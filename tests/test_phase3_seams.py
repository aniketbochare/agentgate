"""Phase 3 cloud seams: Vertex route + store, ledger sinks, Pub/Sub
events, Ollama route.

Everything here is offline by construction: LiteLLM is faked in
sys.modules (the Phase 2 pattern), the Vertex/BigQuery/PubSub clients
are fakes implementing the wrapper interfaces, and no google-cloud-*
package is installed. The seams under test are the contracts — env
selection, route resolution, batching, isolation — not Google's SDKs.
"""
import json
import sys
import types

import pytest

from app.events import NullPublisher, PubSubPublisher, build_event_publisher
from app.gateway import Gateway, Message, MockProvider
from app.gateway.providers import LiteLLMProvider
from app.gateway.sinks import BigQueryLedgerSink, JsonlLedgerSink, build_ledger_sink
from app.rag.embeddings import cosine, embed
from app.rag.vertex_store import VertexVectorStore

MSGS = [Message(role="user", content="Hello there")]


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
def make_fake_litellm():
    calls = []

    def completion(model=None, messages=None, stream=False, stream_options=None, extra_headers=None):
        calls.append({"model": model})
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=f"answer from {model}"))],
            usage=types.SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    def completion_cost(completion_response=None):
        return 0.001

    return types.SimpleNamespace(completion=completion, completion_cost=completion_cost, calls=calls)


@pytest.fixture()
def fake_litellm(monkeypatch):
    fake = make_fake_litellm()
    monkeypatch.setitem(sys.modules, "litellm", fake)
    return fake


def litellm_gateway():
    return Gateway(providers={"litellm": LiteLLMProvider(), "mock": MockProvider()})


class FakeVertexClient:
    """In-memory stand-in for VertexMatchingEngineClient: honours the
    tenant restricts the way the real service does."""

    def __init__(self):
        self.points: dict[str, tuple[list[float], str]] = {}  # id -> (embedding, tenant)

    def upsert(self, datapoints):
        for d in datapoints:
            self.points[d["id"]] = (d["embedding"], d["tenant"])

    def find_neighbors(self, embedding, tenant, k):
        scored = [
            (pid, 1.0 - cosine(embedding, vec))
            for pid, (vec, t) in self.points.items()
            if t == tenant
        ]
        scored.sort(key=lambda x: x[1])
        return scored[:k]

    def remove(self, datapoint_ids):
        for pid in datapoint_ids:
            self.points.pop(pid, None)


class FakeBigQueryClient:
    def __init__(self, errors=()):
        self.calls: list[tuple[str, list[dict]]] = []
        self._errors = list(errors)

    def insert_rows_json(self, table, rows):
        self.calls.append((table, list(rows)))
        return list(self._errors)


class FakePubSubClient:
    def __init__(self):
        self.published: list[dict] = []

    def topic_path(self, project, topic):
        return f"projects/{project}/topics/{topic}"

    def publish(self, path, data, **attrs):
        self.published.append({"path": path, "data": data, "attrs": attrs})
        return types.SimpleNamespace(result=lambda timeout=None: "msg-1")


class RecordingPublisher:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def publish(self, event_type, payload):
        self.events.append((event_type, payload))


