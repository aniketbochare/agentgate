"""Survey durability (ADR 0018, gap G-4): the survey sink.

The claim under test: with `SURVEY_JSONL_PATH` set, survey records
survive a restart — a rebuilt service reloads them from the sink,
still tenant-scoped — and a sink failure is counted, never raised
into the submission path (the ledger sink's posture). Without the
env var, behaviour is the pre-chapter in-memory default.
"""
import pytest

from app.gateway import Gateway, MockProvider
from app.surveys import JsonlSurveySink, LexiconSentimentScorer, SurveyService, SurveySink


def _service(sink=None, env_sink=True) -> SurveyService:
    kwargs = {}
    if not env_sink:
        kwargs["sink"] = sink
    elif sink is not None:
        kwargs["sink"] = sink
    return SurveyService(
        gateway=Gateway(providers={"mock": MockProvider()}),
        scorer=LexiconSentimentScorer(),
        **kwargs,
    )


def _submit(service: SurveyService, tenant: str, conversation_id: str, csat: int = 5):
    return service.submit(
        tenant,
        conversation_id=conversation_id,
        csat=csat,
        feedback_text="great and fast",
        resolved_confirmed=True,
    )


def test_jsonl_sink_roundtrip(tmp_path):
    sink = JsonlSurveySink(tmp_path / "surveys.jsonl")
    sink.append({"tenant": "acme", "conversation_id": "c1", "csat": 5})
    sink.append({"tenant": "globex", "conversation_id": "c2", "csat": 2})
    loaded = sink.load()
    assert [r["conversation_id"] for r in loaded] == ["c1", "c2"]
    sink.replace_all([{"tenant": "globex", "conversation_id": "c2", "csat": 2}])
    assert [r["conversation_id"] for r in sink.load()] == ["c2"]


def test_records_survive_rebuild_and_stay_tenant_scoped(tmp_path):
    path = tmp_path / "surveys.jsonl"
    first = _service(sink=JsonlSurveySink(path))
    _submit(first, "acme", "conv-a1")
    _submit(first, "acme", "conv-a2", csat=4)
    _submit(first, "globex", "conv-g1", csat=2)

    rebuilt = _service(sink=JsonlSurveySink(path))
    assert [r["conversation_id"] for r in rebuilt.list("acme")] == ["conv-a1", "conv-a2"]
    assert [r["conversation_id"] for r in rebuilt.list("globex")] == ["conv-g1"]
    summary = rebuilt.summary("acme")
    assert summary["count"] == 2
    assert summary["mean_csat"] == pytest.approx(4.5)


def test_sink_selected_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SURVEY_JSONL_PATH", str(tmp_path / "env-surveys.jsonl"))
    first = SurveyService(gateway=Gateway(providers={"mock": MockProvider()}), scorer=LexiconSentimentScorer())
    assert isinstance(first.sink, JsonlSurveySink)
    _submit(first, "acme", "conv-env")
    second = SurveyService(gateway=Gateway(providers={"mock": MockProvider()}), scorer=LexiconSentimentScorer())
    assert [r["conversation_id"] for r in second.list("acme")] == ["conv-env"]


def test_no_sink_by_default(monkeypatch):
    monkeypatch.delenv("SURVEY_JSONL_PATH", raising=False)
    service = SurveyService(gateway=Gateway(providers={"mock": MockProvider()}), scorer=LexiconSentimentScorer())
    assert service.sink is None


class _BoomSink(SurveySink):
    def append(self, record):
        raise OSError("disk is gone")

    def load(self):
        return []

    def replace_all(self, records):
        raise OSError("disk is gone")


def test_sink_failure_is_counted_never_raised():
    service = _service(sink=_BoomSink())
    record = _submit(service, "acme", "conv-boom")
    assert record["conversation_id"] == "conv-boom"  # submission succeeded
    assert service.sink_errors == 1
    assert service.summary("acme")["count"] == 1  # the in-memory record is intact


def test_purge_rewrites_sink_so_restart_cannot_resurrect(tmp_path):
    path = tmp_path / "surveys.jsonl"
    service = _service(sink=JsonlSurveySink(path))
    _submit(service, "acme", "conv-a1")
    _submit(service, "globex", "conv-g1")
    assert service.purge_tenant("acme") == 1
    rebuilt = _service(sink=JsonlSurveySink(path))
    assert rebuilt.list("acme") == []
    assert [r["conversation_id"] for r in rebuilt.list("globex")] == ["conv-g1"]
