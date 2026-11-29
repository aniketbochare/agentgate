# 0014 — Inference & MLOps: serve our own models, and let promoted models earn their traffic

**Status:** Accepted (2026-11-29)

## Context

After ADR 0010, the platform could *make* a model: curate a dataset,
train a LoRA adapter, gate it against its base, and record the
promotion in a registry. Two gaps remained, and both are the parts of
MLOps a platform team actually gets paged for:

1. **Serving was somebody else's problem.** A promoted adapter became
   a route only if an operator happened to run an endpoint somewhere.
   The base model itself — the thing every adapter is compared
   against — had no first-class self-hosted route at all: every rung
   of the cost ladder was a metered API or the offline mock. A
   platform that cannot serve its own weights does not own its
   inference story.
2. **Promotion was binary.** The registry flipped a model from
   candidate to promoted and the serving seam pointed the tenant's
   whole route at it. Nobody ships a model to 100% of a tenant's
   conversations on the strength of an offline eval alone — the eval
   gate is necessary, not sufficient. Production model changes roll
   out gradually, watched against the incumbent, with a rollback that
   is faster than the deploy that caused the problem.

There was also a standing temptation to answer both gaps by adopting
an MLOps platform — MLflow for the registry and experiment tracking,
a serving framework with its own routing, a rollout controller. This
ADR records why the platform instead grew three small mechanisms of
its own, and what it deliberately refused.

## Decision

### 1. vLLM is the self-hosted serving engine; the route is a provider, not a transport

The compose `vllm` profile runs vLLM's OpenAI-compatible server with
the fine-tuning pipeline's base model (Qwen2.5-3B-Instruct). The
gateway reaches it through a dedicated `SelfHostedProvider` — the
OpenAI implementation with its URL and ledger name pointed at our
endpoint, exactly the pattern the `finetuned` provider and the xAI
provider already use — and a `self-hosted` tenant route. It is *not*
a LiteLLM model string: vLLM is a dedicated endpoint with its own
operational shape (a base URL, an optional `--api-key`, no per-token
invoice), and a named provider is what makes that shape visible in
the ledger, the breakers, and the metrics.

- **vLLM over TGI**: TGI is a fine server, but its development has
  slowed to maintenance while vLLM is where the serving community —
  and the PagedAttention lineage — actively is; the LoRA hot-swap
  story (`--enable-lora --lora-modules`) also maps directly onto
  the registry's one-endpoint-many-adapters model.
- **vLLM over Ollama**: not a replacement — Ollama already exists in
  this platform as the `offline-local` tenant, and the two are
  different tools. Ollama is a *developer laptop* runtime: one
  model, one user, convenience first. vLLM is a *production*
  server: continuous batching, many concurrent conversations, many
  LoRA adapters on one set of base weights. The platform keeps both,
  labelled as what they are.
- **One endpoint, two routes.** The same vLLM process serves the
  base model (`selfhosted` provider) and promoted adapters
  (`finetuned` provider). The serving seam resolves its URL as
  `FINETUNED_MODEL_BASE_URL`, falling back to `VLLM_BASE_URL` — an
  explicit fine-tuned endpoint (hosted serving, a tenant's own
  server) still wins, but the default topology is one process.
- **The price is a modelled estimate, labelled as one.** There is no
  per-token invoice for your own GPU, so the ledger carries an
  amortised estimate — ~$0.50/hr GPU ÷ ~3,000 tok/s blended ≈
  $0.05/1M tokens — with the derivation and its exclusions (idle
  time above all) written next to the number in
  `app/gateway/models.py`. An estimate that states its assumptions
  is honest accounting; a zero would be a lie in the other
  direction.
- **Honest limits.** GPU is the real deployment (the compose
  service reserves one). CPU serving is smoke-test-only: it proves
  the wiring, not the product. Nothing in this repo's tests runs
  vLLM — the provider is fake-transport tested, the compose file is
  statically validated, and live serving is a runbook step.

### 2. Canary rollouts: promotion records intent, the canary meters traffic

A promoted model no longer rewrites its tenant's route. The serving
seam installs a **canary config** (`app/gateway/canary.py`) at
`FINETUNED_CANARY_PERCENT` (default 100), and the router consults it
per conversation:

