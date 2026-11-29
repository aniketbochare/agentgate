# 0015 — Tenant boundaries: structural isolation gets a credential layer

**Status:** Accepted (2026-11-29)

## Context

AgentGate's tenant isolation was structural from the first chapter,
and genuinely so: prompts keyed by `(tenant, name)`; a vector store
per tenant (its own in-memory instance, Qdrant collection, Pinecone
namespace, Elasticsearch index, or Vertex datapoint restricts); the
tenant inside every response-cache key; a rate-limit bucket per
tenant; a fine-tuning registry that raises `TenantAccessError` on a
cross-tenant read and an API that maps it to 404; survey records
held per tenant; a dataset builder whose API endpoint refused
mixed-tenant payloads; LangSmith projects named per tenant.

What the platform never had was a *credential bound to a tenant*.
The tenant on a request was asserted — a body field, a query
parameter, a path segment — and the only key in the system,
`AGENTGATE_API_KEY`, was a single global operator credential gating
*writes*. An audit of every endpoint and store (this ADR's working
notes; the matrix is summarised in README's "Tenant isolation"
section) found the structural layer sound and the identity layer
absent. Concretely, any unauthenticated caller who could reach the
API could:

- read any tenant's full prompt templates (`GET /prompts/{tenant}/{name}`)
  and render them with attacker-chosen variables (`POST /prompts/render`)
  — system-prompt extraction as a feature of the demo surface;
- query any tenant's knowledge base (`POST /rag/query`,
  `GET /rag/articles`) and run agents over it (`POST /agents/run`);
- chat *as* any tenant (`POST /gateway/chat`), spending its
  rate-limit bucket and writing into its cost ledger;
- list every tenant's prompt metadata (`GET /prompts`), every
  tenant's spend/volume/error aggregates and canary state
  (`GET /gateway/stats`, `GET /finetuning/canary` unfiltered);
- submit surveys under any tenant (`POST /surveys`) — CSAT
  poisoning with no credential at all;
- **approve or decline another tenant's human handoff**: the agent
  resume endpoint took only a `thread_id` — no tenant field existed
  to check — and thread ids are returned in run responses;
- call the MCP tools for any tenant: the HTTP transport's bearer
  token was global, and every tool takes `tenant` as a plain
  argument (the stdio transport's process-spawn trust model is
  documented and deliberate; the unbounded tenant argument inside
  that trust was not).

Two further gaps below the HTTP layer: the dataset builder's
single-tenant refusal lived only in the API endpoint, so any
non-API caller could mix tenants into one dataset; and a caller
could pass another tenant's `thread_id` to `/agents/run`, writing
its task into that thread's checkpoint.

None of this was a bug in a store. Every store did its job. The
missing piece was identity: *who is asking, and which tenant are
they entitled to act for?*

## Decision

### 1. A principal model, in a framework-free core module

`app/tenancy.py` resolves every request to one of three principals:

- **admin** — presents `AGENTGATE_API_KEY`. The pre-existing
  operator credential, unchanged: it gates writes and promotion
  exactly as before, and it may act for any tenant.
- **tenant** — presents a per-tenant key from the new
  `AGENTGATE_TENANT_KEYS` env var (`tenant=key` pairs, comma
  separated; resolved through the secrets seam like every other
  key, compared in constant time, never logged). The principal is
  *bound* to that one tenant.
- **anonymous** — no credential, or one that matches nothing.

One policy function, `authorize_tenant(principal, tenant)`, is the
only place the rules live; the API layer resolves the principal and
maps denials to HTTP. Every endpoint that names a tenant — body,
path or query — passes it through `enforce_tenant` in `app/api.py`
before touching a store. There is no second, per-endpoint policy to
drift.

### 2. Enforcement activates with configuration, and says so

Enforcement is active **iff at least one tenant key is configured**.
With none configured, behaviour is byte-for-byte the pre-ADR demo
posture: tenant is a routing and isolation label, reads and the
conversational surface are open, writes sit behind the admin key
when one is set. That preserves the offline demo and every existing
test — and it is an honest limit, stated in SECURITY.md and the
README in the same words: **tenant isolation is a security
boundary only once tenant keys are configured.** Startup logs which
posture the process is in (`tenant_enforcement_active`, tenant
names only) alongside the existing API-key warning.

Alternatives considered: making tenant keys mandatory would break
the zero-config demo that is this project's front door; deriving
the tenant from the admin key alone changes nothing (it is global
by design); JWTs/OIDC are the production answer and are listed as
such in SECURITY.md — the seam they would plug into is
`principal_for`.

### 3. Non-disclosure is the denial policy: 404, uniformly

