"""AgentGate MCP server — streamable HTTP transport, bearer-authenticated.

The remote twin of `server.py`: the same four tools, registered by the
same code (`server.build_fastmcp` → `handlers.py` → the platform's
service layer), served over the MCP streamable HTTP transport at
`/mcp` so a client on another machine — Claude Code or Claude Desktop
with a custom `Authorization` header — can reach the platform as a
remote MCP server / custom connector.

Why this file is shaped the way it is (ADR 0009):

- **Fail closed.** A network listener is not stdio: anything that can
  reach the port can call the tools, and `kb_add_article` writes.
  The server therefore refuses to start unless `AGENTGATE_MCP_TOKEN`
  is set — there is no unauthenticated remote mode, not even a
  "localhost-only" one, because "localhost" stops meaning anything
  the moment a tunnel or a proxy is involved. The token resolves
  through the platform's secrets seam (`app.secrets`), so an OpenBao
  vault overlays it exactly like the provider keys (ADR 0008).
- **One comparison, done properly.** The `Authorization: Bearer …`
  value is checked with `hmac.compare_digest` (constant time). The
  token is never logged, never echoed in a response, and never put in
  a URL — auth failures log a structured event naming the *reason*
  (missing / malformed / mismatch), never the value presented.
- **`/healthz` is open and empty.** Load balancers and Cloud Run need
  a liveness probe that works before credentials exist; it returns
  `{"status": "ok"}` and nothing else — no config, no tool list, no
  version. Everything else on the listener requires the token.
- **stdio keeps its trust model.** `server.py` stays unauthenticated:
  the host spawns it as a local process, and process spawn *is* the
  access control there. The contrast is deliberate and documented in
  mcp/README.md.

Run it (from the repo root, in a venv with the optional extras):

    pip install -r requirements-optional.txt
    AGENTGATE_MCP_TOKEN=<a long random value> python mcp/http_server.py

Env: `MCP_HTTP_HOST` (default 127.0.0.1), `MCP_HTTP_PORT` (default
8765). Binding 0.0.0.0 is an explicit operator choice — do it only
behind TLS (Cloud Run terminates it) or on a network you trust.
`AGENTGATE_MCP_TENANT` optionally binds the listener to a single
tenant (ADR 0015): the token authenticates the caller, the binding
scopes the tools to that tenant's data only.
"""
from __future__ import annotations

import hmac
import importlib.util
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.observability import log_event  # noqa: E402
from app.secrets import apply_secrets_overlay  # noqa: E402

TOKEN_ENV = "AGENTGATE_MCP_TOKEN"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"


