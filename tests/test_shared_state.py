"""Shared rate-limit and budget counters (ADR 0021, gap G-11).

The claim under test: with a shared store, two gateways ("replicas")
enforce ONE token bucket and ONE spend counter per tenant — a tenant
cannot get double its rate or double its budget by landing on
different replicas — while the default (no REDIS_URL) is exactly the
old per-process behaviour, and a Redis outage degrades to per-replica
limits instead of failing requests.

Two tiers, both offline:

- `FakeRedis` below runs everywhere (CI installs core only). Its
  token-bucket script is a Python port of `TOKEN_BUCKET_LUA` on an
  injected clock, so refill timing is deterministic.
- The `fakeredis` tier (skipped unless `fakeredis` + `lupa` are
  installed) executes the real Lua script, so the script itself is
  tested, not only its port.
"""
import sys
import types

import pytest

from app.gateway import BaseProvider, Completion, Gateway, Message, Route
from app.gateway.budget import BudgetEnforcer, BudgetExceeded
from app.gateway.limiter import TokenBucketLimiter
from app.gateway.shared_state import (
    TOKEN_BUCKET_LUA,
    RedisCounterStore,
    bucket_ttl_seconds,
    build_counter_store,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeRedis:
    """The subset of redis-py the store uses, in a dict. One instance
    shared by two stores is 'one Redis behind two replicas'."""

    def __init__(self, clock: Clock | None = None):
        self.clock = clock or Clock()
        self.data: dict = {}
        self.scripts: list[str] = []

    # redis-py's register_script returns a callable Script object
    def register_script(self, lua: str):
        self.scripts.append(lua)
        assert lua == TOKEN_BUCKET_LUA
        return self._token_bucket

    def _token_bucket(self, keys, args):
        (key,) = keys
        rate, burst, cost, _ttl = float(args[0]), float(args[1]), float(args[2]), int(args[3])
        now = self.clock()
        h = self.data.setdefault(key, {})
        tokens = float(h["tokens"]) if "tokens" in h else burst
        ts = float(h["ts"]) if "ts" in h else now
        tokens = min(burst, tokens + rate * max(0.0, now - ts))
        allowed = 0
        if cost <= 0:
            allowed = 1
        elif tokens >= cost:
            tokens -= cost
            allowed = 1
            h["allowed"] = int(h.get("allowed", 0)) + 1
        else:
            h["rejected"] = int(h.get("rejected", 0)) + 1
        h["tokens"], h["ts"] = str(tokens), str(now)
        return [allowed, str(tokens).encode()]

    def hget(self, key, field):
        value = self.data.get(key, {}).get(field)
        return None if value is None else str(value).encode()

    def delete(self, key):
        return 1 if self.data.pop(key, None) is not None else 0

    def incrbyfloat(self, key, amount):
        value = float(self.data.get(key, 0.0)) + float(amount)
        self.data[key] = value
        return str(value).encode()

    def get(self, key):
        value = self.data.get(key)
        return None if value is None else str(value).encode()

    def set(self, key, value, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True


class DownRedis:
    """Every call fails the way a dead Redis does."""

    def register_script(self, lua):
        def _fail(keys, args):
            raise ConnectionError("redis down")

        return _fail

    def __getattr__(self, name):
        def _fail(*a, **k):
            raise ConnectionError("redis down")

        return _fail


class FixedCostProvider(BaseProvider):
    name = "stub"

    def __init__(self, cost: float = 0.45):
        self.cost = cost
        self.calls = 0

    def complete(self, messages, model, tenant):
        self.calls += 1
        return Completion(
            text="stub answer", provider=self.name, model=model,
            tokens_in=10, tokens_out=10, cost_usd=self.cost, latency_ms=1.0,
        )


def _replica(store, budgets=None, **kw) -> Gateway:
    return Gateway(
        providers={"stub": FixedCostProvider()},
        routes={"*": Route(primary=("stub", "stub-1"))},
        budgets=budgets,
        shared_state=store,
        **kw,
    )


def _chat(gw: Gateway, tenant: str, text: str):
    # distinct text per call: a cache hit would be free and never blocked
    return gw.chat(tenant, [Message(role="user", content=text)])


# ---------------------------------------------------------------------------
# Selection: env-gated, offline default
# ---------------------------------------------------------------------------
def test_no_redis_url_means_no_shared_store():
    assert build_counter_store({}) is None
    gw = Gateway()
    assert gw.shared_state is None
    stats = gw.stats()
    assert stats["shared_state"] == {"backend": "memory", "errors": 0}
    assert stats["rate_limiter"]["backend"] == "memory"


def test_redis_url_without_package_falls_back(monkeypatch):
    monkeypatch.setitem(sys.modules, "redis", None)  # import redis -> ImportError
    assert build_counter_store({"REDIS_URL": "redis://localhost:6379/0"}) is None


def test_redis_url_with_client_builds_store(monkeypatch):
    seen = {}

    class _Redis:
        @staticmethod
        def from_url(url, **kw):
            seen["url"], seen["kw"] = url, kw
            return FakeRedis()

    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(Redis=_Redis))
    store = build_counter_store({"REDIS_URL": "redis://r:6379/2", "AGENTGATE_REDIS_PREFIX": "prod"})
    assert isinstance(store, RedisCounterStore)
    assert seen["url"] == "redis://r:6379/2"
    assert seen["kw"]["socket_timeout"] <= 1  # a slow Redis must not stall requests
    assert store.bucket_key("acme") == "prod:ratelimit:acme"
    assert store.spend_key("acme") == "prod:budget:spent:acme"


def test_bucket_ttl_outlives_a_full_refill():
    assert bucket_ttl_seconds(10.0, 20) >= 60
    assert bucket_ttl_seconds(0.01, 20) > 20 / 0.01
    assert bucket_ttl_seconds(0.0, 5) == 3600


# ---------------------------------------------------------------------------
# Rate limiting across replicas
# ---------------------------------------------------------------------------
def test_without_shared_store_each_replica_has_its_own_bucket():
    """The G-11 gap, pinned: two in-process limiters = double the burst."""
    a = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=2, time_fn=Clock())
    b = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=2, time_fn=Clock())
    results = [a.allow("acme")[0], a.allow("acme")[0], b.allow("acme")[0], b.allow("acme")[0]]
    assert results == [True, True, True, True]


