"""The secrets-provider contract, the env provider, and the factory.

Every other seam in this platform resolves its configuration from the
process environment — providers read `os.environ` when the gateway is
constructed, stores when the factory builds them. That made the
environment itself the config store, and `.env` files the de-facto
vault. This seam inserts a resolution step *in front of* the
environment instead of rewriting every call site:

- `build_secrets_provider` picks the provider from env (OpenBao when
  `OPENBAO_ADDR` is set, env otherwise — the ADR 0007 rule: a seam is
  on only when its env var says so).
- `apply_secrets_overlay` runs once at startup, in
  `app.state.build_state`, **before** the gateway, stores or providers
  are constructed. The selected provider returns a `{KEY: value}`
  overlay; the overlay is written into the environment mapping, so
  every existing `os.environ.get(...)` downstream sees vault values
  with zero call-site changes.

Precedence is deliberate: **vault wins for keys it holds, env fills
the gaps**. A key the vault doesn't carry keeps its env value; a key
in neither stays unset and the platform runs offline, exactly as it
did before this seam existed.

Failure behaviour is part of the contract: a provider that cannot
reach its backend returns an empty overlay and logs a structured
warning — it never raises into startup. A demo that crashes because
its vault is down is a demo that doesn't run in the room; the env
fallback is the documented, logged degradation, not a silent one.
Secret *values* are never logged — events carry key names only.
"""
from __future__ import annotations

import os

from ..observability import log_event

# The secret keys this platform knows how to consume. The OpenBao
# provider warns about whichever of these its document does *not*
# hold (the env may still fill them — the warning exists so an
# operator notices a half-seeded vault), and scripts/seed-vault.sh
# writes placeholders for the provider-key subset of this list.
KNOWN_SECRET_KEYS = (
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "XAI_API_KEY",
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
    # Open-weight inference providers, carried by the LiteLLM
    # transport (FIREWORKS_API_KEY et al. are the names LiteLLM itself
    # reads, which is why they follow each provider's convention).
    "FIREWORKS_API_KEY",
    "NEBIUS_API_KEY",
    "TOGETHER_API_KEY",
    "PINECONE_API_KEY",
    "ELASTIC_API_KEY",
    "QDRANT_API_KEY",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    # The remote MCP server's bearer token (ADR 0009): a secret like
    # any other — the vault can hold it, and the HTTP server resolves
    # it through this seam.
    "AGENTGATE_MCP_TOKEN",
    # The main API's admin key: gates state-mutating endpoints when
    # set, and is *required* (fail closed) for fine-tuned model
    # promotion. Resolved through this seam like every other secret,
    # so the vault can hold it.
    "AGENTGATE_API_KEY",
    # Bearer token for a self-hosted fine-tuned model endpoint, when
    # the serving deployment asks for one (FINETUNED_MODEL_BASE_URL is
    # the endpoint; this is its credential — never a URL parameter).
    "FINETUNED_API_KEY",
    # Speech service (Chapter 3): ElevenLabs is the first TTS route;
    # the SPEECH_*_API_KEY entries credential the OpenAI-compatible
    # alternate endpoints (SPEECH_STT_BASE_URL / SPEECH_TTS_BASE_URL).
    "ELEVENLABS_API_KEY",
    # Observability (Chapter 4): the Slack alert webhook is a secret
    # (it is a bearer URL); the Grafana admin password likewise. Both
    # resolve through this seam like every other credential.
    "SLACK_ALERT_WEBHOOK_URL",
    # LangSmith (Chapter 5): the hosted observatory's API key. A
    # credential like any other — env or vault, never committed.
    "LANGSMITH_API_KEY",
    # Braintrust (Chapter 5 amendment): the eval observatory's API
    # key — same treatment as LangSmith's.
    "BRAINTRUST_API_KEY",
    "GRAFANA_ADMIN_PASSWORD",
    "SPEECH_STT_API_KEY",
    "SPEECH_TTS_API_KEY",
)


class SecretsProvider:
    """Contract: `load()` returns a `{KEY: value}` overlay dict.

    Implementations must not raise for backend failures — return `{}`
    and log a structured warning instead (see module docstring).
    """

    name: str = "base"

    def load(self) -> dict[str, str]:
        raise NotImplementedError


class EnvSecretsProvider(SecretsProvider):
    """The pre-seam behaviour, named: secrets *are* the environment.

    There is nothing to overlay — every call site already reads the
    environment directly — so `load()` is an empty dict by definition.
    Keeping this as an explicit provider (rather than a special case in
    the factory's callers) is what makes the vault a drop-in: startup
    code is identical whichever provider is selected.
    """

    name = "env"

    def __init__(self, env: dict | None = None):
        self.env = os.environ if env is None else env

    def load(self) -> dict[str, str]:
        return {}


def build_secrets_provider(env: dict | None = None) -> SecretsProvider:
    """Select the secrets provider — env-gated, like every seam:

    1. `OPENBAO_ADDR` set → `OpenBaoSecretsProvider` (self-hosted
       vault; ADR 0008).
    2. Else `EnvSecretsProvider` — today's behaviour, the default.
    """
    env = os.environ if env is None else env
    if (env.get("OPENBAO_ADDR") or "").strip():
        from .openbao import OpenBaoSecretsProvider

        return OpenBaoSecretsProvider(env=env)
    return EnvSecretsProvider(env=env)


def apply_secrets_overlay(
    env: dict | None = None,
    *,
    target: dict | None = None,
    provider: SecretsProvider | None = None,
) -> dict:
    """Resolve secrets at startup and overlay them onto `target`.

    `env` is the mapping the provider is selected/configured from
    (default `os.environ`); `target` is the mapping overlay values are
    written into (default `os.environ` — the same mapping every call
    site reads, which is the whole trick). Tests pass explicit dicts
    and a pre-built provider with a fake client.

    Returns `{"provider": name, "applied": [key, ...]}` — key names
    only, never values. Never raises.
    """
    env = os.environ if env is None else env
    target = os.environ if target is None else target
    provider = provider if provider is not None else build_secrets_provider(env)
    try:
        overlay = provider.load()
    except Exception as exc:  # providers promise not to raise; belt and braces
        log_event(
            "secrets_overlay_failed",
            level="warning",
            provider=provider.name,
            error=type(exc).__name__,
        )
        return {"provider": provider.name, "applied": []}
    applied = []
    for key, value in overlay.items():
        target[key] = str(value)
        applied.append(key)
    if applied:
        log_event(
            "secrets_overlay_applied",
            provider=provider.name,
            keys=sorted(applied),
            count=len(applied),
        )
    return {"provider": provider.name, "applied": sorted(applied)}
