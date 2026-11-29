"""LangChain RAG: retriever -> Prompt Library prompt -> gateway -> citations.

The centrepiece is `GatewayChatModel`: a LangChain `BaseChatModel` whose
only job is to call the AgentGate gateway. That one wrapper is what makes
the LangChain ecosystem composable with everything Phase 1 built —
routing, fallback, circuit breaking, rate limiting, the cost ledger and
Langfuse spans all sit *behind* the gateway, so a LangChain chain (or a
LangGraph agent) gets the full platform treatment without knowing any of
it exists. Swapping this wrapper for `ChatAnthropic` / `ChatGoogleGenAI`
directly is a two-line change — and would silently bypass routing, cost
accounting and the breaker, which is exactly the trade-off to be able to
articulate in an interview.

Response contract: `RagChainService.query(...)` returns exactly the dict
shape `RagService.query(...)` returns, so `/rag/query` can prefer the
chain whenever LangChain is installed and fall back to the Phase 1
service when it is not. The `<<CONTEXT>>` prompt contract is preserved,
so the offline mock provider stays grounded through the chain too.

This module imports langchain at top level on purpose: `app.state`
imports it inside a try/except ImportError, so a deployment without the
LangChain dependencies simply never loads it.
"""
from __future__ import annotations

from typing import Any, Iterator

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.documents import Document
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.retrievers import BaseRetriever
from pydantic import ConfigDict, PrivateAttr

from ..gateway import Completion, Gateway, Message
from ..observability import langchain_config
from ..prompts import PromptLibrary, PromptNotFound
from .store import ScoredChunk

# The grounding instruction the Phase 1 service uses; kept identical so
# both paths behave the same way against the same providers.
SYSTEM_INSTRUCTION = "Answer the question using only the retrieved context. If the context is silent, say so."

# Fallback user template when the tenant has no "rag-answer" prompt in the
# library. The seeded library prompt (see app.state) has this same text.
DEFAULT_RAG_TEMPLATE = "<<CONTEXT>>\n{context}\n<<END_CONTEXT>>\n\nQuestion: {question}"


def _to_gateway_messages(messages: list[BaseMessage]) -> list[Message]:
    out: list[Message] = []
    for m in messages:
        role = "user"
        if isinstance(m, SystemMessage):
            role = "system"
        elif isinstance(m, AIMessage):
            role = "assistant"
        content = m.content if isinstance(m.content, str) else str(m.content)
        out.append(Message(role=role, content=content))
    return out


class GatewayChatModel(BaseChatModel):
    """A LangChain chat model that answers through the AgentGate gateway.

    `last_completion` exposes the gateway's Completion (provider, model,
    tokens, cost) after each call — LangChain's own llm_output carries it
    too, but the attribute is how the RAG service rebuilds the Phase 1
    response shape without re-parsing chain internals.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    gateway: Any
    tenant: str = "default"
    _last_completion: Completion | None = PrivateAttr(default=None)

    @property
    def _llm_type(self) -> str:
        return "agentgate-gateway"

    @property
    def last_completion(self) -> Completion | None:
        return self._last_completion

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        completion = self.gateway.chat(self.tenant, _to_gateway_messages(messages))
        self._last_completion = completion
        message = AIMessage(
            content=completion.text,
            usage_metadata={
                "input_tokens": completion.tokens_in,
                "output_tokens": completion.tokens_out,
                "total_tokens": completion.tokens_in + completion.tokens_out,
            },
        )
        return ChatResult(
            generations=[ChatGeneration(message=message)],
            llm_output={
                "provider": completion.provider,
                "model": completion.model,
                "cost_usd": completion.cost_usd,
            },
        )

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        completion: Completion | None = None
        for event in self.gateway.chat_stream(self.tenant, _to_gateway_messages(messages)):
            if event.get("type") == "token":
                text = event["text"]
                if run_manager:
                    run_manager.on_llm_new_token(text)
                yield ChatGenerationChunk(message=AIMessageChunk(content=text))
            elif event.get("type") == "done":
                completion = Completion(
                    text="",
                    provider=event["provider"],
                    model=event["model"],
                    tokens_in=event["tokens_in"],
                    tokens_out=event["tokens_out"],
                    cost_usd=event["cost_usd"],
                    latency_ms=event["latency_ms"],
                )
        self._last_completion = completion


class GatewayRetriever(BaseRetriever):
    """LangChain retriever over whichever vector store the app selected
    (in-memory or Qdrant — both answer `search(query, k)`)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    store: Any
    k: int = 4
    _last_hits: list[ScoredChunk] = PrivateAttr(default_factory=list)

    @property
    def last_hits(self) -> list[ScoredChunk]:
        return self._last_hits

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        self._last_hits = self.store.search(query, k=self.k)
        return [
            Document(
                page_content=hit.chunk.text,
                metadata={
                    "doc_id": hit.chunk.doc_id,
                    "chunk_id": hit.chunk.chunk_id,
                    "title": hit.chunk.title,
                    "score": round(hit.score, 4),
                },
            )
            for hit in self._last_hits
        ]


