# Changelog

All notable changes to AgentGate are documented here. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Output guardrails and per-tenant policy packs (ADR 0022)** — every
  completion the gateway returns (chat, streams, RAG, agents, cache
  hits) is screened under the tenant's policy pack: output PII
  (SSN, card, and optionally email/phone) is redacted or blocked,
  verbatim system-prompt echoes (`output.system_prompt_leak`) and
  tenant denylist terms (`output.denied_term`) block with a fixed
  refusal. Streams pass through a 64-char holdback window so only
  screened text is sent; a block is a terminal
  `guardrail_output_blocked` event. Packs (`standard`, `strict`,
  `lenient`, plus custom JSON packs) are assigned with
  `AGENTGATE_TENANT_POLICIES` and also drive the input screen's PII
  actions and budget; the prompt-injection rules block in every
  pack. `/gateway/chat` adds a `guardrail_output` field and
  `/gateway/stats` a tenant-filtered `guardrails.output` section.

## [1.6.0] - 2026-11-29

### Added

- **Transcript email (ADR 0020)** — the resolution loop's records
  artifact: when a conversation resolves and the resolving request
  carries the customer's address (`customer_email` on
  `POST /agents/run`), the platform emails the customer their
  transcript (brand, date, conversation reference, resolution
  summary, messages in order; plain text + simple HTML). The rule
  is the surveys' resolved-only rule with the status vocabulary
  imported from `app/surveys.py`, so the two features cannot drift.
  Content is guardrail-screened before it leaves — the emailed
  copy is the screened copy, a blocking rule means no email with
  the rule id recorded, and system messages are filtered before
  screening. Send records (the audit trail) store only a SHA-256
  hash and a redacted form of the customer's address; the raw
  address appears in no record, log, metric label, or response.
- **Trigger modes for transcripts**, mirroring surveys:
  `TRANSCRIPT_TRIGGER_MODE=direct` (default — in-process at
  resolution time) or `event` — the API stages the delivery and
  the event-workflow consumer discharges it off
  `conversation.completed` (the event is the release signal; the
  staged store carries the content, keeping customer text and
  addresses off the bus). Idempotency is per (tenant,
  conversation): terminal state rebuilt from durable send records
  at startup, discharge deletes the staged job, provider retries
  bounded by `TRANSCRIPT_MAX_ATTEMPTS` (default 3) — duplicates,
  redeliveries, and restarts proven by tests to send exactly once.
  The consumer's per-tenant aggregates gain `transcripts_sent`.
- **Email provider seam** (`app/transcripts.py`): a log sender by
  default (demo and tests send nothing real) and **stdlib SMTP**
  as the first real provider — no new dependency in either
  requirements file — selected by `EMAIL_PROVIDER` /
  `EMAIL_SMTP_HOST` in the platform's usual conventions. Every
  send is ledgered through the gateway's record seam at
  `EMAIL_PRICES_PER_MESSAGE` ($0.00 for both shipped routes: the
  operator's relay carries no per-message fee; a metered ESP
  joins the table when its provider class lands). Budget caps do
  not gate sends (ADR 0020 §8). New metric:
  `agentgate_transcript_emails_total` (tenant, status).
- **Per-tenant transcript configuration**
  (`AGENTGATE_TENANT_TRANSCRIPTS`, JSON through the env/secrets
  seam: enabled, from-name, from-address, reply-to, subject
  template; global `TRANSCRIPT_FROM_*` fallbacks), fail-closed —
  malformed or incomplete config disables the channel for that
  tenant. Configured tenants are named in the boot log.
- **Erasure coverage**: the ADR 0017 walk gains a `transcripts`
  section — send records and staged jobs (the platform's one raw-
  address store) are purged in memory and in the durable sinks;
  the other tenant's records are untouched.

## [1.5.0] - 2026-11-29

### Added

- **Kafka event streaming (ADR 0019, gap G-12 fixed for Kafka
  mode)** — the event seam gains a third mode beside Null and
  Pub/Sub. `EVENT_PUBLISHER=kafka` (or `KAFKA_BOOTSTRAP_SERVERS`)
  selects `KafkaOutboxPublisher`: `publish()` becomes a durable
  SQLite **transactional outbox** write (stable event id — the
  trace id for conversation events — in the same completion step
  as the ledger entry), relayed **at-least-once** by a background
  relay with broker acks, bounded retries
  (`KAFKA_OUTBOX_MAX_RETRIES`, default 3) and a dead-letter topic
  (`agentgate.events.dead-letter`) on exhaustion; a failed DLQ
  write leaves the row pending rather than marking the only
  durable copy dead. The wire envelope matches Pub/Sub's; the
  tenant is the message **key and header**, so partitioning and
  ordering are per-tenant. Client: `kafka-python` (pure Python,
  lazily imported, `requirements-optional.txt` only; core
  requirements untouched). Pub/Sub remains the GCP default.
