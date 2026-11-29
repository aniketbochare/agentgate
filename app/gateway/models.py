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
    cached: bool = False  # True when served from the response cache (cost zeroed)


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
    cached: bool = False  # cache hits are ledgered at zero provider cost


def estimate_tokens(text: str) -> int:
    """Cheap, deterministic token estimate (~4 chars/token, like most BPE tokenisers).

    Good enough for cost accounting in a demo; a production system would use the
    provider's own tokenizer / usage response.
    """
    return max(1, round(len(text) / 4))


# ---------------------------------------------------------------------------
# ESTIMATED list prices, USD per 1M tokens (input, output).
#
# These are *approximate* public list prices used only so the cost ledger
# can compare routes — they are estimates for accounting, not billing data,
# and they drift as vendors reprice. One dict, one place to update.
#
# The ordering the user cares about: Gemini Flash is the cheapest real
# route (and the user holds substantial Gemini credits), which is why the
# example routing table tries Gemini first, then Claude, then Grok, then
# the free offline mock.
# ---------------------------------------------------------------------------
ESTIMATED_PRICES_PER_1M: dict[tuple[str, str], tuple[float, float]] = {
    ("mock", "mock-1"): (0.10, 0.20),
    ("mock", "mock-unstable"): (0.10, 0.20),
    ("gemini", "gemini-3.8-flash"): (0.30, 2.50),
    ("gemini", "gemini-2.5-flash"): (0.30, 2.50),
    ("gemini", "gemini-2.5-pro"): (1.25, 10.00),
    ("gemini", "gemini-1.5-flash"): (0.075, 0.30),
    ("gemini", "gemini-1.5-pro"): (1.25, 5.00),
    ("anthropic", "claude-haiku-4-5"): (1.00, 5.00),
    ("anthropic", "claude-sonnet-4-5"): (3.00, 15.00),
    ("xai", "grok-4"): (3.00, 15.00),
    ("xai", "grok-4-1-fast-reasoning"): (0.20, 0.50),
    # Groq is used on its FREE TIER in this deployment: $0 in the ledger,
    # labelled "free tier". (Groq also sells paid capacity; the zero here
    # is an account fact, like the Gemini credits, not a list price.)
    # Model names are the post-prefix halves of the LiteLLM strings
    # "groq/openai/gpt-oss-120b" / "groq/openai/gpt-oss-20b" — the models
    # verified live on the owner's Groq account (no Llama models are in
    # that account's catalog).
    ("groq", "openai/gpt-oss-120b"): (0.00, 0.00),
    ("groq", "openai/gpt-oss-20b"): (0.00, 0.00),
    ("openai", "gpt-4o-mini"): (0.15, 0.60),
    ("openai", "gpt-4o"): (2.50, 10.00),
    # Vertex AI serving of Gemini (Phase 3): same model, Google Cloud
    # endpoint — priced at the Gemini API estimate so a vertex_ai/ hop
    # and a gemini/ hop are comparable in the ledger. Keys here use the
    # post-prefix halves of the LiteLLM strings, as with Groq above.
    ("vertex_ai", "gemini-3.8-flash"): (0.30, 2.50),
    # Ollama is local compute: no per-token price exists to estimate.
    # $0 in the ledger means "no metered API cost", not "free" — the
    # electricity and the laptop are the operator's, as with Groq's
    # free tier the zero is an account fact, labelled where it is used.
    ("ollama", "llama3.1"): (0.00, 0.00),
}

# The ledger historically works per 1K tokens; derive it from the 1M table
# so there is exactly one price source to keep honest.
PRICES: dict[tuple[str, str], tuple[float, float]] = {
    key: (pin / 1000.0, pout / 1000.0) for key, (pin, pout) in ESTIMATED_PRICES_PER_1M.items()
}
DEFAULT_PRICE = (0.00020, 0.00040)


def price_for(provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
    pin, pout = PRICES.get((provider, model), DEFAULT_PRICE)
    return round(tokens_in / 1000 * pin + tokens_out / 1000 * pout, 8)
