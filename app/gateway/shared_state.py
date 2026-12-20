"""Shared counter state for multi-replica deployments (ADR 0021,
closing design-doc gap G-11).

The token buckets (`limiter.py`) and the budget spend (`budget.py`)
were per-process: behind N replicas a tenant got N times its rate
limit and N independent spend counters, each of which could stay
under the cap while the sum blew through it. This module is the one
seam both of them go through when counters must be shared.

Selection is by environment, like every other Phase 3 seam:

- `REDIS_URL` unset (the default, and the offline posture) -> no
  shared store; the limiter and the enforcer keep their in-process
  state and behave byte-for-byte as before this module existed.
- `REDIS_URL=redis://host:6379/0` -> a `RedisCounterStore`. The
  `redis` client package is an optional extra
  (`requirements-optional.txt`), imported lazily here and nowhere
  else; asking for Redis without the package logs once and falls
  back to in-process state rather than failing the boot.
- `AGENTGATE_REDIS_PREFIX` (default `agentgate`) namespaces the keys
  so several deployments can share one Redis.

Correctness choices, each a decision point:

- **One atomic step per request.** The token bucket's
  read-refill-spend-write is a Lua script, so two replicas racing for
  a tenant's last token cannot both win. The script reads the clock
  from Redis (`TIME`), not from the replicas: replica clocks drift,
  and a bucket refilled by two different clocks leaks tokens.
- **Spend is `INCRBYFLOAT`** — atomic, and the total it returns is
  the shared total the enforcer then compares to the cap.
- **Threshold events fire once across the fleet** via `SET NX`: the
  replica whose increment crosses 80% (or 100%) is the one that
  logs and counts it; the others see the flag already set.
- **A Redis outage degrades, it does not take the API down.** Every
  caller wraps the store in try/except and falls back to its own
  in-process state, counting the error (`shared_state_errors` in
  `/gateway/stats` and `agentgate_shared_state_errors_total`). For
  that window the limits are per-replica again — the pre-ADR
  behaviour, never no limits at all. The ADR records the
  fail-closed alternative and why it was rejected.
"""
from __future__ import annotations

import os

from ..observability import log_event

REDIS_URL_ENV = "REDIS_URL"
REDIS_PREFIX_ENV = "AGENTGATE_REDIS_PREFIX"
DEFAULT_PREFIX = "agentgate"

# Token bucket, atomically. KEYS[1] = the tenant's bucket hash.
# ARGV = rate_per_sec, burst, cost (1 to spend, 0 to only look),
# ttl_seconds. Returns {allowed (0/1), tokens_after (string — a Lua
# number in a reply is truncated to an integer, so floats travel as
# strings)}. The hash carries allowed/rejected counters so the stats
# view reports fleet-wide numbers, not one replica's.
TOKEN_BUCKET_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local b = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(b[1])
local ts = tonumber(b[2])
if tokens == nil or ts == nil then
  tokens = burst
  ts = now
end
local elapsed = now - ts
if elapsed < 0 then elapsed = 0 end
tokens = math.min(burst, tokens + rate * elapsed)
local allowed = 0
if cost <= 0 then
  allowed = 1
elseif tokens >= cost then
  tokens = tokens - cost
  allowed = 1
  redis.call('HINCRBY', KEYS[1], 'allowed', 1)
else
  redis.call('HINCRBY', KEYS[1], 'rejected', 1)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', KEYS[1], ttl)
