"""LiteLLM transport: dispatch, fallback, breaker interaction, ledger.

The litellm module is replaced with a fake in sys.modules — no network,
no real package calls. The point under test is the layering: AgentGate's
router owns policy; LiteLLM only carries the hop.
"""
import sys
import types

import pytest

from app.gateway import Gateway, Message, MockProvider, ProviderError
from app.gateway.models import price_for
from app.gateway.providers import LiteLLMProvider, build_providers

MSGS = [Message(role="user", content="Hello there")]
GEMINI_STR = "gemini/gemini-3.8-flash"
CLAUDE_STR = "anthropic/claude-haiku-4-5"


class _Usage:
    def __init__(self, prompt_tokens=10, completion_tokens=5):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens


def _response(text):
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=text))],
        usage=_Usage(),
    )


def make_fake_litellm(fail_models=(), cost=0.0042, cost_raises=False):
    calls = []

    def completion(model=None, messages=None, stream=False, stream_options=None, extra_headers=None):
        calls.append(
            {"model": model, "messages": messages, "stream": stream, "extra_headers": extra_headers}
        )
        if model in fail_models:
            raise RuntimeError("upstream is down")
        if stream:
            chunks = [
                types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="Hel"))], usage=None
                ),
                types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="lo"))], usage=None
                ),
                types.SimpleNamespace(choices=[], usage=_Usage(10, 5)),
            ]
            return iter(chunks)
        return _response(f"answer from {model}")

    def completion_cost(completion_response=None):
        if cost_raises:
            raise RuntimeError("no pricing data")
        return cost

    return types.SimpleNamespace(completion=completion, completion_cost=completion_cost, calls=calls)


@pytest.fixture()
def fake_litellm(monkeypatch):
    fake = make_fake_litellm()
    monkeypatch.setitem(sys.modules, "litellm", fake)
    return fake


def make_gateway(fake, **kwargs) -> Gateway:
    return Gateway(providers={"litellm": LiteLLMProvider(), "mock": MockProvider()}, **kwargs)


def test_litellm_tenant_route_dispatches_model_string(fake_litellm):
    gateway = make_gateway(fake_litellm)
    route = gateway.route_for("acme")
    assert route.primary == ("litellm", GEMINI_STR)
    assert route.fallback[0] == ("litellm", CLAUDE_STR)

    out = gateway.chat("acme", MSGS)
    assert out.provider == "litellm"
    assert out.model == GEMINI_STR
    assert out.text == f"answer from {GEMINI_STR}"
    # Cost came from litellm.completion_cost and landed in the ledger.
    assert out.cost_usd == 0.0042
    entry = gateway.ledger[-1]
    assert (entry.provider, entry.model, entry.ok) == ("litellm", GEMINI_STR, True)
    assert entry.cost_usd == 0.0042
    assert fake_litellm.calls[0]["model"] == GEMINI_STR


def test_litellm_example_tenant_routes(fake_litellm):
    gateway = make_gateway(fake_litellm)
    assert gateway.route_for("globex").primary == ("litellm", "xai/grok-4")
    assert gateway.route_for("globex").fallback[0] == ("litellm", GEMINI_STR)
    assert gateway.route_for("initech").primary == ("litellm", CLAUDE_STR)


def test_litellm_fallback_to_next_chain_entry(monkeypatch):
    fake = make_fake_litellm(fail_models={GEMINI_STR})
    monkeypatch.setitem(sys.modules, "litellm", fake)
    gateway = make_gateway(fake)
    out = gateway.chat("acme", MSGS)
    assert out.model == CLAUDE_STR
    assert out.text == f"answer from {CLAUDE_STR}"
    failed = [e for e in gateway.ledger if not e.ok]
    assert failed and failed[0].model == GEMINI_STR
    assert gateway.ledger[-1].ok and gateway.ledger[-1].model == CLAUDE_STR


def test_litellm_failure_opens_breaker(monkeypatch):
    fake = make_fake_litellm(fail_models={GEMINI_STR})
    monkeypatch.setitem(sys.modules, "litellm", fake)
    gateway = make_gateway(fake, breaker_threshold=1)
    gateway.chat("acme", MSGS)
    assert gateway.breakers.state_for("litellm", GEMINI_STR) == "open"
    stats = gateway.stats()
    states = {(b["provider"], b["model"]): b["state"] for b in stats["circuit_breakers"]}
    assert states[("litellm", GEMINI_STR)] == "open"


