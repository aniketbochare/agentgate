# RFC 0001 — AgentGate platform design

| | |
|---|---|
| **Status** | Implemented |
| **Author** | Aniket Bochare |
| **Date** | 2026-11-29 |
| **Reviewers** | — (solo project; this document is the review record) |
| **Decisions** | ADR 0001–0006 (`docs/adr/`) |

## Summary

AgentGate is a multi-tenant GenAI bot platform: one LLM gateway owning all
routing policy, a versioned prompt library, per-tenant RAG over a vector
store, an agent runtime with genuine human-in-the-loop handoffs, and an
eval harness that gates CI — fronted by a voice + messaging console. It
runs end-to-end offline on a deterministic mock provider; real providers,
stores and tracing activate from environment variables alone, with no code
changes and no change in behaviour contracts.

This RFC is the design a team would review before building it. It is
written after the fact — Status: Implemented — and describes the system
exactly as built, including the seams where the demo deliberately stops
short of production.

## Motivation

Three problems recur in every production conversational-AI deployment this
design draws from. AgentGate exists to answer all three in one system.

**1. Resolution — bots deflect, they don't resolve.** Most support bots
paste FAQ links and call it containment; the customer still has the
problem. The product face of AgentGate is an agent that *acts* — searches
the knowledge base, calculates, checks the time — and, the moment a
conversation should go to a person, genuinely pauses and waits for a human
decision before completing the run. Every conversation ends in an answer
or a real handoff, never a dead end.

**2. Trust — an answer nobody can verify is a liability.** RAG answers
must be grounded in the tenant's own knowledge base and carry citations
for their claims; inputs must be screened for injection and PII before
anything runs; and quality must be measured, not vibed — an eval gate
that blocks CI when faithfulness or relevance regresses is what makes a
bot something a compliance team can approve.

**3. Governance — model spend and model risk, per tenant, in the open.**
Multi-provider traffic without a policy layer means one provider's outage
becomes your outage, one tenant's spike becomes everyone's incident, and
nobody can say what a customer's conversations cost or why they were
routed where they were. Routing, resilience and cost accounting are
platform concerns and belong in exactly one place.

## Goals

- One gateway contract for all generation; every feature (chat, RAG,
  agents) generates through it and inherits routing, fallback, circuit
  breaking, rate limiting, caching and cost accounting.
- Per-tenant everything: routes, prompts, knowledge bases, rate limits,
  ledger — with tenant isolation structural, not conventional.
- Prompts as data: versioned, experiment-split, rollback-able, resolved
  at request time with no redeploy.
- Any model per tenant, ordered as a cost ladder (free open-weight →
  credit-backed → premium), with spend legible per tenant after the fact.
- A human handoff that is a real pause in a checkpointed state machine,
  resumable with the human's decision.
- Quality as a CI gate: a golden-set eval harness whose exit code fails
  the build on regression.
- Fully offline demo and test suite: zero keys, zero network, zero
  infrastructure required to evaluate the whole system.

## Non-goals

- **Authentication / authorization.** The demo has none, by design
  (see `SECURITY.md`). Production adds per-tenant API keys and edge auth;
  no design decision here precludes it.
- **Durable state.** Ledger, prompts, limiter, cache and the agent
  checkpointer are process-local. Each is a class seam whose distributed
  replacement (Redis/Postgres) is a construction swap.
- **Being a provider.** AgentGate routes to models; it does not serve,
  fine-tune or evaluate base models.
- **A hosted gateway product.** This is a readable reference platform,
  not a multi-region service; there is no control plane beyond the API.

## Detailed design

### System context

