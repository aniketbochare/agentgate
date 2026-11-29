"""LangChain RAG path, fully offline: retriever -> Prompt Library prompt
-> GatewayChatModel (mock provider) -> cited answer, in the exact
response shape the Phase 1 RagService returns."""
from langchain_core.messages import AIMessage, HumanMessage

from app.gateway import Gateway, MockProvider
from app.prompts import PromptLibrary
from app.rag import VectorStore
from app.rag.chain import GatewayChatModel, GatewayRetriever, RagChainService


def make_service() -> RagChainService:
    store = VectorStore()
    store.ingest(
        "refund-policy",
        "Refund Policy",
        "Refunds are available within 30 days of purchase. Refunds are paid to the original payment method within 5 business days.",
    )
    prompts = PromptLibrary()
    prompts.create(
        "default",
        "rag-answer",
        "<<CONTEXT>>\n{context}\n<<END_CONTEXT>>\n\nQuestion: {question}",
        note="test seed",
    )
    return RagChainService(store, Gateway(providers={"mock": MockProvider()}), prompts)


def test_chain_query_grounded_answer_with_citations():
    result = make_service().query("default", "How long do I have to get a refund, and how is it paid?")
    assert result["provider"] == "mock"
    assert result["model"] == "mock-1"
    assert "30 days" in result["answer"]
    assert "[refund-policy]" in result["answer"]
    assert result["sources"][0]["doc_id"] == "refund-policy"
    assert set(result["sources"][0]) == {"doc_id", "chunk_id", "score", "text"}
    assert result["cost_usd"] > 0


def test_gateway_chat_model_speaks_langchain():
    model = GatewayChatModel(gateway=Gateway(providers={"mock": MockProvider()}), tenant="default")
    out = model.invoke([HumanMessage(content="Say hello")])
    assert isinstance(out, AIMessage)
    assert "mock" in out.content
    assert model.last_completion is not None
    assert model.last_completion.provider == "mock"


def test_gateway_retriever_returns_documents_with_metadata():
    service = make_service()
    retriever = GatewayRetriever(store=service.store, k=2)
    docs = retriever.invoke("refund window")
    assert docs
    assert docs[0].metadata["doc_id"] == "refund-policy"
    assert docs[0].metadata["chunk_id"] == "refund-policy#0"
    assert "score" in docs[0].metadata


def test_chain_falls_back_to_default_template_without_library_prompt():
    store = VectorStore()
    store.ingest("refunds", "Refunds", "Refunds are available within 30 days of purchase.")
    service = RagChainService(store, Gateway(providers={"mock": MockProvider()}), PromptLibrary())
    result = service.query("default", "What is the refund window?")
    assert "30 days" in result["answer"]


def test_state_wires_chain_when_langchain_present():
    from app.state import build_state

    assert build_state().rag_chain is not None