def test_litellm_cost_falls_back_to_local_price_table(monkeypatch):
    fake = make_fake_litellm(cost_raises=True)
    monkeypatch.setitem(sys.modules, "litellm", fake)
    out = LiteLLMProvider().complete(MSGS, GEMINI_STR, "acme")
    assert out.cost_usd == price_for("gemini", "gemini-3.8-flash", 10, 5)


def test_litellm_exception_becomes_provider_error(monkeypatch):
    fake = make_fake_litellm(fail_models={GEMINI_STR})
    monkeypatch.setitem(sys.modules, "litellm", fake)
    with pytest.raises(ProviderError):
        LiteLLMProvider().complete(MSGS, GEMINI_STR, "acme")


def test_litellm_streaming(fake_litellm):
    gen = LiteLLMProvider().stream_complete(MSGS, GEMINI_STR, "acme")
    chunks = []
    completion = None
    try:
        while True:
            chunks.append(next(gen))
    except StopIteration as stop:
        completion = stop.value
    assert chunks == ["Hel", "lo"]
    assert completion is not None
    assert completion.text == "Hello"
    assert (completion.tokens_in, completion.tokens_out) == (10, 5)
    assert completion.provider == "litellm"


def test_litellm_joins_build_providers_only_with_a_key(monkeypatch):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert "litellm" not in build_providers()
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert "litellm" in build_providers()


# ---------------------------------------------------------------------------
# Groq: the free, open-weight first hop of the cost ladder
# ---------------------------------------------------------------------------
def _groq_gateway(monkeypatch, **gateway_kwargs) -> Gateway:
    # Isolate from any keys in the ambient environment: Groq only.
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    providers = build_providers()
    assert "litellm" in providers  # GROQ_API_KEY alone activates the transport
    return Gateway(providers=providers, **gateway_kwargs)


def test_groq_cost_ladder_on_acme_and_default(monkeypatch):
    gateway = _groq_gateway(monkeypatch)
    acme = gateway.route_for("acme")
    # Free open-weight -> credit-backed Gemini -> premium Claude -> Grok.
    assert acme.primary == ("litellm", "groq/openai/gpt-oss-120b")
    assert acme.fallback == [
        ("litellm", "gemini/gemini-3.8-flash"),
        ("litellm", "anthropic/claude-haiku-4-5"),
        ("litellm", "xai/grok-4"),
        ("mock", "mock-1"),
    ]
    # The default route gets the free hop in front too.
    assert gateway.route_for("some-tenant").primary == ("litellm", "groq/openai/gpt-oss-120b")
    # The open-weight-only tenant: both LLM hops are Groq models.
    ow = gateway.route_for("open-weight")
    assert ow.primary == ("litellm", "groq/openai/gpt-oss-120b")
    assert ow.fallback[0] == ("litellm", "groq/openai/gpt-oss-20b")


def test_groq_model_env_override(monkeypatch):
    monkeypatch.setenv("AGENTGATE_GROQ_MODEL", "qwen/qwen3.8-27b")
    gateway = _groq_gateway(monkeypatch)
    assert gateway.route_for("acme").primary == ("litellm", "groq/qwen/qwen3.8-27b")


def test_groq_free_tier_costs_zero_in_ledger(monkeypatch):
    """Even if completion_cost quotes a list price, Groq here is the
    free tier: the ledger records $0."""
    fake = make_fake_litellm(cost=0.42)
    monkeypatch.setitem(sys.modules, "litellm", fake)
    gateway = _groq_gateway(monkeypatch)
    comp = gateway.chat("acme", MSGS)
    assert comp.provider == "litellm"
    assert comp.model == "groq/openai/gpt-oss-120b"
    assert comp.cost_usd == 0.0
    assert sum(e.cost_usd for e in gateway.ledger) == 0.0


def test_litellm_calls_send_user_agent(fake_litellm):
    """Groq sits behind Cloudflare (403 error 1010 on default client
    user-agents): every LiteLLM call must carry our explicit header."""
    provider = LiteLLMProvider()
    provider.complete(MSGS, "groq/openai/gpt-oss-120b", "acme")
    headers = fake_litellm.calls[-1].get("extra_headers") or {}
    assert "AgentGate" in headers.get("User-Agent", "")
