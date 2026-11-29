# Changelog

All notable changes to AgentGate are documented here. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **OpenBao secrets vault (ADR 0008)** — a secrets-provider seam
  (`app/secrets/`): environment variables remain the default source;
  when `OPENBAO_ADDR` is set, the app authenticates to a self-hosted
  OpenBao vault (token for dev, AppRole for machines), reads one
  KV v2 document, and overlays it onto its config at startup, before
  the gateway is constructed — vault wins for keys it holds, env
  fills the gaps. An unreachable vault, a missing document or missing
  keys degrade to env values with structured warning events; startup
  never crashes on its vault, and secret values are never logged.
  Ships with a profile-gated dev-mode `openbao` compose service, a
  least-privilege read-only policy and a production-style server
  config in `infra/openbao/`, and an idempotent
  `scripts/seed-vault.sh` (KV v2 + policy + placeholder keys + file
  audit device). OpenBao is the Linux Foundation fork of HashiCorp
  Vault's last MPL-licensed release — same API, open-source licence.
  No new dependencies: the client wraps `httpx`, already a core
  requirement, so core requirements are unchanged again.

## [1.1.0] - 2026-11-29

### Added — cheap vector stores (ADR 0004 amendment, 2026-11-29)

- **Pinecone serverless store** behind the vector-store contract
  (tenant isolation via namespaces; citation metadata stored on the
  vectors and returned by the service), selected by
  `VECTOR_STORE=pinecone`. Free tier / per-request pricing — the
  hosted cheap option, no hourly endpoint.
- **Elasticsearch / OpenSearch store** behind the same contract
  (`dense_vector` kNN; tenant isolation via an index per tenant;
  raw [0, 1] cluster scores converted back to cosine in the store),
  selected by `VECTOR_STORE=elastic`. Self-hosted via Docker = $0.
- **Cheap-first selection order** in `app.state.selected_store_kind`:
  explicit `VECTOR_STORE` wins → Qdrant when `QDRANT_URL` is set →
  in-memory. **Vertex Vector Search is now explicit-only**
  (`VECTOR_STORE=vertex`); the Phase 3 inference from
  `VERTEX_INDEX_ENDPOINT` is removed, so leftover env cannot switch
  on an hourly-billing store.
- Both new clients are optional extras (`pinecone`,
  `elasticsearch` in `requirements-optional.txt`), lazily imported;
  core requirements unchanged. Fake-tested like the other stores.

### Added — Phase 3: cloud seams and a deployable pipeline

Every item below is env-gated and off by default; the platform's
offline behaviour is unchanged, and every new dependency lives in
`requirements-optional.txt`, never in core requirements (ADR 0007).

- **CI/CD**: GitHub Actions CI on Python 3.12 — pytest, the eval gate
  as a required step, and a production image build on every push to
  main and every PR. A manual-dispatch deploy workflow (Workload
  Identity Federation, `production` environment approval) ships to
  Cloud Run at demo sizing: min-instances 0, max-instances 2, 512Mi.
- **Production Dockerfile**: multi-stage, Python 3.12, non-root,
  healthcheck, `$PORT`-aware; the console (`web/`) is in the image.
  docker-compose gains an optional Langfuse profile.
- **Vertex AI route**: a `vertex` tenant routing
  `vertex_ai/gemini-3.8-flash` via LiteLLM when a GCP project is
  configured — the Gemini route as a config change, not a code change.
- **Vertex AI Vector Search store** behind the vector-store contract
  (tenant isolation via datapoint restricts), fake-tested; live use
  requires a manually deployed index endpoint (hourly billing —
  see `docs/deployment.md`).
- **Ledger sinks**: the cost ledger mirrors to a local JSONL file
  (`LEDGER_JSONL_PATH`) or, batched at 50 rows, to BigQuery
  (`BIGQUERY_DATASET`). Sink failures are counted, never fatal.
- **Pub/Sub events**: `conversation.completed` emitted per finished
  turn when `PUBSUB_TOPIC` is set; NullPublisher otherwise.
- **Presidio PII engine** (`GUARDRAILS_PII=presidio`): Presidio
  detections of SSNs / cards block as `PII_PRESIDIO.*` under the same
  400 contract; absent package or model falls back to the rules
  engine, logged and visible in stats.
- **MCP server** (`mcp/`): `gateway_chat`, `rag_query`,
  `kb_add_article`, `kb_list_articles` over stdio, calling the service
  layer in-process.