- **Event workflow consumer (`app/event_workflow.py`)** — its own
  process (`python -m app.event_workflow`), manual offset commits,
  three real jobs: live **per-tenant aggregates** (resolutions,
  tokens, cost, cache hits, surveys, CSAT) published as a snapshot
  that `/gateway/stats` surfaces as `event_consumer`
  (tenant-filtered under ADR 0015); **event-driven survey
  triggers** in `SURVEY_TRIGGER_MODE=event` (the direct path
  remains the default — the trigger mode is a deployment policy);
  and a **tenant-tagged fine-tuning dataset intake**
  (`records_from_intake` in the dataset builder — provenance
  rows; the event payload deliberately carries no customer text,
  and the builder's tenant-purity refusal applies unchanged).
  The consumer is **idempotent on event id** — aggregates,
  triggers and intake each absorb redeliveries exactly once,
  including across restarts, proven by tests.
- **Compose profile `kafka`** — single-node Apache Kafka 3.9 in
  KRaft mode (no Zookeeper), 127.0.0.1-bound, a one-shot
  topic-creation service (`conversation.completed`,
  `survey.completed`, the DLQ), and the `event-consumer` service.
  Statically validated in this repo's sandbox (no Docker there);
  the live broker run is a documented reader step.
- **Event metrics + dashboard panels** — `agentgate_event_consumer_processed_total`,
  `agentgate_event_consumer_duplicates_total`,
  `agentgate_event_consumer_lag`, `agentgate_event_consumer_dlq_total`
  join the metrics registry; the platform-health Grafana dashboard
  gains consumer-lag, processed-vs-duplicate and dead-letter
  panels (the dashboard tests prove every referenced metric is
  emitted).

### Notes

- Suite 346 → 372 (26 new tests in `tests/test_kafka_events.py`:
  fake-transport publisher, outbox relay/DLQ, ledger+outbox
  seam atomicity, consumer idempotency, stats surfacing). Eval
  gate unchanged: faithfulness 0.940, relevance 0.938, context
  precision 0.552, judge 0.869.

## [1.4.0] - 2026-11-29

### Added

- **Per-tenant budget caps (ADR 0016, gap G-1)** — the rate
  limiter throttled how fast a tenant could spend; nothing bounded
  how much. New `app/gateway/budget.py`: `AGENTGATE_TENANT_BUDGETS`
  (secrets seam) configures per-tenant USD ceilings; the enforcer
  is fed by the cost ledger itself (`Gateway._record`) and checks
  pre-flight in `chat`/`chat_stream` — at the cap the call is
  refused before any provider spend (API: **HTTP 402**, distinct
  from 429), a call that starts under the cap always completes, an
  80% crossing emits a one-time warning event + metrics, and cache
  hits (cost $0) are never blocked. Silent downgrade-routing was
  considered and rejected in the ADR. `/gateway/stats` gains a
  `budgets` section, tenant-filtered under ADR 0015.
- **Tenant erasure (ADR 0017, gap G-3)** — one admin operation
  (`POST /admin/tenants/{tenant}/erase`, behind the fail-closed
  promotion gate; CLI `python -m app.erasure`) purges a tenant
  from every store: vector store + KB registry, Prompt Library,
  surveys (memory and sink), agent threads/checkpoints, response
  cache, canary config, fine-tuning registry, dataset artifacts.
  Per-store results are reported — a partial erasure is `partial`,
  never a dressed-up success — and a counts-only audit record (no
  tenant content, no model ids) is appended to the erasure audit
  log (`ERASURE_AUDIT_PATH`). **The ledger is retained and
  anonymized** (tenant attribution replaced with the shared
  tombstone `erased`): it is the financial record, and the policy
  is stated in the ADR, the README and every erasure report.
  Supporting changes: `purge_tenant` on the prompt library, model
  registry, survey service and agent runner, and a
  tenant-attribution index on the response cache (its keys are
  content hashes; the index is what makes them erasable).
- **Survey durability (ADR 0018, gap G-4)** — survey records were
  the one irreplaceable dataset with no durable copy: a restart
  silently deleted the CSAT data the fine-tuning flywheel runs
  on. They now get the ledger's sink treatment: `SURVEY_JSONL_PATH`
  selects a `JsonlSurveySink`; the service mirrors every record
  and reloads at boot, tenant-scoped. Sink failures are counted
  (`sink_errors`), never raised into a submission — except in
  erasure's sink rewrite, where they propagate into the report.
  ADR 0018 records what deliberately did not get a sink (the KB
  article registry, an index whose content lives in the vector
  store) and why.

### Tests

- 324 → 346: 11 budget tests (pre-flight rejection, free cache
  hit at an exhausted cap, warning/cap events, the 402 shape,
  tenant-filtered stats), 5 erasure tests (two-tenant seed, the
  survivor byte-identical, no retrievable residue, partial-failure
  reporting, the fail-closed gate incl. tenant principals), 6
  survey-durability tests (sink roundtrip, restart rebuild,
  counted-never-raised failures, purge-rewrite). Eval gate
  unchanged: 0.940 / 0.938 / 0.552 / 0.869.

## [1.3.0] - 2026-11-29

### Added

- **Tenant boundaries: structural isolation gets a credential layer
  (ADR 0015)** — a full audit of every endpoint, data store and
  export path found the structural layer sound (per-tenant vector
  stores, `(tenant, name)` prompt keys, tenant in every cache key,
  a registry that raises on cross-tenant access) and the identity
  layer absent: the tenant on a request was asserted, and the only
  credential was one global admin key. New `app/tenancy.py` resolves
  each request to a principal — **admin** (`AGENTGATE_API_KEY`,
  unchanged), **tenant** (a per-tenant key from the new
  `AGENTGATE_TENANT_KEYS`, secrets seam, constant-time compared),
  or **anonymous** — and one policy function enforces the binding
  on every tenant-scoped endpoint. A tenant principal naming
  another tenant gets **404** (non-disclosure: existence is tenant
  data); anonymous callers get 401 while enforcement is active.
  Cross-tenant aggregates (`/gateway/stats`, the prompt list, the
  unfiltered canary list) are filtered to the caller's own rows.
  Agent **threads now belong to tenants**: the LangGraph runner
  enforces ownership on resume (previously the endpoint took no
  tenant at all — any holder of a thread id could deliver the
  human decision) and refuses thread-id squatting on run, reading
  ownership from the checkpointed state so it survives restarts.
  The fine-tuning dataset builder refuses mixed-tenant records in
  its core (`build_dataset(..., tenant=...)`), not just at the API
  endpoint. MCP servers can be bound to one tenant with
  `AGENTGATE_MCP_TENANT`. Enforcement activates when tenant keys
  are configured; with none set, the documented demo posture is
  unchanged (tenant = routing label) and startup logs which
  posture the process is in. 19 adversarial cross-tenant tests
  (suite 305 → 324); eval gate unchanged.

## [1.2.0] - 2026-11-29

### Added

- **Inference & MLOps: self-hosted vLLM serving + canary rollouts
  (ADR 0014)** — the platform now serves its own models and lets a
  promoted model earn its traffic. **Self-hosted route:** a compose
  `vllm` profile runs vLLM's OpenAI-compatible server with the
  fine-tuning pipeline's base model (Qwen2.5-3B-Instruct, GPU
  reserved; CPU is smoke-test-only); `VLLM_BASE_URL` lights up a
  dedicated `SelfHostedProvider` and a `self-hosted` tenant route —
  a provider, not a LiteLLM string, because the endpoint has its own
  operational shape. The serving seam now falls back to
  `VLLM_BASE_URL` when `FINETUNED_MODEL_BASE_URL` is unset (one
  process serves base + LoRA adapters; an explicit endpoint still
  wins). Ledger pricing for the route is a **modelled estimate**
  (~$0.05/1M from a ~$0.50/hr GPU at ~3,000 tok/s blended; derivation
  and exclusions stated in `app/gateway/models.py`) — labelled,
  never presented as measured. **Canary rollouts**
  (`app/gateway/canary.py`): promotion installs a canary config at
  `FINETUNED_CANARY_PERCENT` (default 100) instead of rewriting the
  tenant's route; conversations split by deterministic hash
  bucketing (the prompt-experiment construction — stable per
  conversation, reproducible, no test flakiness); the incumbent
  chain stays as fallback; canary traffic bypasses the response
  cache so the comparison stays honest; every attempt emits
  `agentgate_canary_requests_total{arm, outcome}` (arm = the arm
  that actually served), feeding a new Gateway & Cost dashboard
  panel and a `CanaryErrorRateHigh` alert. Rollback is a config
  flip: `POST /finetuning/models/{id}/canary` with percent 0,
  effective on the next request. Canary writes sit behind the
  fail-closed promotion key (`require_promotion_key`); reads are
  open (`GET /finetuning/canary`); `DELETE …/canary` clears a
  config. **Console:** chat now falls back to the plain endpoint
  when streaming itself is unavailable (HTTP errors are rendered,
  not retried). MLflow was considered for the registry and refused
  — the ADR records why the registry stays a deliberately boring
  JSON audit trail and the gate + canary are the machinery that
  matters. Also repaired: `scripts/seed-vault.sh` had a corrupted
  tail (lost line-continuations and a swallowed `fi`); the seed
  block is whole again and gains the `VLLM_API_KEY` placeholder.
  16 tests; live vLLM serving is fake-transport tested only and
  remains a runbook step, stated plainly in the ADR.

