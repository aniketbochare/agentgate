"""Circuit breaker, rate limiter and response cache."""
import pytest
from fastapi.testclient import TestClient

from app.gateway import Gateway, Message, MockProvider, ProviderError, Route
from app.gateway.breaker import CircuitBreaker
from app.gateway.cache import ResponseCache, make_cache_key
from app.gateway.limiter import TokenBucketLimiter
from app.gateway.models import Completion
from app.main import create_app


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# Circuit breaker (unit)
# ---------------------------------------------------------------------------
def test_breaker_opens_after_threshold_and_rejects():
    clock = FakeClock()
    breaker = CircuitBreaker("mock", "m", failure_threshold=2, cooldown_seconds=30.0, time_fn=clock)
    assert breaker.allow_request()
    breaker.record_failure()
    assert breaker.state == "closed"
    breaker.record_failure()
    assert breaker.state == "open"
    assert not breaker.allow_request()
    assert breaker.rejected_requests == 1


def test_breaker_half_open_probe_success_closes():
    clock = FakeClock()
    breaker = CircuitBreaker("mock", "m", failure_threshold=1, cooldown_seconds=30.0, time_fn=clock)
    breaker.record_failure()
    assert breaker.state == "open"
    clock.advance(29.0)
    assert not breaker.allow_request()  # still cooling down
    clock.advance(1.0)
    assert breaker.allow_request()  # the one probe
    assert breaker.state == "half_open"
    assert not breaker.allow_request()  # no second concurrent probe
    breaker.record_success()
    assert breaker.state == "closed"
    assert breaker.consecutive_failures == 0


def test_breaker_half_open_probe_failure_reopens():
    clock = FakeClock()
    breaker = CircuitBreaker("mock", "m", failure_threshold=1, cooldown_seconds=10.0, time_fn=clock)
    breaker.record_failure()
    clock.advance(10.0)
    assert breaker.allow_request()
    breaker.record_failure()
    assert breaker.state == "open"
    assert breaker.opened_count == 2
    assert not breaker.allow_request()


# ---------------------------------------------------------------------------
# Circuit breaker (gateway integration)
# ---------------------------------------------------------------------------
def test_gateway_breaker_skips_open_primary():
    clock = FakeClock()
    gw = Gateway(providers={"mock": MockProvider()}, breaker_threshold=3, breaker_cooldown_seconds=30.0, time_fn=clock)
    msgs = [Message(role="user", content="ping")]
    gw.chat("flaky", msgs)  # 2 failures on mock-unstable, fallback answers
    gw.chat("flaky", msgs)  # 1 more failure trips the breaker (3), fallback answers
    errors_before = len([e for e in gw.ledger if not e.ok])
    assert errors_before == 3
    completion = gw.chat("flaky", msgs)  # breaker open: primary not even attempted
    assert completion.model == "mock-1"
    assert len([e for e in gw.ledger if not e.ok]) == 3  # no new attempts recorded
    snap = next(b for b in gw.stats()["circuit_breakers"] if b["model"] == "mock-unstable")
    assert snap["state"] == "open"
    assert snap["rejected_requests"] >= 1


class FlakyProvider:
    """Fails `fail_times` times, then succeeds — for half-open recovery."""

    name = "flaky-provider"

    def __init__(self, fail_times: int):
        self.fail_times = fail_times
        self.calls = 0

    def complete(self, messages, model, tenant):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ProviderError("still down")
        return Completion(
            text="recovered", provider=self.name, model=model,
            tokens_in=5, tokens_out=2, cost_usd=0.001, latency_ms=1.0,
        )


def test_gateway_breaker_half_open_recovers():
    clock = FakeClock()
    provider = FlakyProvider(fail_times=2)
    gw = Gateway(
        providers={"flaky-provider": provider},
        routes={"*": Route(primary=("flaky-provider", "m"))},
        breaker_threshold=2,
        breaker_cooldown_seconds=30.0,
        time_fn=clock,
    )
    with pytest.raises(ProviderError):
        gw.chat("acme", [Message(role="user", content="hi")])  # 2 attempts fail -> breaker opens
    with pytest.raises(ProviderError):
        gw.chat("acme", [Message(role="user", content="hi")])  # open: skipped, no provider call
    assert provider.calls == 2
    clock.advance(31.0)
    completion = gw.chat("acme", [Message(role="user", content="hi")])  # half-open probe succeeds
    assert completion.text == "recovered"
    snap = gw.stats()["circuit_breakers"][0]
    assert snap["state"] == "closed"


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------
def test_token_bucket_allows_burst_then_denies_with_retry_after():
    clock = FakeClock()
    limiter = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=2, time_fn=clock)
    assert limiter.allow("acme") == (True, 0.0)
    assert limiter.allow("acme") == (True, 0.0)
    allowed, retry_after = limiter.allow("acme")
    assert not allowed
    assert retry_after == pytest.approx(1.0)
    clock.advance(1.0)
    assert limiter.allow("acme")[0] is True


