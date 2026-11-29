"""Shared value objects for the gateway."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Message:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass
class Completion:
    text: str
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: float


@dataclass
class LedgerEntry:
    tenant: str
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: float
    ok: bool
    error: str = ""


def estimate_tokens(text: str) -> int:
    """Cheap, deterministic token estimate (~4 chars/token, like most BPE tokenisers).

    Good enough for cost accounting in a demo; a production system would use the
    provider's own tokenizer / usage response.
    """
    return max(1, round(len(text) / 4))


# Illustrative list prices, USD per 1K tokens (input, output).
PRICES: dict[tuple[str, str], tuple[float, float]] = {
    ("mock", "mock-1"): (0.00010, 0.00020),
    ("mock", "mock-unstable"): (0.00010, 0.00020),
    ("openai", "gpt-4o-mini"): (0.00015, 0.00060),
    ("openai", "gpt-4o"): (0.00250, 0.01000),
    ("gemini", "gemini-1.5-flash"): (0.000075, 0.00030),
    ("gemini", "gemini-1.5-pro"): (0.00125, 0.00500),
}
DEFAULT_PRICE = (0.00020, 0.00040)


def price_for(provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
    pin, pout = PRICES.get((provider, model), DEFAULT_PRICE)
    return round(tokens_in / 1000 * pin + tokens_out / 1000 * pout, 8)
