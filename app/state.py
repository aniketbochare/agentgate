"""Application state: one instance of each subsystem, shared by the API layer.

Everything is in-memory by design (see README trade-offs). The seams are
the classes themselves — Gateway, PromptLibrary, the vector stores — so
swapping in Redis/Postgres later touches construction, not call sites.

Secrets wiring (ADR 0008): `build_state` calls
`secrets.apply_secrets_overlay()` before constructing anything, so a
configured OpenBao vault's values are already in the environment when
the subsystems below read their keys. No vault → no change.

Phase 2 wiring, all env-selected with offline fallbacks:

- Vector store: see `selected_store_kind` — explicit `VECTOR_STORE`
  wins, else Qdrant when QDRANT_URL is set, else in-memory.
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
from .secrets import apply_secrets_overlay
from .rag import RagService, VectorStore
from .rag.embeddings import build_embedder
from .rag.qdrant_store import COLLECTION, QdrantVectorStore


STORE_KINDS = ("qdrant", "pinecone", "elastic", "vertex", "memory")


def selected_store_kind(env: dict | None = None) -> str:
    """Which vector store the factory builds — cheap first, by design
    (ADR 0004, amended 2026-11-29):

    1. An explicit `VECTOR_STORE` env var always wins; its value must
       be one of STORE_KINDS. This is the ONLY way Vertex is ever
       selected: a deployed Vertex endpoint bills by the hour, so it
       is never a default and never inferred from the mere presence of
       `VERTEX_INDEX_ENDPOINT`.
    2. Else Qdrant when `QDRANT_URL` is set (self-hosted = $0).
    3. Else the in-memory store (offline default; tests and CI).
    """
    env = os.environ if env is None else env
    explicit = (env.get("VECTOR_STORE") or "").strip().lower()
    if explicit:
        if explicit not in STORE_KINDS:
            raise RuntimeError(
                f"VECTOR_STORE={explicit!r} is not a known vector store; "
                f"expected one of: {', '.join(STORE_KINDS)}"
            )
        return explicit
    if env.get("QDRANT_URL"):
        return "qdrant"
    return "memory"


def make_store_factory():
    """Per-tenant vector stores, created lazily and cached.

    Each tenant gets an isolated knowledge base: its own in-memory
    store, or — on Qdrant — its own collection (the default tenant
    keeps the original `agentgate_docs` collection name). This is
    what makes console knowledge-base injection tenant-safe: an article
    added for `acme` is invisible to `default`'s retrieval.

    The store kind comes from `selected_store_kind` (cheap-first
    ordering, ADR 0004 as amended): a Pinecone namespace named by the
    tenant id, or an Elasticsearch index with the same naming as the
    Qdrant collections, or Vertex datapoint restricts (see
    rag/vertex_store.py for its trade-offs, including the
    process-local chunk-text map).
    """
    cache: dict = {}

    def store_for(tenant: str):
        if tenant not in cache:
            kind = selected_store_kind()
            if kind == "vertex":
                from .rag.vertex_store import VertexVectorStore

                cache[tenant] = VertexVectorStore(tenant=tenant, embedder=build_embedder())
            elif kind == "pinecone":
                from .rag.pinecone_store import PineconeVectorStore

                cache[tenant] = PineconeVectorStore(tenant=tenant, embedder=build_embedder())
            elif kind == "elastic":
                from .rag.elastic_store import ElasticVectorStore

                cache[tenant] = ElasticVectorStore(tenant=tenant, embedder=build_embedder())
            elif kind == "qdrant":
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
    rag_store: object  # any store implementing the vector-store contract (see selected_store_kind)
    rag: RagService
    guardrails: GuardrailScreen
    rag_chain: object | None = None  # rag.chain.RagChainService when LangChain is available
    agent_graph: object | None = None  # agents.graph.GraphAgentRunner when LangGraph is available
    store_factory: object = None  # callable: tenant -> that tenant's vector store
    kb_articles: dict = field(default_factory=dict)  # tenant -> [{id, title, chunks}]


def build_state() -> State:
    # Secrets first (ADR 0008): when OPENBAO_ADDR is set, the vault's
    # values overlay the environment *before* the gateway, providers
    # or stores read a single key from it. With no vault configured
    # this is a no-op, and an unreachable vault degrades to env values
    # with a structured warning — it never fails startup.
    apply_secrets_overlay()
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
