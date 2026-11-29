"""Chapter 5: the LangChain ecosystem — LangSmith seam (env-gated,
per-tenant projects, never a dependency), the eval export with a
fake client, LangGraph checkpointer selection, the LangChain
splitter preference, and Studio wiring.

The langsmith package happens to be installed in this venv (LangChain
brings it), but every test here stubs at the seam's own boundaries —
no network, no real LangSmith account, no traces leave the process.
"""
import json
import sys
import types
from pathlib import Path

import pytest

from app import observability
from app.observability import (
    configure_langsmith,
    get_langsmith_tracer,
    langchain_config,
    langsmith_enabled,
    langsmith_project_for,
)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset_langsmith(monkeypatch):
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.delenv("LANGSMITH_TRACING", raising=False)
    observability._langsmith_tracer_factory = None
    yield
    observability._langsmith_tracer_factory = None


# ---------------------------------------------------------------------------
# LangSmith seam
# ---------------------------------------------------------------------------
def test_langsmith_disabled_without_key():
    assert langsmith_enabled({}) is False
    assert configure_langsmith({}) is False
    assert get_langsmith_tracer("acme") is None
    config = langchain_config("trace-1", "acme")
    assert "callbacks" not in config  # nothing rides the run
    assert config["metadata"] == {"trace_id": "trace-1", "tenant": "acme"}


def test_langsmith_projects_are_per_tenant():
    assert langsmith_project_for("acme") == "agentgate-acme"
    assert langsmith_project_for("globex") == "agentgate-globex"
    assert langsmith_project_for(None) == "agentgate-default"


