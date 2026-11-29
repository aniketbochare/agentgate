# Security Policy

## Reporting a vulnerability

AgentGate is a demonstration platform maintained by one person. If you
find a security issue, please report it privately — open a vulnerability
report via GitHub's **Security → Report a vulnerability** on the
[agentgate repository](https://github.com/aniketbochare/agentgate), or
contact the maintainer through their GitHub profile
([@aniketbochare](https://github.com/aniketbochare)). Please don't open a
public issue for a sensitive report. Expect an acknowledgement within a
few days; there is no bug bounty.

## What is demo-grade here — read this before deploying anything

AgentGate is built to demonstrate GenAI platform architecture. It runs
with **no authentication or authorization by design**, and several
controls are teaching implementations. Concretely:

- **No authN/Z.** Every API endpoint, including per-tenant routes and
  knowledge-base injection, is open to anyone who can reach the server.
  There are no per-tenant API keys. Do not expose an unmodified instance
  to a network you don't fully trust.
- **State is process-local.** The cost ledger, prompt library, rate
  limiter, response cache and the LangGraph checkpointer are in-memory;
  a restart clears them, and replicas don't share them.
- **Guardrails are a floor, not a ceiling.** The input screen
  (`app/guardrails/screen.py`) is deterministic rules: it catches
  textbook injection patterns and redacts SSN / card shapes, and it is
  trivially evaded by paraphrase. It screens input only — there is no
  output screening.
- **Costs are estimates.** Ledger prices come from a local table
  (`ESTIMATED_PRICES_PER_1M`), not from provider billing.
- **Secrets handling is the one production-grade part:** API keys come
  from environment variables only, are never committed (`.env` is
  gitignored), and the console's ElevenLabs key is typed into the page
  and used from the browser only — it is never sent to this server.

## What production would add

Per-tenant API keys with authN/Z in front of every route; budget caps
alongside the rate limits; prompt-change approvals; Microsoft Presidio
for PII plus a model-based injection classifier and output screening
(ADR 0005); distributed (Redis) limiter/cache state and a durable
(Postgres/Redis) agent checkpointer; TLS termination and edge auth at a
real API gateway; OpenTelemetry tracing behind the
`app/observability.py` seam; and secret management via a cloud KMS /
secret manager instead of plain env vars.

## Supported versions

Only the latest release is maintained. Fixes land on `main` and in the
next release; there are no backport branches.
