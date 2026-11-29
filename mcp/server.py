"""AgentGate MCP server — stdio transport, official `mcp` Python SDK.

Exposes the platform to any MCP client (Claude Code, Claude Desktop,
IDEs) as four tools: gateway_chat, rag_query, kb_add_article,
kb_list_articles. The tools delegate to handlers.py, which calls the
same service layer as the HTTP API, in-process.

The SDK is an optional extra (requirements-optional.txt) and is imported
only inside build_server() — this module, and the handlers, import and
test cleanly without it.

Run it (from the repo root, in a venv with the optional extras):

    pip install -r requirements-optional.txt
    python mcp/server.py

For the remote (streamable HTTP, bearer-authenticated) transport of
the same tools, see `http_server.py` in this directory and ADR 0009.

Provider keys work exactly as for the API: set them in the MCP host's
env configuration and routing lights up; unset, the server answers on
the deterministic mock provider. See mcp/README.md for host configs.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _load_handlers():
    """Load the sibling handlers module by path: deterministic whether
    this file runs as a script (mcp/ on sys.path) or is imported by a
    test loader, and immune to the local directory shadowing the SDK's
    own `mcp` package name."""
    spec = importlib.util.spec_from_file_location("agentgate_mcp_handlers", _HERE / "handlers.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


handlers = _load_handlers()


def _register_tools(server, state, bound_tenant=None):
    """Register the four AgentGate tools on a FastMCP instance.

    The one place tool wiring lives: the stdio server (below) and the
    streamable-HTTP server (`http_server.py`) both build through here,
    so the two transports can never drift apart — same tools, same
    handlers, same service layer.

    `bound_tenant` (ADR 0015) is captured here and passed to every
    handler call: when set, the server process serves that one
    tenant and refuses tool calls naming any other."""

    @server.tool()
    def gateway_chat(tenant: str, message: str) -> dict:
        """Send one chat message for a tenant through the AgentGate
        gateway (guardrails, routing, fallback, cost ledger). Returns
        the reply plus provider, model and cost."""
        return handlers.gateway_chat(tenant, message, state=state, bound_tenant=bound_tenant)

    @server.tool()
    def rag_query(tenant: str, question: str) -> dict:
        """Ask a grounded question over the tenant's knowledge base.
        Returns the answer with the sources it was grounded in."""
        return handlers.rag_query(tenant, question, state=state, bound_tenant=bound_tenant)

    @server.tool()
    def kb_add_article(tenant: str, title: str, text: str) -> dict:
        """Add a knowledge-base article to the tenant's own store so
        rag_query can answer from it (chunked and embedded on add)."""
        return handlers.kb_add_article(tenant, title, text, state=state, bound_tenant=bound_tenant)

    @server.tool()
    def kb_list_articles(tenant: str) -> dict:
        """List the knowledge-base articles injected for a tenant."""
        return handlers.kb_list_articles(tenant, state=state, bound_tenant=bound_tenant)

    return server


def build_fastmcp(state=None, bound_tenant=None, **settings):
    """Construct a FastMCP server with the four AgentGate tools.

    `state` is the platform state the tools will call (tests inject a
    fresh one); None means the handlers' lazy singleton. Extra keyword
    arguments are FastMCP settings (host, port, streamable_http_path,
    json_response, …) — the HTTP transport passes its own; stdio needs
    none."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "the MCP server needs the mcp SDK (optional extra): "
            "pip install -r requirements-optional.txt"
        ) from exc

    return _register_tools(FastMCP("agentgate", **settings), state, bound_tenant=bound_tenant)


def build_server(state=None, bound_tenant=None):
    """The stdio server, as before: a default-settings FastMCP with
    the four tools (kept as the entry point existing callers use)."""
    return build_fastmcp(state=state, bound_tenant=bound_tenant)


def main() -> None:
    # AGENTGATE_MCP_TENANT optionally binds this process to one
    # tenant (ADR 0015); unset, stdio keeps its process-spawn trust
    # model for all tenants.
    build_server(bound_tenant=handlers.bound_tenant_from_env()).run()  # stdio transport (the default)


if __name__ == "__main__":
    main()
