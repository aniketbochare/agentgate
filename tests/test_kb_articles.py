"""Knowledge-base injection: articles in, cited answers out, articles deleted.

Offline, in-memory per-tenant stores, mock provider. The flow under
test is the console's: POST /rag/articles -> ask in RAG mode -> the
answer cites the injected article exactly like a sample doc -> DELETE
-> it is gone from both the listing and retrieval.
"""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.rag.store import VectorStore

ARTICLE = {
    "tenant": "default",
    "title": "Warranty Policy",
    "text": (
        "The NimbusDesk warranty covers parts and labour for five years "
        "from the date of purchase. Accidental damage is not covered."
    ),
}


@pytest.fixture()
def client():
    return TestClient(create_app())


def test_add_list_and_cited_answer(client):
    resp = client.post("/rag/articles", json=ARTICLE)
    assert resp.status_code == 201
    body = resp.json()
    assert body["id"] == "kb-warranty-policy"
    assert body["chunks"] >= 1

    listing = client.get("/rag/articles", params={"tenant": "default"}).json()
    assert [a["id"] for a in listing["articles"]] == ["kb-warranty-policy"]
    assert listing["articles"][0]["chunks"] == body["chunks"]

    answer = client.post(
        "/rag/query",
        json={"tenant": "default", "question": "How long does the warranty cover parts and labour?"},
    ).json()
    assert "kb-warranty-policy" in [s["doc_id"] for s in answer["sources"]]
    assert "[kb-warranty-policy]" in answer["answer"]


def test_articles_are_tenant_isolated(client):
    client.post("/rag/articles", json={**ARTICLE, "tenant": "acme"})
    assert client.get("/rag/articles", params={"tenant": "default"}).json()["articles"] == []
    assert len(client.get("/rag/articles", params={"tenant": "acme"}).json()["articles"]) == 1
    # Retrieval isolation too: the default tenant cannot cite acme's KB.
    answer = client.post(
        "/rag/query",
        json={"tenant": "default", "question": "How long does the warranty cover parts and labour?"},
    ).json()
    assert "kb-warranty-policy" not in [s["doc_id"] for s in answer["sources"]]


def test_delete_article_removes_it_from_store_and_listing(client):
    client.post("/rag/articles", json=ARTICLE)
    resp = client.delete("/rag/articles/kb-warranty-policy", params={"tenant": "default"})
    assert resp.status_code == 200
    assert resp.json()["chunks_removed"] >= 1
    assert client.get("/rag/articles", params={"tenant": "default"}).json()["articles"] == []
    answer = client.post(
        "/rag/query",
        json={"tenant": "default", "question": "How long does the warranty cover parts and labour?"},
    ).json()
    assert "kb-warranty-policy" not in [s["doc_id"] for s in answer["sources"]]
    # Deleting twice is a clean 404, not a 500.
    assert client.delete("/rag/articles/kb-warranty-policy", params={"tenant": "default"}).status_code == 404


def test_duplicate_titles_get_unique_ids_and_empty_text_rejected(client):
    first = client.post("/rag/articles", json=ARTICLE).json()
    second = client.post("/rag/articles", json=ARTICLE).json()
    assert first["id"] == "kb-warranty-policy"
    assert second["id"] == "kb-warranty-policy-2"
    bad = client.post("/rag/articles", json={"tenant": "default", "title": "Empty", "text": "   "})
    assert bad.status_code == 422


def test_vector_store_delete_unit():
    store = VectorStore()
    store.ingest("doc-a", "A", "alpha beta gamma delta epsilon zeta eta theta")
    store.ingest("doc-b", "B", "one two three four five six seven eight")
    removed = store.delete("doc-a")
    assert removed >= 1
    assert all(c.doc_id != "doc-a" for c in store.chunks)
    assert store.delete("doc-a") == 0
