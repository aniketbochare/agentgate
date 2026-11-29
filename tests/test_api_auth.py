"""API-key auth for state-mutating endpoints (app.api.require_admin_key).

The model under test (SECURITY.md): with AGENTGATE_API_KEY set,
mutating endpoints require the bearer token; read-only GETs and the
conversational demo endpoints stay open; with no key set, the demo
runs open (and startup logs a warning). The key value must never
appear in a response.
"""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

KEY = "test-admin-key-12345"
AUTH = {"Authorization": f"Bearer {KEY}"}
PROMPT = {"tenant": "acme", "name": "greeter", "template": "Hello {{name}}", "note": "v1"}
ARTICLE = {"tenant": "acme", "title": "Refunds FAQ", "text": "Refunds are issued within 30 days."}


@pytest.fixture()
def keyed_client(monkeypatch) -> TestClient:
    monkeypatch.setenv("AGENTGATE_API_KEY", KEY)
    return TestClient(create_app())


@pytest.fixture()
def open_client(monkeypatch) -> TestClient:
    monkeypatch.delenv("AGENTGATE_API_KEY", raising=False)
    return TestClient(create_app())


def test_mutating_endpoint_rejects_missing_and_wrong_tokens(keyed_client):
    assert keyed_client.post("/prompts", json=PROMPT).status_code == 401
    wrong = keyed_client.post("/prompts", json=PROMPT, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.json()["detail"]["error"] == "unauthorized"
    # The configured key is never echoed back, on success or failure.
    assert KEY not in wrong.text


def test_mutating_endpoint_accepts_the_key(keyed_client):
    resp = keyed_client.post("/prompts", json=PROMPT, headers=AUTH)
    assert resp.status_code == 201
    assert KEY not in resp.text


def test_read_only_and_conversational_endpoints_stay_open(keyed_client):
    assert keyed_client.get("/prompts").status_code == 200
    assert keyed_client.get("/gateway/stats").status_code == 200
    chat = keyed_client.post("/gateway/chat", json={"tenant": "acme", "user_message": "hi"})
    assert chat.status_code == 200
    query = keyed_client.post("/rag/query", json={"tenant": "acme", "question": "what is this?"})
    assert query.status_code == 200


def test_kb_article_write_and_delete_are_gated(keyed_client):
    assert keyed_client.post("/rag/articles", json=ARTICLE).status_code == 401
    created = keyed_client.post("/rag/articles", json=ARTICLE, headers=AUTH)
    assert created.status_code == 201
    article_id = created.json()["id"]
    assert keyed_client.delete(f"/rag/articles/{article_id}", params={"tenant": "acme"}).status_code == 401
    deleted = keyed_client.delete(f"/rag/articles/{article_id}", params={"tenant": "acme"}, headers=AUTH)
    assert deleted.status_code == 200


def test_rag_ingest_is_gated(keyed_client):
    payload = {"tenant": "acme", "documents": [{"id": "d1", "title": "Doc", "text": "Some text."}]}
    assert keyed_client.post("/rag/ingest", json=payload).status_code == 401
    assert keyed_client.post("/rag/ingest", json=payload, headers=AUTH).status_code == 201


def test_prompt_activation_is_gated(keyed_client):
    assert keyed_client.post("/prompts", json=PROMPT, headers=AUTH).status_code == 201
    assert keyed_client.post("/prompts/acme/greeter/rollback").status_code == 401


def test_open_demo_mode_without_a_key(open_client):
    # No key configured: the offline demo runs open, exactly as before
    # the gate existed (startup logs the api_auth_not_configured
    # warning — behaviour covered by the log, asserted here by the
    # endpoint simply working).
    assert open_client.post("/prompts", json=PROMPT).status_code == 201
    assert open_client.post("/rag/articles", json=ARTICLE).status_code == 201