def test_langsmith_tracer_rides_the_config_when_configured(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test-key")
    seen = {}

    class FakeTracer:
        def __init__(self, project):
            seen["project"] = project

    observability._langsmith_tracer_factory = lambda project: FakeTracer(project)
    assert configure_langsmith() is True
    tracer = get_langsmith_tracer("acme")
    assert isinstance(tracer, FakeTracer) and seen["project"] == "agentgate-acme"
    config = langchain_config("trace-1", "acme")
    assert len(config["callbacks"]) == 1
    assert isinstance(config["callbacks"][0], FakeTracer)


# ---------------------------------------------------------------------------
# Eval export (fake client — the seam's whole point)
# ---------------------------------------------------------------------------
class FakeDataset:
    id = "ds-1"


class FakeLangSmithClient:
    def __init__(self, existing_case_ids=()):
        self.existing = list(existing_case_ids)
        self.created_examples = []
        self.dataset_created = False
        self.evaluated = None

    def has_dataset(self, dataset_name):
        return bool(self.existing) or self.dataset_created

    def read_dataset(self, dataset_name):
        return FakeDataset()

    def create_dataset(self, name, description=None):
        self.dataset_created = True
        return FakeDataset()

    def list_examples(self, dataset_id):
        return [types.SimpleNamespace(inputs={"case_id": cid}) for cid in self.existing]

    def create_example(self, inputs, outputs, dataset_id):
        self.created_examples.append((inputs, outputs))
        self.existing.append(inputs["case_id"])

    def evaluate(self, target, data, evaluators, experiment_prefix):
        self.evaluated = {"data": data, "evaluators": len(evaluators), "prefix": experiment_prefix}
        return "fake-experiment-result"


def _cases():
    from app.evals.run import load_cases

    return load_cases()


def test_export_dataset_creates_and_uploads():
    from app.evals.langsmith_export import export_dataset

    client = FakeLangSmithClient()
    summary = export_dataset(client, _cases())
    assert summary["examples_created"] == summary["examples_total"] == len(_cases())
    first_inputs, first_outputs = client.created_examples[0]
    assert first_inputs["question"] and first_inputs["case_id"]
    assert "expected_keywords" in first_outputs


def test_export_dataset_is_idempotent():
    from app.evals.langsmith_export import export_dataset

    client = FakeLangSmithClient()
    export_dataset(client, _cases())
    again = export_dataset(client, _cases())
    assert again["examples_created"] == 0


def test_export_refuses_without_key(monkeypatch, capsys):
    from app.evals.langsmith_export import main

    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    assert main([]) == 2
    assert "LANGSMITH_API_KEY is not set" in capsys.readouterr().err


def test_scoring_evaluators_wrap_the_harness_metrics():
    from app.evals.langsmith_export import scoring_evaluators

    evaluators = scoring_evaluators()
    assert len(evaluators) == 2
    run = types.SimpleNamespace(outputs={"answer": "Refunds are available within 30 days.", "context": "Refunds are available within 30 days of purchase."})
    example = types.SimpleNamespace(outputs={"expected_keywords": ["30"]})
    scores = {ev(run, example)["key"]: ev(run, example)["score"] for ev in evaluators}
    assert scores["faithfulness"] > 0.5
    assert scores["answer_relevance"] == 1.0


# ---------------------------------------------------------------------------
# LangGraph checkpointer selection + Studio
# ---------------------------------------------------------------------------
def test_checkpointer_defaults_to_memory():
    pytest.importorskip("langgraph")
    from langgraph.checkpoint.memory import MemorySaver

    from app.agents.graph import build_checkpointer

    assert isinstance(build_checkpointer({}), MemorySaver)
    assert isinstance(build_checkpointer({"LANGGRAPH_CHECKPOINTER": "memory"}), MemorySaver)


def test_checkpointer_sqlite_falls_soft_without_the_extra():
    pytest.importorskip("langgraph")
    from langgraph.checkpoint.memory import MemorySaver

    from app.agents.graph import build_checkpointer

    # langgraph-checkpoint-sqlite is not installed in this venv: the
    # selection must degrade to memory, never raise.
    if "langgraph.checkpoint.sqlite" not in sys.modules:
        try:
            import langgraph.checkpoint.sqlite  # noqa: F401

            pytest.skip("sqlite checkpointer is installed here; fallback path not exercisable")
        except ImportError:
            pass
    saver = build_checkpointer({"LANGGRAPH_CHECKPOINTER": "sqlite"})
    assert isinstance(saver, MemorySaver)


def test_langgraph_json_points_at_a_real_graph():
    pytest.importorskip("langgraph")
    config = json.loads((ROOT / "langgraph.json").read_text())
    assert config["graphs"]["agentgate_agent"].endswith("app/agents/studio.py:graph")
    from app.agents.studio import graph

    assert graph is not None  # the compiled graph Studio would serve


# ---------------------------------------------------------------------------
# KB chunking: the contract, whichever splitter is active
# ---------------------------------------------------------------------------
def test_chunk_text_contract():
    from app.rag.store import chunk_text

    text = ("NimbusDesk refunds are available within 30 days of purchase. " * 30).strip()
    chunks = chunk_text(text, size=500, overlap=100)
    assert len(chunks) > 1
    assert all(0 < len(c) <= 600 for c in chunks)  # ~size, with boundary slack
    assert chunk_text("") == []
    assert chunk_text("short text") == ["short text"]


def test_chunk_text_prefers_langchain_splitter_when_present(monkeypatch):
    fake = types.ModuleType("langchain_text_splitters")

    class FakeSplitter:
        def __init__(self, chunk_size, chunk_overlap):
            self.chunk_size = chunk_size

        def split_text(self, text):
            return ["langchain-chunk-1", "langchain-chunk-2"]

    fake.RecursiveCharacterTextSplitter = FakeSplitter
    monkeypatch.setitem(sys.modules, "langchain_text_splitters", fake)
    from app.rag.store import chunk_text

    assert chunk_text("x " * 400, size=500, overlap=100) == ["langchain-chunk-1", "langchain-chunk-2"]


# ---------------------------------------------------------------------------
# Braintrust export (fake transport — no network, no account)
# ---------------------------------------------------------------------------
class _FakeResp:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        return None


def _braintrust_transport(calls):
    def request(method, url, *, headers=None, params=None, json_body=None, timeout=30.0):
        calls.append({"method": method, "url": url, "headers": headers, "params": params, "json": json_body})
        if url.endswith("/v1/project") and method == "GET":
            return _FakeResp({"objects": []})
        if url.endswith("/v1/project"):
            return _FakeResp({"id": "proj-1"})
        if url.endswith("/v1/experiment"):
            return _FakeResp({"id": "exp-1"})
        if "/insert" in url:
            return _FakeResp({"row_ids": ["r"] * len(json_body["events"])})
        raise AssertionError(f"unexpected call {method} {url}")

    return request


def _run_details():
    from app.evals.run import evaluate_cases, load_sample_docs
    from app.state import build_state

    state = build_state()
    for doc in load_sample_docs():
        state.rag_store.ingest(doc["id"], doc["title"], doc["text"])
    return evaluate_cases(state)


def test_braintrust_export_flow_and_event_shape():
    from app.evals.braintrust_export import BraintrustClient, export_run

    calls = []
    client = BraintrustClient("bt-test-key", transport=_braintrust_transport(calls))
    details = _run_details()
    summary = export_run(details, {"faithfulness": 0.94}, client=client)
    assert summary["events"] == len(details) == 16
    assert summary["experiment_id"] == "exp-1"
    # Auth rode every call; no key appears in any URL.
    assert all(c["headers"]["Authorization"] == "Bearer bt-test-key" for c in calls)
    assert all("bt-test-key" not in c["url"] for c in calls)
    insert = next(c for c in calls if "/insert" in c["url"])
    event = insert["json"]["events"][0]
    assert set(event["scores"]) == {"faithfulness", "answer_relevance", "context_precision", "judge"}
    assert event["metadata"]["case_id"] == details[0]["id"]
    assert event["input"] and "output" in event and "expected" in event


def test_braintrust_export_refuses_without_key(monkeypatch):
    from app.evals.braintrust_export import export_run

    monkeypatch.delenv("BRAINTRUST_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="BRAINTRUST_API_KEY is not set"):
        export_run(_run_details(), {})


def test_braintrust_cli_refuses_without_key(monkeypatch, capsys):
    from app.evals.braintrust_export import main

    monkeypatch.delenv("BRAINTRUST_API_KEY", raising=False)
    assert main([]) == 2
    assert "BRAINTRUST_API_KEY is not set" in capsys.readouterr().err


def test_eval_run_export_flag_warns_but_never_flips_the_gate(monkeypatch, capsys):
    # No key configured: the flag must warn, and the gate must still
    # pass on its own merits — the observatory never decides.
    from app.evals.run import main

    monkeypatch.delenv("BRAINTRUST_API_KEY", raising=False)
    assert main(["--export", "braintrust"]) == 0
    out = capsys.readouterr().out
    assert "CI GATE: PASS" in out
    assert "braintrust export failed (gate verdict unaffected)" in out