```mermaid
flowchart LR
    User([End user]) --> Console[AgentGate console<br/>voice + messaging, web/]
    Tenant([Tenant operator]) -->|inject KB articles,<br/>manage prompts| API
    Console --> API[AgentGate API<br/>single FastAPI process]
    Client([API client]) --> API
    API -->|env-gated, via gateway| Providers[LLM providers<br/>Groq · Gemini · Claude · Grok · OpenAI]
    API -->|QDRANT_URL set| Qdrant[(Qdrant<br/>local Docker or Cloud)]
    API -.->|LANGFUSE_* set| Langfuse[Langfuse tracing]
    CI[CI — GitHub Actions / GitLab] -->|tests + eval gate| API
```

One process is the system boundary. Everything outside it is optional and
env-gated: with no keys and no `QDRANT_URL`, the boundary contains the
whole platform, running on the mock provider and the in-memory store.

### Components

```mermaid
flowchart TB
    subgraph Edge[Edge]
        MW[Trace-id middleware]
        API[API layer — app/api.py<br/>thin HTTP over the subsystems]
    end
    subgraph Platform[Platform core — hand-rolled]
        GR[Guardrails<br/>block / redact rules]
        GW[Gateway — app/gateway/<br/>limiter · cache · breakers · router · ledger]
        PL[Prompt Library — app/prompts/<br/>versions · experiments · rollback]
        EV[Eval harness — app/evals/<br/>golden set · scoring · thresholds]
    end
    subgraph Features[Features — frameworks at the seams]
        RAG[RAG — app/rag/<br/>LangChain chain · GatewayChatModel]
        AG[Agent — app/agents/<br/>LangGraph StateGraph · interrupt handoff]
    end
    subgraph Stores[Stores — one contract each]
        IM[(In-memory vector store)]
        QD[(Qdrant — per-tenant collections)]
    end
    subgraph Transport[Transports — no policy]
        NAT[Native providers<br/>Gemini · Anthropic · xAI · OpenAI]
        LIT[LiteLLMProvider<br/>any model string]
        MOCK[Mock provider<br/>deterministic, offline]
    end

    MW --> API
    API --> GR --> GW
    API --> PL
    API --> RAG
    API --> AG
    PL -. resolves at request time .-> GW
    RAG -. generates via GatewayChatModel .-> GW
    AG -. answers via .-> RAG
    RAG --> IM
    RAG --> QD
    GW --> NAT
    GW --> LIT
    GW --> MOCK
    EV -. CI gate over .-> GW
    EV -. CI gate over .-> PL
    EV -. CI gate over .-> RAG
```

The load-bearing rule: **everything generates through the Gateway.**
LangChain enters via `GatewayChatModel` (a `BaseChatModel` over
`Gateway.chat`), LangGraph tools call the RAG services, the API calls the
gateway. No feature code calls a provider SDK, so no feature can bypass
policy. The request lifecycle across these components is drawn as a
sequence diagram in the README's Architecture section.

Per-tenant state is resolved through factories in `app/state.py`
(`store_factory(tenant)`); there are no module-level singletons for
tenant data.

### Data model

There is no database schema to migrate — state lives in typed dataclasses
behind store classes — but the entity relationships are the design, so
they are drawn as one. A *tenant* is a key, not a table: it scopes every
entity below.

