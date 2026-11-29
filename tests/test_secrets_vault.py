"""Secrets seam (ADR 0008): env default, OpenBao overlay when asked.

Everything here is offline by construction: the OpenBao client is
driven through a fake `httpx` transport, so the tests prove the
contract — KV v2 parsing, both auth shapes, overlay precedence,
logged fallback — without a vault server, exactly the way the Phase 3
seams are tested against fake Google clients.
"""
import httpx
import pytest

from app.observability import clear_logs, recent_logs
from app.secrets import (
    EnvSecretsProvider,
    OpenBaoSecretsProvider,
    apply_secrets_overlay,
    build_secrets_provider,
)
from app.secrets.openbao import OpenBaoClient
from app.state import build_state

VAULT_DOC = {
    "ANTHROPIC_API_KEY": "sk-vault-anthropic",
    "XAI_API_KEY": "xai-vault",
    "a note with spaces": "not an env name — must be filtered out",
}


@pytest.fixture(autouse=True)
def _clean_log_buffer():
    clear_logs()
    yield
    clear_logs()


def events_named(name):
    return [r for r in recent_logs(limit=500) if r.get("event") == name]


def make_client(handler) -> OpenBaoClient:
    return OpenBaoClient("http://bao.test:8200", transport=httpx.MockTransport(handler))


