"""Open-weight inference providers (Fireworks / Nebius / Together) via
the LiteLLM transport.

Same discipline as test_litellm_provider.py: the litellm module is a
fake in sys.modules — no network, no real keys. What is under test is
the wiring: model strings, price-table entries, route construction
(the "open-market" tenant, the Nebius rung in the acme ladder),
fallback across the market, and ledger accounting.
"""
import sys
import types

import pytest

from app.gateway import Gateway, Message
from app.gateway.models import ESTIMATED_PRICES_PER_1M, price_for
from app.gateway.providers import (
    LiteLLMProvider,
    build_providers,
    default_fireworks_model,
    default_nebius_model,
    default_together_model,
)

MSGS = [Message(role="user", content="Hello there")]
FIREWORKS_STR = "fireworks_ai/accounts/fireworks/models/llama-v3p3-70b-instruct"
NEBIUS_STR = "nebius/meta-llama/Llama-3.3-70B-Instruct"
TOGETHER_STR = "together_ai/meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo"
ALL_KEY_VARS = (
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "XAI_API_KEY",
    "OPENAI_API_KEY",
    "FIREWORKS_API_KEY",
    "NEBIUS_API_KEY",
    "TOGETHER_API_KEY",
    "GOOGLE_CLOUD_PROJECT",
    "VERTEXAI_PROJECT",
    "OLLAMA_HOST",
)


class _Usage:
    def __init__(self, prompt_tokens=10, completion_tokens=5):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens


def _response(text):
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=text))],
        usage=_Usage(),
    )


def make_fake_litellm(fail_models=(), cost_raises=False):
    calls = []

    def completion(model=None, messages=None, stream=False, stream_options=None, extra_headers=None):
        calls.append(
            {"model": model, "messages": messages, "stream": stream, "extra_headers": extra_headers}
        )
        if model in fail_models:
            raise RuntimeError("upstream is down")
        return _response(f"answer from {model}")

    def completion_cost(completion_response=None):
        if cost_raises:
            raise RuntimeError("no pricing data")
        return 0.0042

    return types.SimpleNamespace(completion=completion, completion_cost=completion_cost, calls=calls)


def make_gateway(monkeypatch, fake, keys: dict) -> Gateway:
    """A gateway whose providers come from build_providers() with only
    `keys` set in the environment — the real activation path."""
    for var in ALL_KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    for var, value in keys.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setitem(sys.modules, "litellm", fake)
    providers = build_providers()
    assert "litellm" in providers
    return Gateway(providers=providers)


# ---------------------------------------------------------------------------
# Defaults + price table
# ---------------------------------------------------------------------------
def test_default_models_are_the_same_llama_class_on_all_three():
    # Deliberate: one model class, three clouds — the comparison is
    # about the providers (price/latency/reliability), not the model.
    assert "llama" in default_fireworks_model().lower()
    assert "llama" in default_nebius_model().lower()
    assert "llama" in default_together_model().lower()
    assert default_fireworks_model() == "accounts/fireworks/models/llama-v3p3-70b-instruct"
    assert default_nebius_model() == "meta-llama/Llama-3.3-70B-Instruct"
    assert default_together_model() == "meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo"


def test_default_models_have_env_overrides(monkeypatch):
    monkeypatch.setenv("AGENTGATE_FIREWORKS_MODEL", "accounts/fireworks/models/qwen2p5-72b-instruct")
    monkeypatch.setenv("AGENTGATE_NEBIUS_MODEL", "deepseek-ai/DeepSeek-V3")
    monkeypatch.setenv("AGENTGATE_TOGETHER_MODEL", "Qwen/Qwen2.5-72B-Instruct-Turbo")
    assert default_fireworks_model() == "accounts/fireworks/models/qwen2p5-72b-instruct"
    assert default_nebius_model() == "deepseek-ai/DeepSeek-V3"
    assert default_together_model() == "Qwen/Qwen2.5-72B-Instruct-Turbo"


def test_price_table_entries_match_published_rates():
    # Published per-1M list prices (providers' pricing pages, Nov 2026)
    # — see the source comments in app/gateway/models.py.
    assert ESTIMATED_PRICES_PER_1M[("fireworks_ai", "accounts/fireworks/models/llama-v3p3-70b-instruct")] == (0.90, 0.90)
    assert ESTIMATED_PRICES_PER_1M[("nebius", "meta-llama/Llama-3.3-70B-Instruct")] == (0.13, 0.40)
    assert ESTIMATED_PRICES_PER_1M[("together_ai", "meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo")] == (0.88, 0.88)


# ---------------------------------------------------------------------------
# Per-provider dispatch through the (faked) transport
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "model_str, provider, model_name",
    [
        (FIREWORKS_STR, "fireworks_ai", "accounts/fireworks/models/llama-v3p3-70b-instruct"),
        (NEBIUS_STR, "nebius", "meta-llama/Llama-3.3-70B-Instruct"),
        (TOGETHER_STR, "together_ai", "meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo"),
    ],
)
def test_provider_dispatch_request_shape_and_normalization(monkeypatch, model_str, provider, model_name):
    fake = make_fake_litellm()
    monkeypatch.setitem(sys.modules, "litellm", fake)
    out = LiteLLMProvider().complete(MSGS, model_str, "open-market")
    # Response normalization: the OpenAI-shaped response becomes a
    # Completion with the transport's usage figures.
    assert out.text == f"answer from {model_str}"
    assert (out.tokens_in, out.tokens_out) == (10, 5)
    assert out.provider == "litellm"
    # Request shape: the exact model string, OpenAI-shaped messages,
    # and the explicit User-Agent every LiteLLM call carries.
    call = fake.calls[-1]
    assert call["model"] == model_str
    assert call["messages"] == [{"role": "user", "content": "Hello there"}]
    assert "AgentGate" in (call["extra_headers"] or {}).get("User-Agent", "")


