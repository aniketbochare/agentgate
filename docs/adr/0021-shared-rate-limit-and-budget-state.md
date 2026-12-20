# 0021 — Shared rate-limit and budget counters: one Redis seam, fail to per-replica

**Status:** Accepted (2026-12-20)

## Context

Design-doc gap **G-11**: per-process state on multi-replica deploys.
Two of the gateway's controls were counters held in process memory:

- the **token buckets** (`app/gateway/limiter.py`) — behind N
  replicas a tenant effectively got N times its burst and its
  sustained rate, because each replica refilled its own bucket;
- the **budget spend** (`app/gateway/budget.py`, ADR 0016) — each
  replica enforced the cap against only the spend *it* had seen, so
  N replicas could together spend up to N caps, and the 80%/100%
  events fired once per replica.

Cloud Run (docs/deployment.md) scales out under load, which is
exactly when these controls matter. The limiter and the enforcer
were written with injectable clocks and snapshots so that the
distributed version would be "a construction swap, not a redesign"
(README, limitations). This ADR is that swap.

## Decision

### 1. One seam, Redis behind it, env-gated

`app/gateway/shared_state.py` holds `RedisCounterStore` and
`build_counter_store()`. `REDIS_URL` selects it;
`AGENTGATE_REDIS_PREFIX` (default `agentgate`) namespaces keys so
deployments can share a Redis. Unset — the default, and the offline
posture — the gateway gets no shared store and the limiter and the
enforcer behave byte-for-byte as before. The gateway builds the store
once and hands the same instance to both controls; an explicit
`Gateway(shared_state=...)` wins over env, like the ledger sink.

The `redis` client is an optional extra (`requirements-optional.txt`),
imported lazily inside `build_counter_store` only (ADR 0007). Core
`requirements.txt` does not grow. `REDIS_URL` set without the package
logs `shared_state_unavailable` once and the boot continues with
per-process state.

Redis was chosen over the alternatives because it is the one store
that gives both primitives atomically — a scripted read-modify-write
for the bucket, `INCRBYFLOAT` for spend — at sub-millisecond latency
on the request path, and it is cheap to run (Memorystore's smallest
tier, or a container). Postgres advisory locks would work but put a
transaction on every chat call. Pushing rate limits into the API
gateway / service mesh would cover the limiter but not budgets,
which depend on the ledger's actual costs.

### 2. The token bucket is one Lua script on the Redis clock

The bucket's read-refill-spend-write runs as a single Lua script
(`TOKEN_BUCKET_LUA`), so two replicas racing for a tenant's last
token cannot both get it. The script reads time from Redis (`TIME`),
not from the replicas: replica clocks drift, and a bucket refilled by
two clocks leaks tokens. Token counts travel back as strings, because
Redis truncates a Lua number in a reply to an integer and fractional
refill would be lost. Keys expire after a full refill time (at least
60 seconds), since an idle bucket is full anyway; allowed/rejected
counters live in the same hash, so `/gateway/stats` reports
fleet-wide numbers.

Same algorithm, same limits, same `Retry-After` maths: the semantics
of ADR 0001's limiter are unchanged, only where the bucket lives.
Limits stay configuration that every replica shares; `set_limit`
resets the shared bucket so a bucket sized for an old burst does not
linger.

### 3. Budget spend is one counter, and threshold events fire once for the fleet

`record_spend` does `INCRBYFLOAT` and uses the returned fleet-wide
total for the threshold logic; `check` reads the shared total. The
80% and 100% events are claimed with `SET NX` on a per-tenant flag,
so exactly one replica logs and counts each crossing. ADR 0016's
rules are untouched: pre-flight only, no mid-flight kill, cache hits
free and never blocked, a hard 402.

A side effect worth stating: with Redis, enforced spend **survives a
restart** (ADR 0016 noted the in-memory reset as a consequence). The
counter has no period, like the in-memory one; resetting a tenant's
spend is an operator action (`DEL agentgate:budget:spent:<tenant>`
and the two flag keys). Budget periods (monthly caps) are not part of
this ADR.

### 4. A Redis outage degrades to per-replica, it does not fail requests

Every shared-store call is wrapped: on an error the limiter uses its
own in-process bucket and the enforcer its own last-known spend
(which mirrors the shared total, so it starts from the fleet figure,
not from zero). Each failure is logged (`shared_state_error`) and
counted (`agentgate_shared_state_errors_total{component}` and
`shared_state.errors` in `/gateway/stats`). The client uses 0.5 s
socket timeouts so a slow Redis costs a bounded delay, not a stall.

**Rejected: fail closed** (refuse every call while Redis is down).
It makes Redis a hard dependency of every chat call, so a cache-tier
incident becomes a full outage. Per-replica limits are the
pre-ADR-0021 behaviour, which the platform ran on; for the outage
window the limits are looser by at most the replica count, and the
counter makes that visible. **Rejected: fail open** (no limits during
an outage). That removes the control exactly when something is
already wrong.

### 5. Erasure

Bucket and spend keys hold a tenant name and numbers, no content.
Buckets expire on their own. Spend is derived from the ledger, which
erasure retains and anonymizes (ADR 0017), and budget caps are
operator configuration; so the erasure walk does not touch these
keys, consistent with ADR 0017's boundary.

## Consequences

- With `REDIS_URL` set, a tenant gets one rate limit and one budget
  across all replicas. Checked against a real Redis 7 during
  development: 400 requests racing across 4 limiters at burst 50 gave
  exactly 50 allowed, and 200 concurrent spends across 4 enforcers
  gave one warning event and one exceeded event.
- One Redis round trip per chat call for the limiter, plus one per
  ledgered entry and one per budget check when budgets are
  configured.
- The response cache, the ledger and the breakers are still
  per-process. G-11 is closed for the two *controls*; the cache is
  an efficiency loss, not a control gap, and the ledger is already
  mirrored durably by its sink. Breakers per replica are
  deliberate: each replica observes its own provider connectivity.
- Tests: `tests/test_shared_state.py` (17). A dict-backed fake runs
  in core CI (a Python port of the script on an injected clock); a
  second tier runs the real Lua script on `fakeredis` + `lupa` and
  skips when they are not installed. No test opens a socket.
