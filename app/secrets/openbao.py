"""OpenBao-backed secrets provider — the self-hosted vault seam.

OpenBao is the Linux Foundation fork of HashiCorp Vault, taken from
Vault's last MPL-licensed release after HashiCorp relicensed Vault to
the BSL in 2023: same HTTP API, same KV v2 / AppRole / policy model,
under a real open-source licence (MPL-2.0), ours to run for $0. The
full reasoning is ADR 0008; the short version is that a secrets vault
is the one component whose licence and custody you most want to be
boring.

Selection is by environment (see `app.secrets.build_secrets_provider`):
this provider activates **only** when `OPENBAO_ADDR` is set.

    OPENBAO_ADDR        vault base URL, e.g. http://localhost:8200
    OPENBAO_TOKEN       a vault token (dev/demo) — used as-is
    OPENBAO_ROLE_ID     AppRole role id (machine auth) …
    OPENBAO_SECRET_ID   … and its secret id; both required together
    OPENBAO_KV_MOUNT    KV v2 mount point        (default: secret)
    OPENBAO_KV_PATH     document path in the mount (default: agentgate)

So the default read is `GET /v1/secret/data/agentgate` — one KV v2
document holding the app's keys, read once at startup and overlaid
onto the environment by `apply_secrets_overlay` before the gateway is
constructed. Auth precedence: an explicit token wins (it is the dev
shape — the compose demo's well-known root token); AppRole is the
machine shape, a login exchange for a leased token, used when no
token is configured. The app's least-privilege policy
(`infra/openbao/agentgate-policy.hcl`) grants read on exactly this
document and nothing else — no list, no other paths.

Failure behaviour follows the seam contract: unreachable vault, failed
login, a 404 on the document, missing credentials — all degrade to an
empty overlay (env values, if any, carry the app) with a structured
warning event. Nothing here raises into startup, and no secret value
is ever logged; events carry key names only.

`httpx` is a core requirement, so this seam adds **zero** dependencies
— there is no vault SDK in either requirements file. The client is a
deliberately thin wrapper (two operations, plain dicts) so it is
testable against a fake `httpx` transport.

Verification status: unit-tested against a fake transport (KV v2
parsing, both auth shapes, overlay precedence, fallback). It has NOT
been exercised against a live OpenBao server in CI; the compose demo
(`docker compose --profile openbao up -d` + `scripts/seed-vault.sh`)
is the live check, and the wrapper's smallness is what makes that a
reasonable thing to say.
"""
from __future__ import annotations

import os
import re

import httpx

from ..observability import log_event
from .provider import KNOWN_SECRET_KEYS, SecretsProvider

# Vault document keys become environment variable names verbatim, so
# only keys shaped like env names are overlaid — a stray key in the
# document (a note field, a typo with spaces) must not land in the
# process environment.
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class OpenBaoError(RuntimeError):
    """A vault call completed but failed (bad status, malformed body)."""


class OpenBaoClient:
    """Thin wrapper over the two OpenBao HTTP calls the provider needs.

    - login_approle(role_id, secret_id) -> client token (str)
    - read_kv2(mount, path, token) -> {key: value} dict, or None when
      the document does not exist (404)

    Transport/HTTP failures raise (httpx exceptions, or OpenBaoError
    for non-200 statuses); the provider is the layer that converts
    those into the seam's logged fallback.
    """

    def __init__(
        self,
        addr: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 5.0,
        client: httpx.Client | None = None,
    ):
        self.addr = addr.rstrip("/")
        if client is not None:
            self._client = client
        else:
            # trust_env=False: a vault address is explicit config; a
            # stray proxy env var must not reroute it (same reasoning
            # as demo.py's localhost health check).
            self._client = httpx.Client(
                base_url=self.addr, transport=transport, timeout=timeout, trust_env=False
            )

    def login_approle(self, role_id: str, secret_id: str) -> str:
        response = self._client.post(
            "/v1/auth/approle/login", json={"role_id": role_id, "secret_id": secret_id}
        )
        if response.status_code != 200:
            raise OpenBaoError(f"AppRole login failed: HTTP {response.status_code}")
        token = response.json().get("auth", {}).get("client_token")
        if not token:
            raise OpenBaoError("AppRole login response carried no client_token")
        return str(token)

    def read_kv2(self, mount: str, path: str, token: str) -> dict[str, str] | None:
        response = self._client.get(
            f"/v1/{mount}/data/{path}", headers={"X-Vault-Token": token}
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise OpenBaoError(
                f"KV v2 read of {mount}/data/{path} failed: HTTP {response.status_code}"
            )
        # KV v2 nests the payload twice: {"data": {"data": {...},
        # "metadata": {...}}}. The metadata (version, timestamps) is
        # the vault's bookkeeping, not app config — drop it.
        data = response.json().get("data", {}).get("data", {})
        return {str(k): str(v) for k, v in data.items()}


class OpenBaoSecretsProvider(SecretsProvider):
    """Reads the app's KV v2 document and returns it as an overlay."""

    name = "openbao"

    def __init__(self, client: OpenBaoClient | None = None, *, env: dict | None = None):
        env = os.environ if env is None else env
        self.addr = (env.get("OPENBAO_ADDR") or "").strip()
        self.mount = (env.get("OPENBAO_KV_MOUNT") or "secret").strip("/")
        self.path = (env.get("OPENBAO_KV_PATH") or "agentgate").strip("/")
        self._token = env.get("OPENBAO_TOKEN") or ""
        self._role_id = env.get("OPENBAO_ROLE_ID") or ""
        self._secret_id = env.get("OPENBAO_SECRET_ID") or ""
        self.client = client if client is not None else OpenBaoClient(self.addr)

    def _resolve_token(self) -> str | None:
        """A configured token wins; else AppRole login; else None.

        Returning None (with the auth-missing warning logged here) is
        a configuration state, not a transport failure — the caller
        treats it as "no overlay", same as an unreachable vault.
        """
        if self._token:
            return self._token
        if self._role_id and self._secret_id:
            return self.client.login_approle(self._role_id, self._secret_id)
        log_event(
            "secrets_vault_auth_missing",
            level="warning",
            provider=self.name,
            addr=self.addr,
            detail="OPENBAO_ADDR is set but neither OPENBAO_TOKEN nor "
            "OPENBAO_ROLE_ID + OPENBAO_SECRET_ID is configured",
        )
        return None

    def load(self) -> dict[str, str]:
        try:
            token = self._resolve_token()
            if token is None:
                return {}
            data = self.client.read_kv2(self.mount, self.path, token)
        except Exception as exc:
            # Unreachable vault, refused login, malformed response —
            # one degradation path for all of them: warn, fall back.
            log_event(
                "secrets_vault_unreachable",
                level="warning",
                provider=self.name,
                addr=self.addr,
                error=type(exc).__name__,
            )
            return {}
        if data is None:
            log_event(
                "secrets_vault_path_empty",
                level="warning",
                provider=self.name,
                addr=self.addr,
                path=f"{self.mount}/data/{self.path}",
                detail="no KV v2 document at the configured path; "
                "run scripts/seed-vault.sh or write the document",
            )
            return {}
        overlay = {k: v for k, v in data.items() if _ENV_KEY.match(k)}
        missing = [k for k in KNOWN_SECRET_KEYS if k not in overlay]
        if missing:
            log_event(
                "secrets_vault_keys_missing",
                level="warning",
                provider=self.name,
                path=f"{self.mount}/data/{self.path}",
                keys=missing,
            )
        return overlay
