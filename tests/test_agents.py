from app.agents import AgentRuntime, build_tools, calculator
from app.gateway import Gateway, MockProvider
from app.rag import RagService, VectorStore


def make_runtime(max_steps: int = 5) -> AgentRuntime:
    store = VectorStore()
    store.ingest("refunds", "Refund Policy", "Refunds are available within 30 days of purchase, no questions asked.")
    rag = RagService(store, Gateway(providers={"mock": MockProvider()}))
    return AgentRuntime(build_tools(rag, "default"), max_steps=max_steps)


def test_calculator_tool_arithmetic():
    assert calculator({"expression": "12 * 8 + 4"})["result"] == 100.0
    assert calculator({"expression": "(10 - 4) / 2"})["result"] == 3.0


def test_calculator_rejects_code():
    result = calculator({"expression": "__import__('os').system('echo hi')"})
    assert "error" in result


def test_agent_uses_calculator_for_math_task():
    result = make_runtime().run("What is 12 * 8 + 4?")
    assert result.status == "completed"
    assert result.trace[0].tool == "calculator"
    assert "100" in result.answer


def test_agent_answers_from_docs_by_default():
    result = make_runtime().run("What is the refund window?")
    assert result.status == "completed"
    assert result.trace[0].tool == "rag_query"
    assert "30" in result.answer


def test_agent_hands_off_for_angry_customer():
    result = make_runtime().run("I am furious, I want to cancel my account and speak to a human")
    assert result.status == "needs_human"
    assert result.trace[-1].tool == "human_handoff"
    assert result.trace[-1].result["handoff"] is True


def test_agent_respects_max_steps():
    runtime = make_runtime(max_steps=1)
    result = runtime.run("What is 3 * 3 and what time is it today?")
    assert len(result.trace) == 1