# ---------------------------------------------------------------------------
# Vertex AI route via LiteLLM
# ---------------------------------------------------------------------------
def test_vertex_route_resolves_when_project_configured(fake_litellm, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project")
    gateway = litellm_gateway()
    route = gateway.route_for("vertex")
    assert route.primary == ("litellm", "vertex_ai/gemini-3.8-flash")

    out = gateway.chat("vertex", MSGS)
    assert out.provider == "litellm"
    assert out.model == "vertex_ai/gemini-3.8-flash"
    assert fake_litellm.calls[0]["model"] == "vertex_ai/gemini-3.8-flash"
    # The ledger carries the same model string, so Vertex spend is
    # distinguishable from Gemini-API spend in the rollup.
    assert gateway.ledger[-1].model == "vertex_ai/gemini-3.8-flash"


def test_vertex_route_absent_without_project(fake_litellm, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("VERTEXAI_PROJECT", raising=False)
    gateway = litellm_gateway()
    # No dedicated vertex tenant: the name falls back to the default route.
    assert gateway.route_for("vertex") == gateway.route_for("no-such-tenant")


# ---------------------------------------------------------------------------
# Ollama route
# ---------------------------------------------------------------------------
def test_ollama_route_resolves_when_host_configured(fake_litellm, monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")
    gateway = litellm_gateway()
    route = gateway.route_for("offline-local")
    assert route.primary == ("litellm", "ollama/llama3.1")
    assert route.fallback == [("mock", "mock-1")]

    out = gateway.chat("offline-local", MSGS)
    assert out.model == "ollama/llama3.1"
    assert fake_litellm.calls[0]["model"] == "ollama/llama3.1"


def test_ollama_route_absent_without_host(fake_litellm, monkeypatch):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    gateway = litellm_gateway()
    assert gateway.route_for("offline-local") == gateway.route_for("no-such-tenant")


# ---------------------------------------------------------------------------
# VertexVectorStore against the fake client
# ---------------------------------------------------------------------------
def make_vertex_store(tenant="acme"):
    client = FakeVertexClient()
    return VertexVectorStore(client=client, tenant=tenant), client


def test_vertex_store_ingest_search_delete_roundtrip():
    store, client = make_vertex_store()
    n = store.ingest("refund-policy", "Refund Policy", "Refunds are available within 30 days of purchase.")
    assert n >= 1
    assert len(store) == n

    hits = store.search("How long do I have to get a refund?", k=2)
    assert hits
    assert hits[0].chunk.doc_id == "refund-policy"
    assert hits[0].chunk.text  # text comes back for citation
    assert 0.0 <= hits[0].score <= 1.0  # cosine distance converted to similarity

    removed = store.delete("refund-policy")
    assert removed == n
    assert len(store) == 0
    assert store.search("refund", k=2) == []


def test_vertex_store_tenant_isolation_via_restricts():
    client = FakeVertexClient()
    acme = VertexVectorStore(client=client, tenant="acme")
    globex = VertexVectorStore(client=client, tenant="globex")
    acme.ingest("acme-doc", "Acme", "Acme refunds are processed in five business days.")
    # Same underlying index, different restrict: globex sees nothing.
    assert globex.search("refunds", k=4) == []
    assert acme.search("refunds", k=4)


def test_vertex_store_skips_vectors_without_local_text():
    store, client = make_vertex_store()
    # A datapoint upserted by "another process": present in the index,
    # absent from this process's payload map — unrenderable, so skipped.
    client.upsert([{"id": "foreign#0", "embedding": embed("refund policy"), "tenant": "acme"}])
    assert store.search("refund policy", k=4) == []


def test_vertex_store_missing_env_is_a_named_error(monkeypatch):
    for var in ("VERTEX_PROJECT", "GOOGLE_CLOUD_PROJECT", "VERTEX_INDEX_ID", "VERTEX_INDEX_ENDPOINT", "VERTEX_DEPLOYED_INDEX_ID"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(RuntimeError, match="VERTEX_INDEX_ID"):
        VertexVectorStore()


# ---------------------------------------------------------------------------
# Ledger sinks
# ---------------------------------------------------------------------------
def test_no_sink_by_default(monkeypatch):
    monkeypatch.delenv("BIGQUERY_DATASET", raising=False)
    monkeypatch.delenv("LEDGER_JSONL_PATH", raising=False)
    assert build_ledger_sink() is None
    gateway = Gateway(providers={"mock": MockProvider()})
    assert gateway.ledger_sink is None


def test_jsonl_sink_receives_every_ledger_entry(tmp_path):
    path = tmp_path / "ledger.jsonl"
    gateway = Gateway(providers={"mock": MockProvider()}, ledger_sink=JsonlLedgerSink(path))
    gateway.chat("default", MSGS)
    gateway.chat("flaky", MSGS)  # 2 failure entries (retry-once) + 1 success
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == len(gateway.ledger) == 4
    assert {r["ok"] for r in rows} == {True, False}
    assert all("recorded_at" in r for r in rows)
    assert gateway.stats()["ledger_sink"] == "JsonlLedgerSink"


def test_bigquery_sink_batches_and_flushes():
    client = FakeBigQueryClient()
    sink = BigQueryLedgerSink("agentgate_demo", client=client, batch_size=3)
    gateway = Gateway(providers={"mock": MockProvider()}, ledger_sink=sink)
    gateway.chat("default", MSGS)
    gateway.chat("default", MSGS)
    assert client.calls == []  # below batch size: nothing inserted yet
    gateway.chat("default", MSGS)
    assert len(client.calls) == 1
    table, rows = client.calls[0]
    assert table == "agentgate_demo.ledger_entries"
    assert len(rows) == 3
    assert rows[0]["tenant"] == "default" and rows[0]["provider"] == "mock"
    sink.flush()  # empty buffer: no further call
    assert len(client.calls) == 1


def test_bigquery_sink_insert_errors_are_recorded_not_raised():
    client = FakeBigQueryClient(errors=[{"index": 0, "errors": [{"reason": "invalid"}]}])
    sink = BigQueryLedgerSink("agentgate_demo", client=client, batch_size=1)
    gateway = Gateway(providers={"mock": MockProvider()}, ledger_sink=sink)
    out = gateway.chat("default", MSGS)  # the chat itself must still succeed
    assert out.provider == "mock"
    assert sink.dropped_batches == 1
    assert sink.insert_errors


def test_broken_sink_never_breaks_a_chat():
    class ExplodingSink:
        def append(self, entry):
            raise RuntimeError("disk full")

    gateway = Gateway(providers={"mock": MockProvider()}, ledger_sink=ExplodingSink())
    out = gateway.chat("default", MSGS)
    assert out.text
    assert gateway.ledger_sink_errors == 1
    assert len(gateway.ledger) == 1  # in-memory ledger is unaffected


# ---------------------------------------------------------------------------
# Pub/Sub events
# ---------------------------------------------------------------------------
def test_default_publisher_is_null(monkeypatch):
    monkeypatch.delenv("PUBSUB_TOPIC", raising=False)
    assert isinstance(build_event_publisher(), NullPublisher)


def test_gateway_emits_conversation_completed():
    publisher = RecordingPublisher()
    gateway = Gateway(providers={"mock": MockProvider()}, event_publisher=publisher)
    gateway.chat("default", MSGS)
    assert len(publisher.events) == 1
    event_type, payload = publisher.events[0]
    assert event_type == "conversation.completed"
    assert payload["tenant"] == "default"
    assert payload["provider"] == "mock"
    assert payload["cached"] is False
    assert payload["trace_id"]


def test_gateway_emits_for_streamed_turns_too():
    publisher = RecordingPublisher()
    gateway = Gateway(providers={"mock": MockProvider()}, event_publisher=publisher)
    events = list(gateway.chat_stream("default", MSGS))
    assert events[-1]["type"] == "done"
    assert [e[0] for e in publisher.events] == ["conversation.completed"]


def test_broken_publisher_never_breaks_a_chat():
    class ExplodingPublisher:
        def publish(self, event_type, payload):
            raise RuntimeError("broker down")

    gateway = Gateway(providers={"mock": MockProvider()}, event_publisher=ExplodingPublisher())
    assert gateway.chat("default", MSGS).text


def test_pubsub_publisher_envelope_and_topic_path():
    client = FakePubSubClient()
    publisher = PubSubPublisher("conversation-events", client=client, project="demo-project")
    assert publisher.topic_path == "projects/demo-project/topics/conversation-events"
    publisher.publish("conversation.completed", {"tenant": "acme", "cost_usd": 0.01})
    (sent,) = client.published
    body = json.loads(sent["data"])
    assert body["event_type"] == "conversation.completed"
    assert body["payload"]["tenant"] == "acme"
    assert sent["attrs"]["event_type"] == "conversation.completed"
    assert sent["attrs"]["tenant"] == "acme"


def test_pubsub_publisher_accepts_full_topic_path():
    client = FakePubSubClient()
    publisher = PubSubPublisher("projects/other/topics/t", client=client)
    assert publisher.topic_path == "projects/other/topics/t"