A tenant principal naming another tenant gets **404** — the same
response as "this does not exist" — on every surface, including
actions (chat, resume, survey submission). 403 would confirm the
tenant (and often the resource) exists, and existence is itself
tenant data: which brands a platform serves, which of them have
fine-tuned models, which have a paused agent thread. An anonymous
caller while enforcement is active gets 401 instead — it has no
identity to protect, and "a credential would fix this" is the
useful signal. The fine-tuning registry already worked this way;
this ADR generalises its policy to the whole API.

### 4. Threads belong to tenants

`GraphAgentRunner` now records thread ownership and enforces it in
the runtime, not just the API: `resume(..., tenant=...)` refuses a
decision from a non-owning tenant, and `run()` refuses a
caller-supplied `thread_id` already owned by another tenant
(checkpoint squatting). Ownership is read from the checkpointed
graph state first — `AgentState.tenant` was already persisted —
so the check survives a restart on the SQLite checkpointer, with
the in-memory registry as a fast path. Mismatches raise
`ThreadTenantMismatch`, which the API maps to 404; a genuinely
unpaused thread keeps its 409. `POST /agents/resume` gains an
optional `tenant` field; while enforcement is active, a tenant
principal's credential supplies the tenant and the field must
agree with it.

### 5. Cross-tenant aggregates are operator data

`GET /gateway/stats`, `GET /prompts` and the unfiltered
`GET /finetuning/canary` spanned all tenants. While enforcement is
active, a tenant principal's view is filtered to its own rows
(ledger groups, limiter buckets, canary configs; stats gains a
`tenant_view` marker), anonymous callers are refused, and the admin
keeps the full operator view. The circuit-breaker and cache
sections of stats stay visible to a tenant principal: they are
shared-infrastructure aggregates keyed by provider/model, carrying
no tenant's data. `GET /metrics` is unchanged — Prometheus labels
include tenant names by design, and the endpoint is documented as
a trusted-network scrape in SECURITY.md.

### 6. The dataset builder refuses in the core, not the endpoint

`build_dataset(..., tenant=...)` now raises on foreign records
itself; the API endpoint passes its tenant through and keeps its
422 mapping. Every caller — endpoint, training CLI, a future
survey-flywheel job — gets the same refusal. Refused, never
filtered: a mixed payload is a caller bug, and silent filtering
would produce a dataset whose provenance nobody can state.

### 7. MCP servers can be bound to one tenant

`AGENTGATE_MCP_TENANT` optionally binds an MCP server process
(stdio or HTTP) to a single tenant: the handlers take a
`bound_tenant` and refuse tool calls naming any other tenant
before touching state. Unbound remains the default and keeps the
documented trust models (process spawn for stdio, the bearer token
for HTTP) — the binding is how a deployment narrows that trust,
e.g. one HTTP listener per tenant behind the token. The refusal
names the *bound* tenant (the caller's own configuration), never
anything about the tenant that was asked for.

### 8. What stays global, deliberately

- **Admin endpoints** (writes, promotion, canary writes, speech,
  survey summary) are operator surfaces gated by the admin key;
  the admin principal is global by definition. Their audit fields
  already record the actor.
- **Eval exports** (LangSmith dataset, Braintrust experiment) run
  over the golden set — the platform's own test data, tenant
  `default` — as explicit operator CLI actions. They carry no
  production tenant data. LangSmith *tracing* remains per-tenant
  projects, as built in ADR 0013.
- **The ledger sink and event publisher** are operator plumbing:
  entries carry their tenant field and land in operator-owned
  storage, like a production data warehouse would.
- **Survey submission** stays open in demo mode (it is the
  customer-facing end of the loop); with enforcement active it
  requires the tenant's credential — a tenant's integration
  submits server-side with its key. The trade-off is stated
  plainly: there is no anonymous customer submission path in a
  tenant-key deployment.

## Consequences

- 19 adversarial tests (`tests/test_tenant_boundaries.py`) seed
  data under one tenant and prove the other cannot read, list,
  modify, resume, retrieve, cache-hit or export it — plus one test
  pinning the demo posture so it can only change deliberately,
  with its docs. Suite: 305 → 324, eval gate unchanged
  (0.940 / 0.938 / 0.552 / 0.869).
- The web console is a demo-mode client: it sends no credentials,
  so against a tenant-key deployment its calls are refused — the
  correct failure, and the README says so. Serving the console
  per-tenant is future work, not a silent gap.
- Tenant identity is only as strong as key distribution: whoever
  holds a tenant's key *is* that tenant, exactly as whoever holds
  the admin key is the operator. There are no user accounts,
  scopes within a tenant, or rotation machinery. SECURITY.md's
  production list (OAuth/OIDC, scoped keys, rotation) stands.
- A tenant principal cannot perform writes (prompt/KB/registry
  writes remain admin-key operations). Tenant self-service writes
  are a plausible next step; they were left out deliberately so
  this chapter changed *who can act as a tenant*, not *what a
  tenant can do*.