- **Open-weight inference providers: Fireworks, Nebius, Together** —
  three more routes through the existing LiteLLM transport (no second
  transport, no new provider classes): the same Llama 3.3 70B-class
  model on three competing inference clouds, with published per-1M
  prices in the one estimates table (Nebius $0.13/$0.40, Together
  $0.88/$0.88, Fireworks $0.90/$0.90; sources cited in
  `app/gateway/models.py`). Each key (`FIREWORKS_API_KEY`,
  `NEBIUS_API_KEY`, `TOGETHER_API_KEY` — the names LiteLLM reads)
  alone activates the transport; defaults carry env overrides like
  every other model. New **`open-market` tenant**: whichever subset is
  keyed, ordered purely by price, fallback walking the market; and
  Nebius joins the `acme` cost ladder as its cheapest paid rung,
  directly above free Groq. Keys resolve through the secrets seam
  (env or the OpenBao document) like every other credential.

- **API-key auth for mutating endpoints** — `AGENTGATE_API_KEY`
  (secrets seam) now gates every state-mutating endpoint — prompt
  create/activate/rollback/experiment, KB article add/delete, RAG
  ingest — behind a constant-time bearer check (`hmac.compare_digest`,
  401 + a structured failure event naming the category, never the
  value). Read-only GETs and the conversational demo endpoints stay
  open by design (stated plainly in SECURITY.md); with no key
  configured the demo runs open and startup logs an
  `api_auth_not_configured` warning saying so. Fine-tuned model
  promotion uses a stricter gate that **fails closed**: refused
  outright while no key is configured.

