"""Cheap vector stores (ADR 0004, amended 2026-11-29): Pinecone
serverless and Elasticsearch behind the store contract, plus the
factory's cheap-first selection order.

Everything here is offline by construction: both stores are tested
against fakes implementing their wrapper-client interfaces, and
neither the `pinecone` nor the `elasticsearch` package is installed.
The seams under test are the contracts — namespace/index isolation,
citation metadata, score shapes, env selection — not the vendors'
SDKs.
"""
import pytest

from app.rag.elastic_store import ElasticVectorStore, index_for_tenant
from app.rag.embeddings import cosine
from app.rag.pinecone_store import PineconeVectorStore
from app.rag.store import VectorStore
from app.state import make_store_factory, selected_store_kind

REFUND_TEXT = "Refunds are available within 30 days of purchase."


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakePineconeClient:
    """In-memory stand-in for PineconeIndexClient: namespaces are
    isolated dicts, query scores by cosine over the stored values."""

    def __init__(self):
        self.namespaces: dict[str, dict[str, tuple[list[float], dict]]] = {}

    def upsert(self, vectors, namespace):
        ns = self.namespaces.setdefault(namespace, {})
        for v in vectors:
            ns[v["id"]] = (v["values"], dict(v["metadata"]))

    def query(self, vector, namespace, k):
        scored = [
            {"id": vid, "score": cosine(vector, values), "metadata": meta}
            for vid, (values, meta) in self.namespaces.get(namespace, {}).items()
        ]
        scored.sort(key=lambda m: m["score"], reverse=True)
        return scored[:k]

    def delete_ids(self, ids, namespace):
        ns = self.namespaces.get(namespace, {})
        for vid in ids:
            ns.pop(vid, None)

    def list_ids(self, prefix, namespace):
        return [vid for vid in self.namespaces.get(namespace, {}) if vid.startswith(prefix)]

    def count(self, namespace):
        return len(self.namespaces.get(namespace, {}))


class FakeElasticClient:
    """In-memory stand-in for ElasticSearchClient. `search` returns
    RAW cluster scores — (1 + cosine) / 2 in [0, 1], the way a real
    Elasticsearch kNN search does — so the store's conversion back to
    cosine similarity is exercised, not assumed."""

    def __init__(self):
        self.indexes: dict[str, dict[str, dict]] = {}
        self.created: dict[str, int] = {}  # index -> dim it was ensured with

    def ensure_index(self, index, dim):
        self.created[index] = dim
        self.indexes.setdefault(index, {})

    def upsert(self, index, docs):
        idx = self.indexes.setdefault(index, {})
        for d in docs:
            idx[d["id"]] = d

    def search(self, index, vector, k):
        out = [
            {
                "id": d["id"],
                "score": (1.0 + cosine(vector, d["vector"])) / 2.0,
                "chunk_id": d["chunk_id"],
                "doc_id": d["doc_id"],
                "title": d["title"],
                "text": d["text"],
            }
            for d in self.indexes.get(index, {}).values()
        ]
        out.sort(key=lambda h: h["score"], reverse=True)
        return out[:k]

    def delete_doc(self, index, doc_id):
        idx = self.indexes.get(index, {})
        ids = [vid for vid, d in idx.items() if d["doc_id"] == doc_id]
        for vid in ids:
            del idx[vid]
        return len(ids)

    def count(self, index):
        return len(self.indexes.get(index, {}))


# ---------------------------------------------------------------------------
# PineconeVectorStore
# ---------------------------------------------------------------------------
def make_pinecone_store(tenant="acme"):
    client = FakePineconeClient()
    return PineconeVectorStore(client=client, tenant=tenant), client


def test_pinecone_store_ingest_search_delete_roundtrip():
    store, client = make_pinecone_store()
    n = store.ingest("refund-policy", "Refund Policy", REFUND_TEXT)
    assert n >= 1
    assert len(store) == n

    hits = store.search("How long do I have to get a refund?", k=2)
    assert hits
    assert hits[0].chunk.doc_id == "refund-policy"
    # Citation metadata round-trips through the service, not local state.
    assert hits[0].chunk.title == "Refund Policy"
    assert hits[0].chunk.text == REFUND_TEXT
    assert hits[0].chunk.chunk_id == "refund-policy#0"
    assert -1.0 <= hits[0].score <= 1.0

    removed = store.delete("refund-policy")
    assert removed == n
    assert len(store) == 0
    assert store.search("refund", k=2) == []


def test_pinecone_store_tenant_isolation_via_namespaces():
    client = FakePineconeClient()
    acme = PineconeVectorStore(client=client, tenant="acme")
    globex = PineconeVectorStore(client=client, tenant="globex")
    acme.ingest("acme-doc", "Acme", "Acme refunds are processed in five business days.")
    # Same underlying index, different namespace: globex sees nothing.
    assert globex.search("refunds", k=4) == []
    assert acme.search("refunds", k=4)
    assert set(client.namespaces) == {"acme"}


