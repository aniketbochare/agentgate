# 0005 — Rule-based guardrails first

**Status:** Accepted (Phase 1, 2026-11-29)

## Context

Every request crosses a screen before it reaches a model: prompt-injection
attempts, system-prompt extraction, jailbreak phrasing, oversized inputs,
and PII that should never be sent to a provider raw. The candidate
implementations were:

- An **LLM judge in the request path** — a model call to grade every
  input. Flexible, but it adds latency and cost to *every* request, is
  nondeterministic (a screening decision you can't reproduce is a
  debugging dead end), and is itself a prompt-injection target.
- A **managed moderation service** — another network dependency and key,
  and the demo stops running offline.
- **Deterministic rules** — fast and reproducible, but blind to
  paraphrase.

## Decision

Ship deterministic rules first (`app/guardrails/screen.py`). Named rules
with stable ids and a block/redact contract:

- **Block** — `prompt_injection.ignore_previous`,
  `prompt_injection.reveal_system_prompt`,
  `prompt_injection.role_override`, `input_too_long` (a character budget:
  the cheap defence against context-stuffing and runaway cost). A block
  stops the request with HTTP 400 and the rule id — never echoing the
  offending content.
- **Redact** — `pii.ssn`, `pii.credit_card` (bare digit runs redact only
  when Luhn-valid, so order numbers don't false-positive). The request
  proceeds with the sensitive text replaced; the provider never sees raw
  PII, and the caller is told a redaction happened, by rule id only.

Hit counters record which rules actually fire, so the rule set is tuned
from evidence rather than vibes.

## Consequences

- Zero added latency, zero added cost, fully testable offline, and every
  rejection is reproducible and debuggable from its rule id.
- The limit is stated in the code, not hidden: case-insensitive
  substring/regex matching is trivially evaded by paraphrase. Rules are
  the honest floor, not the ceiling.
- The roadmap layers *under the same rule-id contract*, so callers never
  change: **Microsoft Presidio** replaces the hand-rolled PII regexes
  with a maintained recognizer set, and a model-based classifier plus
  **output** screening (a model can leak PII it was given legitimately)
  join as additional rules. The judge arrives as one layer among several
  — never as the only thing standing in the request path.

## Update (Phase 3, 2026-11-29)

The Presidio step of this roadmap has landed, in the shape this record
prescribed: `GUARDRAILS_PII=presidio` swaps the PII half of the screen
to Presidio's recognisers under the same rule-id contract (detections
block as `PII_PRESIDIO.<ENTITY_TYPE>`), as an optional extra, with a
logged fallback to the rules engine when the package or its spaCy model
is unavailable. The model-based classifier and output screening remain
roadmap. See ADR 0007 for the optional-dependency pattern this follows.

## Update (2026-12-20)

Output screening and per-tenant policy packs have landed under the
same rule-id contract: see ADR 0022. The model-based classifier and
human review queues remain roadmap.
