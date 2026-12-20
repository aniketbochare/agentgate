# Security Policy

## Reporting a vulnerability

AgentGate is a demonstration platform maintained by one person. If you
find a security issue, please report it privately — open a vulnerability
report via GitHub's **Security → Report a vulnerability** on the
[agentgate repository](https://github.com/aniketbochare/agentgate), or
contact the maintainer through their GitHub profile
([@aniketbochare](https://github.com/aniketbochare)). Please don't open a
public issue for a sensitive report. Expect an acknowledgement within a
few days; there is no bug bounty.

## What is demo-grade here — read this before deploying anything

AgentGate is built to demonstrate GenAI platform architecture. Its
security model is real but deliberately small, and several controls
are teaching implementations. Concretely:

- **API auth: one admin key, honestly scoped.** When
  `AGENTGATE_API_KEY` is set (environment, or the OpenBao vault via
  the secrets seam), every state-mutating endpoint — prompt
  create/activate/rollback/experiment, knowledge-base article
  add/delete, RAG ingest, fine-tuning registry writes — requires
  `Authorization: Bearer <key>`, compared in constant time
  (`hmac.compare_digest`). Read-only GETs and the conversational
  endpoints (chat, RAG query, agent run/resume, prompt render) stay
  **open by design** in demo mode: they are the demo surface, and
  this file is where that choice is stated rather than implied.
  With no key configured, mutating endpoints run open too — the
  offline-demo default — and startup logs an
  `api_auth_not_configured` warning saying exactly that. **Do not
  expose an instance beyond a trusted network without setting the
  key.** The admin key is a single shared operator credential, not
  an authorization system; per-tenant credentials are the separate
  layer described next (ADR 0015), and there are no user accounts.
- **Promotion fails closed — and so does the canary (ADR 0014).**
  Promoting a fine-tuned model to a served route is the one
  privileged, hard-to-reverse action, and it is *not* part of the
  open demo mode: with no `AGENTGATE_API_KEY` configured, the
  promotion endpoint refuses outright, for local callers too. With a
  key, promotion still requires a recorded, passing eval gate — the
  registry enforces that in code, so there is no API path around it.
  Promotions record actor and timestamp in the registry's audit
  fields. Changing a promoted model's **canary percent** — how much
  of a tenant's live traffic it serves — sits behind the same
  fail-closed gate (`require_promotion_key`), because it is the same
  decision at a finer grain; every change logs a structured event
  with tenant, model, percent and actor. Canary reads stay open,
  like the model list: a percent is not a secret.
- **The self-hosted endpoint is trusted infrastructure (ADR 0014).**
  `VLLM_BASE_URL` is operator configuration, and the gateway treats
  the endpoint it names the way it treats any provider endpoint:
  whatever serves there is inside the trust boundary. vLLM commonly
  runs without auth on a private network — when it does, the
  provider sends vLLM's documented placeholder bearer ("EMPTY");
  when the server is started with `--api-key`, `VLLM_API_KEY`
  (secrets seam) is the credential. Do not point `VLLM_BASE_URL` at
  an endpoint you do not operate or trust, and do not expose a
  keyless vLLM server beyond the private network — anyone who can
  reach it can spend your GPU.
- **Tenant isolation is structural, and tested.** Vector stores are
  per-tenant (collection / namespace / index per tenant); fine-tuning
  datasets and registry entries are tenant-scoped, and the registry
  raises on any cross-tenant read, evaluation or promotion attempt
  (the API maps that to 404 rather than confirming another tenant's
  model exists). Tests prove both directions.
- **Tenant identity is a credential layer, on when configured
  (ADR 0015).** Structural isolation alone meant the tenant on a
  request was *asserted*: any caller could name any tenant and be
  served its prompts, knowledge base and agent. Setting
  `AGENTGATE_TENANT_KEYS` (`tenant=key` pairs, secrets seam,
  constant-time comparison) binds a credential to one tenant, and
  from then on every tenant-scoped endpoint enforces the binding:
  a tenant principal naming another tenant gets 404 (the
  non-disclosure response — existence is tenant data), anonymous
  callers get 401, cross-tenant aggregates (`/gateway/stats`, the
  prompt list, the canary list) are filtered to the caller's own
  rows, agent threads refuse cross-tenant resume and thread-id
  squatting in the runtime itself, and an MCP server can be bound
  to one tenant via `AGENTGATE_MCP_TENANT`. **With no tenant keys
  configured, none of this is active**: the demo posture above
  applies and the tenant is a routing label, not a security
  boundary — startup logs which posture the process is in. A
  tenant's key *is* that tenant: there are no scopes within a
  tenant and no rotation machinery, and writes (prompts, KB,
  registry) remain admin-key operations — tenant keys are
  read/act-as credentials, not self-service accounts.
- **Training data is screened before it can be learned.** The
  fine-tuning dataset builder runs every record through the guardrail
  screen: PII shapes are redacted into the dataset (the raw payload
  is never written), and injection-shaped "resolutions" are dropped
  as data-poisoning attempts. Dataset builds refuse mixed-tenant
  payloads (422) rather than filtering them silently. The serving
  endpoint's credential (`FINETUNED_API_KEY`), when one is needed,
  resolves through the same secrets seam as every other key.
- **Speech is a governed channel, not a browser side-channel
  (ADR 0011).** The transcribe/synthesize endpoints sit behind the
  admin key (they incur provider cost and write ledger entries);
  transcripts are guardrail-screened before use — PII redacted by
  the active engine, blocking-rule matches refused — and audio is
  processed in memory, never persisted by the service. Provider keys
  (`ELEVENLABS_API_KEY`, the alternate-endpoint keys) resolve through
  the secrets seam. The console's *browser* fallback path still lets
  a user paste an ElevenLabs key that never leaves their browser;
  that is the user's own key in their own browser, and the console
  says so.
- **Survey data is tenant-scoped and scrubbed.** Free-text answers
  pass the guardrail screen before storage; records are held per
  tenant; the aggregate summary is behind the admin key. With
  `SURVEY_JSONL_PATH` set, records are also mirrored to a JSONL
  sink and reloaded at boot (ADR 0018); sink failures are counted,
  never raised into a submission.
- **Transcript email is screened, and the customer's address is
  barely stored (ADR 0020).** A transcript is emailed only for a
  resolved conversation, only to an address the customer supplied
  on that conversation, and only after the content passes the
  guardrail screen — redactions are applied to the emailed copy,
  a blocking rule means no email (rule id recorded), and system
  messages are filtered out before screening. The durable send
  record holds only a SHA-256 hash and a redacted form
  (`j***@example.com`) of the address — never the raw address,
  which appears in no record, log line, metric label, or API
  response; in event trigger mode it exists only inside a staged
  delivery, deleted at discharge. Per-tenant enablement
  (`AGENTGATE_TENANT_TRANSCRIPTS`) is fail-closed: malformed or
  incomplete config disables the channel for that tenant rather
  than enabling it. Tenant erasure purges send records and staged
  jobs. The default sender sends nothing (log outbox); real
  delivery is stdlib SMTP through the operator's own relay.
- **Budget caps are a hard control when configured (ADR 0016).**
  `AGENTGATE_TENANT_BUDGETS` (secrets seam) gives a tenant a USD
  spend ceiling, enforced pre-flight from the ledger's own
  accounting: at the cap, chat is refused (HTTP 402) before any
  provider spend; an 80% crossing emits a warning event and
  metric. Cache hits are never blocked (they cost $0). Unconfigured
  tenants are uncapped, and with no budgets configured the control
  is off — the same opt-in posture as tenant keys.
- **Tenant erasure exists and is admin-only, fail closed
  (ADR 0017).** `POST /admin/tenants/{tenant}/erase` sits behind
  the promotion gate: no admin key configured, no erasure for
  anyone; tenant keys never satisfy it (no self-service erasure).
  It purges the tenant from every store and reports per-store
  results (partial is reported, never hidden), and appends a
  counts-only record (no tenant content, no model ids) to the
  erasure audit log. **The ledger is retained and anonymized, not
  deleted** — it is the financial record; entries keep their
  amounts with the tenant attribution replaced by the shared
  tombstone `erased`, and durable sink copies are append-only
  warehouse records under the same policy. Tenant keys, routes
  and budgets are operator configuration, not tenant data, and
  are not erased.
- **Observability surface (ADR 0012).** `GET /metrics` is open like
  `/health`: it exposes counts, latencies and cost aggregates —
  never payloads, prompts, or secrets — and is meant to be scraped
  on a trusted network. In the observability compose profile,
  Prometheus, Alertmanager, Loki and Tempo bind to localhost only;
  Grafana is the single UI and requires its admin login, whose
  password resolves through the secrets seam (the committed compose
  default is a flagged demo value — change it anywhere beyond a
  laptop). The Slack alert webhook is a bearer URL and is treated
  as a secret: injected via env/OpenBao, never committed. Enabling
  OTLP tracing sends span data (route names, timing, tenant labels —
  not message content) to the configured collector.
- **LangSmith and Braintrust are hosted services — enabling either
  exports data (ADR 0013).** With `LANGSMITH_API_KEY` set, LangChain/LangGraph
  runs are traced to LangSmith's cloud, which means prompts, inputs
  and outputs leave this deployment for LangSmith's systems, under
  LangSmith's data policies. With `BRAINTRUST_API_KEY` set, an
  *explicit* eval export (`--export braintrust`) sends eval
  questions, answers and scores to Braintrust under its data
  policies; nothing is sent automatically. Both are operator decisions, made by
  setting the key; nothing is sent anywhere with the key unset, the
  eval export is a separate explicit command, and the local eval
  harness (the CI gate) neither needs nor uses LangSmith. Langfuse
  (self-hosted) is the alternative when data residency rules
  LangSmith out.
- **Auth failures never leak values.** A rejected bearer token logs a
  structured event naming the failure category (missing / malformed /
  mismatch) — never the presented value. The same rule holds for the
  MCP HTTP server's token (ADR 0009) and for provider keys generally:
  secrets are never logged, echoed, or put in URLs.
- **State is process-local.** The cost ledger, prompt library, rate
  limiter, response cache, canary configs and the LangGraph checkpointer are in-memory;
  a restart clears them, and replicas don't share them. (The
  fine-tuning registry is the exception: a JSON file, written
  atomically — still single-host by design. Survey records have
  the ledger's escape hatch: `SURVEY_JSONL_PATH` makes them
  durable across restarts, ADR 0018. Budget accounting follows
  the ledger it is fed by — process-local, reset by a restart.)
- **Guardrails are a floor, not a ceiling.** The input screen
  (`app/guardrails/screen.py`) is deterministic rules: it catches
  textbook injection patterns and redacts SSN / card shapes, and it is
  trivially evaded by paraphrase. It screens input only — there is no
  output screening.
- **Costs are estimates.** Ledger prices come from a local table
  (`ESTIMATED_PRICES_PER_1M`), not from provider billing. The
  self-hosted route's price is a modelled GPU-amortised estimate
  with its derivation stated in the table — there is no invoice for
  your own GPU, and the number is labelled an estimate wherever it
  is used.
- **Secrets handling is the production-grade part:** API keys come
  from environment variables or the OpenBao vault only, are never
  committed (`.env` is gitignored), and the console's ElevenLabs key is typed into the page
  and used from the browser only — it is never sent to this server.

## What production would add

Scoped, rotatable per-tenant keys (ADR 0015 ships the keys; scopes
and rotation are the production step), OAuth/OIDC for human
operators, and tenant self-service writes behind those scopes;
prompt-change
approvals; Microsoft Presidio for PII plus a model-based injection
classifier and output screening (ADR 0005); a distributed (Redis)
response cache (limiter and budget counters are shared via Redis
per ADR 0021) and a durable (Postgres/Redis) agent checkpointer;
TLS termination and edge auth at a real API gateway; OpenTelemetry
tracing behind the `app/observability.py` seam; and secret management
via a cloud KMS / secret manager instead of plain env vars.

## Supported versions

Only the latest release is maintained. Fixes land on `main` and in the
next release; there are no backport branches.