- **Fine-tuning pipeline (ADR 0010)** — `app/finetuning/`, the
  platform layer around fine-tuning: a dataset builder (resolution
  records → guardrail-screened, PII-redacted, deduped instruction
  JSONL; deterministic split; SHA-256 manifest), a config-driven
  LoRA/QLoRA training job (PEFT/TRL as an optional extra;
  `--dry-run` validates and reports `"trained": false`, and the real
  path refuses to run without the stack and a CUDA GPU rather than
  faking results), an eval gate (base vs adapter on the golden set
  through the eval harness; >0.02 absolute regression in
  faithfulness or relevance blocks promotion), a tenant-scoped JSON
  model registry (dataset hash, eval scores, status,
  `promoted_by`/`promoted_at` audit — the gate is enforced in
  `promote()` itself), and serving (a promoted adapter becomes a
  gateway route via `FINETUNED_MODEL_BASE_URL`, priced at a labelled
  $0.05/1M estimate). API: open `GET /finetuning/models`; admin-key
  `POST /finetuning/models`, `…/retire`, `POST /finetuning/datasets`;
  fail-closed `POST /finetuning/models/{id}/promote`. Cross-tenant
  access returns 404. 25 tests.

- **Demo corpus realism** — the NimbusDesk knowledge base grows from
  5 to 9 support articles (API rate limits/webhooks, mobile
  troubleshooting, account access, incident communications) and the
  golden set from 12 to 16 cases. Re-measured scorecard:
  faithfulness 0.940, answer relevance 0.938, context precision
  0.552, judge 0.869 — CI gate PASS, thresholds unchanged.

