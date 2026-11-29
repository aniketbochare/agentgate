# 0009 — The MCP server goes remote: streamable HTTP behind a bearer token, fail closed

**Status:** Accepted (2026-11-29)

## Context

The MCP server shipped in Phase 3 as a stdio process (`mcp/server.py`):
the host — Claude Code, Claude Desktop — spawns it locally, and process
spawn is the access control. That is the right trust model for a
developer's own machine and a hard limit everywhere else: a client on
another machine, or a hosted Claude surface, cannot spawn your process.
Being addable as a **remote MCP server / custom connector** requires a
network transport, and a network transport changes the threat model
completely:

- Anything that can reach the port can call the tools. The surface is
  not read-only: `kb_add_article` writes to a tenant's knowledge base,
  and `gateway_chat` spends real provider money when keys are set.
- "Bind it to localhost" is not an answer. Tunnels, port forwards,
  sidecar proxies and one careless `0.0.0.0` later, localhost-only is a
  hope, not a control.
- The MCP specification's own answer for remote servers is OAuth 2.0
  (authorization server, dynamic client registration, PKCE) — and that
  is what Claude.ai's web custom connectors expect. It is also a
  meaningful build: an authorization server is a security product of
  its own, not a middleware.

The options, against the project's standing constraints (budget under
$100, few dependencies, honesty about what is and isn't built):

- **Stay stdio-only.** Zero risk, zero reach. The README already said
  a network transport "would need authentication before it is safe";
  this ADR is that sentence coming due.
- **Streamable HTTP + bearer token.** The SDK's remote transport, one
  shared secret, constant-time comparison. Claude Code and Claude
  Desktop both accept remote servers with custom headers today, so
  this is a working connector for the clients a developer actually
  runs locally. It is not what the Claude.ai *web* connector flow
  expects.
- **Streamable HTTP + full OAuth 2.0.** The complete story, including
  the web connector — at the cost of building (or embedding) an
  authorization server before any of it can be reviewed sensibly.
  Sequencing that first would delay a working, honestly-scoped remote
  server by weeks to serve one additional client surface.

## Decision

Ship the remote transport now, bearer-authenticated, and write down
exactly where its reach ends:

- **Same tools, same code path.** `mcp/http_server.py` builds its
  FastMCP instance through `server.build_fastmcp` — the registration
  code the stdio server uses — over the SDK's streamable HTTP
  transport at `/mcp`, with JSON responses. Handlers and the service
  layer are untouched; a behaviour change still lands in one place.
- **Fail closed, no exceptions.** The server refuses to start unless
  `AGENTGATE_MCP_TOKEN` is set — no unauthenticated mode, no
  localhost carve-out. The token resolves through the secrets seam
  (ADR 0008): env by default, the OpenBao document when
  `OPENBAO_ADDR` is configured. It is in `KNOWN_SECRET_KEYS` and the
  seed script's placeholder document, like every other secret.
- **The check is small and done properly.** An ASGI middleware
  compares the `Authorization: Bearer …` value with
  `hmac.compare_digest`. Failures return a plain JSON 401 and log a
  structured event naming the failure *category* (missing / malformed
  / mismatch). The token is never logged, never echoed, never in a
  URL.
- **`/healthz` is unauthenticated and empty.** Probes (compose,
  Cloud Run) must work before credentials exist, so it returns
  `{"status": "ok"}` — no config, no tool list, no version. That is
  the entire unauthenticated surface.
- **stdio is unchanged.** Its trust model (the host spawns it; spawn
  is the control) is stated next to the HTTP server's wherever both
  are documented, so nobody mistakes one for the other.
- **Deployment stays scale-to-zero.** The same Docker image runs the
  HTTP server via command override (built with `INSTALL_OPTIONAL=1`
  for the SDK); compose gains a profile-gated `agentgate-mcp`
  service. Nothing new is always-on; the Cloud Run story is the
  existing one — the public URL is what makes it a connector, and
  creating it waits on the operator's GCP project, like the rest of
  Phase 3's deploy.

## Consequences

- Claude Code and Claude Desktop can add AgentGate as a remote
  server today (`claude mcp add --transport http … --header
  "Authorization: Bearer …"`), from the same machine or across a
  network the operator controls.
- **The Claude.ai web custom-connector flow is explicitly not
  supported yet.** It expects OAuth 2.0; a static bearer token is not
  something it can use. The documented next step is an OAuth
  authorization-server seam in front of this same endpoint — the
  FastMCP construction already accepts `auth` settings, and the
  middleware seam is where a token *verifier* replaces the shared
  secret comparison. Until that lands, the README says so in plain
  words rather than letting a user discover it in a failed connect.
- A bearer token is a shared secret: one credential for all clients,
  no per-client identity, no scopes, revocation = rotate and
  redistribute. That is proportionate for a single-operator demo
  platform and would not be for a multi-user product — the OAuth
  step is where per-client identity belongs, and this ADR is the
  record that we know it.
- TLS is the platform's job, not the app's: locally the default bind
  is loopback; remotely, Cloud Run (or any reverse proxy) terminates
  TLS. A bearer token over plaintext HTTP on an untrusted network is
  a credential handed to the network — the docs say so at the exact
  place the `0.0.0.0` bind is documented.
- Like the other Phase 3 seams, this is tested hermetically: the
  ASGI app is driven in-process through the real JSON-RPC wire format
  (401s, tools/list, a tool call, the fail-closed startup, the vault
  overlay), and the module was smoke-run live against curl. It has
  not been exercised from a real Claude client against a public URL —
  that check needs the Cloud Run deploy above.
