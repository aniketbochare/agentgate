# 0002 — LiteLLM as transport, not router

**Status:** Accepted (Phase 2, 2026-11-29)

## Context

Tenants need to route to *any* model, not just the vendors we hand-wrote
providers for. LiteLLM speaks 100+ providers behind one call shape, which
solves the breadth problem in one dependency. But LiteLLM also ships its
own Router — fallback chains, cooldowns, load balancing — which overlaps
almost exactly with the policy layer ADR 0001 says we own. Using both
routers would mean two fallback engines with different semantics, and no
single answer to "why did this call go there, and what did it cost?"

## Decision

Use LiteLLM purely as a transport beneath our router. One provider class,
`LiteLLMProvider` (`app/gateway/providers.py`), carries LiteLLM model
strings (`groq/…`, `gemini/…`, `anthropic/…`, `xai/…`, `openai/…`) and
folds each response into the same `Completion` contract as the native
providers. LiteLLM's internal Router/fallback configuration is
deliberately unused.

The README states the rationale, and it is the rule:

> LiteLLM is used purely as a *transport beneath* the router — deliberately
> **not** as the routing layer. Its internal Router/fallback configuration
> goes unused, because AgentGate already owns that policy: guardrails,
> rate limiting, the response cache, circuit breakers and the cost ledger
> all sit in front of every hop, whichever transport carries it, and there
> must be exactly one policy layer — ours — so behaviour is uniform across
> native and LiteLLM hops and testable offline with the transport faked.

## Consequences

- A tenant's route can name any LiteLLM model with no new provider class;
  adding a vendor is a route-table entry, not a code change.
- Behaviour is uniform: a LiteLLM hop gets the same breaker, cache,
  limiter and ledger treatment as a native hop. Cost reporting prefers
  `litellm.completion_cost` when available and falls back to the local
  estimated price table, so LiteLLM traffic lands in the same ledger.
- We give up LiteLLM Router features (its own cooldowns and balancing).
  That is the point: duplicated policy with different semantics is worse
  than one policy layer we can test.
- Tests fake `litellm` via `sys.modules`, keeping the suite offline.
- One transport quirk is handled here, not in policy: Groq sits behind
  Cloudflare and rejects default HTTP-client User-Agents
  (`403 error 1010`), so `LiteLLMProvider` sends an explicit
  `User-Agent` via `extra_headers` on every call.