```mermaid
erDiagram
    TENANT ||--o{ PROMPT_RECORD : "owns (tenant, name)"
    PROMPT_RECORD ||--|{ PROMPT_VERSION : "versions"
    PROMPT_RECORD ||--o| EXPERIMENT : "optional split"
    TENANT ||--|| ROUTE : "has one route"
    ROUTE ||--o{ ROUTE_HOP : "ordered chain"
    TENANT ||--o{ LEDGER_ENTRY : "every call appends"
    TENANT ||--o{ KB_ARTICLE : "injects"
    KB_ARTICLE ||--|{ CHUNK : "chunked + embedded into"
    TENANT ||--o{ AGENT_THREAD : "runs"
    EVAL_CASE }o--|| GOLDEN_SET : "scored against thresholds"

    PROMPT_RECORD {
        string tenant
        string name
        int active_version
        int[] history "activation order, for rollback"
    }
    PROMPT_VERSION {
        int version
        string template
        string status "draft | active | archived"
        string note
    }
    EXPERIMENT {
        int version "challenger"
        int percent "0..100, hash-bucketed"
    }
    ROUTE_HOP {
        int position "0 = primary"
        string provider "mock | gemini | anthropic | xai | openai | litellm"
        string model "or a LiteLLM model string"
    }
    LEDGER_ENTRY {
        string tenant
        string provider
        string model
        int tokens_in
        int tokens_out
        float cost_usd "estimated, labelled as such"
        float latency_ms
        bool ok
        bool cached "cache hits ledger at $0"
        string error
    }
    KB_ARTICLE {
        string id
        string title
        int chunks
    }
    CHUNK {
        string chunk_id
        string doc_id
        string title
        string text
        float[] vector "hashing embedder offline, Gemini when keyed"
    }
    AGENT_THREAD {
        string thread_id "LangGraph checkpointer key"
        string status "running | paused at interrupt | done"
    }
    EVAL_CASE {
        string id
        string question
        string[] expected_keywords
    }
```

Isolation notes: chunks for a tenant live in that tenant's own store
instance (in-memory) or collection — `agentgate_docs` for the default
tenant, `agentgate_docs_<tenant>` otherwise (ADR 0004). Ledger entries
are append-only within the process and roll up at `GET /gateway/stats`.

### The eval gate

Quality is enforced in the delivery pipeline, not in a dashboard someone
might check. `python -m app.evals.run` boots the real platform on the
mock provider, replays the golden set through the actual RAG and
prompt-render paths, scores every case, and compares aggregates against
`app/evals/thresholds.json`:

```mermaid
flowchart LR
    subgraph CI[CI job — every push and PR]
        A[checkout] --> B[setup Python] --> C[pip install -r requirements.txt]
        C --> D[pytest — 123 tests, offline]
        D --> E[python -m app.evals.run]
    end
    subgraph Gate[Eval harness]
        E --> F[Load golden set + sample docs]
        F --> G[Boot platform state<br/>mock provider, in-memory store]
        G --> H[Replay each case through<br/>RAG chain / prompt render]
        H --> I[Score: faithfulness · answer relevance<br/>context precision · LLM-judge interface]
        I --> J{Aggregates ≥ thresholds.json?}
    end
    J -->|yes| K[CI GATE: PASS — exit 0]
    J -->|no| L[CI GATE: FAIL — exit 1, build red]
```

The gate's honesty rules: thresholds are never lowered to make a change
pass (fix the behaviour, or extend the golden set deliberately), and the
mock provider answers extractively from retrieved context precisely so
the gate measures the *system* — retrieval, prompts, grounding — rather
than a model's fluency.

### Deployment

Two shapes exist today; a third is the documented production path the
seams were cut for.

```mermaid
flowchart TB
    subgraph Local[Local / demo — as built]
        direction LR
        UV[uvicorn app.main:app<br/>in-memory store, mock provider] 
        DC[docker compose: agentgate + qdrant<br/>qdrant_storage volume]
    end
    subgraph Cloud[Cloud — production path, enabled by the seams]
        direction LR
        CR[Cloud Run or GKE<br/>same container image, N replicas]
        VS[(Vertex AI Vector Search<br/>managed store, same contract — ADR 0004)]
        RD[(Redis — distributed limiter / cache)]
        PG[(Postgres — prompt store, ledger,<br/>LangGraph checkpointer)]
        SM[Secret Manager<br/>provider keys as env]
        CR --> VS
        CR --> RD
        CR --> PG
        SM -. injects .-> CR
    end
    Local -. "swap store, state and checkpointer<br/>implementations — call sites unchanged" .-> Cloud
```

What changes between the shapes is construction, not code paths: the
vector store implementation (`QDRANT_URL` today, Vertex behind the same
contract), the limiter/cache backing, the checkpointer, and where secrets
come from. The Dockerfile already builds the deployable image
(`python:3.11-slim`, uvicorn on :8000); docker-compose adds Qdrant for
the local real-store path.

