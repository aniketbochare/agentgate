# 0016 — Budget caps: the control half of cost governance

**Status:** Accepted (2026-11-29)

## Context

Design-doc gap G-1 (High): the platform had a spending *speed
limit* but no spending *limit*. The rate limiter throttles requests
per second per tenant; nothing bounded dollars. A malfunctioning
integration or an abusive tenant pointed at the premium rungs of
the cost ladder could spend without bound. Every dollar was
ledgered and visible in `/gateway/stats` — the reporting half of
cost governance — but nothing stopped it automatically. A ledger a
CFO can read deserves the control that makes the reading matter
less often.

## Decision

### 1. Budgets are per-tenant USD caps, configured like tenant keys

`AGENTGATE_TENANT_BUDGETS=acme=25.00,globex=10.50` — parsed by
`app/gateway/budget.py`, read from the environment at gateway
construction (after the secrets overlay, so the OpenBao document
can hold it, exactly like `AGENTGATE_API_KEY` and
`AGENTGATE_TENANT_KEYS`). Malformed pairs and non-positive amounts
are skipped, not fatal — the same posture as `parse_tenant_keys` —
and startup logs which tenants have budgets
(`tenant_budgets_active`). An explicit `budgets=` constructor
argument wins over env, as with every other gateway seam.

### 2. The enforcer is fed by the ledger, and enforces pre-flight

`Gateway._record` reports every ledgered entry's cost to the
`BudgetEnforcer`, so the number enforced against is the same
number `/gateway/stats` reports — one accounting, two readers.
Enforcement happens in `Gateway.chat`/`chat_stream` *before* any
provider is called: if recorded spend plus a projection reaches
the cap, the call raises `BudgetExceeded`. The projection is an
estimate and is labelled one: input tokens priced both ways at the
route's primary hop (output length is unknowable pre-flight;
input-both-ways is the cheap deterministic stand-in).

A call that *starts* under the cap always completes and is
ledgered at actuals, even when it lands over. There is no
mid-flight kill: a half-answered customer conversation is worse
than a few cents of overshoot, and the next call is the one
refused. Streaming is checked before the first hop (streams are
never cached, so there is no free path); a refusal is a terminal
`budget_exceeded` error event, never a partial answer.

### 3. Hard reject, distinct signal — downgrade-routing rejected

At the API, a budget refusal is **HTTP 402** with
`{error: "budget_exceeded", spent_usd, budget_usd}` — distinct
from 429 (rate limit: *too fast*, retry later) because this is
*the budget is spent*, and retrying changes nothing until an
operator raises the cap.

The alternative — silently downgrade-routing a capped tenant to a
cheaper model — was considered and rejected. It changes the
product the tenant receives (a weaker model answering their
customers) as a side effect of a billing condition, with no human
deciding that trade. The loud refusal is the feature: it forces
the conversation. Nothing in the seam prevents an operator from
*choosing* a downgrade (re-route the tenant, raise the cap, or
both); the platform just does not choose it unilaterally.

### 4. Cache hits are free, and are never blocked

The budget check sits *after* the cache lookup in `chat`. A cache
hit costs $0 by construction — the provider is never called — so
an exhausted tenant can still be served answers already paid for;
it just cannot buy new ones. Blocking free answers would punish
the tenant's customers for the tenant's billing state and save
exactly nothing. (Cache bypasses — `cache: false`, canary traffic,
streams — have no free path and are always checked.)

### 5. Warning before the wall

Crossing 80% of a cap and crossing the cap each emit exactly one
structured log event (`tenant_budget_warning` /
`tenant_budget_exceeded`) and one metric increment
(`agentgate_tenant_budget_events_total`), plus gauges for spent
and fraction (`agentgate_tenant_budget_spent_usd`,
`agentgate_tenant_budget_fraction`). Alerting can page a human
while there is still time to raise the cap deliberately, instead
of learning about it from refused customers. Every rejection is
also logged and counted (`tenant_budget_rejected`,
`agentgate_tenant_budget_rejections_total`).

### 6. Opt-in, like the rest of the security posture

No budgets configured → no enforcement, byte-for-byte the previous
behaviour (the ADR 0015 philosophy: the demo's zero-config front
door stays open, and configuration is what turns controls on).
`/gateway/stats` gains a `budgets` section — one row per
*configured* budget, with state ok/warning/exceeded — filtered to
the caller's own row for tenant principals under ADR 0015, like
every other aggregate.

## Consequences

- Spend accounting is process-local, like the ledger it reads:
  a restart resets the enforced spend to zero (the durable record
  is the ledger sink's). Production budgets would seed from the
  warehouse rollup at boot or read it per check; the seam is the
  enforcer's `record_spend` feed, and ADR 0018's sink pattern is
  the shape. Multi-replica deployments share the G-11 caveat
  until the ledger itself is shared. *(Superseded in part by ADR
  0021: with `REDIS_URL` set, spend is one shared counter across
  replicas and survives restarts.)*
- The projection can under-estimate a long-output call: a tenant
  can overshoot by one call's actual cost. That is the accepted
  price of never killing a call mid-flight, and it is bounded by
  the per-call cost of the tenant's route.
- 11 tests (`tests/test_budgets.py`): parsing, no-config posture,
  env selection, under-cap serving, at-cap pre-flight rejection
  (provider never called), the other tenant unaffected, the
  starts-under-lands-over rule, the free cache hit at an exhausted
  cap, the streaming terminal error, single-fire warning/cap
  events, the API's 402 shape, and the tenant-filtered stats view.
  Suite: 324 → 335 on this ADR; eval gate unchanged
  (0.940 / 0.938 / 0.552 / 0.869).
