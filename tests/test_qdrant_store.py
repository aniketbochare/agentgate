"""Qdrant vector store against an in-memory Qdrant client — same contract
as the Phase 1 in-memory store, no server and no network."""
import pytest
from qdrant_client import QdrantClient

from app.rag import VectorStore
from app.rag.qdrant_store import QdrantVectorStore, build_vector_store

REFUND = "Refunds are available within 30 days of purchase, no questions asked. Refunds are paid to the original payment method."
PRICING = "The Pro plan costs twenty dollars per month. The Enterprise plan adds SSO and audit logs."


@pytest.fixture()
def store():
    return QdrantVectorStore(client=QdrantClient(":memory:"), collection="test_docs")


def test_ingest_and_len(store):
    assert store.ingest("refunds", "Refund Policy", REFUND) == 1
    assert store.ingest("pricing", "Pricing", PRICING) == 1
    assert len(store) == 2


def test_search_returns_scored_chunks_with_payload(store):
    store.ingest("refunds", "Refund Policy", REFUND)
    store.ingest("pricing", "Pricing", PRICING)
    hits = store.search("how long do I have to get a refund", k=1)
    assert hits[0].chunk.doc_id == "refunds"
    assert hits[0].chunk.chunk_id == "refunds#0"
    assert hits[0].chunk.title == "Refund Policy"
    assert hits[0].score > 0


def test_reingest_overwrites_instead_of_duplicating(store):
    store.ingest("refunds", "Refund Policy", REFUND)
    store.ingest("refunds", "Refund Policy", REFUND)
    assert len(store) == 1


def test_factory_selects_in_memory_without_env(monkeypatch):
    monkeypatch.delenv("QDRANT_URL", raising=False)
    assert isinstance(build_vector_store(), VectorStore)


def test_factory_selects_qdrant_with_env(monkeypatch):
    monkeypatch.setenv("QDRANT_URL", ":memory:")
    assert isinstance(build_vector_store(), QdrantVectorStore)
