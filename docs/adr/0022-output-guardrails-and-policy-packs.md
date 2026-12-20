# 0022 — Output guardrails and per-tenant policy packs

**Status:** Accepted (2026-12-20; output screening on by default, chosen by the project owner)

## Context

ADR 0005 shipped a deterministic *input* screen and named its own
roadmap: output screening ("a model can leak PII it was given
legitimately") and per-tenant policy packs. Two gaps follow from the
current shape:

1. **Nothing screens what a model says.** The input screen runs in
   `app/api.py` before `/gateway/chat`. A completion that echoes a
   card number from a retrieved document, repeats the operator's
   system prompt, or names a term the tenant has promised never to
   say goes straight back to the caller. RAG (`/rag/query`) and the
   agent (`/agents/run`) don't pass through `_screen_and_limit` at
   all, so their outputs are unscreened in both directions.
2. **Every tenant gets one policy.** A bank and a games studio share
   the same rule set, the same input budget, and the same
   redact-vs-block choice for PII. There is no place to say "this
   tenant blocks card numbers instead of redacting them" or "this
   tenant must never mention a competitor".

## Decision

### 1. A policy pack is a named, frozen rule configuration

`app/guardrails/policy.py` defines `PolicyPack`: a name, the input
character budget, an action per rule (`block` / `redact` / `off`),
and a tenant term denylist. Every rule keeps its stable rule id
(ADR 0005's contract), so callers and dashboards don't change.

Three built-in packs:

| Pack | Input PII (SSN, card) | Input email/phone | Output PII (SSN, card) | Output email/phone | Prompt-leak | Input budget |
|---|---|---|---|---|---|---|
| `standard` (default) | redact | off | redact | off | block | 8000 |
| `strict` | block | redact | block | redact | block | 4000 |
| `lenient` | redact | off | redact | off | block | 16000 |

`standard` reproduces today's input behaviour exactly, so a
deployment with no packs configured sees the same input screen it
had before this ADR. Output screening is new for everyone.

**The injection floor is not configurable.** The three
`prompt_injection.*` rules block in every pack, and a custom pack
that tries to set them to anything else is rejected at load. A pack
can reshape PII handling and raise or lower the budget; it cannot
turn off the part of the screen that exists because callers are
adversarial. PII rules may be `redact` or `block` (never `off`) for
SSN and card, the same floor reasoning.

### 2. Configuration follows the tenant-key / budget pattern

- `AGENTGATE_TENANT_POLICIES=acme=strict,globex=acme-custom` assigns
  packs to tenants (parsed like `AGENTGATE_TENANT_BUDGETS`;
  unassigned tenants get `standard`).
- `AGENTGATE_POLICY_PACKS_PATH` optionally points to a JSON file of
  custom packs, each `extends` a built-in and overrides fields
  (including `blocked_terms`). Malformed packs are skipped with a
  structured log event, never fatal, and a tenant assigned to an
  unknown pack falls back to `standard` with a startup warning —
  no weaker than the pre-ADR posture.
- Startup logs which tenants have non-default packs
  (`tenant_policies_active`), as with budgets.

### 3. Output screening lives in the Gateway

The output screen runs inside `Gateway.chat` and `Gateway.chat_stream`,
not in the API. That is the "everything generates through the
Gateway" seam: RAG (both the Phase 1 service and the LangChain
chain), the LangGraph agent, surveys and evals are all covered
without each caller remembering to screen. The input screen stays
where it is (the API endpoints that own the request shape); it now
resolves the tenant's pack.

Output rules:

- `output.pii.ssn`, `output.pii.credit_card`, `output.pii.email`,
  `output.pii.phone` — the same detectors as the input side.
- `output.system_prompt_leak` — **block** when the completion
  contains a verbatim run of 50+ characters (case- and
  whitespace-normalised) from any `system` message in the request.
  Deterministic shingle matching, no model call. RAG context lives
  in the user message, so extractive RAG answers don't trip it.
- `output.denied_term` — **block** when the completion contains a
  term from the tenant's `blocked_terms`.

A blocked output is replaced with a fixed refusal
(`OUTPUT_BLOCKED_TEXT`); a redacted output carries the same
`[REDACTED-…]` markers as input redaction. `Completion` gains two
fields with defaults, `guardrail_output_rules` and
`guardrail_output_blocked`, so existing constructors and the
response contracts keep working; `/gateway/chat` adds a
`guardrail_output` object to its response (additive).

**Cost is still ledgered.** The tokens were spent; a blocked answer
is a served-and-refused answer, not a free one.

**The cache stores what the provider returned, and every return is
screened — hits included.** Screening is cheap and deterministic,
so screening on read means a pack change takes effect on the next
request instead of after the cache TTL.

### 4. Streaming uses a holdback window

A stream can't be un-sent, so `chat_stream` passes tokens through
`OutputStreamScreen`, which holds back the tail of the text and
releases only up to the last whitespace at least `HOLDBACK_CHARS`
(64) characters before the end (raised to the longest blocked term
when that is longer). Every redaction pattern that can contain
whitespace is shorter than the window, and every pattern without
whitespace is never split at a whitespace cut, so redaction is
complete on what is released. The leak threshold (50) is below the
window, so a leaked span is detected before any of it is released.
A block ends the stream with a terminal
`{"type": "error", "error": "guardrail_output_blocked", "rule": …}`
event — the same shape budget refusals use. Text already released
before the block was clean by construction.

The cost: the client sees text roughly 64 characters behind the
provider. That is the honest physics of screening a stream.

### 5. Observability

Per-tenant hit counters and a `agentgate_guardrail_output_total
{tenant, rule, action}` metric. `/gateway/stats` reports the output
counters beside the input ones, plus each tenant's active pack
name (tenant-filtered like the other rollups).

## Consequences

- Output PII and prompt leaks are caught on every generation path,
  offline, with zero added latency on non-streamed calls.
- Regex remains evadable (ADR 0005); this ADR widens the surface
  the rules cover, it does not make the rules smarter. A
  model-based classifier still slots in under the same rule-id
  contract.
- Streams lag by the holdback window.
- `standard` changes behaviour for existing tenants only on the
  output side, and only when a completion contains PII or a
  system-prompt echo.

## Not in this change

- Input screening for `/rag/query` and `/agents/run` (a real gap,
  noted above; it is a request-path change with its own response
  contract questions).
- Human review queues for blocked outputs.
- Presidio on the output side (the analyzer seam is reusable; the
  rules engine is the first version).
- Per-tenant packs editable through the API (config-only today,
  like budgets).