@pytest.mark.parametrize(
    "model_str, provider, model_name",
    [
        (FIREWORKS_STR, "fireworks_ai", "accounts/fireworks/models/llama-v3p3-70b-instruct"),
        (NEBIUS_STR, "nebius", "meta-llama/Llama-3.3-70B-Instruct"),
        (TOGETHER_STR, "together_ai", "meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo"),
    ],
)
def test_provider_cost_falls_back_to_the_price_table(monkeypatch, model_str, provider, model_name):
    """Auth note: the provider keys themselves are read by LiteLLM from
    the environment (FIREWORKS_API_KEY / NEBIUS_API_KEY /
    TOGETHER_API_KEY) — there is no second credential path in this
    codebase to test. What is ours is the accounting: when the
    transport can't price a call, the local table does, per provider."""
    fake = make_fake_litellm(cost_raises=True)
    monkeypatch.setitem(sys.modules, "litellm", fake)
    out = LiteLLMProvider().complete(MSGS, model_str, "open-market")
    assert out.cost_usd == price_for(provider, model_name, 10, 5)
    assert out.cost_usd > 0


@pytest.mark.parametrize("key", ["FIREWORKS_API_KEY", "NEBIUS_API_KEY", "TOGETHER_API_KEY"])
def test_each_new_key_alone_activates_the_transport(monkeypatch, key):
    fake = make_fake_litellm()
    monkeypatch.setitem(sys.modules, "litellm", fake)
    for var in ALL_KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    assert "litellm" not in build_providers()
    monkeypatch.setenv(key, "test-key")
    assert "litellm" in build_providers()


# ---------------------------------------------------------------------------
# Routing: the open-market tenant + the ladder
# ---------------------------------------------------------------------------
def test_open_market_orders_by_price_and_dispatches(monkeypatch):
    fake = make_fake_litellm()
    gateway = make_gateway(
        monkeypatch,
        fake,
        {"FIREWORKS_API_KEY": "fw", "NEBIUS_API_KEY": "nb", "TOGETHER_API_KEY": "tg"},
    )
    route = gateway.route_for("open-market")
    # Price order from the table: Nebius ($0.13/$0.40) -> Together
    # ($0.88) -> Fireworks ($0.90) -> mock tail.
    assert route.primary == ("litellm", NEBIUS_STR)
    assert route.fallback == [("litellm", TOGETHER_STR), ("litellm", FIREWORKS_STR), ("mock", "mock-1")]

    out = gateway.chat("open-market", MSGS)
    assert out.model == NEBIUS_STR
    entry = gateway.ledger[-1]
    assert (entry.provider, entry.model, entry.ok) == ("litellm", NEBIUS_STR, True)


def test_open_market_with_a_subset_of_keys(monkeypatch):
    fake = make_fake_litellm()
    gateway = make_gateway(monkeypatch, fake, {"FIREWORKS_API_KEY": "fw"})
    route = gateway.route_for("open-market")
    assert route.primary == ("litellm", FIREWORKS_STR)
    assert route.fallback == [("mock", "mock-1")]


def test_open_market_absent_without_any_new_key(monkeypatch):
    fake = make_fake_litellm()
    gateway = make_gateway(monkeypatch, fake, {"GEMINI_API_KEY": "g"})
    # No open-market tenant: an unknown tenant falls back to '*'.
    assert gateway.route_for("open-market") == gateway.route_for("some-other-tenant")


def test_open_market_falls_through_the_market_on_failure(monkeypatch):
    """Graceful degradation, market edition: Nebius down -> Together
    serves; both attempts are in the ledger."""
    fake = make_fake_litellm(fail_models={NEBIUS_STR})
    gateway = make_gateway(
        monkeypatch, fake, {"NEBIUS_API_KEY": "nb", "TOGETHER_API_KEY": "tg"}
    )
    out = gateway.chat("open-market", MSGS)
    assert out.model == TOGETHER_STR
    failed = [e for e in gateway.ledger if not e.ok]
    assert failed and all(e.model == NEBIUS_STR for e in failed)
    assert gateway.ledger[-1].ok and gateway.ledger[-1].model == TOGETHER_STR


def test_nebius_joins_the_acme_ladder_above_gemini(monkeypatch):
    fake = make_fake_litellm()
    gateway = make_gateway(monkeypatch, fake, {"GROQ_API_KEY": "gq", "NEBIUS_API_KEY": "nb"})
    acme = gateway.route_for("acme")
    assert acme.primary == ("litellm", "groq/openai/gpt-oss-120b")
    # The cheapest paid rung sits directly above the free one.
    assert acme.fallback[0] == ("litellm", NEBIUS_STR)
    assert acme.fallback[1] == ("litellm", "gemini/gemini-3.8-flash")


def test_ladder_without_nebius_is_unchanged(monkeypatch):
    fake = make_fake_litellm()
    gateway = make_gateway(monkeypatch, fake, {"GROQ_API_KEY": "gq"})
    acme = gateway.route_for("acme")
    assert acme.fallback[0] == ("litellm", "gemini/gemini-3.8-flash")
