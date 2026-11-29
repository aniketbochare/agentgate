import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client() -> TestClient:
    return TestClient(create_app())


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_gateway_chat_plain(client):
    resp = client.post("/gateway/chat", json={"tenant": "acme", "user_message": "hello gateway"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "mock"
    assert body["cost_usd"] > 0


def test_gateway_chat_resolves_prompt_library(client):
    # Seeded in app/state.py: default/support-assistant v1 is active.
    resp = client.post(
        "/gateway/chat",
        json={
            "tenant": "default",
            "prompt_name": "support-assistant",
            "prompt_variables": {"product": "NimbusDesk"},
            "user_message": "hi",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["prompt_version"] == 1


def test_gateway_chat_flaky_tenant_falls_back(client):
    resp = client.post("/gateway/chat", json={"tenant": "flaky", "user_message": "ping"})
    assert resp.status_code == 200
    assert resp.json()["model"] == "mock-1"
    stats = client.get("/gateway/stats").json()
    assert stats["total_requests"] >= 3  # 2 failed attempts (retry) + 1 success


def test_prompt_lifecycle_over_http(client):
    created = client.post(
        "/prompts",
        json={"tenant": "acme", "name": "greeter", "template": "Hello {{name}}", "note": "v1"},
    )
    assert created.status_code == 201
    rendered = client.post(
        "/prompts/render", json={"tenant": "acme", "name": "greeter", "variables": {"name": "Sam"}}
    )
    assert rendered.json()["text"] == "Hello Sam"
    client.post(
        "/prompts",
        json={"tenant": "acme", "name": "greeter", "template": "Hey {{name}}", "note": "v2"},
    )
    assert client.post("/prompts/acme/greeter/rollback").json()["active_version"] == 1
    got = client.get("/prompts/acme/greeter").json()
    assert got["active_version"] == 1
    assert len(got["versions"]) == 2


def test_rag_flow_over_http(client):
    ingest = client.post(
        "/rag/ingest",
        json={
            "documents": [
                {
                    "id": "refunds",
                    "title": "Refund Policy",
                    "text": "Refunds are available within 30 days of purchase, issued to the original payment method.",
                }
            ]
        },
    )
    assert ingest.status_code == 201
    assert ingest.json()["ingested_chunks"] == 1
    query = client.post("/rag/query", json={"question": "How long do I have to get a refund?"})
    assert query.status_code == 200
    assert "[refunds]" in query.json()["answer"]


def test_agent_run_over_http_with_handoff(client):
    resp = client.post("/agents/run", json={"task": "I am angry and want to cancel my account, get me a human"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "needs_human"
    assert body["trace"][0]["tool"] == "human_handoff"