def test_pinecone_store_missing_env_is_a_named_error(monkeypatch):
    for var in ("PINECONE_API_KEY", "PINECONE_INDEX"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(RuntimeError, match="PINECONE_API_KEY"):
        PineconeVectorStore(env={})


# ---------------------------------------------------------------------------
# ElasticVectorStore
# ---------------------------------------------------------------------------
def make_elastic_store(tenant="acme"):
    client = FakeElasticClient()
    return ElasticVectorStore(client=client, tenant=tenant), client


def test_elastic_store_ingest_search_delete_roundtrip():
    store, client = make_elastic_store()
    # The tenant index is ensured with the embedder's dimension.
    assert client.created == {"agentgate_docs_acme": store.embedder.dim}

    n = store.ingest("refund-policy", "Refund Policy", REFUND_TEXT)
    assert n >= 1
    assert len(store) == n

    hits = store.search("How long do I have to get a refund?", k=2)
    assert hits
    assert hits[0].chunk.doc_id == "refund-policy"
    assert hits[0].chunk.title == "Refund Policy"
    assert hits[0].chunk.text == REFUND_TEXT
    assert hits[0].chunk.chunk_id == "refund-policy#0"
    # The raw [0, 1] cluster score was converted back to cosine range.
    assert -1.0 <= hits[0].score <= 1.0

    removed = store.delete("refund-policy")
    assert removed == n
    assert len(store) == 0
    assert store.search("refund", k=2) == []


def test_elastic_store_tenant_isolation_via_indexes():
    client = FakeElasticClient()
    acme = ElasticVectorStore(client=client, tenant="acme")
    globex = ElasticVectorStore(client=client, tenant="globex")
    acme.ingest("acme-doc", "Acme", "Acme refunds are processed in five business days.")
    # Separate indexes per tenant: globex's index exists but is empty.
    assert globex.search("refunds", k=4) == []
    assert acme.search("refunds", k=4)
    assert set(client.created) == {"agentgate_docs_acme", "agentgate_docs_globex"}


def test_elastic_index_naming():
    assert index_for_tenant("default") == "agentgate_docs"
    assert index_for_tenant("acme") == "agentgate_docs_acme"
    # Index names must be lowercase-safe even if a tenant id is not.
    assert index_for_tenant("Acme Corp") == "agentgate_docs_acme-corp"


def test_elastic_store_missing_env_is_a_named_error(monkeypatch):
    monkeypatch.delenv("ELASTIC_URL", raising=False)
    with pytest.raises(RuntimeError, match="ELASTIC_URL"):
        ElasticVectorStore(env={})


# ---------------------------------------------------------------------------
# Factory selection order — cheap first, Vertex explicit-only
# ---------------------------------------------------------------------------
def test_selection_defaults_to_memory():
    assert selected_store_kind({}) == "memory"


def test_selection_qdrant_when_url_set():
    assert selected_store_kind({"QDRANT_URL": "http://localhost:6333"}) == "qdrant"


def test_selection_explicit_wins_over_qdrant_url():
    env = {"VECTOR_STORE": "pinecone", "QDRANT_URL": "http://localhost:6333"}
    assert selected_store_kind(env) == "pinecone"
    env = {"VECTOR_STORE": "elastic", "QDRANT_URL": "http://localhost:6333"}
    assert selected_store_kind(env) == "elastic"
    env = {"VECTOR_STORE": "memory", "QDRANT_URL": "http://localhost:6333"}
    assert selected_store_kind(env) == "memory"


def test_selection_vertex_is_never_inferred():
    # The Phase 3 behaviour — VERTEX_INDEX_ENDPOINT set selects Vertex —
    # is deliberately gone: an hourly-billing endpoint is chosen, never
    # stumbled into.
    assert selected_store_kind({"VERTEX_INDEX_ENDPOINT": "123"}) == "memory"
    env = {"VERTEX_INDEX_ENDPOINT": "123", "QDRANT_URL": "http://localhost:6333"}
    assert selected_store_kind(env) == "qdrant"
    # Only the explicit word selects it.
    assert selected_store_kind({"VECTOR_STORE": "vertex"}) == "vertex"


def test_selection_unknown_kind_is_a_named_error():
    with pytest.raises(RuntimeError, match="VECTOR_STORE"):
        selected_store_kind({"VECTOR_STORE": "weaviate"})


def test_factory_memory_stores_are_per_tenant(monkeypatch):
    for var in ("VECTOR_STORE", "QDRANT_URL", "VERTEX_INDEX_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    factory = make_store_factory()
    acme = factory("acme")
    assert isinstance(acme, VectorStore)
    assert factory("acme") is acme  # cached
    assert factory("globex") is not acme


def test_factory_reaches_pinecone_branch(monkeypatch):
    # No PINECONE_API_KEY: construction fails with the store's named
    # env error, which proves the factory routed there — without the
    # pinecone package installed or any network.
    monkeypatch.setenv("VECTOR_STORE", "pinecone")
    monkeypatch.delenv("PINECONE_API_KEY", raising=False)
    monkeypatch.delenv("PINECONE_INDEX", raising=False)
    with pytest.raises(RuntimeError, match="PINECONE_API_KEY"):
        make_store_factory()("acme")


def test_factory_reaches_elastic_branch(monkeypatch):
    monkeypatch.setenv("VECTOR_STORE", "elastic")
    monkeypatch.delenv("ELASTIC_URL", raising=False)
    with pytest.raises(RuntimeError, match="ELASTIC_URL"):
        make_store_factory()("acme")