## Alternatives considered

Each significant fork has its own ADR; this is the index a reviewer needs:

- **Hosted LLM gateway vs building our own** — built our own; policy must
  live in the repo and be testable offline.
  [ADR 0001](../adr/0001-build-the-gateway-own-the-policy-layer.md)
- **LiteLLM as the router vs as transport** — transport only; exactly one
  policy layer, ours.
  [ADR 0002](../adr/0002-litellm-as-transport-not-router.md)
- **Hand-rolled agent loop vs LangGraph** — LangGraph for the handoff
  semantics; the hand-rolled runtime is kept as reference.
  [ADR 0003](../adr/0003-langgraph-for-agent-handoffs.md)
- **Vector store choice** — in-memory by default, Qdrant when configured,
  Vertex AI Vector Search as the managed GCP path, per-tenant
  collections for isolation.
  [ADR 0004](../adr/0004-qdrant-with-managed-vertex-option.md)
- **LLM judge in the request path vs deterministic guardrails** — rules
  first, with Presidio and a classifier layered later under the same
  rule-id contract.
  [ADR 0005](../adr/0005-rule-based-guardrails-first.md)
- **Best-model-first vs cheapest-first routing** — a cost ladder, with
  fallback doubling as the quality escalator.
  [ADR 0006](../adr/0006-cost-ladder-routing.md)

Also considered and rejected without an ADR: calling provider SDKs
directly from LangChain/LangGraph (two lines shorter, silently bypasses
routing and cost accounting — the one trade this design refuses), and a
frontend framework for the console (a build step buys nothing the demo
needs; the console is three static files FastAPI serves).

## Risks

- **Free-tier dependence.** The ladder's first rung is Groq's free tier:
  rate limits, catalog changes and terms changes are outside our control.
  Mitigated by the breaker + ladder (failure moves up a rung), by
  model-availability-as-config (env overrides, no code edits), and by the
  mock tail keeping the demo alive with zero providers.
- **Rule-based guardrails are evadable.** Known and stated in ADR 0005.
  The risk is accepted for the demo and bounded by the roadmap: Presidio,
  a model-based classifier and output screening under the same contract.
- **Per-process state under replicas.** Limiter and cache are per-process,
  so N replicas multiply effective rate limits and split the cache. Fine
  for a single-instance demo; the Redis swap is the known first
  production change, and the classes were shaped for it.
- **Estimated costs drift.** Ledger prices come from a local table, not
  provider billing; they will drift as providers reprice. Bounded by
  keeping prices in exactly one labelled place and preferring
  `litellm.completion_cost` where the transport reports it.
- **Framework gravity.** LangChain/LangGraph evolve quickly. Contained by
  keeping them at two seams (the chain, the graph) behind the gateway
  contract, with the hand-rolled runtime retained as a working reference.

## Rollout

As built, in the order it shipped:

1. **Phase 1 — platform core.** Gateway with policy pipeline, prompt
   library, in-memory RAG, hand-rolled agent, guardrails, eval harness,
   console, demo — fully offline, CI running tests + eval gate.
2. **Resilience pack.** Circuit breakers, per-tenant rate limiting,
   response cache, SSE streaming, trace ids and structured logging —
   each proven against the live server, suite growing 41 → 75 tests.
3. **Phase 2 — real bot platform.** Native Gemini/Claude/Grok providers,
   LiteLLM transport with per-tenant any-model routes, Groq and the cost
   ladder, Qdrant, LangChain chain via `GatewayChatModel`, LangGraph
   agent with interrupt handoffs, console voice + knowledge-base
   injection, Langfuse tracing — 123 tests, eval gate green throughout.
4. **Next, when it stops being a demo:** authN/Z and per-tenant API keys,
   durable state (Postgres/Redis), Presidio + classifier guardrails,
   Vertex AI Vector Search, Cloud Run/GKE deployment — in that order,
   each behind the seams this design already cut.
