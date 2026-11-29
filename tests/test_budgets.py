"""Per-tenant budget caps (ADR 0016, gap G-1).

The claim under test: a tenant with a configured budget is refused
*before* spending once its ledgered spend reaches the cap — with a
warning crossing at 80% — while an uncapped tenant, a tenant under
its cap, and a $0 cache hit are all unaffected. With no budgets
configured anywhere, behaviour is exactly the pre-chapter behaviour.

The dollar figures are small and exact on purpose: a stub provider
charges a fixed $0.45 per call, so spend after n calls is n × 0.45
and every threshold crossing is deterministic.
"""
import pytest
from fastapi.testclient import TestClient

from app.gateway import (
    BaseProvider,
    BudgetExceeded,
    Completion,
    Gateway,
    Message,
    MockProvider,
    Route,
    parse_tenant_budgets,
)
from app.main import create_app

ADMIN_KEY = "admin-key-999"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
ACME_KEY = "acme-key-111"
ACME = {"Authorization": f"Bearer {ACME_KEY}"}


class FixedCostProvider(BaseProvider):
    """Charges exactly `cost` per completion, whatever the prompt."""

    name = "stub"

    def __init__(self, cost: float = 0.45):
        self.cost = cost
        self.calls = 0

    def complete(self, messages, model, tenant):
        self.calls += 1
        return Completion(
            text="stub answer",
            provider=self.name,
            model=model,
            tokens_in=10,
            tokens_out=10,
            cost_usd=self.cost,
            latency_ms=1.0,
        )


def _gateway(cost: float = 0.45, budgets=None) -> Gateway:
    provider = FixedCostProvider(cost)
    gateway = Gateway(
        providers={"stub": provider},
        routes={"*": Route(primary=("stub", "stub-1"))},
        budgets=budgets,
    )
    return gateway


def _chat(gateway: Gateway, tenant: str, text: str = "hello", **kwargs):
    return gateway.chat(tenant, [Message(role="user", content=text)], **kwargs)


# ---------------------------------------------------------------------------
# Parsing + the no-config posture
# ---------------------------------------------------------------------------
def test_parse_tenant_budgets_skips_malformed():
    assert parse_tenant_budgets("acme=25.00,globex=10.5") == {"acme": 25.0, "globex": 10.5}
    assert parse_tenant_budgets("acme=-5,badpair,globex=abc,=9") == {}
    assert parse_tenant_budgets("") == {}
    assert parse_tenant_budgets(None) == {}


def test_no_budgets_configured_behaviour_unchanged():
    gateway = _gateway(budgets=None)
    for _ in range(5):
        _chat(gateway, "acme")
    assert gateway.budget.snapshot() == []
    assert gateway.stats()["budgets"] == []


def test_budgets_from_env(monkeypatch):
    monkeypatch.setenv("AGENTGATE_TENANT_BUDGETS", "acme=0.90")
    gateway = Gateway(providers={"mock": MockProvider()}, routes={"*": Route(primary=("mock", "mock-1"))})
    assert gateway.budget.budget_for("acme") == 0.90
    assert gateway.budget.budget_for("globex") is None


# ---------------------------------------------------------------------------
# Enforcement at the gateway
# ---------------------------------------------------------------------------
def test_under_cap_serves_and_spend_accumulates_from_ledger():
    gateway = _gateway(budgets={"acme": 1.00})
    _chat(gateway, "acme")
    _chat(gateway, "acme")
    assert gateway.budget.spent_for("acme") == pytest.approx(0.90)
    row = gateway.stats()["budgets"][0]
    assert row["tenant"] == "acme"
    assert row["spent_usd"] == pytest.approx(0.90)
    assert row["state"] == "warning"  # 90% crosses the 80% warning threshold


def test_at_cap_rejects_before_spending_and_other_tenant_unaffected():
    provider_gateway = _gateway(budgets={"acme": 0.90})
    _chat(provider_gateway, "acme")
    _chat(provider_gateway, "acme")  # spent exactly 0.90 = the cap
    with pytest.raises(BudgetExceeded) as exc:
        _chat(provider_gateway, "acme")
    assert exc.value.spent_usd == pytest.approx(0.90)
    assert exc.value.budget_usd == 0.90
    # The rejection happened pre-flight: no third provider call, no
    # third ledger charge.
    assert provider_gateway.providers["stub"].calls == 2
    # A tenant with no budget is not the capped tenant's problem.
    _chat(provider_gateway, "globex")
    assert provider_gateway.providers["stub"].calls == 3


