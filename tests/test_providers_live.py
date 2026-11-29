"""Phase 2 providers: Anthropic, xAI, Gemini key handling, routing order.

No network anywhere: HTTP is faked by monkeypatching httpx, and keyless
providers must fail with ProviderError (which is what triggers gateway
fallback in production).
"""
import contextlib

import httpx
import pytest

from app.gateway import Gateway, Message, ProviderError
from app.gateway.providers import (
    AnthropicProvider,
    GeminiProvider,
    OpenAIProvider,
    XAIProvider,
    build_providers,
    default_gemini_model,
)

MSGS = [Message(role="user", content="Hello there")]


class FakeResp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def test_anthropic_without_key_raises_provider_error():
    with pytest.raises(ProviderError):
        AnthropicProvider(api_key="").complete(MSGS, "claude-haiku-4-5", "t")


def test_anthropic_complete_parses_messages_api(monkeypatch):
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json)
        return FakeResp(
            {
                "content": [{"type": "text", "text": "Hello from Claude"}],
                "usage": {"input_tokens": 11, "output_tokens": 4},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = AnthropicProvider(api_key="sk-ant-test").complete(MSGS, "claude-haiku-4-5", "t")
    assert out.text == "Hello from Claude"
    assert out.provider == "anthropic"
    assert (out.tokens_in, out.tokens_out) == (11, 4)
    assert out.cost_usd > 0
    # The Messages API shape: key header + version header + system split out.
    assert captured["headers"]["x-api-key"] == "sk-ant-test"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["json"]["messages"] == [{"role": "user", "content": "Hello there"}]


def test_anthropic_stream_parses_typed_sse_events(monkeypatch):
    lines = [
        'data: {"type": "message_start", "message": {"usage": {"input_tokens": 9}}}',
        'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}}',
        'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": " world"}}',
        'data: {"type": "message_delta", "usage": {"output_tokens": 3}}',
    ]

    @contextlib.contextmanager
    def fake_stream(method, url, headers=None, json=None, timeout=None):
        class Resp:
            def raise_for_status(self):
                pass

            def iter_lines(self):
                return iter(lines)

        yield Resp()

    monkeypatch.setattr(httpx, "stream", fake_stream)
    gen = AnthropicProvider(api_key="sk-ant-test").stream_complete(MSGS, "claude-haiku-4-5", "t")
    chunks = []
    completion = None
    try:
        while True:
            chunks.append(next(gen))
    except StopIteration as stop:
        completion = stop.value
    assert chunks == ["Hello", " world"]
    assert completion is not None
    assert completion.text == "Hello world"
    assert (completion.tokens_in, completion.tokens_out) == (9, 3)


def test_xai_is_openai_shaped_with_own_identity(monkeypatch):
    assert XAIProvider.URL == "https://api.x.ai/v1/chat/completions"
    assert XAIProvider.KEY_ENV == "XAI_API_KEY"
    assert XAIProvider(api_key="x").name == "xai"

    def fake_post(url, headers=None, json=None, timeout=None):
        assert url == "https://api.x.ai/v1/chat/completions"
        return FakeResp(
            {
                "choices": [{"message": {"content": "Hello from Grok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 4},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = XAIProvider(api_key="xai-test").complete(MSGS, "grok-4", "t")
    assert out.text == "Hello from Grok"
    assert out.provider == "xai"
    assert isinstance(XAIProvider(api_key="x"), OpenAIProvider)


def test_xai_without_key_raises_provider_error():
    with pytest.raises(ProviderError):
        XAIProvider(api_key="").complete(MSGS, "grok-4", "t")


def test_gemini_accepts_google_api_key_alias(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    assert GeminiProvider().api_key == "google-key"


def test_gemini_complete_parses_response(monkeypatch):
    def fake_post(url, params=None, json=None, timeout=None):
        assert params == {"key": "g-key"}
        return FakeResp(
            {
                "candidates": [{"content": {"parts": [{"text": "Hello from Gemini"}]}}],
                "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 4},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = GeminiProvider(api_key="g-key").complete(MSGS, "gemini-3.8-flash", "t")
    assert out.text == "Hello from Gemini"
    assert (out.tokens_in, out.tokens_out) == (7, 4)


def test_default_gemini_model_is_38_flash_and_configurable(monkeypatch):
    monkeypatch.delenv("AGENTGATE_GEMINI_MODEL", raising=False)
    assert default_gemini_model() == "gemini-3.8-flash"
    monkeypatch.setenv("AGENTGATE_GEMINI_MODEL", "gemini-3.8-pro")
    assert default_gemini_model() == "gemini-3.8-pro"


def test_build_providers_and_gemini_first_routing(monkeypatch):
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert set(build_providers()) == {"mock"}

    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.setenv("XAI_API_KEY", "x")
    providers = build_providers()
    assert {"mock", "gemini", "anthropic", "xai"} <= set(providers)

    gateway = Gateway(providers=providers)
    route = gateway.route_for("some-unlisted-tenant")
    # The user's order on the default route: Gemini -> Claude -> Grok -> mock.
    assert route.primary == ("gemini", "gemini-3.8-flash")
    assert route.fallback == [
        ("anthropic", "claude-haiku-4-5"),
        ("xai", "grok-4"),
        ("mock", "mock-1"),
    ]
    # With LiteLLM installed + keys present, "acme" is the LiteLLM
    # example tenant (see test_litellm_provider.py) and takes precedence.
    assert gateway.route_for("acme").primary == ("litellm", "gemini/gemini-3.8-flash")
    assert gateway.route_for("claude-live").primary == ("anthropic", "claude-haiku-4-5")
    assert gateway.route_for("grok-live").primary == ("xai", "grok-4")
