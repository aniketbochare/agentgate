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
from .metrics import REGISTRY
from .observability import log_event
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
    finetuning_registry: object = None  # finetuning.ModelRegistry (ADR 0010)
    finetuned_routes: list = field(default_factory=list)  # [{tenant, model_id}] served at startup
    canary: object = None  # gateway.CanaryManager (ADR 0014) — the gateway's own manager, shared
    speech: object = None  # speech.SpeechService (Chapter 3)
    surveys: object = None  # surveys.SurveyService (Chapter 3)
    transcripts: object = None  # transcripts.TranscriptService (ADR 0020)


def build_state() -> State:
    # Secrets first (ADR 0008): when OPENBAO_ADDR is set, the vault's
    # values overlay the environment *before* the gateway, providers
    # or stores read a single key from it. With no vault configured
    # this is a no-op, and an unreachable vault degrades to env values
    # with a structured warning — it never fails startup.
    apply_secrets_overlay()
    # LangSmith (Chapter 5): after the overlay, so a vault-held key
    # activates tracing exactly like an env-held one. No key -> the
    # call is a no-op and LangChain runs untraced, as before.
    from .observability import configure_langsmith

    configure_langsmith()
    if not os.environ.get("AGENTGATE_API_KEY"):
        # Said out loud, once, at startup — never silently: without an
        # API key the mutating endpoints run in open demo mode. Model
        # promotion is NOT part of that bargain; it fails closed in
        # app.api.require_promotion_key regardless.
        log_event(
            "api_auth_not_configured",
            level="warning",
            detail=(
                "AGENTGATE_API_KEY is unset: state-mutating endpoints run in open demo mode; "
                "fine-tuned model promotion stays disabled (fail closed). "
                "Set the key before exposing this API beyond a trusted network."
            ),
        )
    # Tenant enforcement (ADR 0015): said out loud at startup too —
    # an operator should be able to tell from the boot log whether
    # tenant identity is a security boundary in this process or
    # still the demo's routing label. Tenant names are logged; the
    # keys themselves never are.
    from .tenancy import enforcement_active, tenant_keys

    if enforcement_active():
        log_event(
            "tenant_enforcement_active",
            tenants=sorted(set(tenant_keys().values())),
            detail="AGENTGATE_TENANT_KEYS is set: tenant-scoped endpoints enforce per-tenant credentials.",
        )
    # Budget caps (ADR 0016): same posture — say at boot which
    # tenants have a spending ceiling, so "why was that call
    # refused?" is answerable from the log. Amounts are operator
    # configuration, not secrets; they are logged, keys never are.
    from .gateway import tenant_budgets

    _budgets = tenant_budgets()
    if _budgets:
        log_event(
            "tenant_budgets_active",
            budgets={t: _budgets[t] for t in sorted(_budgets)},
            detail="AGENTGATE_TENANT_BUDGETS is set: listed tenants have per-tenant spend caps enforced pre-flight.",
        )
    # Guardrail policy packs (ADR 0022): one registry, read once from
    # env, shared by the input screen (API) and the output screen
    # (inside the gateway) so both sides agree on a tenant's pack.
    from .guardrails.output import OutputScreen
    from .guardrails.policy import build_policy_registry

    policies = build_policy_registry()
    gateway = Gateway(output_screen=OutputScreen(policies=policies, metrics=REGISTRY))
    guardrails = GuardrailScreen(policies=policies)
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
    rag = RagService(store, gateway, store_factory=store_factory, metrics=REGISTRY)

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

    # Fine-tuning pipeline (ADR 0010): the registry is state the API
    # reads and the promotion endpoint writes; promoted models become
    # gateway routes here, at construction — a restart is what takes a
    # newly promoted model live, which is the deliberate operational
    # shape (promotion is recorded instantly, serving changes on the
    # next deploy/restart, like every other route change).
    from .finetuning import ModelRegistry, default_registry_path
    from .finetuning.serving import install_promoted_routes

    finetuning_registry = ModelRegistry(default_registry_path())
    # Canary wiring (ADR 0014): promoted models are installed against
    # the gateway's canary manager, so a promotion takes traffic at
    # FINETUNED_CANARY_PERCENT (default 100) and the API's canary
    # endpoint can ramp/roll back live, with no restart. (Promotion
    # itself is still recorded instantly in the registry; a *newly*
    # promoted model starts serving on the next restart, like every
    # other route change.)
    finetuned_routes = install_promoted_routes(
        gateway, registry=finetuning_registry, canary=gateway.canary
    )

    # Speech + surveys (Chapter 3): voice becomes a platform channel
    # (providers env-selected through the same secrets-merged env;
    # every call lands in the gateway's ledger), and resolved
    # conversations get the survey loop whose records feed the
    # fine-tuning dataset builder. Sentiment scoring defaults to the
    # gateway route; SURVEY_SENTIMENT=lexicon selects the
    # deterministic offline stand-in.
    from .speech import build_speech_service
    from .surveys import LexiconSentimentScorer, SurveyService

    speech = build_speech_service(dict(os.environ), ledger_record=gateway._record, screen=guardrails)
    survey_scorer = (
        LexiconSentimentScorer() if os.environ.get("SURVEY_SENTIMENT") == "lexicon" else None
    )
    surveys = SurveyService(gateway=gateway, screen=guardrails, publisher=gateway.events, scorer=survey_scorer)

    # Transcript email (ADR 0020): the resolution loop's records
    # artifact. Shares the guardrail screen (the verdicts that gate
    # a chat gate an email) and the gateway's ledger seam (a send is
    # a costed provider call, like speech). Always constructed;
    # with no tenant configured it declines every resolution, which
    # is the feature's off state — and when tenants ARE configured,
    # the boot log says so, with the posture (budgets' convention).
    from .transcripts import build_transcript_service

    transcripts = build_transcript_service(
        dict(os.environ), screen=guardrails, ledger_record=gateway._record, metrics=REGISTRY
    )
    if transcripts.configs:
        log_event(
            "tenant_transcripts_active",
            tenants=sorted(transcripts.configs),
            trigger_mode=transcripts.trigger_mode,
            provider=transcripts.sender.name,
            detail="Transcript email enabled for these tenants (ADR 0020).",
        )

    # Eval gauges (Chapter 4): if the eval harness has run, its last
    # aggregates seed the agentgate_eval_score gauges so /metrics —
    # and the faithfulness alert — have a value from first boot.
    try:
        import json as _json
        from pathlib import Path as _Path

        from .metrics import record_eval_scores

        _scores_file = _Path(__file__).resolve().parent / "evals" / "last_scores.json"
        if _scores_file.is_file():
            record_eval_scores(REGISTRY, _json.loads(_scores_file.read_text()))
    except Exception:
        pass

    return State(
        gateway=gateway,
        prompts=prompts,
        rag_store=store,
        rag=rag,
        guardrails=guardrails,
        rag_chain=rag_chain,
        agent_graph=agent_graph,
        store_factory=store_factory,
        finetuning_registry=finetuning_registry,
        finetuned_routes=finetuned_routes,
        canary=gateway.canary,
        speech=speech,
        surveys=surveys,
        transcripts=transcripts,
    )
