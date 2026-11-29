"""Secrets resolution seam (ADR 0008).

One question — *where do this process's secrets come from?* — answered
in one place, at startup, before anything reads a key:

- default: the environment itself (`EnvSecretsProvider`);
- `OPENBAO_ADDR` set: a self-hosted OpenBao vault overlays the
  environment (`OpenBaoSecretsProvider`).

Everything downstream keeps reading `os.environ` exactly as before.
"""
from .openbao import OpenBaoClient, OpenBaoError, OpenBaoSecretsProvider
from .provider import (
    KNOWN_SECRET_KEYS,
    EnvSecretsProvider,
    SecretsProvider,
    apply_secrets_overlay,
    build_secrets_provider,
)

__all__ = [
    "KNOWN_SECRET_KEYS",
    "EnvSecretsProvider",
    "OpenBaoClient",
    "OpenBaoError",
    "OpenBaoSecretsProvider",
    "SecretsProvider",
    "apply_secrets_overlay",
    "build_secrets_provider",
]