return {allowed, tostring(tokens)}
"""

# An idle bucket is full again after burst/rate seconds, so its key
# can expire then (with margin) without changing any decision. A
# zero-rate bucket never refills; keep it an hour.
_MIN_TTL_SECONDS = 60
_ZERO_RATE_TTL_SECONDS = 3600


def bucket_ttl_seconds(rate_per_sec: float, burst: int) -> int:
    if rate_per_sec <= 0:
        return _ZERO_RATE_TTL_SECONDS
    return max(_MIN_TTL_SECONDS, int(2 * burst / rate_per_sec) + 1)


class RedisCounterStore:
    """The shared store. `client` is a redis-py client (or anything
    with the same `register_script` / `incrbyfloat` / `get` / `set` /
    `hget` / `delete` surface — that is how tests inject fakes)."""

    backend = "redis"

    def __init__(self, client, prefix: str = DEFAULT_PREFIX):
        self.client = client
        self.prefix = prefix.rstrip(":")
        self._bucket_script = client.register_script(TOKEN_BUCKET_LUA)

    # -- keys ----------------------------------------------------------
    def _key(self, *parts: str) -> str:
        return ":".join((self.prefix, *parts))

    def bucket_key(self, tenant: str) -> str:
        return self._key("ratelimit", tenant)

    def spend_key(self, tenant: str) -> str:
        return self._key("budget", "spent", tenant)

    def flag_key(self, tenant: str, flag: str) -> str:
        return self._key("budget", flag, tenant)

    # -- token bucket --------------------------------------------------
    def take_token(self, tenant: str, rate_per_sec: float, burst: int, cost: int = 1) -> tuple[bool, float]:
        """Spend `cost` tokens (0 = only refill and look). Returns
        (allowed, tokens remaining after the decision)."""
        allowed, tokens = self._bucket_script(
            keys=[self.bucket_key(tenant)],
            args=[rate_per_sec, burst, cost, bucket_ttl_seconds(rate_per_sec, burst)],
        )
        return bool(int(allowed)), float(_text(tokens))

    def bucket_counts(self, tenant: str) -> tuple[int, int]:
        key = self.bucket_key(tenant)
        allowed = self.client.hget(key, "allowed")
        rejected = self.client.hget(key, "rejected")
        return int(_text(allowed) or 0), int(_text(rejected) or 0)

    def reset_bucket(self, tenant: str) -> None:
        self.client.delete(self.bucket_key(tenant))

    # -- budget spend --------------------------------------------------
    def add_spend(self, tenant: str, cost_usd: float) -> float:
        """Atomically add to the tenant's shared spend; returns the
        new fleet-wide total."""
        return float(_text(self.client.incrbyfloat(self.spend_key(tenant), cost_usd)))

    def get_spend(self, tenant: str) -> float:
        value = self.client.get(self.spend_key(tenant))
        return float(_text(value)) if value is not None else 0.0

    def mark_once(self, tenant: str, flag: str) -> bool:
        """True for exactly one caller across the fleet (SET NX)."""
        return bool(self.client.set(self.flag_key(tenant, flag), "1", nx=True))

    def has_flag(self, tenant: str, flag: str) -> bool:
        return self.client.get(self.flag_key(tenant, flag)) is not None


def _text(value):
    if isinstance(value, bytes):
        return value.decode()
    return value


def record_shared_state_error(metrics, component: str, exc: Exception) -> None:
    """One structured log line + one counter per failed shared-state
    call. Failure-isolated itself: reporting an outage must not
    become a second outage."""
    try:
        log_event("shared_state_error", component=component, error=type(exc).__name__, detail=str(exc)[:200])
    except Exception:
        pass
    try:
        if metrics is not None:
            metrics.inc("agentgate_shared_state_errors_total", {"component": component})
    except Exception:
        pass


def build_counter_store(env: dict | None = None) -> RedisCounterStore | None:
    """Env-selected shared store, or None (in-process state).

    None is returned — with one log line saying why — when REDIS_URL
    is unset, when the `redis` package is not installed, or when the
    URL is malformed. Connection errors are *not* detected here
    (redis-py connects lazily); they surface per call and are handled
    by the callers' fallback."""
    env = os.environ if env is None else env
    url = (env.get(REDIS_URL_ENV) or "").strip()
    if not url:
        return None
    prefix = (env.get(REDIS_PREFIX_ENV) or DEFAULT_PREFIX).strip() or DEFAULT_PREFIX
    try:
        import redis  # optional extra: requirements-optional.txt
    except ImportError:
        log_event(
            "shared_state_unavailable",
            reason="redis package not installed",
            detail="REDIS_URL is set but `pip install redis` has not been run; "
            "rate limits and budgets stay per-process.",
        )
        return None
    try:
        client = redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)
        store = RedisCounterStore(client, prefix=prefix)
    except Exception as exc:  # malformed URL and the like
        log_event("shared_state_unavailable", reason=type(exc).__name__, detail=str(exc)[:200])
        return None
    log_event("shared_state_active", backend="redis", prefix=prefix)
    return store
