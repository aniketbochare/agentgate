"""Trace ids end to end + structured gateway log lines."""
from fastapi.testclient import TestClient

from app.main import create_app
from app.observability import clear_logs, recent_logs


def test_trace_id_header_on_every_response():
    client = TestClient(create_app())
    resp = client.get("/health")
    assert resp.headers["x-trace-id"]


def test_caller_supplied_trace_id_is_propagated():
    client = TestClient(create_app())
    resp = client.post(
        "/gateway/chat",
        json={"tenant": "acme", "user_message": "trace me"},
        headers={"X-Trace-Id": "trace-abc-123"},
    )
    assert resp.headers["x-trace-id"] == "trace-abc-123"
    assert resp.json()["trace_id"] == "trace-abc-123"


def test_generated_trace_id_matches_header_and_body():
    client = TestClient(create_app())
    resp = client.post("/gateway/chat", json={"tenant": "acme", "user_message": "trace me too"})
    trace_id = resp.json()["trace_id"]
    assert trace_id and len(trace_id) == 32
    assert resp.headers["x-trace-id"] == trace_id


def test_rag_and_agent_responses_carry_trace_id():
    client = TestClient(create_app())
    headers = {"X-Trace-Id": "shared-trace-1"}
    rag = client.post("/rag/query", json={"question": "anything?"}, headers=headers)
    assert rag.json()["trace_id"] == "shared-trace-1"
    agent = client.post("/agents/run", json={"task": "What is 2 + 2?"}, headers=headers)
    assert agent.json()["trace_id"] == "shared-trace-1"


def test_gateway_calls_emit_structured_log_lines():
    clear_logs()
    client = TestClient(create_app())
    payload = {"tenant": "logtest", "user_message": "log this call"}
    client.post("/gateway/chat", json=payload, headers={"X-Trace-Id": "log-trace-1"})
    client.post("/gateway/chat", json=payload, headers={"X-Trace-Id": "log-trace-1"})  # cache hit
    calls = [r for r in recent_logs() if r["event"] == "gateway_call"]
    assert len(calls) == 2
    first, second = calls
    assert first["trace_id"] == "log-trace-1"
    assert first["tenant"] == "logtest" and first["provider"] == "mock"
    assert first["cache_hit"] is False and first["cost_usd"] > 0
    assert first["breaker_state"] == "closed"
    assert second["cache_hit"] is True and second["cost_usd"] == 0.0