def test_shared_bucket_is_one_bucket_across_replicas():
    redis = FakeRedis()
    store_a, store_b = RedisCounterStore(redis), RedisCounterStore(redis)
    a = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=2, shared=store_a)
    b = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=2, shared=store_b)
    assert a.allow("acme") == (True, 0.0)
    assert b.allow("acme") == (True, 0.0)
    allowed, retry_after = a.allow("acme")
    assert allowed is False and retry_after == pytest.approx(1.0)
    assert b.allow("acme")[0] is False
    assert a.allow("globex")[0] is True  # other tenants have their own bucket
    redis.clock.t += 1.0  # refill happens on the store's clock
    assert b.allow("acme")[0] is True
    assert a.allow("acme")[0] is False


def test_shared_snapshot_reports_fleet_wide_counts():
    redis = FakeRedis()
    a = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=1, shared=RedisCounterStore(redis))
    b = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=1, shared=RedisCounterStore(redis))
    a.allow("acme")
    b.allow("acme")
    b.allow("acme")
    snap = a.snapshot()
    assert snap["backend"] == "redis"
    (row,) = snap["tenants"]
    assert (row["tenant"], row["allowed"], row["rejected"]) == ("acme", 1, 2)
    assert row["tokens_available"] == 0.0


def test_set_limit_resets_the_shared_bucket():
    redis = FakeRedis()
    a = TokenBucketLimiter(default_rate_per_sec=0.0, default_burst=1, shared=RedisCounterStore(redis))
    assert a.allow("acme")[0] and not a.allow("acme")[0]
    a.set_limit("acme", rate_per_sec=0.0, burst=3)
    assert [a.allow("acme")[0] for _ in range(4)] == [True, True, True, False]


def test_redis_outage_degrades_to_per_replica_limits():
    from app.metrics import MetricsRegistry

    metrics = MetricsRegistry()
    limiter = TokenBucketLimiter(
        default_rate_per_sec=0.0, default_burst=2, time_fn=Clock(),
        shared=RedisCounterStore(DownRedis()), metrics=metrics,
    )
    # still limited — by the local bucket — never unlimited, never raising
    assert [limiter.allow("acme")[0] for _ in range(3)] == [True, True, False]
    assert limiter.shared_errors == 3
    assert metrics.counter_value("agentgate_shared_state_errors_total", {"component": "rate_limiter"}) == 3
    snap = limiter.snapshot()  # falls back to the local view
    assert snap["tenants"][0]["allowed"] == 2