def _load_sibling(name: str, filename: str):
    """Load a module from this directory by path — the same pattern
    server.py uses for handlers.py, immune to this directory shadowing
    the SDK's own `mcp` package name."""
    spec = importlib.util.spec_from_file_location(name, _HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MissingTokenError(RuntimeError):
    """AGENTGATE_MCP_TOKEN is not set — the HTTP server must not start."""


def resolve_mcp_token(env: dict | None = None, *, provider=None) -> str | None:
    """Resolve the bearer token through the secrets seam.

    Runs the platform's startup overlay (OpenBao when `OPENBAO_ADDR`
    is set, env otherwise — ADR 0008) onto `env`, then reads
    `AGENTGATE_MCP_TOKEN` from it. Returns None when no token is
    configured anywhere. `provider` is injectable for tests, like the
    seam itself."""
    env = os.environ if env is None else env
    apply_secrets_overlay(env, target=env, provider=provider)
    token = (env.get(TOKEN_ENV) or "").strip()
    return token or None


def require_mcp_token(env: dict | None = None, *, provider=None) -> str:
    """The token, or raise MissingTokenError — the fail-closed gate
    every startup path goes through."""
    token = resolve_mcp_token(env, provider=provider)
    if token is None:
        raise MissingTokenError(
            f"{TOKEN_ENV} is not set: the MCP HTTP server refuses to "
            "start without a bearer token (there is no unauthenticated "
            "remote mode). Set it in the environment, or in the "
            "OpenBao vault document when OPENBAO_ADDR is configured."
        )
    return token


class BearerAuthMiddleware:
    """ASGI gate in front of the MCP app: every path except /healthz
    requires `Authorization: Bearer <token>`.

    Pure ASGI (no framework dependency of its own) so it wraps the
    FastMCP Starlette app without caring which Starlette version the
    SDK pinned. Non-HTTP scopes (lifespan, websocket) pass through
    untouched — the session manager's lifespan must run regardless;
    it exposes nothing by itself.
    """

    def __init__(self, app, token: str):
        self.app = app
        self._token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == HEALTH_PATH:
            await self.app(scope, receive, send)
            return
        reason = self._check(scope)
        if reason is not None:
            log_event(
                "mcp_http_auth_failed",
                level="warning",
                path=scope.get("path"),
                reason=reason,
            )
            from starlette.responses import JSONResponse

            response = JSONResponse(
                {
                    "error": "unauthorized",
                    "detail": "a valid Authorization: Bearer token is required",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _check(self, scope) -> str | None:
        """None when the request is authorized, else the failure
        reason (a category, never the presented value)."""
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        presented = headers.get("authorization")
        if presented is None:
            return "missing_authorization_header"
        scheme, _, value = presented.partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            return "malformed_authorization_header"
        if not hmac.compare_digest(value.strip(), self._token):
            return "token_mismatch"
        return None


def build_http_app(state=None, *, token: str | None = None, env: dict | None = None):
    """The authenticated ASGI app for the remote MCP server.

    `token` is explicit for tests; when omitted it is resolved (and
    required) through the secrets seam from `env`. Raises
    MissingTokenError before building anything when no token is
    available — fail fast, fail closed."""
    if token is None:
        token = require_mcp_token(env)
    server_module = _load_sibling("agentgate_mcp_server", "server.py")
    config = os.environ if env is None else env
    handlers_module = _load_sibling("agentgate_mcp_handlers", "handlers.py")
    fastmcp = server_module.build_fastmcp(
        state=state,
        # AGENTGATE_MCP_TENANT optionally binds this listener to one
        # tenant (ADR 0015): the bearer token authenticates the
        # caller, the binding scopes what the caller can reach.
        bound_tenant=handlers_module.bound_tenant_from_env(config),
        host=config.get("MCP_HTTP_HOST") or DEFAULT_HOST,
        port=int(config.get("MCP_HTTP_PORT") or DEFAULT_PORT),
        streamable_http_path=MCP_PATH,
        # JSON responses instead of SSE streams for ordinary
        # request/response calls: spec-compliant, and it keeps the
        # endpoint curl-able for operators (see the smoke test in
        # mcp/README.md).
        json_response=True,
    )
    inner = fastmcp.streamable_http_app()

    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    async def healthz(request):
        # Liveness only — deliberately no config, tool list or
        # version. The auth middleware lets this path through.
        return JSONResponse({"status": "ok"})

    from starlette.applications import Starlette

    app = Starlette(
        routes=[Route(HEALTH_PATH, healthz, methods=["GET"]), Mount("/", app=inner)],
        lifespan=inner.router.lifespan_context,
    )
    return BearerAuthMiddleware(app, token)


def main() -> int:
    env = os.environ
    try:
        token = require_mcp_token(env)
    except MissingTokenError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    host = env.get("MCP_HTTP_HOST") or DEFAULT_HOST
    try:
        port = int(env.get("MCP_HTTP_PORT") or DEFAULT_PORT)
    except ValueError:
        print(
            f"error: MCP_HTTP_PORT={env.get('MCP_HTTP_PORT')!r} is not a port number",
            file=sys.stderr,
        )
        return 2

    import uvicorn

    app = build_http_app(token=token)
    log_event("mcp_http_server_starting", host=host, port=port, path=MCP_PATH, auth="bearer")
    uvicorn.run(app, host=host, port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
