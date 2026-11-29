"""Provider implementations behind one small interface.

Every provider implements:

    complete(messages, model, tenant) -> Completion

The gateway router only ever talks to this interface, so adding a provider is
a new class + a price-table row, never a router change.
"""
from __future__ import annotations

import os
import re
import time

import httpx

from .models import Completion, Message, estimate_tokens, price_for


class ProviderError(Exception):
    """Raised when a provider cannot produce a completion (triggers fallback)."""


class BaseProvider:
    name = "base"

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        raise NotImplementedError


def _prompt_text(messages: list[Message]) -> str:
    return "\n".join(m.content for m in messages)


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

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        if not self.api_key:
            raise ProviderError("OPENAI_API_KEY is not set")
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
            raise ProviderError(f"openai request failed: {exc}") from exc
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


class GeminiProvider(BaseProvider):
    name = "gemini"
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "")

    def complete(self, messages: list[Message], model: str, tenant: str) -> Completion:
        if not self.api_key:
            raise ProviderError("GEMINI_API_KEY is not set")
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


def build_providers() -> dict[str, BaseProvider]:
    """Mock is always available; live providers join only when their key is set."""
    providers: dict[str, BaseProvider] = {"mock": MockProvider()}
    if os.environ.get("OPENAI_API_KEY"):
        providers["openai"] = OpenAIProvider()
    if os.environ.get("GEMINI_API_KEY"):
        providers["gemini"] = GeminiProvider()
    return providers
