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
    # Output guardrails (ADR 0022): the output rule ids that fired on
    # this completion (redactions are already applied to `text`), and
    # whether `text` was replaced by the fixed refusal. Defaults keep
    # every existing constructor and response contract unchanged.
    guardrail_output_rules: tuple[str, ...] = ()
    guardrail_output_blocked: bool = False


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
    # Open-weight inference providers, all reached via the LiteLLM
    # transport: the same Llama 3.3 70B-class model served by three
    # competing inference clouds, so the price spread *is* the routing
    # decision (see the "open-market" tenant in router.py). Published
    # per-1M-token list prices for these models, from the providers'
    # pricing pages (Nov 2026):
    #   Fireworks AI — https://fireworks.ai/pricing
    #   Nebius Token Factory — https://nebius.com/pricing
    #   Together AI — https://www.together.ai/pricing
    # Keys are the post-prefix halves of the LiteLLM model strings, as
    # with Groq/Vertex above — note the Fireworks model id is a full
    # resource path, slashes and all.
    ("fireworks_ai", "accounts/fireworks/models/llama-v3p3-70b-instruct"): (0.90, 0.90),
    ("nebius", "meta-llama/Llama-3.3-70B-Instruct"): (0.13, 0.40),
    ("together_ai", "meta-llama/Meta-Llama-3.3-70B-Instruct-Turbo"): (0.88, 0.88),
    # Fine-tuned small models served by the platform itself (the
    # fine-tuning pipeline's promoted adapters, app/finetuning/). The
    # price is registered at install time by the serving seam — see
    # register_price() below and ADR 0010 — because the model id is a
    # registry fact, not a constant. The estimate derives from GPU
    # rental: a 3B model under vLLM on a ~$0.50/hr GPU serving ~3,000
    # tok/s blended is ≈ $0.05 per 1M tokens.
    ("finetuned", "agentgate-slm-qwen2.5-3b-lora-v1"): (0.05, 0.05),
    # Self-hosted base model on the platform's own vLLM server
    # (ADR 0014): the same Qwen2.5-3B weights the fine-tuning pipeline
    # trains adapters on, served before/without any adapter. This is a
    # MODELLED ESTIMATE, not a measured bill — there is no per-token
    # invoice for your own GPU. Derivation, so it can be argued with:
    # a rented L4/A10G-class GPU at ~$0.50/hr, vLLM serving a 3B model
    # at ~3,000 tok/s blended (continuous batching, support-length
    # prompts) moves ~10.8M tokens per GPU-hour, so $0.50 / 10.8M ≈
    # $0.046 ≈ $0.05 per 1M tokens. Excluded, deliberately: idle time
    # (a GPU at 10% utilisation costs 10x this per token), host/
    # storage, and the operator's time. The number exists so the
    # ledger can compare the self-hosted rung against metered rungs
    # on one scale — the same derivation as the finetuned row above,
    # because it is the same weights on the same class of GPU.
    ("selfhosted", "Qwen/Qwen2.5-3B-Instruct"): (0.05, 0.05),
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


# The self-hosted serving estimate (derivation in the table above),
# as a constant: the router registers it for whatever model id
# AGENTGATE_SELF_HOSTED_MODEL names, since an env-overridden id is a
# runtime fact the static table cannot know.
SELF_HOSTED_PRICE_PER_1M = (0.05, 0.05)


def register_price(provider: str, model: str, price_in_per_1m: float, price_out_per_1m: float) -> None:
    """Register an estimated price for a (provider, model) pair at runtime.

    Exists for exactly one caller shape: a seam whose model ids are
    runtime facts rather than constants — the fine-tuning serving seam
    registering a promoted adapter's estimate when it installs the
    model's route (ADR 0010). Both tables are updated so the 1M table
    stays the single source the 1K ledger table derives from. Prices
    registered here are estimates, like everything else in the table.
    """
    ESTIMATED_PRICES_PER_1M[(provider, model)] = (price_in_per_1m, price_out_per_1m)
    PRICES[(provider, model)] = (price_in_per_1m / 1000.0, price_out_per_1m / 1000.0)


# --- Speech prices (Chapter 3) -------------------------------------------
# Speech is billed on different units than chat — STT per audio
# minute, TTS per 1K characters — so it gets its own tables beside the
# token table rather than a fake conversion into tokens. Same rule:
# estimates from published prices, in one place.
#
# STT, USD per audio minute:
#   groq whisper-large-v3-turbo: $0.04 per hour of audio
#     (groq.com/pricing, Nov 2026) = $0.000667/min.
#   whisper-1 on an OpenAI-compatible endpoint: $0.006/min
#     (OpenAI's published Whisper price, openai.com/pricing, Nov 2026).
STT_PRICES_PER_MINUTE: dict[tuple[str, str], float] = {
    ("groq", "whisper-large-v3-turbo"): 0.04 / 60,
    ("openai-compatible", "whisper-1"): 0.006,
}
# TTS, USD per 1K characters:
#   ElevenLabs eleven_multilingual_v2: API usage is billed per
#     character; ~$0.30 per 1K characters at the published API rates
#     (elevenlabs.io/pricing, Nov 2026).
#   tts-1 on an OpenAI-compatible endpoint: $15 per 1M characters
#     (openai.com/pricing, Nov 2026) = $0.015 per 1K.
TTS_PRICES_PER_1K_CHARS: dict[tuple[str, str], float] = {
    ("elevenlabs", "eleven_multilingual_v2"): 0.30,
    ("openai-compatible", "tts-1"): 0.015,
}
# Transcript email (ADR 0020) is billed per message sent, so it gets
# a per-message table beside the speech tables. Both routes the
# platform ships are priced at $0.00 — honestly, not as a rounding
# shortcut: the SMTP route sends through the operator's own mailbox
# or relay, which carries no per-message platform fee (the cost is
# the mailbox the operator already runs), and the log route sends
# nothing at all. A metered ESP (SendGrid, SES, Postmark) would join
# this table with its published per-message price the day a provider
# for one is implemented; inventing a price for a route that does
# not meter would corrupt the ledger's one rule — every figure is
# sourced or labelled.
EMAIL_PRICES_PER_MESSAGE: dict[str, float] = {
    "smtp": 0.0,
    "log": 0.0,
}
