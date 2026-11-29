"""Provider implementations behind one small interface.

Every provider implements:

    complete(messages, model, tenant) -> Completion

The gateway router only ever talks to this interface, so adding a provider is
a new class + a price-table row, never a router change.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Iterator

import httpx

from .models import Completion, Message, estimate_tokens, price_for


class ProviderError(Exception):
    """Raised when a provider cannot produce a completion (triggers fallback)."""


class BaseProvider:
    name = "base"

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        raise NotImplementedError

    def stream_complete(
        self, messages: list[Message], model: str, tenant: str
    ) -> Iterator[str]:
        """Streaming contract: yield text chunks, then *return* the Completion
        (it surfaces as StopIteration.value to whoever drives the generator).

        Default implementation: call complete(), then chunk the finished
        text word by word. Providers with a native streaming API override
        this (OpenAI does; Gemini uses this default — its streaming API
        shape differs enough that chunking the completed response is the
        honest simplification here, and the Completion is identical either
        way).
        """
        completion = self.complete(messages, model, tenant)
        words = completion.text.split(" ")
        for i, word in enumerate(words):
            yield word if i == 0 else " " + word
        return completion


def _prompt_text(messages: list[Message]) -> str:
    return "\n".join(m.content for m in messages)


def default_gemini_model() -> str:
    """The Gemini model the routing table uses by default.

    `gemini-3.8-flash`: verified live against the project owner's
    account, where gemini-2.5-flash returns 404 ("no longer available
    to new users") and the API itself directs callers to 3.8-flash.
    Override with AGENTGATE_GEMINI_MODEL — model availability is an
    account property, not a code property, so it lives in config.
    """
    return os.environ.get("AGENTGATE_GEMINI_MODEL", "gemini-3.8-flash")


def default_groq_model() -> str:
    """The Groq model (post-prefix) the routing table uses by default.

    `openai/gpt-oss-120b`: verified live against the project owner's
    Groq account, whose catalog has no Llama models (llama-3.3-70b
    returns 404 model_not_found) — the available chat models are the
    open-weight gpt-oss family, qwen3.8 and allam-2. Override with
    AGENTGATE_GROQ_MODEL.
    """
    return os.environ.get("AGENTGATE_GROQ_MODEL", "openai/gpt-oss-120b")


def default_ollama_model() -> str:
    """The Ollama model the `offline-local` tenant route uses.

    `llama3.1` is the reference local model (the 8B variant is the one a
    laptop actually runs). Override with AGENTGATE_OLLAMA_MODEL — which
    local models exist is a property of the operator's machine, exactly
    like cloud model availability is a property of the account.
    """
    return os.environ.get("AGENTGATE_OLLAMA_MODEL", "llama3.1")


def default_fireworks_model() -> str:
    """The Fireworks AI model (post-prefix) routes use by default.

    `accounts/fireworks/models/llama-v3p3-70b-instruct` — Llama 3.3 70B
    on Fireworks' serverless inference. Fireworks model ids are full
    resource paths, which is why this default carries slashes the other
    providers' don't. The same open-weight model class is the default
    on all three inference providers (Fireworks / Nebius / Together)
    deliberately: it makes the "open-market" tenant a like-for-like
    price/latency comparison, not a model comparison. Override with
    AGENTGATE_FIREWORKS_MODEL.
    """
    return os.environ.get(
        "AGENTGATE_FIREWORKS_MODEL", "accounts/fireworks/models/llama-v3p3-70b-instruct"
    )


def default_nebius_model() -> str:
    """The Nebius Token Factory model (post-prefix) routes use by default.

    `meta-llama/Llama-3.3-70B-Instruct` — the cheapest paid open-weight
    rung in the price table, which is why Nebius also joins the `acme`
    cost ladder directly above the free Groq rung. Override with
    AGENTGATE_NEBIUS_MODEL.
    """
    return os.environ.get("AGENTGATE_NEBIUS_MODEL", "meta-llama/Llama-3.3-70B-Instruct")


def default_together_model() -> str:
    """The Together AI model (post-prefix) routes use by default.

    `meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo` — Together's Turbo
    serving of the same Llama 3.3 70B. Override with
    AGENTGATE_TOGETHER_MODEL.
    """
    return os.environ.get(
        "AGENTGATE_TOGETHER_MODEL", "meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo"
    )


def default_self_hosted_model() -> str:
    """The model the self-hosted vLLM route serves by default.

    `Qwen/Qwen2.5-3B-Instruct` — deliberately the fine-tuning
    pipeline's base model (ADR 0010/0014): the self-hosted route
    serves the base weights, the `finetuned` route serves promoted
    adapters on top of them, and the eval gate compares the two —
    one set of weights, three roles. Override with
    AGENTGATE_SELF_HOSTED_MODEL.
    """
    return os.environ.get("AGENTGATE_SELF_HOSTED_MODEL", "Qwen/Qwen2.5-3B-Instruct")


class MockProvider(BaseProvider):
    """Deterministic offline provider.

    - No network, no keys: the whole platform demos and tests against this.
    - Simulates token counts and a small, deterministic latency.
    - Extractive behaviour: if the prompt carries a <<CONTEXT>> block (the RAG
      service marks retrieved context this way), the answer is built from that
      context, which is what makes offline RAG answers grounded rather than
      hallucinated.
    - Failure mode: any model whose name contains "unstable" always raises
      ProviderError, so routing/fallback can be demonstrated on demand.
    """

    name = "mock"

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        started = time.perf_counter()
        if "unstable" in model:
            raise ProviderError(f"mock provider: model '{model}' is down (simulated outage)")

        prompt = _prompt_text(messages)
        last_user = next((m.content for m in reversed(messages) if m.role == "user"), "")
        text = self._respond(prompt, last_user)

        tokens_in = estimate_tokens(prompt)
        tokens_out = estimate_tokens(text)
        latency_ms = 4.0 + (len(prompt) % 37)  # deterministic pseudo-latency
        _ = (time.perf_counter() - started)  # wall time intentionally not used: deterministic
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=price_for(self.name, model, tokens_in, tokens_out),
            latency_ms=round(latency_ms, 2),
        )

    def stream_complete(
        self, messages: list[Message], model: str, tenant: str
    ) -> Iterator[str]:
        """Word-by-word stream with small deterministic pseudo-delays.

        The failure mode fires *before* the first chunk (on the first
        next()), which is what lets the router fall back cleanly — a
        stream that has already sent tokens cannot be retried.
        """
        if "unstable" in model:
            raise ProviderError(f"mock provider: model '{model}' is down (simulated outage)")
        prompt = _prompt_text(messages)
        last_user = next((m.content for m in reversed(messages) if m.role == "user"), "")
        text = self._respond(prompt, last_user)
        words = text.split(" ")
        for i, word in enumerate(words):
            # Deterministic pseudo-delay: 1-4ms by word length. Small enough
            # that tests stay fast, visible enough that SSE clients render
            # progressive output instead of one blob.
            time.sleep(0.001 + (len(word) % 4) * 0.001)
            yield word if i == 0 else " " + word
        tokens_in = estimate_tokens(prompt)
        tokens_out = estimate_tokens(text)
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=price_for(self.name, model, tokens_in, tokens_out),
            latency_ms=round(4.0 + (len(prompt) % 37), 2),
        )

    @staticmethod
    def _respond(prompt: str, last_user: str) -> str:
        if "<<CONTEXT>>" in prompt and "<<END_CONTEXT>>" in prompt:
            context = prompt.split("<<CONTEXT>>", 1)[1].split("<<END_CONTEXT>>", 1)[0].strip()
            question = last_user.split("Question:", 1)[-1].strip().lower()
            # Extractive answer: rank context sentences by token overlap with
            # the question, keep the best two in their original order.
            # Split on sentence-final punctuation only, so "99.9" survives.
            sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", context.replace("\n", " ")) if s.strip()]
            q_tokens = set(re.findall(r"[a-z0-9]+", question))

            def overlap(sentence: str) -> int:
                return len(q_tokens & set(re.findall(r"[a-z0-9]+", sentence.lower())))

            ranked = sorted(range(len(sentences)), key=lambda i: (-overlap(sentences[i]), i))
            picked_idx = sorted(ranked[:2])
            picked = " ".join(sentences[i] for i in picked_idx)
            return f"Based on the retrieved documents: {picked}"
        if last_user:
            return (
                f"[mock:{last_user[:40]}] This is a deterministic mock completion. "
                "Configure OPENAI_API_KEY or GEMINI_API_KEY for a live model."
            )
        return "[mock] Hello from the mock provider."


class OpenAIProvider(BaseProvider):
    name = "openai"
    URL = "https://api.openai.com/v1/chat/completions"
    KEY_ENV = "OPENAI_API_KEY"

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ.get(self.KEY_ENV, "")

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        if not self.api_key:
            raise ProviderError(f"{self.KEY_ENV} is not set")
        started = time.perf_counter()
        try:
            resp = httpx.post(
                self.URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": model, "messages": [{"role": m.role, "content": m.content} for m in messages]},
                timeout=30.0,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name} request failed: {exc}") from exc
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        tokens_in = int(usage.get("prompt_tokens", estimate_tokens(_prompt_text(messages))))
        tokens_out = int(usage.get("completion_tokens", estimate_tokens(text)))
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=price_for(self.name, model, tokens_in, tokens_out),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )

    def stream_complete(
        self, messages: list[Message], model: str, tenant: str
    ) -> Iterator[str]:
        """Native OpenAI streaming: SSE chunks in, text deltas out.

        Token usage arrives in a final usage-only chunk because we ask for
        it (`stream_options.include_usage`); if a deployment doesn't send
        it, we fall back to the same estimates complete() uses.
        """
        if not self.api_key:
            raise ProviderError(f"{self.KEY_ENV} is not set")
        started = time.perf_counter()
        parts: list[str] = []
        usage: dict = {}
        try:
            with httpx.stream(
                "POST",
                self.URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": model,
                    "messages": [{"role": m.role, "content": m.content} for m in messages],
                    "stream": True,
                    "stream_options": {"include_usage": True},
                },
                timeout=30.0,
            ) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[len("data:") :].strip()
                    if payload == "[DONE]":
                        break
                    chunk = json.loads(payload)
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if choices:
                        piece = (choices[0].get("delta") or {}).get("content") or ""
                        if piece:
                            parts.append(piece)
                            yield piece
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name} stream failed: {exc}") from exc
        text = "".join(parts)
        tokens_in = int(usage.get("prompt_tokens", estimate_tokens(_prompt_text(messages))))
        tokens_out = int(usage.get("completion_tokens", estimate_tokens(text)))
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=price_for(self.name, model, tokens_in, tokens_out),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )


class GeminiProvider(BaseProvider):
    # Streaming note: Gemini inherits BaseProvider.stream_complete — it calls
    # complete() and chunks the finished text. Its native streaming endpoint
    # (streamGenerateContent) returns partial JSON arrays rather than clean
    # SSE deltas, so chunking keeps one honest behaviour across both paths;
    # the Completion accounting is identical.
    name = "gemini"
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, api_key: str | None = None):
        # Google documents both names in the wild: AI Studio issues
        # GEMINI_API_KEY, older Google Cloud samples use GOOGLE_API_KEY.
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        if not self.api_key:
            raise ProviderError("GEMINI_API_KEY (or GOOGLE_API_KEY) is not set")
        started = time.perf_counter()
        contents = [
            {"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.content}]}
            for m in messages
            if m.role != "system"
        ]
        system = next((m.content for m in messages if m.role == "system"), None)
        payload: dict = {"contents": contents}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        try:
            resp = httpx.post(
                self.URL.format(model=model),
                params={"key": self.api_key},
                json=payload,
                timeout=30.0,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderError(f"gemini request failed: {exc}") from exc
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        usage = data.get("usageMetadata", {})
        tokens_in = int(usage.get("promptTokenCount", estimate_tokens(_prompt_text(messages))))
        tokens_out = int(usage.get("candidatesTokenCount", estimate_tokens(text)))
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=price_for(self.name, model, tokens_in, tokens_out),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )


class AnthropicProvider(BaseProvider):
    """Claude via the Messages API, with native SSE streaming.

    Differences from the OpenAI-shaped providers that are worth knowing:
    the system prompt is a top-level field (not a message), the key rides
    in an `x-api-key` header (not Authorization), and streaming events are
    typed (`content_block_delta` carries the text; `message_delta` carries
    final usage). Token usage on the non-streaming path comes from the
    response's `usage` block.
    """

    name = "anthropic"
    URL = "https://api.anthropic.com/v1/messages"
    VERSION = "2023-06-01"
    MAX_TOKENS = 1024

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")

    def _headers(self) -> dict:
        return {"x-api-key": self.api_key, "anthropic-version": self.VERSION, "content-type": "application/json"}

    @staticmethod
    def _payload(messages: list[Message], model: str, *, stream: bool = False) -> dict:
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        payload: dict = {
            "model": model,
            "max_tokens": AnthropicProvider.MAX_TOKENS,
            "messages": [
                {"role": m.role, "content": m.content} for m in messages if m.role in ("user", "assistant")
            ],
        }
        if system:
            payload["system"] = system
        if stream:
            payload["stream"] = True
        return payload

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        if not self.api_key:
            raise ProviderError("ANTHROPIC_API_KEY is not set")
        started = time.perf_counter()
        try:
            resp = httpx.post(self.URL, headers=self._headers(), json=self._payload(messages, model), timeout=30.0)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderError(f"anthropic request failed: {exc}") from exc
        data = resp.json()
        text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
        usage = data.get("usage", {})
        tokens_in = int(usage.get("input_tokens", estimate_tokens(_prompt_text(messages))))
        tokens_out = int(usage.get("output_tokens", estimate_tokens(text)))
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=price_for(self.name, model, tokens_in, tokens_out),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )

    def stream_complete(
        self, messages: list[Message], model: str, tenant: str
    ) -> Iterator[str]:
        """Native Anthropic streaming: typed SSE events in, text deltas out.

        Usage arrives split across events — input tokens on
        `message_start`, output tokens on the final `message_delta` — so
        both are accumulated before the Completion is returned.
        """
        if not self.api_key:
            raise ProviderError("ANTHROPIC_API_KEY is not set")
        started = time.perf_counter()
        parts: list[str] = []
        tokens_in = 0
        tokens_out = 0
        try:
            with httpx.stream(
                "POST", self.URL, headers=self._headers(), json=self._payload(messages, model, stream=True), timeout=30.0
            ) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[len("data:") :].strip())
                    etype = event.get("type")
                    if etype == "content_block_delta":
                        piece = (event.get("delta") or {}).get("text") or ""
                        if piece:
                            parts.append(piece)
                            yield piece
                    elif etype == "message_start":
                        tokens_in = int((event.get("message", {}).get("usage") or {}).get("input_tokens", 0))
                    elif etype == "message_delta":
                        tokens_out = int((event.get("usage") or {}).get("output_tokens", 0))
        except httpx.HTTPError as exc:
            raise ProviderError(f"anthropic stream failed: {exc}") from exc
        text = "".join(parts)
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in or estimate_tokens(_prompt_text(messages)),
            tokens_out=tokens_out or estimate_tokens(text),
            cost_usd=price_for(self.name, model, tokens_in or estimate_tokens(_prompt_text(messages)), tokens_out or estimate_tokens(text)),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )


class XAIProvider(OpenAIProvider):
    """Grok via xAI's OpenAI-compatible endpoint.

    xAI deliberately speaks the OpenAI chat-completions shape, so the
    whole provider is the OpenAI implementation with a different base
    URL, key and ledger name — a live demonstration of why the gateway
    interface is worth having.
    """

    name = "xai"
    URL = "https://api.x.ai/v1/chat/completions"
    KEY_ENV = "XAI_API_KEY"


class SelfHostedProvider(OpenAIProvider):
    """Our own model, on our own GPU: a vLLM OpenAI-compatible server
    (ADR 0014).

    vLLM's server deliberately speaks the OpenAI chat-completions
    shape — including SSE streaming — so, like the fine-tuning
    serving seam's provider, this is the OpenAI implementation with
    the URL and ledger name pointed at our endpoint. The differences
    from a metered provider are operational, not structural, and they
    are the point of the route: no per-token invoice (the ledger
    carries a modelled GPU-amortised estimate instead — see
    app/gateway/models.py), no provider outage mode, and the model
    is the fine-tuning pipeline's base weights.

    Activated by `VLLM_BASE_URL` alone — no key is required, because
    a vLLM server on a private network commonly runs without one.
    When the server *is* started with `--api-key`, `VLLM_API_KEY`
    (secrets seam) supplies it. With no key configured the literal
    placeholder "EMPTY" is sent as the bearer: the OpenAI wire shape
    requires a non-empty value, vLLM ignores the header unless it was
    started with a key, and "EMPTY" is the placeholder vLLM's own
    docs use for exactly this situation.
    """

    name = "selfhosted"

    def __init__(self, base_url: str | None = None, api_key: str | None = None):
        base = (base_url or os.environ.get("VLLM_BASE_URL", "")).rstrip("/")
        self.URL = base + "/chat/completions"
        self.api_key = api_key or os.environ.get("VLLM_API_KEY", "") or "EMPTY"


def _load_litellm():
    """Import litellm lazily (it is a heavy import, and the offline path
    must never pay for it). Tests substitute sys.modules['litellm']."""
    import litellm

    return litellm


class LiteLLMProvider(BaseProvider):
    """Any-LLM transport via LiteLLM — *beneath* the router, not instead of it.

    The model argument is a LiteLLM model string ("gemini/gemini-3.8-flash",
    "anthropic/claude-haiku-4-5", "xai/grok-4", "openai/gpt-5-mini", ...),
    so a tenant's route can name any model LiteLLM speaks without a new
    provider class. Keys come from the standard env vars LiteLLM itself
    reads (GEMINI_API_KEY, ANTHROPIC_API_KEY, XAI_API_KEY, OPENAI_API_KEY).

    Layering rule — deliberate, and the reason this class is thin:
    LiteLLM is used purely as a *transport*. Its own Router/fallback
    configuration is NOT used. Routing policy, fallback order, circuit
    breaking, rate limiting, caching and the cost ledger all stay in
    AgentGate's router, in front of this provider, so there is exactly
    one policy layer and it is the one that is testable offline. Cost
    accounting prefers LiteLLM's own `completion_cost` for the response
    and falls back to the local estimated price table, and the resulting
    Completion feeds the same ledger as every native provider.
    """

    name = "litellm"

    # Groq's API sits behind Cloudflare, which 403s (error 1010) the
    # default HTTP-client User-Agents — including LiteLLM's underlying
    # clients. Every LiteLLM call therefore carries an explicit,
    # honest User-Agent; it is harmless on the other providers.
    EXTRA_HEADERS = {"User-Agent": "AgentGate/2.0 (https://github.com/aniketbochare/agentgate)"}

    @staticmethod
    def _split_model(model: str) -> tuple[str, str]:
        """'gemini/gemini-3.8-flash' -> ('gemini', 'gemini-3.8-flash') for
        the local price table, whose keys use the same provider names."""
        if "/" in model:
            provider, name = model.split("/", 1)
            return provider, name
        return "litellm", model

    def _cost(self, litellm, response, model: str, tokens_in: int, tokens_out: int) -> float:
        provider, name = self._split_model(model)
        if provider == "groq":
            # This deployment runs Groq on its free tier: $0 in the
            # ledger, whatever the list-price calculator would say.
            return 0.0
        try:
            cost = litellm.completion_cost(completion_response=response)
            if cost is not None:
                return round(float(cost), 8)
        except Exception:
            pass
        return price_for(provider, name, tokens_in, tokens_out)

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        litellm = _load_litellm()
        started = time.perf_counter()
        try:
            response = litellm.completion(
                model=model,
                messages=[{"role": m.role, "content": m.content} for m in messages],
                extra_headers=self.EXTRA_HEADERS,
            )
        except Exception as exc:
            raise ProviderError(f"litellm request failed ({model}): {exc}") from exc
        text = response.choices[0].message.content or ""
        usage = getattr(response, "usage", None)
        tokens_in = int(getattr(usage, "prompt_tokens", 0) or estimate_tokens(_prompt_text(messages)))
        tokens_out = int(getattr(usage, "completion_tokens", 0) or estimate_tokens(text))
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=self._cost(litellm, response, model, tokens_in, tokens_out),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )

    def stream_complete(
        self, messages: list[Message], model: str, tenant: str
    ) -> Iterator[str]:
        litellm = _load_litellm()
        started = time.perf_counter()
        parts: list[str] = []
        tokens_in = 0
        tokens_out = 0
        try:
            stream = litellm.completion(
                model=model,
                messages=[{"role": m.role, "content": m.content} for m in messages],
                stream=True,
                stream_options={"include_usage": True},
                extra_headers=self.EXTRA_HEADERS,
            )
            for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    tokens_in = int(getattr(usage, "prompt_tokens", tokens_in) or tokens_in)
                    tokens_out = int(getattr(usage, "completion_tokens", tokens_out) or tokens_out)
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                piece = getattr(choices[0].delta, "content", None) or ""
                if piece:
                    parts.append(piece)
                    yield piece
        except Exception as exc:
            raise ProviderError(f"litellm stream failed ({model}): {exc}") from exc
        text = "".join(parts)
        tokens_in = tokens_in or estimate_tokens(_prompt_text(messages))
        tokens_out = tokens_out or estimate_tokens(text)
        provider, name = self._split_model(model)
        return Completion(
            text=text,
            provider=self.name,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=price_for(provider, name, tokens_in, tokens_out),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )


def build_providers() -> dict[str, BaseProvider]:
    """Mock is always available; live providers join only when their key is set."""
    providers: dict[str, BaseProvider] = {"mock": MockProvider()}
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        providers["gemini"] = GeminiProvider()
    if os.environ.get("ANTHROPIC_API_KEY"):
        providers["anthropic"] = AnthropicProvider()
    if os.environ.get("XAI_API_KEY"):
        providers["xai"] = XAIProvider()
    if os.environ.get("OPENAI_API_KEY"):
        providers["openai"] = OpenAIProvider()
    # Self-hosted vLLM (ADR 0014): the base-URL var alone is the
    # signal — the endpoint is ours, on a private network, and
    # commonly keyless, so there is no key requirement to gate on.
    if os.environ.get("VLLM_BASE_URL"):
        providers["selfhosted"] = SelfHostedProvider()
    # LiteLLM transport joins when the package is installed and at least
    # one upstream key exists for it to carry. Importability is probed
    # with find_spec so the heavy litellm import stays lazy.
    import importlib.util

    try:
        litellm_installed = importlib.util.find_spec("litellm") is not None
    except (ImportError, ValueError):
        # A spec-less "litellm" already sitting in sys.modules (e.g. a
        # test double) makes find_spec raise; the lazy import inside
        # LiteLLMProvider will still find that module, so treat it as
        # installed.
        litellm_installed = "litellm" in sys.modules
    if litellm_installed and any(
        os.environ.get(k)
        for k in (
            "GROQ_API_KEY",
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "ANTHROPIC_API_KEY",
            "XAI_API_KEY",
            "OPENAI_API_KEY",
            # Open-weight inference providers (LiteLLM reads these key
            # names itself): each one alone is enough to activate the
            # transport, exactly like the keys above.
            "FIREWORKS_API_KEY",
            "NEBIUS_API_KEY",
            "TOGETHER_API_KEY",
            # Phase 3 transports need no API key: Vertex authenticates
            # via ADC (a project id is the signal it is configured), and
            # Ollama is a local server (its host var is the signal).
            "GOOGLE_CLOUD_PROJECT",
            "VERTEXAI_PROJECT",
            "OLLAMA_HOST",
        )
    ):
        providers["litellm"] = LiteLLMProvider()
    return providers
