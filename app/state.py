"""Application state: one instance of each subsystem, shared by the API layer.

Everything is in-memory by design (see README trade-offs). The seams are
the classes themselves — Gateway, PromptLibrary, the vector stores — so
swapping in Redis/Postgres later touches construction, not call sites.

Phase 2 wiring, all env-selected with offline fallbacks:

- Vector store: Qdrant when QDRANT_URL is set, in-memory otherwise
  (`rag.qdrant_store.build_vector_store`).
- RAG chain: the LangChain path (`rag.chain.RagChainService`) when the
  LangChain dependencies import cleanly; `/rag/query` prefers it and
  falls back to the Phase 1 `RagService`.
- Agent runtime: the LangGraph runner (`agents.graph.GraphAgentRunner`)
  when LangGraph imports cleanly; `/agents/run` prefers it and falls
  back to the hand-rolled runtime.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .gateway import Gateway
from .guardrails import GuardrailScreen
from .prompts import PromptLibrary
from .rag import RagService, VectorStore
from .rag.embeddings import build_embedder
from .rag.qdrant_store import COLLECTION, QdrantVectorStore


def make_store_factory():
    """Per-tenant vector stores, created lazily and cached.

    Each tenant gets an isolated knowledge base: its own in-memory store,
    or — when QDRANT_URL is set — its own Qdrant collection (the default
    tenant keeps the original `agentgate_docs` collection name). This is
    what makes console knowledge-base injection tenant-safe: an article
    added for `acme` is invisible to `default`'s retrieval.

    Phase 3 adds a third selection, checked first: when
    VERTEX_INDEX_ENDPOINT is set, stores are Vertex AI Vector Search,
    with tenant isolation carried by datapoint restricts instead of
    collections (see rag/vertex_store.py for the trade-offs, including
    the process-local chunk-text map).
    """
    cache: dict = {}

    def store_for(tenant: str):
        if tenant not in cache:
            if os.environ.get("VERTEX_INDEX_ENDPOINT"):
                from .rag.vertex_store import VertexVectorStore

                cache[tenant] = VertexVectorStore(tenant=tenant, embedder=build_embedder())
            elif os.environ.get("QDRANT_URL"):
                collection = COLLECTION if tenant == "default" else f"{COLLECTION}_{tenant}"
                cache[tenant] = QdrantVectorStore(collection=collection, embedder=build_embedder())
            else:
                cache[tenant] = VectorStore()
        return cache[tenant]

    return store_for


@dataclass
class State:
    gateway: Gateway
    prompts: PromptLibrary
    rag_store: VectorStore | QdrantVectorStore
    rag: RagService
    guardrails: GuardrailScreen
    rag_chain: object | None = None  # rag.chain.RagChainService when LangChain is available
    agent_graph: object | None = None  # agents.graph.GraphAgentRunner when LangGraph is available
    store_factory: object = None  # callable: tenant -> that tenant's vector store
    kb_articles: dict = field(default_factory=dict)  # tenant -> [{id, title, chunks}]


def build_state() -> State:
    gateway = Gateway()
    guardrails = GuardrailScreen()
    prompts = PromptLibrary()
    # Seed prompts so the demo (and a first-time reader) sees the library working.
    prompts.create(
        "default",
        "support-assistant",
        "You are a support assistant for {{product}}. Be concise, cite policy where relevant, "
        "and never promise refunds beyond the published policy.",
        note="seed v1",
    )
    prompts.create(
        "default",
        "support-assistant",
        "You are a senior support assistant for {{product}}. Answer in at most three sentences, "
        "cite the policy document for any money-related claim, and offer a human handoff when the "
        "customer is upset.",
        note="seed v2 — tighter, adds handoff guidance",
        activate=False,
    )
    # The RAG chain resolves its user template from the library under this
    # name; the {context}/{question} placeholders are LangChain's, filled
    # at chain time (the library's own {{variables}} are a different layer).
    prompts.create(
        "default",
        "rag-answer",
        "<<CONTEXT>>\n{context}\n<<END_CONTEXT>>\n\nQuestion: {question}",
        note="seed — RAG chain template (LangChain placeholders)",
    )
    store_factory = make_store_factory()
    store = store_factory("default")
    rag = RagService(store, gateway, store_factory=store_factory)

    rag_chain = None
    try:
        from .rag.chain import RagChainService

        rag_chain = RagChainService(store, gateway, prompts, store_factory=store_factory)
    except ImportError:
        rag_chain = None

    agent_graph = None
    try:
        from .agents.graph import GraphAgentRunner

        agent_graph = GraphAgentRunner(rag)
    except ImportError:
        agent_graph = None

    return State(
        gateway=gateway,
        prompts=prompts,
        rag_store=store,
        rag=rag,
        guardrails=guardrails,
        rag_chain=rag_chain,
        agent_graph=agent_graph,
        store_factory=store_factory,
    )
