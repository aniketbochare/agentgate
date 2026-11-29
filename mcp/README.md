# AgentGate MCP server

The platform, exposed as [Model Context Protocol](https://modelcontextprotocol.io)
tools — so an MCP client can chat through the gateway, ask the knowledge
base, and inject articles, with the same guardrails, routing, fallback
and cost accounting as the HTTP API. The tools call the service layer
in-process (`mcp/handlers.py`); there is no HTTP hop and no second
implementation of anything.

| Tool | Arguments | Returns |
|---|---|---|
| `gateway_chat` | `tenant`, `message` | reply + provider / model / tokens / cost, or a `guardrail_blocked` error naming the rule |
| `rag_query` | `tenant`, `question` | grounded answer + sources (doc ids, chunk ids, scores) |
| `kb_add_article` | `tenant`, `title`, `text` | the article id (`kb-…`) and its chunk count |
| `kb_list_articles` | `tenant` | the tenant's injected articles |

## Run it

The `mcp` SDK is an optional extra — the platform's core requirements do
not include it:

```bash
pip install -r requirements-optional.txt
python mcp/server.py        # stdio transport
```

With no provider keys in the environment, the server answers on the
deterministic mock provider, fully offline. Set keys in the host config
(below) and the tenants light up exactly as they do for the API —
including the Groq-first cost ladder and the `vertex` / `offline-local`
routes when their env vars are present.

## Claude Code

```bash
claude mcp add agentgate -- /path/to/agentgate/.venv/bin/python /path/to/agentgate/mcp/server.py
```

## Claude Desktop (and other JSON-config hosts)

```json
{
  "mcpServers": {
    "agentgate": {
      "command": "/path/to/agentgate/.venv/bin/python",
      "args": ["/path/to/agentgate/mcp/server.py"],
      "env": {
        "GROQ_API_KEY": "…",
        "GEMINI_API_KEY": "…"
      }
    }
  }
}
```

Omit the `env` block to run on the mock provider. Keys placed here live
in the host's config file on your machine — they are never read from,
or written to, this repository.

## Remote: streamable HTTP with bearer auth

The same four tools, served over the MCP streamable HTTP transport so
a client on another machine can add AgentGate as a remote MCP server
(ADR 0009). This is a different trust model from stdio — anything that
can reach the port can call the tools, and one of them writes — so the
HTTP server is authenticated and **fails closed**:

```bash
pip install -r requirements-optional.txt
AGENTGATE_MCP_TOKEN=<a long random value> python mcp/http_server.py
# serves /mcp on 127.0.0.1:8765 (MCP_HTTP_HOST / MCP_HTTP_PORT override)
```

- **No token, no server.** With `AGENTGATE_MCP_TOKEN` unset the
  process exits with an error before binding — there is no
  unauthenticated remote mode. The token resolves through the
  platform's secrets seam: set it in the environment, or leave it in
  the OpenBao vault document with `OPENBAO_ADDR` configured
  (ADR 0008) — same overlay as the provider keys.
- Clients present it as `Authorization: Bearer <token>`. The check is
  a constant-time comparison; failures get a plain JSON `401` and a
  structured log event naming the failure category. The token is
  never logged, echoed, or put in a URL.
- `GET /healthz` is the one unauthenticated route: it returns
  `{"status": "ok"}` and nothing else (no config, no tool list), so
  load balancers and Cloud Run probes work.
- The default bind is loopback. Binding `0.0.0.0` is an explicit
  choice: do it only behind TLS (Cloud Run terminates it) or on a
  network you trust — a bearer token over plaintext HTTP is a
  credential handed to anyone watching.

Smoke it with curl (the server answers ordinary calls with plain
JSON):

```bash
curl -s localhost:8765/healthz                                   # {"status":"ok"}
curl -s -X POST localhost:8765/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'   # 401 without the header
curl -s -X POST localhost:8765/mcp -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $AGENTGATE_MCP_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'   # 200 + an Mcp-Session-Id header
```

### Claude Code (remote)

```bash
claude mcp add --transport http agentgate http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer <your-token>"
```

Point the URL at wherever the server is reachable — the same
machine, your LAN, or the Cloud Run URL once deployed.

### Claude Desktop (remote)

Desktop's JSON config accepts a remote server entry with a URL and
headers:

```json
{
  "mcpServers": {
    "agentgate": {
      "url": "http://127.0.0.1:8765/mcp",
      "headers": {
        "Authorization": "Bearer <your-token>"
      }
    }
  }
}
```

On Desktop builds whose config only spawns local processes, bridge
the same endpoint with `mcp-remote` instead — the URL and header are
identical:

```json
{
  "mcpServers": {
    "agentgate": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote", "http://127.0.0.1:8765/mcp",
        "--header", "Authorization: Bearer <your-token>"
      ]
    }
  }
}
```

### Claude.ai web custom connectors — not yet

The web app's custom-connector flow expects an **OAuth 2.0**
authorization server in front of a remote MCP endpoint; it cannot
use a static bearer token. So today this server is a connector for
Claude Code and Claude Desktop, and **not** for claude.ai in the
browser. Adding OAuth (authorization server + token verifier in
place of the shared-secret comparison) is the documented next step —
the seam is the auth middleware in `mcp/http_server.py`, and
ADR 0009 records the reasoning. We would rather state this plainly
than let you find it in a failed connect dialog.

### Run it in Docker

The same image runs the HTTP server via command override (the MCP
SDK is an optional extra, so build with `INSTALL_OPTIONAL=1`):

```bash
docker build --build-arg INSTALL_OPTIONAL=1 -t agentgate-mcp .
docker run -e AGENTGATE_MCP_TOKEN=<a long random value> \
  -e MCP_HTTP_HOST=0.0.0.0 -p 8765:8765 \
  agentgate-mcp python mcp/http_server.py
```

Or via compose, profile-gated and on-demand (nothing runs — or
costs — until you start it):

```bash
AGENTGATE_MCP_TOKEN=<a long random value> \
  docker compose --profile mcp up -d agentgate-mcp
```

Deployed to Cloud Run (the Phase 3 pipeline, `docs/deployment.md`),
the public HTTPS URL is what turns this into a connector you can add
from anywhere; the token goes in Secret Manager / the vault, never
in the image or the repo.

## Design notes

- **One service layer, two transports.** HTTP and MCP are both thin
  shells over `app/state.py`'s subsystems. A behaviour change lands in
  exactly one place and both surfaces inherit it.
- **Guardrails are not optional on this surface either.** `gateway_chat`
  screens before it routes, in the same order as `POST /gateway/chat`;
  a blocked message returns the rule id and never reaches a provider.
- **Two transports, two trust models.** stdio (`server.py`) is a
  local process the host spawns — spawn *is* the access control, so
  it carries no auth. Streamable HTTP (`http_server.py`) is a
  network listener, so it is bearer-authenticated and refuses to
  start without a token (ADR 0009). Both are built by the same
  registration code over these handlers; neither re-implements a
  tool.
- **Optional tenant binding (ADR 0015).** Every tool takes the
  tenant as an argument, and both trust models above authenticate
  the *caller*, not a tenant. Set `AGENTGATE_MCP_TENANT` to bind a
  server process to one tenant: the handlers then refuse tool
  calls naming any other tenant before touching state. Unset
  keeps the operator-trust default — one process, all tenants —
  which is the right shape for a personal MCP server and the
  wrong shape for a shared one; the binding is how a deployment
  narrows it (e.g. one HTTP listener per tenant).
