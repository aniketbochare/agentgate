import pytest

from app.gateway import Gateway, Message, MockProvider, ProviderError, Route
from app.gateway.models import estimate_tokens, price_for


def make_gateway() -> Gateway:
    return Gateway(providers={"mock": MockProvider()})


def test_default_route_uses_mock():
    gw = make_gateway()
    completion = gw.chat("acme", [Message(role="user", content="hello there")])
    assert completion.provider == "mock"
    assert completion.model == "mock-1"
    assert completion.tokens_in > 0 and completion.tokens_out > 0
    assert completion.cost_usd > 0


def test_fallback_after_primary_failure():
    gw = make_gateway()
    completion = gw.chat("flaky", [Message(role="user", content="are you up?")])
    # Primary (mock-unstable) is down; the fallback mock-1 must answer.
    assert completion.model == "mock-1"
    errors = [e for e in gw.ledger if not e.ok]
    assert errors and all(e.model == "mock-unstable" for e in errors)


def test_all_providers_fail_raises():
    gw = make_gateway()
    gw.set_route("doomed", Route(primary=("mock", "mock-unstable")))
    with pytest.raises(ProviderError):
        gw.chat("doomed", [Message(role="user", content="hello")])


def test_custom_route_is_used():
    gw = make_gateway()
    gw.set_route("acme", Route(primary=("mock", "mock-1")))
    assert gw.route_for("acme").primary == ("mock", "mock-1")
    assert gw.route_for("unknown-tenant").primary == ("mock", "mock-1")  # '*' default


def test_ledger_cost_math():
    gw = make_gateway()
    messages = [Message(role="user", content="cost check please")]
    completion = gw.chat("acme", messages)
    entry = gw.ledger[-1]
    expected_tokens_in = estimate_tokens("cost check please")
    assert entry.tokens_in == expected_tokens_in
    assert entry.cost_usd == price_for("mock", "mock-1", entry.tokens_in, entry.tokens_out)
    assert entry.cost_usd == completion.cost_usd
    assert entry.ok


def test_stats_aggregation_and_error_rate():
    gw = make_gateway()
    gw.chat("acme", [Message(role="user", content="one")])
    gw.chat("acme", [Message(role="user", content="two")])
    gw.chat("flaky", [Message(role="user", content="three")])
    stats = gw.stats()
    assert stats["total_requests"] == len(gw.ledger)
    acme = next(g for g in stats["groups"] if g["tenant"] == "acme")
    assert acme["requests"] == 2
    assert acme["errors"] == 0
    assert acme["error_rate"] == 0.0
    assert acme["cost_usd"] > 0
    unstable = next(g for g in stats["groups"] if g["model"] == "mock-unstable")
    assert unstable["error_rate"] == 1.0


def test_mock_is_deterministic():
    gw = make_gateway()
    a = gw.chat("acme", [Message(role="user", content="same input")])
    b = gw.chat("acme", [Message(role="user", content="same input")])
    assert a.text == b.text
    assert a.cost_usd == b.cost_usd
    assert a.latency_ms == b.latency_ms
