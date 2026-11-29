# AgentGate

[![CI](https://github.com/aniketbochare/agentgate/actions/workflows/ci.yml/badge.svg)](https://github.com/aniketbochare/agentgate/actions/workflows/ci.yml)
![Tests](https://img.shields.io/badge/tests-123%20passing-brightgreen)
![Eval gate](https://img.shields.io/badge/eval%20gate-CI%20enforced-blue)
![Python](https://img.shields.io/badge/python-3.12-blue)
![License](https://img.shields.io/badge/license-MIT-green)

**AgentGate resolves customer conversations with AI your compliance team can approve and your CFO can read — grounded in your knowledge base, routed across any model at the lowest safe cost, and handed to a human the moment it should be.**

Under the tagline, the platform itself: a multi-provider LLM gateway, a versioned prompt library, RAG over Qdrant, a LangGraph agent with real human-in-the-loop interrupts, an eval harness that gates CI — and a live voice + messaging console to talk to it.

AgentGate distils the systems I ran in production for a conversational-AI platform (multi-tenant LLM traffic, prompt management for dozens of enterprise brands, RAG-backed agents, eval-gated releases) into one readable codebase. The platform core — routing, fallback, circuit breaking, cost accounting, prompt versioning — is hand-rolled plain Python, because those are the decisions worth defending. The modern stack is then integrated *at the seams where it is the industry tool*: LangChain composes the RAG chain, LangGraph runs the agent, Qdrant stores the vectors — all of it behind the gateway, so every call still gets routing, fallback and cost treatment. It runs end-to-end offline on a deterministic mock provider; plug in Gemini / Claude / Grok keys and the same code answers for real.

## What problem this solves

**1. Resolution — bots deflect, they don't resolve.** Most support bots paste FAQ links and call it containment; the customer still has the problem. AgentGate's product face is resolution: a LangGraph agent that actually *acts* — searching the knowledge base, calculating, checking the time — and, the moment a conversation should go to a person (an angry customer, an account action), it genuinely pauses on a LangGraph `interrupt()` and waits for a human decision before it completes the run. Every conversation ends in an answer or a real handoff, never a dead end.

**2. Trust — an answer nobody can verify is a liability.** Every RAG answer is grounded in the tenant's own knowledge base and carries `[doc-id]` citations for its claims; you can inject your own articles in the console and watch the citations change. Guardrails screen every input for injection and PII before anything runs. And quality is measured, not vibed: the eval harness scores faithfulness, relevance and context precision against a golden set and **blocks CI** when they regress — which is what makes the bot something a compliance team can actually approve.

**3. Governance — model spend and model risk, per tenant, in the open.** Each tenant routes across *any* model — native Gemini / Claude / Grok providers, or any LiteLLM model string — ordered as a cost ladder: free open-weight models on Groq first, credit-backed Gemini next, premium pay-as-you-go last, with circuit breakers and fallback so one provider's outage never becomes yours. Every call lands in a cost ledger with provider, model, tokens and price, per tenant — the CFO can read exactly what each customer's conversations cost, and why they were routed where they were.

## Architecture

```mermaid
flowchart LR
    Console([Voice + messaging console<br/>web/]) --> API[FastAPI API layer<br/>trace-id middleware]
    Client([API client]) --> API
    API --> GR[Guardrails<br/>injection block · PII redact]
    GR --> GW[LLM Gateway<br/>rate limit · cache · breaker<br/>routing · fallback · cost ledger]
    API --> PL[Prompt Library<br/>versions · experiments · rollback]
    API --> RAG[RAG — LangChain chain<br/>retriever · prompt · gateway wrapper]
    API --> AG[Agent — LangGraph<br/>tools · interrupt handoff]
    PL -. resolves prompts at request time .-> GW
    RAG -. generates through GatewayChatModel .-> GW
    AG -. answers via .-> RAG
    RAG --> VS[(Vector store contract<br/>memory / Qdrant / Pinecone / Elastic / Vertex)]
    GW --> LIT[LiteLLM transport<br/>any-model strings]
    GW --> Mock[Mock provider<br/>deterministic, offline]
    GW --> GEM[Gemini 3.8 Flash]
    GW --> ANT[Claude Haiku 4.5]
    GW --> XAI[Grok 4]
    GW --> OAI[OpenAI]
    EV[Eval harness<br/>golden set · thresholds] -. CI gate .-> GW
    EV -. CI gate .-> PL
    EV -. CI gate .-> RAG
    GW -. spans + callbacks, env-gated .-> LF[Langfuse]
```

A chat request meets the cross-cutting concerns in this order: **trace id → guardrail screen → rate limit → response cache → circuit breaker → retry/fallback → provider**. Each layer is a small class with its own tests, and each is visible in `GET /gateway/stats`.

The same lifecycle as a sequence — shown for `POST /gateway/chat`; the streaming endpoint (`/gateway/chat/stream`) runs the identical guardrail and rate-limit checks *before* the stream opens, then emits SSE token events followed by a final done event carrying provider/model/cost, and is never cached:

```mermaid
sequenceDiagram
    actor User
    participant Console as Console (web/)
    participant API as FastAPI API
    participant PL as Prompt Library
    participant GR as Guardrails
    participant GW as Gateway
    participant Cache as Response cache
    participant P as Provider (native or via LiteLLM)
    participant Ledger as Cost ledger

    User->>Console: message (chat / voice)
    Console->>API: POST /gateway/chat {tenant, prompt_name, user_message}
    Note over API: trace-id middleware stamps the request
    API->>PL: render(tenant, prompt_name, variables)
    PL-->>API: prompt text + version (experiment-aware)
    API->>GR: screen(assembled messages)
    alt blocked by a rule
        GR-->>API: blocked + rule id (content never echoed)
        API-->>Console: 400 guardrail_blocked
    else redacted or clean
        GR-->>API: screened messages (+ redaction rule ids)
        API->>GW: limiter.allow(tenant)?
        alt bucket empty
            GW-->>API: not allowed + retry-after
            API-->>Console: 429 rate_limited (Retry-After header)
        else allowed
            GW->>Cache: lookup(tenant, prompt, version, messages, primary model)
            alt cache hit
                Cache-->>GW: stored completion
                GW->>Ledger: append entry (cost $0, cached=true)
                GW-->>API: completion (cache_hit=true)
            else cache miss
                GW->>GW: route_for(tenant) → chain [primary, ...fallback]
                loop each hop until one succeeds
                    GW->>GW: breaker.allow_request(provider, model)?
                    GW->>P: complete(messages, model, tenant)
                    alt provider error
                        P-->>GW: ProviderError
                        GW->>Ledger: append error entry; breaker records failure
                        Note over GW: retry the hop once, then fall through the chain
                    else success
                        P-->>GW: Completion (tokens, cost, latency)
                        GW->>Ledger: append entry (ok=true); breaker records success
                    end
                end
                GW->>Cache: put(completion) — successes only
                GW-->>API: completion
            end
            API-->>Console: text · provider · model · tokens · cost · latency · prompt_version · trace_id
            Console-->>User: rendered reply (+ provider/cost line)
        end
    end
```

## The five subsystems

| Subsystem | What it does | Production problem it mirrors |
|---|---|---|
| **LLM Gateway** (`app/gateway/`) | One interface over multiple providers; per-tenant routing table; circuit breakers, per-tenant token-bucket rate limiting and an exact-match response cache in front of provider selection; retry-once + fallback chain; streaming over SSE; per-request cost/latency/error ledger with a `/gateway/stats` rollup | Multi-provider traffic for many tenants, where one provider's outage or price change can't be allowed to become your outage — and one tenant's traffic spike can't become everyone's |
| **Prompt Library** (`app/prompts/`) | Prompts as data: versioned per (tenant, name), draft/active/archived, activate + rollback, deterministic hash-based experiment splits, `{{variable}}` rendering | Prompt changes without code deploys — with the safety rails (versions, rollback, canary %) that make that safe for enterprise tenants |
| **RAG service** (`app/rag/`) | Ingestion with sentence-aware chunking, local deterministic embeddings, cosine retrieval, grounded answers with citations appended by the service (never left to the model) | Support answers that must be traceable to a policy document, not vibes |
| **Agent runtime** (`app/agents/`) | Tool registry (RAG query, calculator, clock, handoff), a full trace returned with every run, and `human_handoff` as a first-class state — implemented on LangGraph with a genuine `interrupt()` pause + resume (`graph.py`); the original hand-rolled loop (`runtime.py`) is kept as the reference implementation | Agents that act on real accounts need audit trails and a designed escape hatch to a human — not an exception |
| **Eval harness** (`app/evals/`) | Golden dataset (~12 cases) scored for faithfulness, answer relevance, context precision and an LLM-as-judge interface; exits non-zero below thresholds | The CI gate that stops a "harmless prompt tweak" from silently degrading answer quality for every tenant |

The centrepiece integration: `POST /gateway/chat` accepts a `prompt_name`, resolves it through the Prompt Library (experiment-aware) at request time, and reports which version answered. Prompts change; the gateway doesn't redeploy.

## Real bot platform (Phase 2)

Phase 1 proved the platform mechanics offline. Phase 2 makes it a real bot platform on the modern stack — every piece env-activated, every piece with an offline fallback, so the repo still demos and tests with zero keys.

### Providers

All providers sit behind the one gateway interface (`complete` / `stream_complete` → `Completion`), so routing, fallback, breakers and the ledger treat them identically. Prices live in one clearly-labelled estimates table (`ESTIMATED_PRICES_PER_1M` in `app/gateway/models.py`) used for ledger accounting.

| Provider | Default model | Env key | Streaming | Notes |
|---|---|---|---|---|
| **Groq** (via LiteLLM) | `groq/openai/gpt-oss-120b` (override: `AGENTGATE_GROQ_MODEL`) | `GROQ_API_KEY` | native (via LiteLLM) | **Free tier, open-weight** — the first rung of the cost ladder, $0 in the ledger. Model availability is account-specific: this account's catalog carries the gpt-oss family, not Llama |
| **Gemini** | `gemini-3.8-flash` (override: `AGENTGATE_GEMINI_MODEL`) | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | chunked completion | Cheapest paid route — and the project owner's credit balance makes it effectively free, so it leads the native chain |
| **Anthropic (Claude)** | `claude-haiku-4-5` | `ANTHROPIC_API_KEY` | native SSE (typed events) | System prompt is a top-level field; usage split across stream events — handled in `AnthropicProvider` |
| **xAI (Grok)** | `grok-4` | `XAI_API_KEY` | native SSE | OpenAI-compatible endpoint — the provider *is* the OpenAI implementation with a new URL/key/name |
| **OpenAI** | `gpt-4o-mini` | `OPENAI_API_KEY` | native SSE | |
| **Mock** | `mock-1` | — | word-by-word | Deterministic, offline; `mock-unstable` fails on demand for fallback demos |
| **LiteLLM** (transport) | any model string, e.g. `openai/gpt-5-mini` | the upstream model's own key | native (via LiteLLM) | One class, 100+ models; see "Any LLM per tenant" below |
| **Vertex AI** (via LiteLLM) | `vertex_ai/gemini-3.8-flash` | ADC — `GOOGLE_CLOUD_PROJECT` | native (via LiteLLM) | The Gemini model served from Google Cloud instead of the Gemini API: same route shape, different prefix (Phase 3) |
| **Ollama** (via LiteLLM) | `ollama/llama3.1` (override: `AGENTGATE_OLLAMA_MODEL`) | — (`OLLAMA_HOST`) | native (via LiteLLM) | Open-weight models on the operator's own machine — the any-model claim extends to a laptop; no key, no cloud, no metered cost (Phase 3) |

**Routing preference** (when keys are present): the native chain runs **Gemini → Claude → Grok → OpenAI → mock** on the `*` default route; the pinned tenants `gemini-live` / `claude-live` / `grok-live` each force one provider, which is how you demo routing itself — same question, three tenants, three lines in the cost ledger. Add `GROQ_API_KEY` and the whole platform gains a free first rung: the default route and the `acme` demo tenant become a **cost ladder** — Groq (free, open-weight) → Gemini (credits) → Claude → Grok (premium pay-as-you-go) → mock — and the `open-weight` tenant routes Groq-only, to prove a tenant can run at $0.

### Any LLM per tenant — the LiteLLM transport

One provider class, `LiteLLMProvider` (`app/gateway/providers.py`), speaks [LiteLLM](https://docs.litellm.ai/) model strings — so a tenant's route can name *any* model LiteLLM supports without a new provider class per vendor:

| Tenant | Primary | Fallback |
|---|---|---|
| `acme` (with `GROQ_API_KEY`) | `groq/openai/gpt-oss-120b` — free | `gemini/gemini-3.8-flash` → `anthropic/claude-haiku-4-5` → `xai/grok-4` → mock (the cost ladder) |
| `acme` (no Groq key) | `gemini/gemini-3.8-flash` | `anthropic/claude-haiku-4-5` → mock |
| `globex` | `xai/grok-4` | `gemini/gemini-3.8-flash` → mock |
| `initech` | `anthropic/claude-haiku-4-5` | mock |
| `open-weight` | `groq/openai/gpt-oss-120b` — free | `groq/openai/gpt-oss-20b` → mock |
| `vertex` (with `GOOGLE_CLOUD_PROJECT`) | `vertex_ai/gemini-3.8-flash` | mock |
| `offline-local` (with `OLLAMA_HOST`) | `ollama/llama3.1` — local | mock |

**Rationale (the layering rule).** LiteLLM is used purely as a *transport beneath* the router — deliberately **not** as the routing layer. Its internal Router/fallback configuration goes unused, because AgentGate already owns that policy: guardrails, rate limiting, the response cache, circuit breakers and the cost ledger all sit in front of every hop, whichever transport carries it, and there must be exactly one policy layer — ours — so behaviour is uniform across native and LiteLLM hops and testable offline with the transport faked. LiteLLM's contribution is breadth (100+ providers behind one call shape) and its own usage/cost reporting, which the provider folds into the same `Completion` contract — preferring `litellm.completion_cost` when available, else the local estimated price table — so LiteLLM traffic lands in the same ledger, breaker and stats as everything else.

### Vector stores: cheap first, managed last

Five implementations sit behind the one store contract (`ingest` / `search` / `delete` / `len`), and selection is a cost decision before it is a technology one (ADR 0004, amended 2026-11-29). Embeddings follow the same env logic on every store: Gemini embeddings (`gemini-embedding-001`, 768-dim) when a Gemini key is set, the deterministic hashing embedder otherwise.

| Store | Cost shape | Tenant isolation | Selected by | Notes |
|---|---|---|---|---|
| In-memory (`app/rag/store.py`) | $0, no infrastructure | Store instance per tenant | Default when nothing is set | What tests, CI and the offline demo run against |
| **Qdrant** (`app/rag/qdrant_store.py`) — **the default real store** | $0 self-hosted (Docker); Qdrant Cloud free tier hosted | Collection per tenant | `QDRANT_URL` set, or `VECTOR_STORE=qdrant` | Local: `docker compose up qdrant`, `QDRANT_URL=http://localhost:6333`. Cloud: cluster URL + `QDRANT_API_KEY` |
| **Pinecone serverless** (`app/rag/pinecone_store.py`) | Free tier / per-request serverless pricing — no hourly endpoint | Namespace per tenant (tenant id = namespace) | `VECTOR_STORE=pinecone` (+ `PINECONE_API_KEY`, `PINECONE_INDEX`) | The hosted cheap option: citation metadata returns with query results, so nothing is process-local. The index is created once, outside the request path |
| **Elasticsearch / OpenSearch** (`app/rag/elastic_store.py`) | $0 self-hosted (Docker); Elastic Cloud if wanted | Index per tenant (same naming as the Qdrant collections) | `VECTOR_STORE=elastic` (+ `ELASTIC_URL`, optional `ELASTIC_API_KEY`) | `dense_vector` kNN; raw [0, 1] cluster scores are converted back to cosine in the store. Also the store whose production behaviour I know best — Elasticsearch backed search at Cerner scale |
| Vertex AI Vector Search (`app/rag/vertex_store.py`) | **Managed, ≈ $0.30/hr per deployed endpoint (≈ $220/mo)** | Datapoint restricts per tenant | `VECTOR_STORE=vertex` — **explicit only, never a default** | A seam, not a default: chunk text is process-local in this implementation (Vertex returns ids and distances, not payloads — production joins text from Firestore/BigQuery), and the endpoint is created manually for bounded experiments, never by the Terraform (see [Deployment & cost](#deployment--cost)) |

**Selection order** (`app.state.selected_store_kind`): an explicit `VECTOR_STORE` (`qdrant|pinecone|elastic|vertex|memory`) always wins → else Qdrant when `QDRANT_URL` is set → else in-memory. Vertex is deliberately last and explicit-only: an earlier version inferred it from `VERTEX_INDEX_ENDPOINT` being set, which meant an hourly-billing resource could be switched on by leftover env — exactly the failure the $100 budget ceiling cannot absorb.

### RAG on LangChain — through the gateway, not around it

`app/rag/chain.py` builds the answer path as a LangChain runnable: `GatewayRetriever` (over whichever store is selected) → the tenant's `rag-answer` prompt resolved from the Prompt Library → **`GatewayChatModel`** → string parser → service-appended citations. `GatewayChatModel` is a thin `BaseChatModel` that calls the AgentGate gateway — the architectural centrepiece of Phase 2. It means LangChain (and LangGraph) traffic still gets per-tenant routing, fallback, circuit breaking and cost accounting. Calling `ChatAnthropic` directly would be two lines shorter and would silently bypass all of it; that trade-off is deliberate, and documented because it's the kind of thing that gets asked about. `/rag/query` prefers the chain when LangChain is installed and falls back to the Phase 1 service — identical response shape either way.

### Agent on LangGraph — a handoff that actually pauses

`app/agents/graph.py` re-implements the runtime as a `StateGraph`:

```
START -> plan -> (route) -> execute -> finalize -> END
                         +-> handoff -> finalize -> END
```

The planner (policy) is reused verbatim from the hand-rolled runtime; what changes is the machinery. The handoff node calls LangGraph's `interrupt()`: the graph pauses, its state is checkpointed under a `thread_id`, and `POST /agents/resume {thread_id, approved}` delivers the human decision via `Command(resume=...)`. The checkpointer is in-memory here; the Postgres/Redis checkpointer is a construction swap for deployments where paused agents must survive restarts.

### The console — voice + messaging, in the browser

`web/` is a no-build-step single-page console (one HTML, one JS, one CSS) served by FastAPI at `/`:

- **Chat** mode streams from `/gateway/chat/stream` (SSE), rendering tokens as they arrive; every reply shows the provider, model and cost that served it.
- **Ask the docs** mode runs the RAG chain and shows the sources used.
- **Agent task** mode runs the LangGraph agent; a handoff pauses the conversation and surfaces Approve / Decline buttons wired to `/agents/resume`.
- **Voice in**: the microphone button uses the browser Web Speech API (`SpeechRecognition`) — free, in-browser.
- **Voice out**: `speechSynthesis` by default, or ElevenLabs TTS when you paste *your own* ElevenLabs key into the settings panel (it is used from your browser only, never sent to this server, never stored in the code).
- A **voice-flow panel** lights up each pipeline stage per turn: STT → Guardrails → LLM Gateway → RAG/Agent → TTS.
- A **knowledge-base panel**: paste an article (or load a `.md` / `.txt` file), and it is chunked + embedded into the *selected tenant's own* vector store via `POST /rag/articles`; articles list with their chunk counts and can be deleted. Ask about the article in RAG mode and the answer cites it as `[kb-…]`, indistinguishable from the sample docs — inject your KB → ask → grounded cited answer, live. Each tenant's store is isolated, so one tenant's articles never leak into another's answers.
- Tenant selector includes `flaky`, whose primary model is always down — the fastest way to watch fallback and the ledger work.

The console is also deployable as a static site on **Vercel** (`web/vercel.json` is included): host `web/` there and set the API base URL in the console's settings panel to point at your API deployment.

**What the console looks like** (text walkthrough):

```
┌ AgentGate ───────────────────────────── tenant: acme ▾   mode: Chat ▾ ┐
│ ◈ AgentGate                                   ⚙ Settings              │
│ ┌─ conversation ────────────────────┐ ┌─ Voice flow ────────────────┐ │
│ │ you:  How long do I have to get   │ │ ● STT        (lit on voice) │ │
│ │       a refund?                   │ │ ● Guardrails                │ │
│ │ bot:  Based on the retrieved      │ │ ● LLM Gateway               │ │
│ │       documents: Refunds are      │ │ ● RAG / Agent               │ │
│ │       available within 30 days…   │ │ ● TTS        (lit on speak) │ │
│ │       gemini · gemini-3.8-flash · │ ├─ Last reply ────────────────┤ │
│ │       $0.000042 · 74+41 tokens    │ │ Provider  gemini            │ │
│ └───────────────────────────────────┘ │ Cost      $0.000042         │ │
│ [🎙] [ type or talk…            ] [Send] └─────────────────────────────┘ │
└────────────────────────────────────────────────────────────────────────┘
```

### Observability: Langfuse

Set `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY` (+ optional `LANGFUSE_HOST`) and two things attach automatically: a Langfuse callback handler on every LangChain/LangGraph run, and spans around gateway calls (`app/observability.py`) — one trace per conversation, prompt to cost. Unset, everything runs untraced with zero errors. Langfuse was chosen over LangSmith because it is open-source, self-hostable and has a usable free tier; LangSmith is the more polished hosted product and would attach at the same callback seam — the integration cost is one handler class either way, which is exactly why the seam exists.

### Secrets: env by default, OpenBao when you want a vault

Out of the box, keys come from environment variables — the offline demo needs nothing else. Set `OPENBAO_ADDR` and startup changes source: before the gateway is built, the app authenticates to a self-hosted [OpenBao](https://openbao.org) vault (a token for dev, AppRole for machines), reads one KV v2 document (`secret/data/agentgate`), and overlays those values onto its config — vault wins where it holds a key, env fills the gaps, and an unreachable vault degrades to env with a structured warning instead of crashing the demo (`app/secrets/`, [ADR 0008](docs/adr/0008-openbao-for-secrets.md)).

```bash
docker compose --profile openbao up -d     # dev-mode vault on :8200 (demo only)
./scripts/seed-vault.sh                    # KV v2 + least-privilege policy + placeholder keys
export OPENBAO_ADDR=http://localhost:8200 OPENBAO_TOKEN=dev-only-root-token
uvicorn app.main:app --port 8000
```

The app's policy (`infra/openbao/agentgate-policy.hcl`) is read-only on its own document — no list, no metadata, no writes — and the seed script enables the **file audit device** so every read leaves a record. Why OpenBao and not HashiCorp Vault: Vault relicensed to the BSL in 2023, so OpenBao — the Linux Foundation fork of its last open-source release, same API, MPL-2.0 — is the one whose custody and licence need no position paper. Production honesty: dev mode is a demo shape (in-memory, auto-unsealed, well-known root token); a real deployment runs `infra/openbao/config.hcl` with a managed unseal story, and on Cloud Run the pragmatic pattern remains Secret Manager or an externally hosted vault — a scale-to-zero service can't host its own always-on vault (ADR 0008).

### Demo with real keys (demo2)

```bash
docker compose up qdrant -d                       # local Qdrant on :6333
export GEMINI_API_KEY=...                          # and/or ANTHROPIC_API_KEY, XAI_API_KEY
export GROQ_API_KEY=...                            # adds the free first rung of the ladder
export QDRANT_URL=http://localhost:6333
uvicorn app.main:app --port 8000
# open http://localhost:8000 — tenant "acme" now climbs the cost ladder:
# Groq (free) -> Gemini -> Claude -> Grok -> mock
curl -s localhost:8000/gateway/stats | python3 -m json.tool   # watch the ledger fill per provider
```

### Gotchas (learned from live keys, so you don't have to)

- **Model availability is an account property.** `gemini-2.5-flash` 404s on newer Gemini accounts ("no longer available to new users") — hence the `gemini-3.8-flash` default and the `AGENTGATE_GEMINI_MODEL` override. Groq's catalog is likewise per-account: the account this was built against has **no Llama models** (`llama-3.3-70b-versatile` → 404 `model_not_found`); its open-weight chat models are `openai/gpt-oss-120b` / `openai/gpt-oss-20b`, hence `AGENTGATE_GROQ_MODEL`. When a model 404s, check the provider's models endpoint for *your* key before changing code.
- **Groq sits behind Cloudflare.** Requests carrying a default HTTP-client User-Agent get `403 error 1010`. `LiteLLMProvider` therefore sends an explicit `User-Agent` (`extra_headers`) on every LiteLLM call — harmless elsewhere, load-bearing for Groq.

## Modern platform concepts — where each lives

Every concept below is implemented for real (not stubbed), in the file listed, with the production version named so the simplification is explicit.

| Concept | Where it lives | What production changes |
|---|---|---|
| **Circuit breaker** — per (provider, model); opens after 3 consecutive failures (configurable), 30s cooldown, one half-open probe decides close vs re-open; open hops are skipped before any attempt is made | `app/gateway/breaker.py`, consulted in `router._route_and_call` / `chat_stream`; state in `/gateway/stats` | Same state machine, usually in the service mesh or a shared library, with metrics/alerts on state transitions and per-tenant thresholds |
| **Rate limiting** — token bucket per tenant (default 10/sec sustained, burst 20; per-tenant overrides), HTTP 429 with `Retry-After` and a structured error body | `app/gateway/limiter.py`, enforced in `app/api.py` before the gateway call | Buckets in Redis so all replicas share them; limits tied to tenant plans and budget caps, not just request counts |
| **Response cache** — tenant-scoped exact match; key = SHA-256 of tenant + prompt name **and version** + messages + model, so activating prompt v2 invalidates v1 entries by construction; TTL 60s; hits cost $0 but still log latency; `cache: false` bypasses the read | `app/gateway/cache.py`, driven from `Gateway.chat` | Redis with per-tenant eviction and a data-policy decision per tenant before caching is enabled at all |
| **Streaming** — `POST /gateway/chat/stream` returns Server-Sent Events: token events, then a `done` event carrying provider/model/tokens/cost. Streams are never cached, and fallback only works *before the first token* — after that a failure ends the stream with an error event, because partial output can't be retracted | `Gateway.chat_stream` in `app/gateway/router.py`; provider contract in `app/gateway/providers.py` (mock streams word-by-word with deterministic pseudo-delays; OpenAI, xAI and Anthropic stream natively over httpx; Gemini chunks its completed response) | Backpressure-aware streaming through the load balancer, per-token billing reconciliation, and client-disconnect handling |
| **LangChain integration** — the RAG answer path is an LCEL runnable (retriever → Prompt Library prompt → chat model → parser), but the chat model is `GatewayChatModel`, a `BaseChatModel` that calls the AgentGate gateway — so framework traffic keeps routing/fallback/cost/breaker treatment instead of bypassing it | `app/rag/chain.py` (`GatewayChatModel`, `GatewayRetriever`, `RagChainService`); `/rag/query` prefers it, falls back to the Phase 1 service | Direct vendor chat models where the gateway's treatment isn't needed; LangSmith/Langfuse callbacks already attach at this seam |
| **LangGraph agent** — the agent is a `StateGraph` (plan → execute/handoff → finalize) whose handoff node calls `interrupt()` and parks the run in a checkpointer under a thread id until a human resumes it with `Command(resume=...)` | `app/agents/graph.py`; `POST /agents/run` + `POST /agents/resume` | Durable checkpointer (Postgres/Redis) so paused agents survive restarts; an approval-queue UI on top of the same resume API |
| **Vector database (Qdrant)** — a second store implementation behind the Phase 1 store contract: chunk → embed → upsert with payload, `query_points` for retrieval, deterministic point ids so re-ingestion overwrites | `app/rag/qdrant_store.py`; selected by `QDRANT_URL` in `app/state.py` via `build_vector_store()` | Qdrant Cloud or a sharded self-hosted cluster; hybrid (dense + sparse) search and payload-filtered tenancy |
| **Vector stores, cheap-first (Pinecone / Elastic / Vertex)** — three more implementations of the same contract, ordered by cost shape: Pinecone serverless (namespace per tenant, citation metadata returned by the service), Elasticsearch/OpenSearch (index per tenant, `dense_vector` kNN), Vertex Vector Search (restricts per tenant) | `app/rag/pinecone_store.py`, `app/rag/elastic_store.py`, `app/rag/vertex_store.py`; selected by `VECTOR_STORE` in `app.state.selected_store_kind` | The managed end-state each vendor sells; Vertex only when a deployment deliberately accepts its hourly endpoint billing (ADR 0004) |
| **LLM tracing (Langfuse)** — env-gated callback handler on LangChain/LangGraph runs plus spans around gateway calls; unset means zero tracing and zero errors | `app/observability.py` (`get_langfuse_callback`, `trace_span`, `langchain_config`); span wrap in `Gateway.chat` | Self-hosted Langfuse at scale, or LangSmith at the same callback seam; trace-based evals feeding the golden set |
| **LiteLLM transport** — one provider class carrying LiteLLM model strings (`gemini/…`, `anthropic/…`, `xai/…`, `openai/…`), so a tenant route can name any of 100+ models; used as transport only — AgentGate's router keeps policy, LiteLLM's own Router stays unused | `LiteLLMProvider` in `app/gateway/providers.py`; example tenants `acme` / `globex` / `initech` installed in `app/gateway/router.py` | A LiteLLM proxy deployment for centralised key management — the provider's call shape doesn't change |
| **Guardrails** — input screen before the gateway call: prompt-injection patterns (ignore-previous-instructions, system-prompt extraction, role override) block with HTTP 400 + the rule id (offending content is never echoed); SSN / credit-card shapes are redacted and the request proceeds; an input-length budget blocks context-stuffing | `app/guardrails/screen.py`, enforced in `app/api.py`; hit counters in `/gateway/stats` | The Presidio PII engine already ships as an option (`GUARDRAILS_PII=presidio`, optional extra — detections block as `PII_PRESIDIO.*`, with a logged fallback to rules); still roadmap: model-based classifiers under the regex layer (regex is trivially evadable), output screening, per-tenant policy packs, human review queues |
| **Observability / trace propagation** — every request gets a trace id (caller's `X-Trace-Id` honoured, else a fresh uuid), returned on the response header and embedded in gateway/RAG/agent response bodies; every gateway call emits one JSON-lines log record (trace id, tenant, provider, model, tokens, cost, latency, cache hit, breaker state); Langfuse spans/callbacks layer on top when configured (see below) | `app/observability.py`; middleware in `app/main.py`; log calls in `app/gateway/router.py` | OpenTelemetry: spans instead of log fields, context propagated into provider calls, logs/traces exported to a collector — this module is the seam where it plugs in |
| **Secrets (OpenBao)** — provider keys resolve at startup through a provider seam: env by default; when `OPENBAO_ADDR` is set, a self-hosted OpenBao vault (KV v2, token or AppRole auth, least-privilege read-only policy, file audit device) overlays the environment before the gateway is constructed; an unreachable vault degrades to env with a structured warning, never a crash | `app/secrets/`; policy + server config in `infra/openbao/`; seeding in `scripts/seed-vault.sh`; wiring in `app/state.py` | GCP Secret Manager (already the Terraform'd option) or an externally hosted vault — a scale-to-zero service can't host its own always-on vault; dynamic secrets + lease renewal would attach at the same seam (ADR 0008) |
| **Prompt versioning & experiments** — immutable versions, activate/rollback, deterministic hash-split experiments | `app/prompts/store.py` | Approval workflows and scheduled activations; the data model doesn't change |
| **Eval gate** — golden set scored on faithfulness / relevance / context precision + a judge interface; CI fails below thresholds | `app/evals/` | A real judge model with periodic human calibration of the judge itself |

## Quickstart (5 minutes, no API keys)

```bash
git clone <this repo> && cd agentgate
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

./demo.sh            # boots the server and walks every subsystem end to end
```

Or run the server yourself:

```bash
uvicorn app.main:app --port 8000
curl localhost:8000/health
curl -X POST localhost:8000/rag/ingest -H 'content-type: application/json' \
  -d '{"documents":[{"id":"refunds","title":"Refund Policy","text":"Refunds are available within 30 days of purchase."}]}'
curl -X POST localhost:8000/rag/query -H 'content-type: application/json' \
  -d '{"question":"How long do I have to get a refund?"}'
```

Then open **http://localhost:8000/** — the voice + messaging console is served at the root.

Docker: `docker compose up --build` serves the API **and a local Qdrant** on ports 8000/6333.

**Live models (optional):** set any of `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY`, `OPENAI_API_KEY` (see `.env.example`) and routing prefers Gemini → Claude → Grok → OpenAI → mock. With no keys, everything runs on the deterministic mock provider — including the tests and the eval gate.

## Demo walkthrough

`demo.py` boots the real server and exercises, in order: prompt creation + rendering → gateway chat with the prompt resolved through the library → the deliberately broken `flaky` tenant (primary model "down", fallback answers, ledger shows the errors) → cost/latency/error stats → ingesting the sample NimbusDesk policy docs in `data/sample_docs/` → a grounded RAG answer with citations → an agent doing arithmetic with a full tool trace → an agent refusing to handle an angry customer and handing off to a human → the eval scorecard.

For the Phase 2 surface, use the console (walkthrough in the "Real bot platform" section): stream a chat as tenant `flaky` and watch the fallback fire, ask the refund question in RAG mode and check the sources line, then send the angry-customer task in Agent mode and approve the handoff. With keys set, repeat as tenant `acme` and compare providers in `/gateway/stats`.

## Design trade-offs

- **Hand-rolled core, frameworks at the seams.** The platform core (routing, breaking, costing, prompt versioning, scoring) is plain Python because those are the decisions this project exists to show. LangChain and LangGraph were adopted where they are the industry tool — chain composition and agent state graphs — but *behind* the gateway wrapper, never around it: framework convenience does not get to bypass routing, cost accounting or the eval story.
- **Embeddings: hashing offline, Gemini when keyed.** The hashing bag-of-words embedder is deterministic, offline, zero-download — and honestly *not* semantic ("car" ≠ "automobile"). With a Gemini key, `build_embedder()` swaps in `gemini-embedding-001` and retrieval becomes genuinely semantic. Either way the stores speak `list[float]` + cosine, and retrieval quality is the eval harness's job to measure.
- **Stores: in-memory by default, cheap stores next, managed last.** The ledger and prompt library are process-local by design; the vector store is in-memory unless configured — then Qdrant (self-hosted, $0), Pinecone serverless or Elasticsearch by explicit `VECTOR_STORE`, with Vertex Vector Search explicit-only because its endpoint bills by the hour. The classes are the seams: production swaps are Redis/Postgres for prompts and ledger, a queue for ingestion — construction changes, call sites don't.
- **In-memory limiter and cache.** The token buckets and the response cache are per-process, so behind two replicas each tenant effectively gets double the rate and a coin-flip cache. Both classes take an injectable clock and expose snapshots precisely so the distributed version (Redis, same key shapes) is a construction swap, not a redesign.
- **Rule-based guardrails.** Regex and patterns are the honest floor, not the ceiling: they catch the textbook attacks, are trivially evaded by paraphrase, and say so in `app/guardrails/screen.py`. Production layers a model-based classifier and output screening on top; the rule ids and block/redact contract stay the same.
- **Extractive mock answers.** The mock provider answers RAG questions by ranking retrieved sentences, so offline answers are grounded in the retrieved context instead of invented. That is also what makes the eval gate meaningful without keys.
- **Citations appended by the service.** Models forget citations; services don't. The RAG layer appends `[doc-id]` markers for the chunks actually retrieved.
- **What production would add:** authN/Z and per-tenant API keys, budget caps alongside the rate limits, prompt-change approvals, model-based guardrail classifiers plus output screening, distributed (Redis) limiter/cache state, OpenTelemetry tracing behind the `app/observability.py` seam, and a real judge model behind the `Judge` interface that the mock implements offline.

## Testing and the eval gate

```bash
python -m pytest -q        # 154 tests (+1 SDK-dependent skip): routing/fallback,
                           # ledger math, prompt versioning/rollback/experiment
                           # determinism, RAG ranking, agent loop + handoff,
                           # scoring, HTTP API, circuit breaker, rate limiter,
                           # cache, streaming, guardrails, trace propagation —
                           # plus Phase 2: real-provider parsing (HTTP faked),
                           # Qdrant store (in-memory client), LangChain chain,
                           # LangGraph interrupt/resume, Langfuse gating,
                           # console serving — plus Phase 3: Vertex route +
                           # store (fake client), ledger sinks (JSONL /
                           # BigQuery fake), Pub/Sub events (fake publisher),
                           # Ollama route, Presidio engine (fake analyzer +
                           # not-installed fallback), MCP handlers
python -m app.evals.run    # prints the scorecard; exit 1 if any metric is
                           # below app/evals/thresholds.json
```

Both run in CI (GitHub Actions and GitLab CI are included). The eval gate is the interesting half: unit tests prove the code does what it says; the eval gate proves the *system* still answers well after a prompt or retrieval change.

## Deployment & cost

Phase 3 adds the deployment story, designed under one hard constraint: **total project cost under $100, as a demo that is cheap to leave lying around.** The mechanism is not frugality in the small — it is refusing every always-on shape. Nothing in the stack bills by the hour: the service scales to zero, the warehouse and event bus are free-tier at demo volume, and the one GCP component that bills for existing (a Vertex AI Vector Search endpoint, ≈ $0.30/hr) is deliberately not provisioned by the automation. The full design record — cost model with assumptions, WIF setup, trade-offs with their costs, failure modes — is [`docs/deployment.md`](docs/deployment.md); the Terraform is [`infra/`](infra/).

```mermaid
flowchart LR
    Dev([Developer]) -->|push / PR| CI[CI — GitHub Actions<br/>pytest · eval gate · docker build]
    Dev -->|manual dispatch +<br/>environment approval| DEP[Deploy workflow<br/>workflow_dispatch only]
    DEP -->|WIF — no key files| AR[(Artifact Registry<br/>agentgate images)]
    DEP --> CR[Cloud Run — agentgate<br/>min 0 · max 2 · 512Mi]
    AR -->|image| CR
    CR -->|BIGQUERY_DATASET| BQ[(BigQuery<br/>agentgate_demo.ledger_entries)]
    CR -->|PUBSUB_TOPIC| PS[Pub/Sub<br/>conversation-events]
    CR -.->|vertex_ai/ route, ADC| VX[Vertex AI<br/>Gemini serving]
    CR -.->|VERTEX_* env, manual only| VS[Vertex Vector Search<br/>NOT in Terraform]
    TF[Terraform — infra/<br/>one-time apply] -.->|provisions| AR
    TF -.-> BQ
    TF -.-> PS
    TF -.-> CR
```

**The pipeline is a gate, not a conveyor.** CI (`.github/workflows/ci.yml`) runs pytest, then the eval gate as a *required* step, then a production image build, on every push to main and every PR — a quality regression fails the build exactly like a failing test. Deployment (`.github/workflows/deploy.yml`) has no automatic trigger at all: a human dispatches it, a second human control (the `production` GitHub Environment) approves it, and authentication is Workload Identity Federation — short-lived tokens scoped to this repository, no service-account key files anywhere.

**Running cost at demo volume** (≈100 chat turns/day in active weeks, idle otherwise; assumptions and per-line reasoning in `docs/deployment.md` §2):

| Component | Expected cost |
|---|---|
| Cloud Run (min 0 / max 2 / 512Mi) | $0 — idle is scaled to zero; traffic sits ~3 orders of magnitude under the free tier |
| BigQuery ledger sink (batched) | $0 — ≈1 MB/mo against 10 GB storage + 1 TB query free tiers |
| Pub/Sub events | $0 — first 10 GB/mo free; events are ~1 KB |
| Artifact Registry | $0 under 0.5 GB |
| Secret Manager (4 provider keys) | ≈ $0.25/mo |
| Vertex Gemini calls (active demo use) | ≤ $1.50/mo at the assumed volume |
| **Total** | **$0 idle; < $5 in an active demo month**, under a $50 budget alert set at half the ceiling |

**The cloud seams are env-gated and off by default** — and their dependencies live in `requirements-optional.txt`, never in core requirements, so the deployed image and CI stay lean (ADR 0007):

| Env var | Seam that lights up | Extra required |
|---|---|---|
| `GOOGLE_CLOUD_PROJECT` | `vertex` tenant route (`vertex_ai/…` via LiteLLM, ADC auth) | none beyond LiteLLM (core) |
| `VECTOR_STORE=pinecone` (+ `PINECONE_API_KEY`, `PINECONE_INDEX`) | Pinecone serverless vector store, tenant isolation via namespaces | `pinecone` |
| `VECTOR_STORE=elastic` (+ `ELASTIC_URL`, optional `ELASTIC_API_KEY`) | Elasticsearch/OpenSearch vector store, tenant isolation via per-tenant indexes | `elasticsearch` |
| `VECTOR_STORE=vertex` (+ `VERTEX_INDEX_ENDPOINT`, `VERTEX_INDEX_ID`, `VERTEX_DEPLOYED_INDEX_ID`) | Vertex AI Vector Search store, tenant isolation via datapoint restricts — explicit-only, never inferred (ADR 0004) | `google-cloud-aiplatform` |
| `BIGQUERY_DATASET` | Cost ledger mirrors to BigQuery, batched at 50 rows | `google-cloud-bigquery` |
| `LEDGER_JSONL_PATH` | Cost ledger mirrors to a local JSONL file | none |
| `PUBSUB_TOPIC` | `conversation.completed` event per finished turn | `google-cloud-pubsub` |
| `GUARDRAILS_PII=presidio` | Presidio PII engine in the guardrail screen (blocks as `PII_PRESIDIO.*`; loud fallback to rules when unavailable) | `presidio-analyzer` + spaCy model |
| `OLLAMA_HOST` | `offline-local` tenant on a local Ollama server | a running Ollama |

The platform also ships an **MCP server** (`mcp/`): `gateway_chat`, `rag_query`, `kb_add_article` and `kb_list_articles` over stdio for Claude Code / Claude Desktop and other MCP clients, calling the same service layer as the HTTP API — guardrails included. Its SDK is likewise an optional extra; see [`mcp/README.md`](mcp/README.md).

**Deploy, once a GCP project exists** (one-time setup — Terraform apply, WIF, budget alert — is §3 of `docs/deployment.md`):

```bash
# Actions -> deploy -> Run workflow (inputs: gcp_project, region) -> approve "production"
# …or the equivalent local fallback:
gcloud run deploy agentgate --source . --project <PROJECT_ID> --region us-central1 \
  --allow-unauthenticated --min-instances 0 --max-instances 2 --memory 512Mi
```

## Project layout

```
app/
  main.py          FastAPI entrypoint (+ /health, trace-id middleware,
                   console serving at /)
  api.py           thin HTTP layer over the subsystems
  state.py         construction + seeded prompts + env-selected wiring
  observability.py trace ids + JSON-lines logging + Langfuse hooks
  secrets/         secrets-provider seam: env default; OpenBao vault
                   overlay when OPENBAO_ADDR is set (ADR 0008)
  events.py        conversation.completed publisher seam (NullPublisher
                   default, Pub/Sub when PUBSUB_TOPIC is set)
  gateway/         providers (mock/Gemini/Anthropic/xAI/OpenAI/LiteLLM),
                   router,
                   ledger, models (+ estimated price table), breaker
                   (circuit breaker), limiter (token buckets),
                   cache (response cache), sinks.py (ledger persistence:
                   JSONL / BigQuery, env-selected)
  guardrails/      input screen: injection block, PII redact (rules or
                   Presidio engine), length budget
  prompts/         versioned prompt library: experiments, rollback, render
  rag/             embeddings (hashing + Gemini), chunking, vector stores
                   (in-memory + qdrant_store.py + pinecone_store.py +
                   elastic_store.py + vertex_store.py), grounded answering,
                   chain.py (LangChain: GatewayChatModel + retriever)
  agents/          graph.py (LangGraph runtime, interrupt handoff),
                   runtime.py (hand-rolled reference runtime), tools
  evals/           golden.jsonl, thresholds.json, scoring, run.py (CI gate)
web/               voice + messaging console (index.html, app.js,
                   style.css, vercel.json) — no build step
mcp/               MCP server (handlers + stdio wiring) — optional extra
infra/             Terraform for the GCP demo deployment (ADR 0007)
data/sample_docs/  five fictional NimbusDesk policy docs for the demo/evals
tests/             pytest suite (see Testing above for the count)
demo.py / demo.sh  end-to-end offline demo against the real server
Dockerfile, docker-compose.yml (app + Qdrant, optional Langfuse and
                   OpenBao profiles),
.github/workflows/ (ci.yml + deploy.yml), .gitlab-ci.yml
requirements.txt (core) · requirements-optional.txt (Phase 3 extras)
```

## Project docs

- [`docs/rfcs/0001-agentgate-platform-design.md`](docs/rfcs/0001-agentgate-platform-design.md) — the platform design RFC: motivation, goals/non-goals, component and data-model diagrams, the eval gate, deployment shapes, risks and rollout
- [`docs/adr/`](docs/adr/) — architecture decision records: why the gateway is hand-built, why LiteLLM is transport-only, LangGraph for handoffs, Qdrant, rule-based guardrails, cost-ladder routing, Phase 3 cloud seams, OpenBao for secrets
- [`docs/deployment.md`](docs/deployment.md) — the deployment design record: cost model under the sub-$100 ceiling, Workload Identity Federation setup, the deploy runbook, trade-offs and failure modes
- [`infra/`](infra/) — Terraform for the demo deployment, with its own apply/teardown runbook
- [`mcp/README.md`](mcp/README.md) — the MCP server: tools, host configuration for Claude Code / Claude Desktop, design notes
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — dev setup, make targets, test/eval expectations, the invariants
- [`CHANGELOG.md`](CHANGELOG.md) — what shipped, by release
- [`SECURITY.md`](SECURITY.md) — how to report, and what is demo-grade vs production-grade here
- [`CLAUDE.md`](CLAUDE.md) — the same invariants and architecture map, written for AI coding assistants

## License

MIT