- **Ollama route**: an `offline-local` tenant routing
  `ollama/llama3.1` via LiteLLM when `OLLAMA_HOST` is set.
- **Terraform** (`infra/`): Artifact Registry, Cloud Run, BigQuery
  dataset + ledger table, Pub/Sub topic + subscription, Secret Manager
  containers, and a least-privilege runtime service account — plus the
  deployment design record in `docs/deployment.md`.

## [1.0.0] - 2026-11-29

First release: a multi-tenant GenAI bot platform that runs end-to-end
offline on a deterministic mock provider, and lights up real providers,
stores and tracing from env vars alone.

### Added — platform core

- **LLM gateway** with per-tenant route tables and fallback chains, and
  the full policy pipeline in front of every call: guardrail hand-off,
  rate limiting, response cache, circuit breakers, and a cost ledger
  recording provider, model, tokens and estimated price per tenant.
- **Mock provider** with extractive, retrieval-grounded answers, so the
  offline demo and the eval gate are meaningful without any API keys.
- **Prompt Library**: versioned templates with experiments and rollback,
  resolved by the gateway, the RAG chain and the agents.
- **Rule-based guardrails**: named block rules for prompt injection,
  system-prompt extraction, role override and oversized input; PII
  redaction (SSN, Luhn-validated card numbers) with rule ids in every
  response.
- **RAG** over an in-memory vector store: chunking, deterministic hashing
  embedder, grounded answers with service-appended citations, seeded from
  the fictional NimbusDesk policy docs in `data/sample_docs/`.
- **Hand-rolled agent runtime** with tools and a human-handoff path —
  kept as the reference implementation (see ADR 0003).
- **Eval harness as a CI gate**: golden set, faithfulness/relevance/
  context-precision scoring and an LLM-judge interface, thresholds in
  `app/evals/thresholds.json`; a red gate fails the build.
- **Web console** (no build step): streaming chat, RAG mode with sources,
  agent mode, per-reply provider/model/cost display.
- Scripted end-to-end demo (`demo.sh`), Dockerfile and docker-compose,
  GitHub Actions and GitLab CI running tests + eval gate.

### Added — resilience pack

- **Circuit breakers** per provider/model with open/half-open/close
  states, surfaced in `/gateway/stats`.
- **Per-tenant token-bucket rate limiting** (HTTP 429 with
  `Retry-After`).
- **Tenant-scoped response cache** with TTL; cache hits cost $0 in the
  ledger.
- **Streaming** chat endpoint (SSE) whose reassembled output matches the
  non-streamed path.
- **Trace ids and JSON-lines structured logging** across gateway, RAG
  and agent calls.

### Added — Phase 2: real bot platform

- **Native providers** for Anthropic (Claude Haiku 4.5), Google Gemini
  (3.8 Flash) and xAI (Grok 4), behind the same gateway contract.
- **LiteLLM transport** (`LiteLLMProvider`): any LiteLLM model string in
  any tenant route — transport only, never the router (ADR 0002).
- **Groq** via LiteLLM: free-tier open-weight models (gpt-oss family) as
  the first rung of the **cost ladder** — free open-weight → credit-backed
  Gemini → premium Claude/Grok → mock (ADR 0006).
- **Qdrant vector store** with per-tenant collections, alongside the
  in-memory store; Gemini embeddings when keyed (ADR 0004).
- **LangChain RAG chain** built on `GatewayChatModel`, a chat model that
  routes through the AgentGate gateway — framework traffic keeps routing,
  fallback and cost accounting.
- **LangGraph agent** (`StateGraph`) with a genuine `interrupt()` human
  handoff: pause, checkpoint under a `thread_id`, resume via
  `POST /agents/resume`.
- **Console**: voice in (Web Speech API) and voice out (speechSynthesis,
  or ElevenLabs with a browser-side key), a pipeline visualiser, and a
  **knowledge-base panel** — inject articles per tenant and get grounded,
  cited answers from them live.
- **Langfuse tracing**, env-gated: callback handler on LangChain/
  LangGraph runs plus spans around gateway calls; unset means untraced
  with zero errors.
- Project documentation: `CLAUDE.md`, `.claude/skills/` (add-a-provider,
  run-the-eval-gate), architecture decision records in `docs/adr/`,
  `CONTRIBUTING.md`, `SECURITY.md`, and a `Makefile` for the standard
  verbs.

[Unreleased]: https://github.com/aniketbochare/agentgate/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/aniketbochare/agentgate/releases/tag/v1.0.0
