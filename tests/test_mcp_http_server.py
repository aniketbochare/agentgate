"""Remote MCP server: bearer auth, fail-closed startup, and a real
protocol round-trip over the streamable HTTP transport.

Hermetic throughout: the app is driven in-process through Starlette's
TestClient (no sockets, no subprocess server), state is a fresh
platform state on the mock provider, and the vault test uses the
secrets seam's fake-client pattern. The token-resolution and
fail-closed tests need no SDK at all — `http_server.py` imports the
SDK only when an app is built, like `server.py` — so in the core
environment the protocol tests skip and the auth contract still runs.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.state import build_state

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "test-token-for-http-server"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


http_server = _load("agentgate_mcp_http_server", ROOT / "mcp" / "http_server.py")


def _sdk_required():
    # Same probe discipline as test_mcp_server.py: the submodule, not
    # the top-level name this repo's mcp/ directory would shadow.
    pytest.importorskip(
        "mcp.server.fastmcp", reason="mcp SDK is an optional extra (requirements-optional.txt)"
    )


@pytest.fixture()
def client():
    _sdk_required()
    from starlette.testclient import TestClient

    app = http_server.build_http_app(state=build_state(), token=TOKEN)
    # Host pinned to the loopback default the server binds: FastMCP's
    # DNS-rebinding protection (on for localhost binds) keys off it.
    with TestClient(app, base_url="http://127.0.0.1:8765") as test_client:
        yield test_client


def _rpc(client, payload, token=TOKEN, session_id=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id
    return client.post("/mcp", json=payload, headers=headers)


def _initialize(client, token=TOKEN):
    return _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "agentgate-tests", "version": "0"},
            },
        },
        token=token,
    )


def _session_id(client):
    response = _initialize(client)
    assert response.status_code == 200
    session_id = response.headers.get("mcp-session-id")
    assert session_id
    _rpc(
        client,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        session_id=session_id,
    )
    return session_id


# --- (a)/(b) the gate -------------------------------------------------


def test_mcp_endpoint_rejects_a_missing_token(client):
    response = _initialize(client, token=None)
    assert response.status_code == 401
    body = response.json()
    assert body["error"] == "unauthorized"
    assert TOKEN not in response.text


def test_mcp_endpoint_rejects_a_wrong_token(client):
    response = _initialize(client, token="not-the-token")
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"
    assert "not-the-token" not in response.text  # never echoed back


# --- (c)/(d) the protocol, with the token -----------------------------


def test_tools_list_succeeds_with_the_token(client):
    session_id = _session_id(client)
    response = _rpc(
        client,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        session_id=session_id,
    )
    assert response.status_code == 200
    names = sorted(t["name"] for t in response.json()["result"]["tools"])
    assert names == ["gateway_chat", "kb_add_article", "kb_list_articles", "rag_query"]


def test_tool_call_round_trip_with_the_token(client):
    session_id = _session_id(client)
    response = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "kb_list_articles", "arguments": {"tenant": "acme"}},
        },
        session_id=session_id,
    )
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    # Dict-returning tools arrive as a JSON text content block.
    payload = json.loads(result["content"][0]["text"])
    assert payload == {"tenant": "acme", "articles": []}


# --- (e) fail closed ---------------------------------------------------


def test_require_token_raises_without_one(monkeypatch):
    monkeypatch.delenv("AGENTGATE_MCP_TOKEN", raising=False)
    monkeypatch.delenv("OPENBAO_ADDR", raising=False)
    with pytest.raises(http_server.MissingTokenError):
        http_server.require_mcp_token()
    with pytest.raises(http_server.MissingTokenError):
        http_server.build_http_app(state=build_state(), env={})


def test_main_refuses_to_start_without_a_token():
    env = {"PATH": "/usr/bin:/bin", "HOME": str(ROOT)}
    proc = subprocess.run(
        [sys.executable, str(ROOT / "mcp" / "http_server.py")],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 2
    assert "AGENTGATE_MCP_TOKEN is not set" in proc.stderr
    assert "refuses to start" in proc.stderr


# --- (f) healthz: open, and empty of everything else -------------------


def test_healthz_is_open_and_data_free(client):
    response = client.get("/healthz")  # no Authorization header at all
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    for leak in ("gateway_chat", "rag_query", "kb_add_article", TOKEN, "agentgate"):
        assert leak not in response.text


# --- the secrets seam ---------------------------------------------------


def test_token_resolves_from_the_vault_overlay():
    from app.secrets import OpenBaoSecretsProvider

    class FakeClient:
        def read_kv2(self, mount, path, token):
            return {"AGENTGATE_MCP_TOKEN": "vault-held-token"}

    provider = OpenBaoSecretsProvider(client=FakeClient(), env={"OPENBAO_TOKEN": "root"})
    env: dict = {}
    assert http_server.resolve_mcp_token(env, provider=provider) == "vault-held-token"
    # The overlay wrote it into the target mapping, like every key.
    assert env["AGENTGATE_MCP_TOKEN"] == "vault-held-token"


def test_env_token_wins_when_no_vault(monkeypatch):
    monkeypatch.setenv("AGENTGATE_MCP_TOKEN", "env-held-token")
    monkeypatch.delenv("OPENBAO_ADDR", raising=False)
    assert http_server.resolve_mcp_token() == "env-held-token"
