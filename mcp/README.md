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

## Design notes

- **One service layer, two transports.** HTTP and MCP are both thin
  shells over `app/state.py`'s subsystems. A behaviour change lands in
  exactly one place and both surfaces inherit it.
- **Guardrails are not optional on this surface either.** `gateway_chat`
  screens before it routes, in the same order as `POST /gateway/chat`;
  a blocked message returns the rule id and never reaches a provider.
- **stdio only.** A network transport (streamable HTTP) would need
  authentication before it is safe to expose; the demo posture is a
  local process a developer's own tools spawn.
