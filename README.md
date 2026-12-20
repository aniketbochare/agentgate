# AgentGate

[![CI](https://github.com/aniketbochare/agentgate/actions/workflows/ci.yml/badge.svg)](https://github.com/aniketbochare/agentgate/actions/workflows/ci.yml)
![Tests](https://img.shields.io/badge/tests-401%20passing-brightgreen)
![Eval gate](https://img.shields.io/badge/eval%20gate-CI%20enforced-blue)
![Python](https://img.shields.io/badge/python-3.12-blue)
![License](https://img.shields.io/badge/license-MIT-green)

**AgentGate resolves customer conversations with AI your compliance team can approve and your CFO can read — grounded in your knowledge base, routed across any model at the lowest safe cost, and handed to a human the moment it should be.**

Under the tagline, the platform itself: a multi-provider LLM gateway, a versioned prompt library, RAG over Qdrant, a LangGraph agent with real human-in-the-loop interrupts, an eval harness that gates CI — and a live voice + messaging console to talk to it.

AgentGate distils the systems I ran in production for a conversational-AI platform (multi-tenant LLM traffic, prompt management for dozens of enterprise brands, RAG-backed agents, eval-gated releases) into one readable codebase. The platform core — routing, fallback, circuit breaking, cost accounting, prompt versioning — is hand-rolled plain Python, because those are the decisions worth defending. The modern stack is then integrated *at the seams where it is the industry tool*: LangChain composes the RAG chain, LangGraph runs the agent, Qdrant stores the vectors — all of it behind the gateway, so every call still gets routing, fallback and cost treatment. It runs end-to-end offline on a deterministic mock provider; plug in Gemini / Claude / Grok keys and the same code answers for real.

## See it

- **[Diagrams](docs/diagrams.md)** — all twelve design diagrams (trust boundaries, request and handoff sequences, agent and breaker state machines, outbox, erasure, data model, deployment, and the computed cost chart), each rendered from a text source in [`docs/diagrams/`](docs/diagrams/) and captioned with what it proves.
- **[Watch it work](docs/demo.md)** — the three-act live demo script: a cited answer from an injected knowledge base (Trust), a killed provider absorbed in the open (Governance), and an agent that pauses on a real `interrupt()` for a human decision (Resolution). Ten minutes, offline, zero keys.

## Why "AgentGate"?

Every company is about to put an AI agent in front of its customers. The demo is easy. The hard question is what stands **between** the agent and the customer — and the honest answer, in most stacks, is nothing.

AgentGate is that something. A gate.

The name carries all three of its meanings at once:

- **A gateway** — every model call flows through one LLM gateway: routed across providers per tenant, priced per token, logged to a cost ledger a CFO can read.
- **A quality gate** — like a CI gate, nothing ships past it on vibes. The eval harness scores every change for faithfulness and relevance; regress the bar and the build fails, the way two real bugs failed during this project's own development.
- **A gatekeeper** — PII is screened, prompts are versioned and governed per tenant, and the moment a conversation shouldn't be automated, the gate opens to a human instead.

**The real purpose:** AgentGate is a working miniature of a production support-resolution platform — the same architecture its author ran at 47M conversations a month, rebuilt in the open at demo scale. It exists to prove one claim: a business can let AI resolve customer conversations *and* keep its compliance team, its finance team, and its customers' trust — if there's a gate.

Resolve with AI your compliance team can approve and your CFO can read. That's the gate.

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
| **Eval harness** (`app/evals/`) | Golden dataset (16 cases) scored for faithfulness, answer relevance, context precision and an LLM-as-judge interface; exits non-zero below thresholds | The CI gate that stops a "harmless prompt tweak" from silently degrading answer quality for every tenant |

The centrepiece integration: `POST /gateway/chat` accepts a `prompt_name`, resolves it through the Prompt Library (experiment-aware) at request time, and reports which version answered. Prompts change; the gateway doesn't redeploy.

## Real bot platform (Phase 2)

Phase 1 proved the platform mechanics offline. Phase 2 makes it a real bot platform on the modern stack — every piece env-activated, every piece with an offline fallback, so the repo still demos and tests with zero keys.

### Providers

All providers sit behind the one gateway interface (`complete` / `stream_complete` → `Completion`), so routing, fallback, breakers and the ledger treat them identically. Prices live in one clearly-labelled estimates table (`ESTIMATED_PRICES_PER_1M` in `app/gateway/models.py`) used for ledger accounting.

| Provider | Default model | Env key | Streaming | Notes |
|---|---|---|---|---|
| **Groq** (via LiteLLM) | `groq/openai/gpt-oss-120b` (override: `AGENTGATE_GROQ_MODEL`) | `GROQ_API_KEY` | native (via LiteLLM) | **Free tier, open-weight** — the first rung of the cost ladder, $0 in the ledger. Model availability is account-specific: this account's catalog carries the gpt-oss family, not Llama |
| **Nebius Token Factory** (via LiteLLM) | `nebius/meta-llama/Llama-3.3-70B-Instruct` (override: `AGENTGATE_NEBIUS_MODEL`) | `NEBIUS_API_KEY` | native (via LiteLLM) | Cheapest *paid* open-weight route in the price table ($0.13/$0.40 per 1M) — joins the `acme` ladder directly above the free Groq rung, and leads the `open-market` tenant |
| **Together AI** (via LiteLLM) | `together_ai/meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo` (override: `AGENTGATE_TOGETHER_MODEL`) | `TOGETHER_API_KEY` | native (via LiteLLM) | The same Llama 3.3 70B, Turbo serving ($0.88/$0.88) — the middle of the `open-market` chain |
| **Fireworks AI** (via LiteLLM) | `fireworks_ai/accounts/fireworks/models/llama-v3p3-70b-instruct` (override: `AGENTGATE_FIREWORKS_MODEL`) | `FIREWORKS_API_KEY` | native (via LiteLLM) | The same Llama 3.3 70B again ($0.90/$0.90); Fireworks model ids are full resource paths, slashes and all. Third in `open-market` — by price, not by quality |
| **Gemini** | `gemini-3.8-flash` (override: `AGENTGATE_GEMINI_MODEL`) | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | chunked completion | Cheapest paid route — and the project owner's credit balance makes it effectively free, so it leads the native chain |
| **Anthropic (Claude)** | `claude-haiku-4-5` | `ANTHROPIC_API_KEY` | native SSE (typed events) | System prompt is a top-level field; usage split across stream events — handled in `AnthropicProvider` |
| **xAI (Grok)** | `grok-4` | `XAI_API_KEY` | native SSE | OpenAI-compatible endpoint — the provider *is* the OpenAI implementation with a new URL/key/name |
| **OpenAI** | `gpt-4o-mini` | `OPENAI_API_KEY` | native SSE | |
| **Mock** | `mock-1` | — | word-by-word | Deterministic, offline; `mock-unstable` fails on demand for fallback demos |
| **LiteLLM** (transport) | any model string, e.g. `openai/gpt-5-mini` | the upstream model's own key | native (via LiteLLM) | One class, 100+ models; see "Any LLM per tenant" below |
| **Vertex AI** (via LiteLLM) | `vertex_ai/gemini-3.8-flash` | ADC — `GOOGLE_CLOUD_PROJECT` | native (via LiteLLM) | The Gemini model served from Google Cloud instead of the Gemini API: same route shape, different prefix (Phase 3) |
| **Ollama** (via LiteLLM) | `ollama/llama3.1` (override: `AGENTGATE_OLLAMA_MODEL`) | — (`OLLAMA_HOST`) | native (via LiteLLM) | Open-weight models on the operator's own machine — the any-model claim extends to a laptop; no key, no cloud, no metered cost (Phase 3) |
| **Self-hosted vLLM** | `Qwen/Qwen2.5-3B-Instruct` (override: `AGENTGATE_SELF_HOSTED_MODEL`) | — (`VLLM_BASE_URL`; `VLLM_API_KEY` only if the server asks) | native SSE | Our own base model on our own GPU (ADR 0014): a dedicated provider, not a LiteLLM string; the same server hosts promoted LoRA adapters for the `finetuned` route. Ledger price is a modelled GPU-amortised estimate (~$0.05/1M), labelled as such |

**Routing preference** (when keys are present): the native chain runs **Gemini → Claude → Grok → OpenAI → mock** on the `*` default route; the pinned tenants `gemini-live` / `claude-live` / `grok-live` each force one provider, which is how you demo routing itself — same question, three tenants, three lines in the cost ledger. Add `GROQ_API_KEY` and the whole platform gains a free first rung: the default route and the `acme` demo tenant become a **cost ladder** — Groq (free, open-weight) → Gemini (credits) → Claude → Grok (premium pay-as-you-go) → mock — and the `open-weight` tenant routes Groq-only, to prove a tenant can run at $0. Add any of the open-inference keys (`NEBIUS_API_KEY`, `TOGETHER_API_KEY`, `FIREWORKS_API_KEY`) and two things happen: Nebius — the cheapest paid rung — slots into the `acme` ladder directly above Groq, and an **`open-market` tenant** appears: the *same* Llama 3.3 70B-class model served by three competing inference clouds, ordered purely by the price table (Nebius → Together → Fireworks), so the ledger compares providers like-for-like and fallback walks the market when one of them fails.

### Any LLM per tenant — the LiteLLM transport

One provider class, `LiteLLMProvider` (`app/gateway/providers.py`), speaks [LiteLLM](https://docs.litellm.ai/) model strings — so a tenant's route can name *any* model LiteLLM supports without a new provider class per vendor:

| Tenant | Primary | Fallback |
|---|---|---|
| `acme` (with `GROQ_API_KEY`) | `groq/openai/gpt-oss-120b` — free | `gemini/gemini-3.8-flash` → `anthropic/claude-haiku-4-5` → `xai/grok-4` → mock (the cost ladder) |
| `acme` (with `GROQ_API_KEY` + `NEBIUS_API_KEY`) | `groq/openai/gpt-oss-120b` — free | `nebius/meta-llama/Llama-3.3-70B-Instruct` → `gemini/gemini-3.8-flash` → `anthropic/claude-haiku-4-5` → `xai/grok-4` → mock (Nebius is the ladder's cheapest paid rung) |
| `open-market` (any of `NEBIUS_API_KEY` / `TOGETHER_API_KEY` / `FIREWORKS_API_KEY`) | cheapest keyed provider, `nebius/meta-llama/Llama-3.3-70B-Instruct` when keyed | the remaining keyed providers in price order → mock — the same Llama 3.3 70B on three inference clouds; the ledger is the comparison |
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
- **Voice in**: the microphone button uses the platform's speech service when the server has an STT provider configured (MediaRecorder → `POST /speech/transcribe`; see the speech section below) — and the browser Web Speech API (`SpeechRecognition`) as the fallback when it doesn't.
- **Voice out**: the platform's speech service when configured (`POST /speech/synthesize`); otherwise `speechSynthesis` by default, or ElevenLabs TTS when you paste *your own* ElevenLabs key into the settings panel (browser-side only, never sent to this server, never stored in the code).
- **Survey**: in Agent mode, a resolved run renders the post-resolution survey (CSAT + one open question) — the API only attaches the offer to resolved conversations.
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

Set `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY` (+ optional `LANGFUSE_HOST`) and two things attach automatically: a Langfuse callback handler on every LangChain/LangGraph run, and spans around gateway calls (`app/observability.py`) — one trace per conversation, prompt to cost. Unset, everything runs untraced with zero errors. LangSmith attaches at the same seam when `LANGSMITH_API_KEY` is set (ADR-0013) — the integration cost is one handler class either way, which is exactly why the seam exists; pick hosted convenience (LangSmith) or data residency (self-hosted Langfuse) per deployment.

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
| **Guardrails** — input screen before the gateway call: prompt-injection patterns (ignore-previous-instructions, system-prompt extraction, role override) block with HTTP 400 + the rule id (offending content is never echoed); SSN / credit-card shapes are redacted and the request proceeds; an input-length budget blocks context-stuffing | `app/guardrails/screen.py`, enforced in `app/api.py`; hit counters in `/gateway/stats` | The Presidio PII engine already ships as an option (`GUARDRAILS_PII=presidio`, optional extra — detections block as `PII_PRESIDIO.*`, with a logged fallback to rules); output screening and per-tenant policy packs landed in ADR [0022](docs/adr/0022-output-guardrails-and-policy-packs.md) (see the next row); still roadmap: model-based classifiers under the regex layer (regex is trivially evadable), human review queues, input screening on `/rag/query` and `/agents/run` |
| **Output guardrails + policy packs** — every completion the gateway returns (chat, streams, RAG, agents, cache hits) is screened under the tenant's pack: output PII redacted or blocked, verbatim system-prompt echoes and tenant denylist terms blocked with a fixed refusal (cost still ledgered); streams pass a 64-char holdback window so only screened text is sent; packs (`standard` default, `strict`, `lenient`, custom JSON packs extending them) also set the input screen's PII actions and budget, and no pack can switch off the prompt-injection rules | `app/guardrails/output.py`, `policy.py`, `detect.py`; screened in `Gateway.chat`/`chat_stream`; `AGENTGATE_TENANT_POLICIES`, `AGENTGATE_POLICY_PACKS_PATH`; ADR [0022](docs/adr/0022-output-guardrails-and-policy-packs.md) | A model-based output classifier under the same rule ids; packs editable through the API; Presidio on the output side |
| **Observability / trace propagation** — every request gets a trace id (caller's `X-Trace-Id` honoured, else a fresh uuid), returned on the response header and embedded in gateway/RAG/agent response bodies; every gateway call emits one JSON-lines log record (trace id, tenant, provider, model, tokens, cost, latency, cache hit, breaker state); Langfuse spans/callbacks layer on top when configured (see below) | `app/observability.py`; middleware in `app/main.py`; log calls in `app/gateway/router.py` | OpenTelemetry: spans instead of log fields, context propagated into provider calls, logs/traces exported to a collector — this module is the seam where it plugs in |
| **Secrets (OpenBao)** — provider keys resolve at startup through a provider seam: env by default; when `OPENBAO_ADDR` is set, a self-hosted OpenBao vault (KV v2, token or AppRole auth, least-privilege read-only policy, file audit device) overlays the environment before the gateway is constructed; an unreachable vault degrades to env with a structured warning, never a crash | `app/secrets/`; policy + server config in `infra/openbao/`; seeding in `scripts/seed-vault.sh`; wiring in `app/state.py` | GCP Secret Manager (already the Terraform'd option) or an externally hosted vault — a scale-to-zero service can't host its own always-on vault; dynamic secrets + lease renewal would attach at the same seam (ADR 0008) |
| **API auth** — one admin key (`AGENTGATE_API_KEY`, through the secrets seam) gates every state-mutating endpoint — prompt writes/activation, KB article writes, RAG ingest, fine-tuning registry writes — behind a constant-time bearer check; read-only GETs and the conversational demo endpoints stay open by design and say so; fine-tuned model **promotion fails closed** (refused outright while no key is configured); auth failures log a category, never a value | `require_admin_key` / `require_promotion_key` in `app/api.py`; startup warning in `app/state.py`; full statement in `SECURITY.md` | Scoped keys with rotation, OAuth/OIDC for human operators — the principal seam in `app/tenancy.py` is where each of those attaches |
| **Event streaming (Kafka + outbox)** — in Kafka mode the event seam's publish is a transactional outbox write relayed at-least-once to Apache Kafka (tenant as message key → per-tenant partitioning), with bounded retries and a dead-letter topic; a separate consumer workflow folds events into per-tenant aggregates, triggers surveys off the stream, and stages fine-tuning intake — idempotent on event id throughout | `KafkaOutboxPublisher` / `EventOutbox` / `OutboxRelay` in `app/events.py`; `app/event_workflow.py`; compose profile `kafka`; ADR [0019](docs/adr/0019-kafka-event-streaming.md) | Multi-broker cluster (RF ≥ 3, SASL/TLS), the outbox table inside the service's Postgres written in the ledger's own transaction, stream processing (Kafka Streams/Flink) on the same log |
| **Tenant isolation** — every store is structurally per-tenant (vector store, prompt records, cache keys, rate-limit buckets, registry, surveys), and per-tenant keys (`AGENTGATE_TENANT_KEYS`) bind a credential to one tenant so the boundary is enforced, not just structured: a tenant principal naming another tenant gets 404 (non-disclosure) on every surface — chat, prompts, RAG, agent resume, model lists, stats — and cross-tenant aggregates are filtered to the caller's own rows | `app/tenancy.py` (principal model + the one policy function); `enforce_tenant` in `app/api.py`; thread ownership in `app/agents/graph.py`; `AGENTGATE_MCP_TENANT` binding in `mcp/`; ADR [0015](docs/adr/0015-tenant-boundaries.md) | Tenant self-service writes; per-tenant console sessions; scoped/rotating keys (see the Tenant isolation section below for the honest limits) |
| **Budget caps** — a per-tenant USD ceiling (`AGENTGATE_TENANT_BUDGETS`) enforced pre-flight by an enforcer the ledger itself feeds: at the cap the call is refused before any provider spend (API: HTTP 402, distinct from the 429 rate limit); an 80% crossing emits a warning event + metric; cache hits cost $0 and are never blocked | `app/gateway/budget.py`; fed in `Gateway._record`, checked in `Gateway.chat`/`chat_stream`; state in `/gateway/stats`; ADR [0016](docs/adr/0016-budget-caps.md) | Budgets seeded from the warehouse rollup (today's accounting is process-local like the ledger); operator-chosen downgrade routing as a policy, never a silent default |
| **Tenant erasure** — one admin operation (`POST /admin/tenants/{tenant}/erase`, fail-closed promotion gate; CLI `python -m app.erasure`) purges a tenant from every store — vector store/KB, prompts, surveys (memory + sink), agent threads, response cache, canary, registry, dataset files — with per-store reporting (partial is reported, never hidden) and a counts-only audit log; the ledger is retained and anonymized, not deleted (financial record — see the ADR) | `app/erasure.py`; purge methods on the owning stores; endpoint in `app/api.py`; ADR [0017](docs/adr/0017-tenant-erasure.md) | Checkpoint-store sweep for restart-restored threads; adapter deletion at serving endpoints as a runbook/API step |
| **Survey durability** — survey records get the ledger's sink treatment: `SURVEY_JSONL_PATH` mirrors every record to JSONL and the service reloads at boot, so a restart no longer silently deletes the CSAT dataset the fine-tuning flywheel runs on; sink failures are counted, never raised into a submission | `SurveySink`/`JsonlSurveySink` in `app/surveys.py`; ADR [0018](docs/adr/0018-survey-durability.md) | A Postgres sink behind the same contract; the KB article registry's content store is the documented remaining item (ADR 0018) |
| **Transcript email** — a resolved conversation emails the customer its own transcript: the surveys' resolved-only rule (the status vocabulary is imported, not copied), content guardrail-screened before it leaves (a blocking rule = no email, reason recorded), system messages filtered, and send records that hold only an address SHA-256 + redaction — the raw address lives solely in a staged delivery until it discharges; direct in-process delivery by default, or event-mode discharge by the workflow consumer off `conversation.completed`, idempotent per conversation across restarts | `app/transcripts.py`; trigger in `app/api.py`, discharge in `app/event_workflow.py`; ADR [0020](docs/adr/0020-transcript-email.md) | A metered ESP (SendGrid/SES) behind the same sender seam, with bounce/suppression handling; the staging store in the transactional store beside the outbox |
| **Prompt versioning & experiments** — immutable versions, activate/rollback, deterministic hash-split experiments | `app/prompts/store.py` | Approval workflows and scheduled activations; the data model doesn't change |
| **Self-hosted inference (vLLM)** — the platform's own base model (Qwen2.5-3B-Instruct, the fine-tuning pipeline's base weights) served by vLLM's OpenAI-compatible server as a first-class `self-hosted` route; the same process hosts promoted LoRA adapters for the `finetuned` route. No per-token invoice: the ledger carries a modelled GPU-amortised estimate (~$0.05/1M, derivation and exclusions stated in the price table) | `SelfHostedProvider` in `app/gateway/providers.py`; route installed in `router._install_live_routes`; compose profile `vllm` (GPU reservation; CPU is smoke-test-only) | A GPU pool with autoscaling replicas behind the same endpoint; the provider's call shape doesn't change |
| **Canary rollout** — a promoted model takes a configurable % of its tenant's conversations, split by deterministic hash bucketing (same construction as prompt experiments: same conversation, same arm, reproducible in an incident review); the incumbent chain stays as fallback, canary traffic bypasses the response cache so the comparison stays honest, both arms emit error-rate metrics with a Grafana panel + alert, and rollback is a percent-to-0 config flip behind the fail-closed promotion key | `app/gateway/canary.py`; consulted in `router.chat` / `chat_stream`; writes via `POST/DELETE /finetuning/models/{id}/canary` in `app/api.py`; install in `app/finetuning/serving.py` | Durable config store instead of in-memory (re-derived from registry + env at startup today); automatic rollback driven by the alert rather than an operator |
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
- **What production would add:** scoped API keys with rotation (today: one admin key on the mutating endpoints, promotion fail-closed — see the API auth row above; per-tenant keys exist per ADR 0015, and budget caps per ADR 0016), prompt-change approvals, model-based guardrail classifiers, distributed (Redis) limiter/cache state, OpenTelemetry tracing behind the `app/observability.py` seam, and a real judge model behind the `Judge` interface that the mock implements offline.

## Testing and the eval gate

```bash
python -m pytest -q        # 401 tests in the full environment (SDK-dependent MCP tests skip in a core-only install): routing/fallback,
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

### Fine-tuning: a platform pipeline, not a research project

`app/finetuning/` owns everything *around* a fine-tune — the layer a platform team is actually responsible for (ADR [0010](docs/adr/0010-fine-tuning-as-a-platform-capability.md)):

```
resolved conversations
  -> dataset builder   guardrail-screened, PII-redacted, deduped, deterministic
                       train/eval split, SHA-256 manifest
  -> training job      one config-driven LoRA/QLoRA run (PEFT + TRL, optional
                       extra):  python -m app.finetuning.train --dataset … --dry-run
  -> eval gate         base vs adapter on the golden set, scored by the same
                       harness as everything else; >0.02 absolute regression
                       in faithfulness or relevance blocks promotion
  -> registry          tenant-scoped audit trail: dataset hash, eval scores,
                       status, promoted_by/promoted_at — promotion enforces
                       the gate in code, behind the fail-closed auth dependency
  -> serving           a promoted adapter becomes a gateway route (vLLM or a
                       hosted fine-tune endpoint) at the bottom of the ladder
```

Two honesty notes, because they are the point. First, *when not to fine-tune*: facts belong in RAG, behaviour tweaks belong in prompts — fine-tuning earns its place for output shape at volume and cost per resolution, and the ADR argues the boundary. Second, the training run itself does not happen in CI or in this repo's tests: there is no GPU here and the stack is an optional extra, so `--dry-run` validates config and data and writes `"trained": false` in its manifest, and the real path refuses to start without the stack and a CUDA GPU rather than faking a result. The reference run (Qwen2.5-3B, QLoRA, 3 epochs over a few hundred resolutions) is well under an hour on a free Colab T4 — a few dollars rented, $0 on the free tier — and the served route is priced in the ledger at an estimated $0.05 per 1M tokens, derived from GPU rental in the code and labelled an estimate like every other price here.

### Speech and the survey loop: voice as a channel, resolutions as signal

Voice stops being a browser side-channel (ADR [0011](docs/adr/0011-speech-and-survey-loop.md)). `app/speech/` serves both directions server-side, behind the API-key auth model: **STT** via Groq Whisper first (an OpenAI-compatible Whisper endpoint as the alternate), **TTS** via ElevenLabs first (an OpenAI-compatible TTS endpoint as the alternate). Every call lands in the same cost ledger as a chat — STT priced per audio minute, TTS per 1K characters — and every transcript passes the guardrail screen (PII redacted, blocking matches refused) before it can reach a model. The console checks `GET /speech/status` and prefers the platform endpoints when a provider is configured; with no speech keys the browser path (Web Speech / speechSynthesis) remains the documented fallback, so the keyless demo still talks. Providers are fake-tested only — no live audio call happens in tests or CI.

`app/surveys.py` closes the loop on every resolution. The rule is singular and stated: **a survey is offered only when a conversation resolved** — never after an escalation or a handoff. Agent-run responses carry the offer; the instrument is CSAT 1–5, an optional issue-resolved confirmation, and one open question ("What could we have done better?"). Free text is PII-scrubbed, sentiment-scored through the gateway's cheap rungs, stored structured and tenant-scoped, and emitted as a `survey.completed` analytics event; `GET /surveys/summary` (admin key) aggregates count, mean CSAT and sentiment distribution. Records are durable when `SURVEY_JSONL_PATH` is set — the ledger's sink treatment (ADR 0018) — so a restart no longer silently deletes the dataset the flywheel runs on. The flywheel is the point: resolution records plus survey records are exactly what the fine-tuning dataset builder curates — what customers said about a resolution becomes, screened and hashed, the next adapter's training data.

### Observability: the Grafana LGTM stack

The monitoring system (ADR [0012](docs/adr/0012-observability-lgtm-stack.md), runbook in [`infra/observability/`](infra/observability/README.md)) is the current free/open-source successor to the Grafana + Kibana + Slack setup this platform's production ancestors ran on: **Prometheus** metrics, **Loki** logs (Kibana's role — label-indexed, with the trade-off stated), **Tempo** traces, **Grafana** dashboards, **Alertmanager → Slack**, and **Grafana Alloy** as the collector. The app instruments itself two ways: a dependency-free Prometheus registry (`app/metrics.py`, rendered at `GET /metrics` — gateway latency/errors/tokens/cost by route and tenant, fallbacks, provider failures, RAG and vector-search latency, agent runs, speech, surveys, and the eval scores as gauges) and env-gated OpenTelemetry traces (`app/otel.py`, optional extras, fails soft). Three dashboards are provisioned from the repo — Gateway & Cost, Quality, Platform Health — and the alert rules (eval faithfulness below the gate floor, error rate, p95 latency, provider failure spike, cost-per-request doubling, CSAT drop) reference only metrics the app actually emits, which the test suite proves. The whole stack is a compose profile (`docker compose --profile observability up -d`): the default demo starts none of it.

### The LangChain ecosystem, piece by piece

Each part of the LangChain ecosystem has exactly one job here (ADR [0013](docs/adr/0013-langchain-ecosystem.md)) — and the gateway core stays framework-free, because the policy layer is the differentiator and must stay readable:

| Piece | Its job in AgentGate |
|---|---|
| **LangChain** (LCEL) | Composes the RAG answer path — retriever → Prompt Library template → `GatewayChatModel` → parser — and provides the standard text splitter for KB ingestion (with the built-in splitter as the core-install fallback) |
| **LangGraph** | The agent runtime: StateGraph with `interrupt()` human handoff; checkpointer selectable (memory default, SQLite for restart-surviving threads, Postgres the documented scale step); `langgraph.json` exposes the real graph to Studio for debugging |
| **LangSmith** | The hosted LLM observatory: per-tenant tracing projects (`agentgate-<tenant>`) for chains and graphs when `LANGSMITH_API_KEY` is set, and the eval dataset/experiments host (`python -m app.evals.langsmith_export`). **Never the CI gate** — the local harness is, and LangSmith is never a runtime dependency |
| **Langfuse** | The self-hosted LLM-tracing alternative, behind the same callback seam — pick LangSmith's hosted convenience or Langfuse's data residency, per deployment |
| **Braintrust** | The eval-experiment tracker in the AI-native product dialect: `python -m app.evals.run --export braintrust` uploads one experiment per run — per-case faithfulness, relevance, context precision, judge — via **plain REST**, no SDK (the export is three calls; the run loop belongs to the local harness, ADR-0013). Explicit flag only — never automatic, never in CI |

The eval story, in three dialects: the **local gate** decides (CI), **LangSmith** observes in the LangChain ecosystem's dialect, **Braintrust** tracks experiments in the AI-native product-company dialect — all three read the same golden set and the same scorers.
| **OpenTelemetry + LGTM** | The system plane (metrics/logs/traces) — a different layer from LLM observability, not a competitor to it |

### Inference & MLOps: our own GPU, and rollouts that earn their traffic

The fine-tuning pipeline makes models; this chapter serves them and de-risks them (ADR [0014](docs/adr/0014-inference-and-mlops.md)).

**Self-hosted serving.** `docker compose --profile vllm up -d` runs **vLLM** — the production open-source inference engine — serving Qwen2.5-3B-Instruct, the same base weights the fine-tuning pipeline trains adapters on. Point `VLLM_BASE_URL` at it and the gateway gains a `self-hosted` tenant route through a dedicated provider (the OpenAI wire shape, our endpoint, an optional `VLLM_API_KEY` through the secrets seam). The same server hosts promoted LoRA adapters (`--enable-lora`), so the `finetuned` route's serving seam falls back to `VLLM_BASE_URL` when no separate `FINETUNED_MODEL_BASE_URL` is set: one process, base + adapters, two routes. Ollama keeps its different job — the `offline-local` laptop tenant; vLLM is the production server (continuous batching, many adapters, GPU), Ollama is the developer runtime. There is no per-token invoice for your own GPU, so the ledger prices the route at a **modelled estimate** (~$0.05/1M tokens: a ~$0.50/hr GPU at ~3,000 tok/s blended), with the derivation — and its big exclusion, idle time — written next to the number in `app/gateway/models.py`. Honest limits: GPU is the real deployment (the compose service reserves one); CPU serving is a smoke test that proves wiring, not product; the tests fake the transport, and live serving is a runbook step, not a CI claim.

**Canary rollouts.** Promotion stops being binary. A promoted model is installed as a **canary config** at `FINETUNED_CANARY_PERCENT` (default 100), and the router splits the tenant's conversations by deterministic hash bucketing — the prompt-experiment construction — so a conversation sees one arm consistently and an incident review can reproduce the split exactly. The incumbent chain remains the fallback behind the canary hop; canary traffic bypasses the response cache (a cache keyed to the incumbent would hand the canary arm incumbent answers and poison the comparison); every attempt under a config emits `agentgate_canary_requests_total` labelled by the arm that actually served it, feeding a Gateway & Cost dashboard panel and a `CanaryErrorRateHigh` alert. The operating loop: **eval gate → promote → canary 5% → watch → ramp → or roll back** — rollback is `POST /finetuning/models/{id}/canary` with percent 0, effective on the next request, no deploy. Canary writes sit behind the same fail-closed promotion key as promotion itself; reads (`GET /finetuning/canary`) are open.

**The registry stays boring — deliberately.** MLflow was the obvious candidate for registry + experiment tracking and was refused (ADR 0014 argues it in full): the registry's job is state + audit with the gate enforced in code, the experiment dialects are already covered by the local harness, LangSmith and Braintrust, and the interesting MLOps machinery was never the registry — it is the gate and the canary. What production changes is the registry's storage (a table), not its shape.

**Streaming, completed.** Gateway streaming (SSE; usage from the stream's final usage chunk; ledgered once at completion; never cached) already existed — the console now honours the other half of the contract and falls back to the plain chat endpoint when streaming itself is unavailable (no ReadableStream, a buffering proxy, a dropped connection), rendering HTTP errors instead of retrying them, since a guardrail block fails identically on both endpoints.

### Tenant isolation: structural first, then enforced (ADR 0015)

Every store in AgentGate was always *structurally* per-tenant — and an audit of every endpoint, store and export path found that structure sound: a vector store per tenant (own in-memory instance / Qdrant collection / Pinecone namespace / Elasticsearch index / Vertex restricts), prompt records keyed by `(tenant, name)`, the tenant inside every response-cache key (a cache hit can never cross tenants — proven by test), a rate-limit bucket per tenant, survey records per tenant, a fine-tuning registry that raises on cross-tenant access, LangSmith projects per tenant. What was missing was *identity*: the tenant on a request was asserted, and the only credential in the system was one global admin key. Anyone who could reach the API could name any tenant and be served its prompts, its knowledge base and its agent — and the agent-resume endpoint took no tenant at all, so anyone who learned a `thread_id` could approve another tenant's human handoff.

The fix is a small credential layer, `app/tenancy.py`, framework-free like the rest of the core:

- **Principals.** A request resolves to **admin** (the existing `AGENTGATE_API_KEY` — global operator, unchanged), **tenant** (a per-tenant key from `AGENTGATE_TENANT_KEYS=acme=<key>,globex=<key>`, resolved through the secrets seam, constant-time compared, never logged), or **anonymous**. One policy function decides; every endpoint that names a tenant — body, path or query — passes it through that function before touching a store.
- **Non-disclosure denials.** A tenant principal naming another tenant gets **404** — the same response as "does not exist" — on every surface, so the API cannot be used to probe which tenants, prompts, models or threads exist. Anonymous callers get 401 while enforcement is active.
- **Threads belong to tenants.** The LangGraph runner records which tenant owns each thread (read from the checkpointed state, so it survives restarts) and refuses cross-tenant resumes and thread-id squatting in the runtime itself, not just the API.
- **Aggregates are tenant data.** `/gateway/stats`, the prompt list and the unfiltered canary list are filtered to the caller's own tenant while enforcement is active; the admin keeps the operator view. The dataset builder refuses mixed-tenant records in its core, not just at the endpoint. An MCP server can be bound to one tenant with `AGENTGATE_MCP_TENANT`.
- **Admin surfaces stay admin.** Writes, promotion, canary writes, speech and the survey summary are operator endpoints behind the admin key — global by definition, audited as before. Eval exports run over the golden set (the platform's own test data) as explicit operator commands; they carry no tenant production data.

**Honest limits.** Enforcement activates when tenant keys are configured; with none set, the platform keeps its documented demo posture — tenant is a routing label, reads and chat are open — and startup logs which posture the process is in. So: *tenant isolation is a security boundary only once tenant keys are configured.* A tenant's key *is* that tenant (no user accounts, no scopes within a tenant, no rotation machinery — SECURITY.md lists the production versions). Tenant principals are read/act credentials: writes remain admin-key operations, and the demo console sends no credentials, so it belongs to demo-mode deployments.

### Budgets, erasure, durability: closing the top three gaps (ADR 0016–0018)

The design doc's gap register (§12) named its three highest-severity holes; this chapter closes them.

**Budget caps (G-1).** The rate limiter was a speed limit with no spending limit: a malfunctioning or abusive tenant could spend without bound, every dollar visible in the ledger and nothing stopping it. Now `AGENTGATE_TENANT_BUDGETS=acme=25.00` (secrets seam, like the keys) gives a tenant a USD ceiling. The enforcer is fed by the ledger itself — the spend it enforces against is the spend `/gateway/stats` reports — and checks *pre-flight*: at the cap, the call is refused before any provider is called (API: **HTTP 402**, distinct from the 429 rate limit, because retrying a spent budget changes nothing). A call that starts under the cap always completes, ledgered at actuals; crossing 80% fires a warning event and metric so a human can raise the cap deliberately. Cache hits cost $0 and are **never blocked** — an exhausted tenant keeps answers already paid for; it just cannot buy new ones. The considered alternative, silently downgrade-routing a capped tenant to a cheaper model, was rejected in ADR 0016: changing what a tenant's customers get is a human decision, and the loud refusal forces it.

**Tenant erasure (G-3).** Privacy law and enterprise contracts both ask "delete everything about customer X"; the platform's only delete was one KB article. `POST /admin/tenants/{tenant}/erase` — behind the fail-closed promotion gate, with a CLI twin (`python -m app.erasure --tenant X --actor Y`) — now walks every store seam: vector store + KB registry, Prompt Library, surveys (memory *and* sink), agent threads/checkpoints, response cache (which gained a tenant-attribution index to make its hash keys erasable), canary config, the fine-tuning registry, and dataset files. Each store reports its own result; a failure anywhere makes the operation `partial`, in the response and in the audit record — never a dressed-up success. **The ledger is the documented exception:** it is the financial record, so its entries are retained and *anonymized* (tenant attribution replaced with the shared tombstone `erased`; amounts stay, belonging to no identifiable tenant) — ADR 0017 states the policy and its reasoning in the open. The audit log (`ERASURE_AUDIT_PATH`) records counts and statuses only: no content, no model ids — proof of the operation that doesn't preserve what it removed. Tenant keys, routes and budgets are operator configuration, not tenant data, and stay; a tenant principal cannot invoke erasure at all.

**Survey durability (G-4).** Survey records — the CSAT data the fine-tuning flywheel curates — lived only in memory; a restart silently deleted them. They now get the ledger's sink treatment: `SURVEY_JSONL_PATH` mirrors every record to a JSONL file and the service reloads at boot, tenant-scoped, summaries continuous across restarts. Sink failures are counted (`sink_errors`), never raised into a submission — except inside erasure, where a failed sink rewrite propagates into the report, because claiming a durable copy was purged when it wasn't is a compliance falsehood. ADR 0018 also records, honestly, what did *not* get a sink and why (the KB article registry is an index whose content lives in the vector store; mirroring the index alone would be a misleading half-fix).

### Kafka event streaming: the stream becomes a workflow (ADR 0019)

The event seam always had two publishers — Null (default) and GCP Pub/Sub — and one honest weakness, gap G-12 in the design doc: fire-and-forget delivery, no replay, and no consumer doing anything with the events. This chapter adds the Kafka shape of the same seam and closes G-12 for it.

**Kafka behind the same seam.** `EVENT_PUBLISHER=kafka` (or just `KAFKA_BOOTSTRAP_SERVERS`) selects `KafkaOutboxPublisher`; the wire envelope is byte-for-byte the Pub/Sub one, with the tenant carried as the **message key and a header** — Kafka's partitioner then keeps each tenant's events ordered on one partition. The client is `kafka-python` (pure Python, no native build; confluent-kafka is the recorded revisit-at-scale option), lazily imported from `requirements-optional.txt` only. **Pub/Sub stays the GCP default** — serverless, scale-to-zero, already Terraform'd; Kafka is for the deployments Pub/Sub doesn't reach: multi-cloud, on-prem, and platform teams whose standard is Kafka and who want replay and stream processing on the same log.

**The outbox changes the delivery contract, not the chat path.** In Kafka mode, `publish()` is a durable SQLite outbox write that returns immediately — a dead broker can neither fail nor stall a completed chat — and a relay delivers at-least-once with bounded retries, dead-lettering to `agentgate.events.dead-letter` on exhaustion (a failed DLQ write leaves the row pending; the only durable copy is never marked dead on a failed copy). Delivery semantics are stated per mode in ADR 0019: none for Null, fire-and-forget for Pub/Sub (the ledger is the record), at-least-once for Kafka — which makes consumer idempotency a contract, discharged on `event_id` (conversation events derive theirs from the trace id, the join key with the ledger).

**The consumer has real jobs.** `python -m app.event_workflow` (compose service `event-consumer`) consumes both topics with manual offset commits and does three things: folds events into **live per-tenant aggregates** (resolutions, tokens, cost, CSAT) published as a snapshot that `/gateway/stats` surfaces as `event_consumer`, tenant-filtered like every other rollup; **triggers post-resolution surveys off the events** in `event` trigger mode — alongside the direct path, which stays the default because it rides the response the customer is already looking at; and appends conversation events to a **tenant-tagged fine-tuning intake** the dataset builder consumes — provenance only, because the event payload deliberately carries no customer text (training text belongs in the resolution record store, not on a general-purpose bus), and the builder's per-tenant purity refusal applies unchanged. Duplicate deliveries — across restarts included — are proven by tests to move aggregates, triggers and intake exactly once, and are counted in metrics (`agentgate_event_consumer_*`: processed, duplicates, lag, DLQ) with three new panels on the platform-health dashboard.

**Try it:** `docker compose --profile kafka up -d` brings up single-node Apache Kafka in KRaft mode (no Zookeeper, 127.0.0.1-bound), creates the topics, and starts the consumer; start the API with `EVENT_PUBLISHER=kafka KAFKA_BOOTSTRAP_SERVERS=localhost:9092` and watch `/gateway/stats`. Demo-grade by label (one broker, RF 1, no auth) — and, in this repo's sandbox, **statically validated and fake-transport tested only**: there is no Docker here, so the broker run itself is the reader's, stated plainly rather than implied.

### Transcript email: the records artifact of a resolution (ADR 0020)

The survey loop asks the customer how it went; this chapter gives them the artifact their own compliance team asks for. When a conversation **resolves** — the same rule as surveys, from the same imported status vocabulary, so the two can never drift — and the resolving request carries the customer's address (`customer_email` on `POST /agents/run`, supplied or confirmed by the customer in the conversation), the platform emails them the transcript: brand, date, conversation reference, resolution summary, and the messages in order, as plain text + simple HTML.

**The PII posture is the feature.** Content passes the guardrail screen before it is rendered or staged — the emailed copy is the *screened* copy (SSNs arrive as `[REDACTED-SSN]`), a blocking rule means no email at all with the rule id recorded, and system messages are filtered out before screening (operator IP never appears in a customer artifact). The address itself is barely stored: the durable send record — the audit trail — holds only a **SHA-256 hash** and a **redacted form** (`j***@example.com`); the raw address appears in no record, log line, metric label, or API response. The one place it exists is a staged delivery in event mode, deleted the moment it discharges.

**Delivery, two modes, one rule.** `TRANSCRIPT_TRIGGER_MODE` mirrors the survey's: `direct` (default) sends in-process at resolution time; `event` stages the delivery and lets the Kafka workflow consumer discharge it off `conversation.completed` — the event is the release signal, never the data carrier (ADR 0019 keeps customer text off the bus; an address is more sensitive than text). Idempotency is per (tenant, conversation) and structural: terminal state is rebuilt from the durable send records at startup, discharge deletes the staged job, and provider retries are bounded (`TRANSCRIPT_MAX_ATTEMPTS`, default 3) — duplicate resolutions, redelivered events, and restarts are all proven by tests to send exactly once. Providers sit behind the speech-style seam: a log sender by default (the demo sends nothing real) and **stdlib SMTP** as the first real provider — chosen because it adds no dependency at all and works with any relay the operator already runs; a metered ESP is a later class behind the same seam. Every send is ledgered through the gateway's own record seam at the price table's honest figure — **$0.00**, because the operator's relay carries no per-message fee — and budget caps deliberately do **not** gate sends (ADR 0020 §8: a transcript is the record of spend already incurred, not a new purchase). Per-tenant config (`AGENTGATE_TENANT_TRANSCRIPTS`: from-name, from-address, reply-to, subject) is fail-closed — a typo disables rather than enables — and erasure (ADR 0017) purges send records and staged jobs with everything else.

**Try it:** set `AGENTGATE_TENANT_TRANSCRIPTS='{"default":{"from_address":"support@example.com","from_name":"Support"}}'`, run a resolving agent task with `customer_email` in the body, and read the outcome in the response's `transcript_email` field and the send in the log (redacted recipient). Point `EMAIL_SMTP_HOST` at a real relay to send for real.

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
| `EVENT_PUBLISHER=kafka` (+ `KAFKA_BOOTSTRAP_SERVERS`) | Kafka event mode: durable outbox + at-least-once relay + DLQ; consumer workflow aggregates/triggers/intake (ADR 0019) | `kafka-python` |
| `GUARDRAILS_PII=presidio` | Presidio PII engine in the guardrail screen (blocks as `PII_PRESIDIO.*`; loud fallback to rules when unavailable) | `presidio-analyzer` + spaCy model |
| `OLLAMA_HOST` | `offline-local` tenant on a local Ollama server | a running Ollama |

The platform also ships an **MCP server** (`mcp/`): `gateway_chat`, `rag_query`, `kb_add_article` and `kb_list_articles` for Claude Code / Claude Desktop and other MCP clients, calling the same service layer as the HTTP API — guardrails included. Two transports, two trust models: stdio (a local process the host spawns) and streamable HTTP behind a bearer token that **refuses to start unauthenticated**, so it can be added as a remote MCP server / custom connector (ADR 0009). Its SDK is likewise an optional extra; see [`mcp/README.md`](mcp/README.md).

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
  events.py        event publisher seam: NullPublisher default, Pub/Sub
                   when PUBSUB_TOPIC is set, Kafka with a transactional
                   outbox (at-least-once + DLQ) in Kafka mode (ADR 0019)
  event_workflow.py the Kafka consumer workflow: per-tenant aggregates
                   (surfaced in /gateway/stats), event-driven survey
                   triggers, fine-tuning dataset intake — idempotent
                   on event id (ADR 0019)
  finetuning/      the fine-tuning pipeline (ADR 0010): dataset curation,
                   LoRA/QLoRA training job, eval gate, tenant-scoped model
                   registry, gateway serving of promoted adapters
  speech/          server-side STT/TTS (ADR 0011): Groq Whisper /
                   OpenAI-compatible STT, ElevenLabs / OpenAI-compatible
                   TTS — guardrail-screened, ledgered, auth-gated
  surveys.py       the post-resolution survey loop (ADR 0011): resolved-
                   only offers, gateway sentiment, tenant-scoped records,
                   survey.completed events, gated summary
  metrics.py       the dependency-free Prometheus registry (ADR 0012):
                   gateway/RAG/agent/speech/survey/eval instrumentation,
                   rendered at GET /metrics
  otel.py          env-gated OpenTelemetry tracing (ADR 0012): OTLP
                   exporter + FastAPI instrumentation, fails soft
  (observability.py also carries the LangSmith seam, ADR 0013:
   per-tenant tracers via langchain_config; evals/langsmith_export.py
   is the hosted-dataset export — the local harness stays the gate)
  gateway/         providers (mock/Gemini/Anthropic/xAI + LiteLLM routes:
                   Groq, Ollama, Vertex, Fireworks, Nebius, Together,
                   any OpenAI-compatible endpoint; the selfhosted vLLM
                   route when VLLM_BASE_URL is set (ADR 0014); + the
                   finetuned serving route when a model is promoted),
                   router, canary.py (deterministic-bucket canary
                   rollouts for promoted models, ADR 0014),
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
mcp/               MCP server (handlers + stdio and authenticated HTTP wiring) — optional extra
infra/             Terraform for the GCP demo deployment (ADR 0007)
data/sample_docs/  nine fictional NimbusDesk support articles for the demo/evals (refunds, pricing, security/SSO, retention, SLA, API limits/webhooks, mobile troubleshooting, account access, incident comms)
tests/             pytest suite (see Testing above for the count)
demo.py / demo.sh  end-to-end offline demo against the real server
Dockerfile, docker-compose.yml (app + Qdrant, optional Langfuse,
                   OpenBao, observability and vLLM profiles),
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