- **Deterministic bucketing** — `sha256(tenant:model:bucket_key) %
  100 < percent`, the same construction as the Prompt Library's
  experiments. The bucket key is the caller's conversation id when
  supplied, else a hash of the conversation. No randomness: a
  conversation never flaps between arms, tests never flake, and an
  incident review can reproduce which arm any conversation saw.
- **The incumbent chain stays as fallback** behind the canary hop,
  so a canary outage degrades to the incumbent, not to silence —
  and a canary-bucketed conversation bypasses the response cache in
  both directions, because a cache keyed to the incumbent's route
  would silently hand the canary arm incumbent answers and poison
  the comparison.
- **Both arms are measured.** Attempts under a canary config emit
  `agentgate_canary_requests_total{arm, outcome}` — labelled by the
  arm that *actually served* the attempt — feeding a Grafana panel
  and a `CanaryErrorRateHigh` alert (>10% canary error rate). The
  workflow is: eval gate → promote → canary 5% → watch the panel →
  ramp (25 → 50 → 100) or roll back.
- **Rollback is a config flip**: set the percent to 0 through the
  API and the next request is incumbent-served. No deploy, no
  restart. The config is kept at 0% so the rollback is itself on
  record; DELETE removes it entirely.
- **The gate is the promotion gate.** Canary writes sit behind
  `require_promotion_key` — fail closed, exactly like promotion —
  because changing the split *is* changing what customers get.
  Reads stay open, like the model list.

### 3. The registry stays a JSON file; MLflow is refused

MLflow is the obvious name for "model registry + experiment
tracking", and it was considered seriously. It is refused, for
reasons that are about what this platform's registry *is*:

- The registry's job is **state + audit**: which models exist, what
  data made them, what the gate said, who promoted them. That is a
  JSON document written atomically, and every property the platform
  needs — tenant scoping enforced in the class, the gate enforced
  in `promote()`, a history per entry — is *code in this repo*,
  reviewable and testable offline. MLflow would move the audit
  trail into a tracking server's database and UI, where the
  platform's invariants become conventions.
- The experiment-tracking half of MLflow is already covered by the
  seams the platform deliberately chose: the local eval harness is
  the gate, LangSmith hosts datasets/experiments for the LangChain
  dialect, Braintrust takes eval exports in the product-company
  dialect (ADR 0013). A fourth system of record for the same runs
  is not depth; it is sprawl.
- The interesting machinery of MLOps was never the registry. It is
  the **gate** (a model cannot be promoted past a regression) and
  the **canary** (a promoted model cannot take traffic it has not
  earned). Those are the parts this platform owns in code.

What production would change is the registry's *storage*, not its
shape: the file becomes a table, the class and its invariants stay.

### 4. Streaming was already the chat seam's shape; the console now degrades honestly

Token streaming through the gateway (SSE, usage taken from the
stream's final usage chunk, ledgered once at completion, never
cached) predates this chapter. What was missing was the console's
half of the contract: it assumed streaming always works. It now
falls back to the plain chat endpoint when streaming itself is
unavailable (no ReadableStream, a buffering proxy, a dropped
connection) — same completion, one response — while HTTP errors
from the stream endpoint (guardrail blocks, rate limits) are
rendered, not retried, because they would fail identically.

## Consequences

- The MLOps loop is closed in one system: resolved conversations →
  dataset → train → eval gate → registry → promote → canary →
  serve (ours or hosted) → observe both arms → ramp or roll back.
  Every step is in the ledger, the registry history, or the metrics.
- One more always-optional surface: with no `VLLM_BASE_URL` and no
  canary configs, routing, caching and accounting behave exactly as
  before this chapter. The core install gains no dependencies —
  vLLM is a server, not a library.
- The canary's bucket key is a conversation identifier, which makes
  it personal-data-adjacent in the same way a thread id already is
  in this system: it is hashed before use as a bucket input and
  never stored by the canary manager.
- Accepted cost: canary configs are in-memory, re-derived at
  startup from the registry + env. A runtime percent change is an
  operator action whose durable record is the structured log the
  API emits — the same trade the rest of the gateway's routing
  state already makes.