def test_api_429_is_shared_across_replicas(monkeypatch):
    """Two app instances on one Redis: the second sees the first's spend."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    redis = FakeRedis()
    clients = []
    for _ in range(2):
        app = create_app()
        gw = app.state.agentgate.gateway
        gw.shared_state = RedisCounterStore(redis)
        gw.limiter.shared = gw.shared_state
        gw.limiter.set_limit("tiny", rate_per_sec=0.0, burst=1)
        clients.append(TestClient(app))
    first = clients[0].post("/gateway/chat", json={"tenant": "tiny", "user_message": "one"})
    assert first.status_code == 200
    resp = clients[1].post("/gateway/chat", json={"tenant": "tiny", "user_message": "two"})
    assert resp.status_code == 429
    assert resp.headers["Retry-After"]
    stats = clients[1].get("/gateway/stats").json()
    assert stats["shared_state"]["backend"] == "redis"


# ---------------------------------------------------------------------------
# Budgets across replicas
# ---------------------------------------------------------------------------
def test_spend_on_one_replica_caps_the_other():
    redis = FakeRedis()
    a = _replica(RedisCounterStore(redis), budgets={"acme": 1.00})
    b = _replica(RedisCounterStore(redis), budgets={"acme": 1.00})
    _chat(a, "acme", "one")    # 0.45
    _chat(b, "acme", "two")    # 0.90 fleet-wide
    _chat(a, "acme", "three")  # starts under, lands at 1.35
    with pytest.raises(BudgetExceeded) as exc:
        _chat(b, "acme", "four")
    assert exc.value.spent_usd == pytest.approx(1.35)
    assert b.providers["stub"].calls == 1  # refused before spending
    row = b.stats()["budgets"][0]
    assert row["spent_usd"] == pytest.approx(1.35) and row["state"] == "exceeded"


def test_without_shared_store_each_replica_spends_a_full_cap():
    """The G-11 gap for budgets, pinned."""
    a = _replica(None, budgets={"acme": 1.00})
    b = _replica(None, budgets={"acme": 1.00})
    for i in range(3):
        _chat(a, "acme", f"a{i}")
        _chat(b, "acme", f"b{i}")
    assert a.budget.spent_for("acme") + b.budget.spent_for("acme") == pytest.approx(2.70)


def test_threshold_events_fire_once_for_the_fleet():
    from app import observability

    redis = FakeRedis()
    a = _replica(RedisCounterStore(redis), budgets={"acme": 1.00})
    b = _replica(RedisCounterStore(redis), budgets={"acme": 1.00})
    before = len(list(observability._recent))
    _chat(a, "acme", "one")
    _chat(b, "acme", "two")    # crosses 80% on b
    _chat(a, "acme", "three")  # a also sees >80% for the first time — must stay quiet
    kinds = [r["event"] for r in list(observability._recent)[before:] if r["event"].startswith("tenant_budget")]
    assert kinds.count("tenant_budget_warning") == 1
    assert kinds.count("tenant_budget_exceeded") == 1


def test_budget_outage_falls_back_to_local_spend():
    enforcer = BudgetEnforcer(budgets={"acme": 1.00}, shared=RedisCounterStore(DownRedis()))
    enforcer.record_spend("acme", 0.6)
    enforcer.record_spend("acme", 0.6)
    assert enforcer.spent_for("acme") == pytest.approx(1.2)
    with pytest.raises(BudgetExceeded):
        enforcer.check("acme")
    assert enforcer.shared_errors >= 3
    assert enforcer.snapshot()[0]["state"] == "exceeded"


# ---------------------------------------------------------------------------
# The real Lua script (fakeredis + lupa; skipped when not installed)
# ---------------------------------------------------------------------------
@pytest.fixture
def real_lua_redis():
    fakeredis = pytest.importorskip("fakeredis")
    pytest.importorskip("lupa")
    return fakeredis.FakeRedis()


def test_lua_token_bucket_shared_across_replicas(real_lua_redis):
    a = TokenBucketLimiter(default_rate_per_sec=0.0, default_burst=2, shared=RedisCounterStore(real_lua_redis))
    b = TokenBucketLimiter(default_rate_per_sec=0.0, default_burst=2, shared=RedisCounterStore(real_lua_redis))
    assert [a.allow("acme")[0], b.allow("acme")[0], a.allow("acme")[0], b.allow("acme")[0]] == [
        True, True, False, False,
    ]
    assert a.snapshot()["tenants"][0]["rejected"] == 2
    assert 0 < real_lua_redis.ttl("agentgate:ratelimit:acme") <= 3600


def test_lua_token_bucket_refills_fractionally(real_lua_redis):
    import time

    limiter = TokenBucketLimiter(default_rate_per_sec=4.0, default_burst=1, shared=RedisCounterStore(real_lua_redis))
    assert limiter.allow("acme")[0]
    allowed, retry_after = limiter.allow("acme")
    # The microseconds of refill between the two calls must survive
    # the reply: had the token count been truncated to an integer by
    # Redis, retry_after would be exactly 1/rate.
    assert not allowed and 0.01 <= retry_after < 0.25
    time.sleep(0.3)
    assert limiter.allow("acme")[0]


def test_lua_budget_spend_is_fleet_wide(real_lua_redis):
    a = BudgetEnforcer(budgets={"acme": 1.00}, shared=RedisCounterStore(real_lua_redis))
    b = BudgetEnforcer(budgets={"acme": 1.00}, shared=RedisCounterStore(real_lua_redis))
    a.record_spend("acme", 0.55)
    b.record_spend("acme", 0.50)
    with pytest.raises(BudgetExceeded):
        a.check("acme")
    assert b.spent_for("acme") == pytest.approx(1.05)
    assert a.shared_errors == b.shared_errors == 0
