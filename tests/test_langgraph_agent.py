"""LangGraph agent runtime: same contract as the hand-rolled runtime,
plus the real interrupt/resume handoff. Fully offline (mock RAG)."""
import pytest
from fastapi.testclient import TestClient

from app.agents.graph import GraphAgentRunner, GraphResumeError
from app.gateway import Gateway, MockProvider
from app.main import create_app
from app.rag import RagService, VectorStore

ANGRY = "I am furious, I want to cancel my account and speak to a human"


def make_runner() -> GraphAgentRunner:
    store = VectorStore()
    store.ingest("refunds", "Refund Policy", "Refunds are available within 30 days of purchase, no questions asked.")
    rag = RagService(store, Gateway(providers={"mock": MockProvider()}))
    return GraphAgentRunner(rag)


def test_graph_agent_uses_calculator():
    result = make_runner().run("default", "What is 12 * 8 + 4?")
    assert result["status"] == "completed"
    assert result["trace"][0]["tool"] == "calculator"
    assert "100" in result["answer"]
    assert result["thread_id"]


def test_graph_agent_answers_from_docs_by_default():
    result = make_runner().run("default", "What is the refund window?")
    assert result["status"] == "completed"
    assert result["trace"][0]["tool"] == "rag_query"
    assert "30" in result["answer"]


def test_graph_agent_handoff_interrupts_and_resume_approves():
    runner = make_runner()
    paused = runner.run("default", ANGRY)
    assert paused["status"] == "needs_human"
    assert paused["trace"][-1]["tool"] == "human_handoff"
    assert paused["trace"][-1]["result"]["pending"] is True

    done = runner.resume(paused["thread_id"], approved=True)
    assert done["status"] == "completed"
    assert done["trace"][-1]["tool"] == "human_handoff"
    assert done["trace"][-1]["result"]["approved"] is True
    assert "approved" in done["answer"]


def test_graph_agent_resume_declined():
    runner = make_runner()
    paused = runner.run("default", ANGRY)
    done = runner.resume(paused["thread_id"], approved=False)
    assert done["status"] == "completed"
    assert done["trace"][-1]["result"]["approved"] is False
    assert "declined" in done["answer"]


def test_graph_resume_unknown_thread_raises():
    with pytest.raises(GraphResumeError):
        make_runner().resume("no-such-thread", approved=True)


def test_agents_api_run_and_resume_round_trip():
    client = TestClient(create_app())
    resp = client.post("/agents/run", json={"tenant": "default", "task": ANGRY})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "needs_human"
    assert body["thread_id"]

    resp2 = client.post("/agents/resume", json={"thread_id": body["thread_id"], "approved": True})
    assert resp2.status_code == 200
    assert resp2.json()["status"] == "completed"

    resp3 = client.post("/agents/resume", json={"thread_id": "nope", "approved": True})
    assert resp3.status_code == 409


def test_state_wires_graph_when_langgraph_present():
    from app.state import build_state

    assert build_state().agent_graph is not None