def _prompt_template_for(prompts: PromptLibrary, tenant: str) -> ChatPromptTemplate:
    """Resolve the tenant's "rag-answer" prompt from the Prompt Library.

    The library template speaks in {context}/{question}; any other braces
    in a tenant-authored template are escaped so PromptTemplate only ever
    sees the two declared variables.
    """
    try:
        template_text = prompts.render(tenant, "rag-answer", {}).text
    except (PromptNotFound, KeyError):
        template_text = DEFAULT_RAG_TEMPLATE
    escaped = template_text.replace("{", "{{").replace("}", "}}")
    escaped = escaped.replace("{{context}}", "{context}").replace("{{question}}", "{question}")
    return ChatPromptTemplate.from_messages(
        [("system", SYSTEM_INSTRUCTION), ("user", escaped)]
    )


class RagChainService:
    """Drop-in replacement for RagService.query, answered by a LangChain chain:

        retriever -> (Prompt Library prompt) -> GatewayChatModel -> parser
        -> service-appended citations (same rule as Phase 1: citations are
        attached by the service, never left to the model).
    """

    def __init__(self, store, gateway: Gateway, prompts: PromptLibrary, store_factory=None):
        self.store = store
        self.gateway = gateway
        self.prompts = prompts
        self.store_factory = store_factory

    def store_for(self, tenant: str):
        return self.store_factory(tenant) if self.store_factory is not None else self.store

    def query(self, tenant: str, question: str, k: int = 4, trace_id: str | None = None) -> dict:
        retriever = GatewayRetriever(store=self.store_for(tenant), k=k)
        documents = retriever.invoke(question)
        hits = retriever.last_hits
        context = "\n\n".join(f"[{d.metadata['doc_id']}] {d.page_content}" for d in documents)

        model = GatewayChatModel(gateway=self.gateway, tenant=tenant)
        chain = _prompt_template_for(self.prompts, tenant) | model | StrOutputParser()
        answer = chain.invoke(
            {"context": context, "question": question},
            config=langchain_config(trace_id, tenant),
        )
        completion = model.last_completion

        citations = sorted({h.chunk.doc_id for h in hits})
        if citations and not any(f"[{c}]" in answer for c in citations):
            answer = answer + " " + " ".join(f"[{c}]" for c in citations)
        return {
            "question": question,
            "answer": answer,
            "sources": [
                {"doc_id": h.chunk.doc_id, "chunk_id": h.chunk.chunk_id, "score": round(h.score, 4), "text": h.chunk.text}
                for h in hits
            ],
            "provider": completion.provider if completion else "unknown",
            "model": completion.model if completion else "unknown",
            "cost_usd": completion.cost_usd if completion else 0.0,
            "trace_id": trace_id,
        }
