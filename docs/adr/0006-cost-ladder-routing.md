# 0006 — Cost-ladder routing

**Status:** Accepted (Phase 2, 2026-11-29)

## Context

Once a tenant can reach any model (ADR 0002), the ordering of its route
*is* the cost policy. The providers available here have wildly different
economics:

- **Groq's free tier** serves open-weight models (the gpt-oss family on
  this account) at $0 — with free-tier rate limits and a smaller catalog.
- **Gemini** is credit-backed: the maintainer holds substantial Gemini
  credits, so its marginal cost is already sunk.
- **Claude and Grok** are premium pay-as-you-go.

"Best model first" burns premium spend on traffic a free open-weight
model answers perfectly well. "Cheapest only" caps answer quality at
whatever the free tier can do and falls over when it rate-limits.

## Decision

Order each tenant's route as a **cost ladder, cheapest first**, and let
the existing fallback machinery double as the quality escalator:

```
Groq (free, open-weight) -> Gemini (credits) -> Claude -> Grok -> mock
```

A failure, a breaker trip, or a rate limit moves the call *up* the ladder
to the next rung — so the free tier absorbs default traffic, and premium
models are spent only when cheaper rungs can't serve.

```mermaid
flowchart TD
    Req[Request for tenant] --> R1{Groq — free, open-weight}
    R1 -->|serves| Done[Ledger entry · answer]
    R1 -->|error · breaker open · rate-limited| R2{Gemini — credit-backed}
    R2 -->|serves| Done
    R2 -->|fails| R3{Claude — premium}
    R3 -->|serves| Done
    R3 -->|fails| R4{Grok — premium}
    R4 -->|serves| Done
    R4 -->|fails| R5[Mock — offline tail]
    R5 --> Done
```

The demo tenants
pin different shapes of the same idea so routing is visible, not just
configured: `acme` climbs the full ladder, `open-weight` is Groq-only,
`globex` leads with Grok, `initech` is Claude-only. Every hop lands in
the cost ledger with provider, model and tokens, so what each tenant's
conversations cost — and why they were routed where they were — is
readable after the fact.

## Consequences

- Default traffic costs $0 until the free rung fails; the ledger proves
  it rather than the README claiming it.
- Free-tier limits become a production concern we chose knowingly:
  rate limits and model-catalog variance on a free tier are real, and
  the breaker + ladder are the mitigation, not an afterthought.
- Prices are estimates and labelled as such — they live in exactly one
  place, `ESTIMATED_PRICES_PER_1M` (`app/gateway/models.py`), with
  account facts (Groq free tier = $0) documented where encoded.
- Model availability is an account property, not a constant: this
  account's Groq catalog carries gpt-oss, not Llama, and its Gemini
  catalog starts at `gemini-3.8-flash`. Defaults come from helpers with
  env overrides (`AGENTGATE_GROQ_MODEL`, `AGENTGATE_GEMINI_MODEL`) so the
  ladder survives catalog changes without code edits.