def test_call_starting_under_cap_completes_even_when_it_lands_over():
    gateway = _gateway(budgets={"acme": 1.00})
    _chat(gateway, "acme")
    _chat(gateway, "acme")  # 0.90 spent, under the cap
    _chat(gateway, "acme")  # starts under, lands at 1.35 — allowed, ledgered
    assert gateway.budget.spent_for("acme") == pytest.approx(1.35)
    with pytest.raises(BudgetExceeded):
        _chat(gateway, "acme")


def test_cache_hit_is_served_even_with_budget_exhausted():
    gateway = Gateway(
        providers={"mock": MockProvider()},
        routes={"*": Route(primary=("mock", "mock-1"))},
        budgets={"acme": 0.000001},
    )
    messages = [Message(role="user", content="hello world")]
    from app.gateway import make_cache_key

    key = make_cache_key("acme", None, None, messages, "mock-1")
    first = gateway.chat("acme", messages, cache_key=key)
    assert not first.cached
    assert gateway.budget.spent_for("acme") > 0.000001  # budget is spent
    # Same call again: a $0 cache hit, served despite the exhausted budget.
    second = gateway.chat("acme", messages, cache_key=key)
    assert second.cached
    # A *new* call is refused.
    with pytest.raises(BudgetExceeded):
        gateway.chat("acme", [Message(role="user", content="a different question")])


def test_streaming_preflight_rejection_is_a_terminal_error_event():
    gateway = _gateway(cost=0.45, budgets={"acme": 0.50})
    events = list(gateway.chat_stream("acme", [Message(role="user", content="hi")]))
    assert events[-1]["type"] == "done"
    events = list(gateway.chat_stream("acme", [Message(role="user", content="hi again")]))
    # spent 0.45, projection is small but the *next* call after this
    # one is what the cap stops — this stream starts under the cap.
    assert events[-1]["type"] == "done"
    events = list(gateway.chat_stream("acme", [Message(role="user", content="third")]))
    assert events[-1]["type"] == "error"
    assert events[-1]["error"] == "budget_exceeded"
    assert not any(e["type"] == "token" for e in events)  # nothing was served


def test_warning_and_cap_events_fire_once_each():
    from app import observability

    gateway = _gateway(budgets={"acme": 1.00})
    before = len(list(observability._recent))
    _chat(gateway, "acme")
    _chat(gateway, "acme")  # crosses 80% (0.90)
    _chat(gateway, "acme")  # crosses the cap (1.35)
    _chat_events = [r for r in list(observability._recent)[before:] if r["event"].startswith("tenant_budget")]
    kinds = [r["event"] for r in _chat_events]
    assert kinds.count("tenant_budget_warning") == 1
    assert kinds.count("tenant_budget_exceeded") == 1


# ---------------------------------------------------------------------------
# The API surface: 402, and the tenant-filtered stats view
# ---------------------------------------------------------------------------
@pytest.fixture()
def budget_client(monkeypatch):
    monkeypatch.setenv("AGENTGATE_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("AGENTGATE_TENANT_BUDGETS", "acme=0.000005")
    monkeypatch.delenv("AGENTGATE_TENANT_KEYS", raising=False)
    return TestClient(create_app())


def test_api_chat_returns_402_at_cap(budget_client):
    body = {"tenant": "acme", "user_message": "first question", "cache": False}
    assert budget_client.post("/gateway/chat", json=body).status_code == 200
    resp = budget_client.post(
        "/gateway/chat", json={"tenant": "acme", "user_message": "second question", "cache": False}
    )
    assert resp.status_code == 402
    detail = resp.json()["detail"]
    assert detail["error"] == "budget_exceeded"
    assert detail["budget_usd"] == 0.000005
    # An uncapped tenant still chats.
    ok = budget_client.post(
        "/gateway/chat", json={"tenant": "globex", "user_message": "hello", "cache": False}
    )
    assert ok.status_code == 200


def test_api_stats_show_budget_state_and_tenant_view_filters_it(monkeypatch):
    monkeypatch.setenv("AGENTGATE_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("AGENTGATE_TENANT_KEYS", "acme=acme-key-111,globex=globex-key-222")
    monkeypatch.setenv("AGENTGATE_TENANT_BUDGETS", "acme=10.00,globex=20.00")
    client = TestClient(create_app())
    admin_stats = client.get("/gateway/stats", headers=ADMIN).json()
    assert {b["tenant"] for b in admin_stats["budgets"]} == {"acme", "globex"}
    acme_stats = client.get("/gateway/stats", headers=ACME).json()
    assert [b["tenant"] for b in acme_stats["budgets"]] == ["acme"]
    assert acme_stats["budgets"][0]["budget_usd"] == 10.00