def kv_handler(doc, seen=None):
    """A handler that serves one KV v2 document and records requests."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(
            200, json={"data": {"data": doc, "metadata": {"version": 1}}}
        )

    return handler


def token_provider(handler, **env_overrides) -> OpenBaoSecretsProvider:
    env = {"OPENBAO_ADDR": "http://bao.test:8200", "OPENBAO_TOKEN": "s.dev-root"}
    env.update(env_overrides)
    return OpenBaoSecretsProvider(client=make_client(handler), env=env)


# ---------------------------------------------------------------------------
# KV v2 parsing + token auth
# ---------------------------------------------------------------------------
def test_kv2_document_parsed_and_token_header_sent():
    seen = []
    provider = token_provider(kv_handler(VAULT_DOC, seen))
    overlay = provider.load()
    # The payload is unwrapped from data.data; non-env-shaped keys drop.
    assert overlay == {"ANTHROPIC_API_KEY": "sk-vault-anthropic", "XAI_API_KEY": "xai-vault"}
    assert len(seen) == 1
    assert seen[0].url.path == "/v1/secret/data/agentgate"
    assert seen[0].headers["x-vault-token"] == "s.dev-root"


def test_custom_mount_and_path():
    seen = []
    provider = token_provider(
        kv_handler({}, seen), OPENBAO_KV_MOUNT="kv", OPENBAO_KV_PATH="apps/agentgate"
    )
    provider.load()
    assert seen[0].url.path == "/v1/kv/data/apps/agentgate"


# ---------------------------------------------------------------------------
# AppRole auth
# ---------------------------------------------------------------------------
def test_approle_login_shape_and_token_use():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/v1/auth/approle/login":
            import json

            assert json.loads(request.content) == {
                "role_id": "role-123",
                "secret_id": "secret-456",
            }
            return httpx.Response(200, json={"auth": {"client_token": "s.leased"}})
        assert request.headers["x-vault-token"] == "s.leased"
        return httpx.Response(200, json={"data": {"data": VAULT_DOC, "metadata": {}}})

    env = {
        "OPENBAO_ADDR": "http://bao.test:8200",
        "OPENBAO_ROLE_ID": "role-123",
        "OPENBAO_SECRET_ID": "secret-456",
    }
    provider = OpenBaoSecretsProvider(client=make_client(handler), env=env)
    assert provider.load()["ANTHROPIC_API_KEY"] == "sk-vault-anthropic"
    assert [c.url.path for c in calls] == [
        "/v1/auth/approle/login",
        "/v1/secret/data/agentgate",
    ]


def test_explicit_token_wins_over_approle():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path != "/v1/auth/approle/login"  # no login exchange
        assert request.headers["x-vault-token"] == "s.direct"
        return httpx.Response(200, json={"data": {"data": {}, "metadata": {}}})

    env = {
        "OPENBAO_ADDR": "http://bao.test:8200",
        "OPENBAO_TOKEN": "s.direct",
        "OPENBAO_ROLE_ID": "role-123",
        "OPENBAO_SECRET_ID": "secret-456",
    }
    provider = OpenBaoSecretsProvider(client=make_client(handler), env=env)
    assert provider.load() == {}


def test_no_credentials_configured_warns_and_returns_empty():
    provider = token_provider(kv_handler(VAULT_DOC), OPENBAO_TOKEN="")
    assert provider.load() == {}
    warnings = events_named("secrets_vault_auth_missing")
    assert warnings and warnings[0]["level"] == "warning"


# ---------------------------------------------------------------------------
# Fallback behaviour — the demo must never crash on its vault
# ---------------------------------------------------------------------------
def test_unreachable_vault_falls_back_with_warning():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    provider = token_provider(handler)
    assert provider.load() == {}
    warnings = events_named("secrets_vault_unreachable")
    assert warnings and warnings[0]["error"] == "ConnectError"


def test_vault_error_status_falls_back_with_warning():
    provider = token_provider(lambda request: httpx.Response(503, json={}))
    assert provider.load() == {}
    assert events_named("secrets_vault_unreachable")[0]["error"] == "OpenBaoError"


def test_missing_document_warns_path_empty():
    provider = token_provider(lambda request: httpx.Response(404, json={}))
    assert provider.load() == {}
    warnings = events_named("secrets_vault_path_empty")
    assert warnings and warnings[0]["path"] == "secret/data/agentgate"


def test_missing_known_keys_are_named_in_a_warning():
    provider = token_provider(kv_handler({"ANTHROPIC_API_KEY": "sk-only"}))
    assert provider.load() == {"ANTHROPIC_API_KEY": "sk-only"}
    warnings = events_named("secrets_vault_keys_missing")
    assert warnings
    assert "GEMINI_API_KEY" in warnings[0]["keys"]
    assert "ANTHROPIC_API_KEY" not in warnings[0]["keys"]


def test_build_state_survives_an_unreachable_vault(monkeypatch):
    monkeypatch.setenv("OPENBAO_ADDR", "http://127.0.0.1:1")  # nothing listens there
    monkeypatch.setenv("OPENBAO_TOKEN", "s.dev")
    state = build_state()
    assert state.gateway is not None
    assert events_named("secrets_vault_unreachable")


# ---------------------------------------------------------------------------
# Overlay precedence + factory
# ---------------------------------------------------------------------------
def test_overlay_precedence_vault_wins_env_fills_gaps():
    provider = token_provider(kv_handler(VAULT_DOC))
    target = {"ANTHROPIC_API_KEY": "sk-env", "GEMINI_API_KEY": "gm-env"}
    result = apply_secrets_overlay(provider=provider, target=target)
    assert target["ANTHROPIC_API_KEY"] == "sk-vault-anthropic"  # vault wins
    assert target["XAI_API_KEY"] == "xai-vault"  # vault-only key lands
    assert target["GEMINI_API_KEY"] == "gm-env"  # env fills the gap
    assert result == {
        "provider": "openbao",
        "applied": ["ANTHROPIC_API_KEY", "XAI_API_KEY"],
    }
    applied_events = events_named("secrets_overlay_applied")
    assert applied_events and applied_events[0]["keys"] == result["applied"]


def test_factory_selects_env_by_default():
    provider = build_secrets_provider({})
    assert isinstance(provider, EnvSecretsProvider)
    assert provider.load() == {}
    result = apply_secrets_overlay(env={}, target={})
    assert result == {"provider": "env", "applied": []}


def test_factory_selects_openbao_only_when_addr_set():
    provider = build_secrets_provider({"OPENBAO_ADDR": "http://localhost:8200"})
    assert isinstance(provider, OpenBaoSecretsProvider)
    assert provider.mount == "secret" and provider.path == "agentgate"