- **Speech service + survey loop (ADR 0011)** — voice becomes a
  governed platform channel: `app/speech/` serves STT (Groq Whisper
  first, OpenAI-compatible alternate) and TTS (ElevenLabs first,
  OpenAI-compatible alternate) behind the API-key auth model, with
  guardrail-screened transcripts and a cost-ledger entry per call
  (STT per audio minute, TTS per 1K characters, published prices in
  the speech tables). The console prefers the platform endpoints
  when configured and keeps the browser Web Speech/speechSynthesis
  path as the documented fallback. `app/surveys.py` adds the
  post-resolution loop: offers only on resolved conversations
  (never escalated/handoff), CSAT + resolved-confirmation + one
  open question, gateway sentiment scoring, PII-scrubbed
  tenant-scoped records, `survey.completed` events, and an
  admin-key-gated summary — the signal source the fine-tuning
  dataset builder curates. 17 tests.

- **Observability: Grafana LGTM stack (ADR 0012)** — the app gains a
  dependency-free Prometheus registry (`app/metrics.py`: gateway
  requests/latency/tokens/cost by route+tenant, fallbacks, provider
  failures, RAG + vector-search latency, agent runs, speech,
  surveys, eval-score gauges) rendered at `GET /metrics`, plus
  env-gated OpenTelemetry tracing (`app/otel.py`, optional extras,
  fails soft). `infra/observability/` carries the profile-gated
  compose stack — Grafana Alloy (collector), Prometheus,
  Alertmanager → Slack (webhook via the secrets seam), Loki (the
  Kibana role), Tempo, Grafana with three provisioned dashboards —
  and alert rules (eval faithfulness regression, error rate, p95,
  provider failure spike, cost-per-request doubling, CSAT drop)
  that tests prove reference only emitted metrics. 14 tests.

- **LangChain ecosystem depth (ADR 0013)** — LangSmith joins as the
  hosted LLM observatory: per-tenant tracing projects
  (`agentgate-<tenant>`) on RAG chains and LangGraph runs through
  the existing `langchain_config` seam (Langfuse may ride the same
  run), plus `python -m app.evals.langsmith_export` exporting the
  golden set as a LangSmith dataset and an experiment scored by the
  harness's own metric functions. Hard rule, enforced by structure:
  the local harness remains the CI gate — LangSmith is env-gated,
  lazily imported, and never a runtime or CI dependency. LangGraph
  checkpointing becomes a selection (memory default; SQLite via
  `LANGGRAPH_CHECKPOINTER=sqlite`, failing soft), with
  `langgraph.json` + `app/agents/studio.py` exposing the real graph
  to LangGraph Studio. KB chunking prefers LangChain's
  `RecursiveCharacterTextSplitter` when installed, with the built-in
  splitter as the core-install fallback; retriever composition
  (multi-query/compression) is deliberately not adopted — the eval
  gate attributes the precision weakness to the hashing embedder,
  not to query formulation (ADR 0013). **Braintrust joins as the
  eval-experiment export** (`app/evals/braintrust_export.py`,
  `--export braintrust` on the eval runner): one experiment per run,
  per-case faithfulness/relevance/context-precision/judge, via plain
  REST over httpx — no SDK, no new dependency — explicit flag only,
  never automatic, never in CI; the export runs after the gate
  verdict and cannot change it. The eval story in three dialects:
  local gate (CI), LangSmith (LangChain ecosystem), Braintrust
  (eval-experiment tracking). 16 tests.
- **README: "Why AgentGate?"** — the naming/purpose section now sits
  near the top of the README and is mirrored in the design doc's
  introduction: gateway, quality gate, gatekeeper — and the real
  purpose stated in one paragraph.

- **Remote MCP server (ADR 0009)** — the MCP server gains a
  streamable HTTP transport (`mcp/http_server.py`): the same four
  tools, registered by the same code as the stdio server, served at
  `/mcp` with JSON responses so Claude Code / Claude Desktop can add
  AgentGate as a remote MCP server with a custom
  `Authorization: Bearer …` header. It **fails closed**: the process
  refuses to start unless `AGENTGATE_MCP_TOKEN` is set — no
  unauthenticated remote mode. The token resolves through the
  secrets seam (env, or the OpenBao document), is compared in
  constant time, and is never logged or echoed; auth failures log a
  structured event naming the failure category only. `/healthz`
  stays unauthenticated and returns liveness only. The same Docker
  image runs it via command override (`INSTALL_OPTIONAL=1` layers
  in the SDK); compose gains a profile-gated `agentgate-mcp`
  service. Documented plainly in `mcp/README.md`: Claude.ai's web
  custom connectors expect OAuth 2.0 and are **not** supported by
  the bearer gate — that is the recorded next step. Core
  requirements unchanged; the stdio server is untouched.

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