def test_token_bucket_is_per_tenant_and_refills_are_capped():
    clock = FakeClock()
    limiter = TokenBucketLimiter(default_rate_per_sec=1.0, default_burst=1, time_fn=clock)
    assert limiter.allow("acme")[0]
    assert not limiter.allow("acme")[0]
    assert limiter.allow("other")[0]  # separate bucket
    clock.advance(100.0)  # long idle must not stockpile more than burst
    assert limiter.allow("acme")[0]
    assert not limiter.allow("acme")[0]
    snap = limiter.snapshot()
    acme = next(t for t in snap["tenants"] if t["tenant"] == "acme")
    assert acme["allowed"] == 2 and acme["rejected"] == 2


def test_rate_limit_returns_429_with_retry_after_header():
    app = create_app()
    client = TestClient(app)
    app.state.agentgate.gateway.limiter.set_limit("tiny", rate_per_sec=0.0, burst=1)
    first = client.post("/gateway/chat", json={"tenant": "tiny", "user_message": "one"})
    assert first.status_code == 200
    second = client.post("/gateway/chat", json={"tenant": "tiny", "user_message": "two"})
    assert second.status_code == 429
    assert second.headers["Retry-After"] == "60"
    body = second.json()
    assert body["error"] == "rate_limited"
    assert body["tenant"] == "tiny"
    # A different tenant is unaffected.
    other = client.post("/gateway/chat", json={"tenant": "roomy", "user_message": "hi"})
    assert other.status_code == 200


# ---------------------------------------------------------------------------
# Response cache
# ---------------------------------------------------------------------------
def test_cache_key_changes_with_prompt_version():
    msgs = [Message(role="user", content="hi")]
    k1 = make_cache_key("acme", "support", 1, msgs, "mock-1")
    k2 = make_cache_key("acme", "support", 2, msgs, "mock-1")
    k3 = make_cache_key("acme", "support", 1, msgs, "mock-1")
    assert k1 != k2
    assert k1 == k3


def test_cache_ttl_expiry_and_counters():
    clock = FakeClock()
    cache = ResponseCache(ttl_seconds=10.0, time_fn=clock)
    completion = Completion("text", "mock", "mock-1", 3, 4, 0.001, 5.0)
    assert cache.get("k") is None
    cache.put("k", completion)
    assert cache.get("k").text == "text"
    clock.advance(11.0)
    assert cache.get("k") is None
    snap = cache.snapshot()
    assert snap["hits"] == 1 and snap["misses"] == 2 and snap["size"] == 0


def test_gateway_cache_hit_is_free_and_ledgered():
    gw = Gateway(providers={"mock": MockProvider()})
    msgs = [Message(role="user", content="cache me")]
    first = gw.chat("acme", msgs, cache_key="key-1")
    second = gw.chat("acme", msgs, cache_key="key-1")
    assert not first.cached and first.cost_usd > 0
    assert second.cached and second.cost_usd == 0.0
    assert second.text == first.text
    hits = [e for e in gw.ledger if e.cached]
    assert len(hits) == 1 and hits[0].cost_usd == 0.0
    stats = gw.stats()
    assert stats["cache"]["hits"] == 1
    group = next(g for g in stats["groups"] if g["tenant"] == "acme")
    assert group["cache_hits"] == 1


def test_gateway_cache_bypass_still_stores():
    gw = Gateway(providers={"mock": MockProvider()})
    msgs = [Message(role="user", content="cache me")]
    gw.chat("acme", msgs, cache_key="key-1")
    bypassed = gw.chat("acme", msgs, cache_key="key-1", use_cache=False)
    assert not bypassed.cached and bypassed.cost_usd > 0
    after = gw.chat("acme", msgs, cache_key="key-1")
    assert after.cached  # the bypassed call refreshed the entry


def test_chat_over_http_caches_and_reports_hit():
    client = TestClient(create_app())
    payload = {"tenant": "cachetest", "user_message": "what is the refund policy?"}
    first = client.post("/gateway/chat", json=payload).json()
    second = client.post("/gateway/chat", json=payload).json()
    assert first["cache_hit"] is False and first["cost_usd"] > 0
    assert second["cache_hit"] is True and second["cost_usd"] == 0.0
    assert second["text"] == first["text"]
    stats = client.get("/gateway/stats").json()
    assert stats["cache"]["hits"] == 1
    no_cache = client.post("/gateway/chat", json={**payload, "cache": False}).json()
    assert no_cache["cache_hit"] is False and no_cache["cost_usd"] > 0
    other = client.post("/gateway/chat", json={"tenant": "cachetest", "user_message": "a different question"}).json()
    assert other["cache_hit"] is False
