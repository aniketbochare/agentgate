# 0001 — Build the gateway, own the policy layer

**Status:** Accepted (Phase 1, 2026-11-29)

## Context

The product claim of AgentGate is per-tenant model policy: which model a
tenant's traffic hits first, what it falls back to, when a sick provider
gets cut off, how fast a tenant may call, what gets cached, and what every
call cost — applied uniformly to every generation, whichever vendor serves
it.

Hosted LLM gateways and provider-side routing services all offer some of
this. Adopting one would move the policy — the thing this platform exists
to demonstrate and control — into a vendor's config UI: not in the repo,
not diffable, not unit-testable, and silently different per provider
feature tier. It would also put a network dependency between the demo and
its own core behaviour.

## Decision

Build the gateway in-process, in plain Python. All policy lives in
`Gateway` (`app/gateway/router.py`): guardrail hand-off, per-tenant rate
limiting, response cache, per-provider circuit breakers, route tables with
fallback chains, and the cost ledger. Providers are deliberately dumb
transports behind one contract — `complete(messages, model, tenant)` and
`stream_complete(...)` — and contain no policy at all.

```mermaid
flowchart LR
    F[Feature code<br/>API · RAG chain · agent] --> GW
    subgraph GW[Gateway — the one policy layer]
        direction LR
        L[Limiter] --> C[Cache] --> B[Breaker] --> R[Router + fallback] --> D[(Cost ledger)]
    end
    GW --> N[Native providers]
    GW --> T[LiteLLM transport]
    GW --> M[Mock provider]
```

Providers sit *below* the policy pipeline and contain none of it — which
is why a new transport can never accidentally bypass a layer.

## Consequences

- Policy is testable offline with a faked transport: the whole pipeline
  (breaker trips, 429s, cache hits, ledger math) is covered by unit tests
  with no sockets and no keys, and the demo runs end-to-end on a
  deterministic mock provider.
- Every feature above the gateway — the LangChain RAG chain, the LangGraph
  agent, the console — inherits the policy for free by calling the
  gateway, and cannot accidentally bypass it.
- We own the gaps a hosted gateway would have filled: limiter and cache
  state are per-process (behind two replicas a tenant effectively gets
  double the rate), and there is no provider-side key vault. Both classes
  were built as seams — injectable clock, snapshot methods — so the
  distributed (Redis) version is a construction swap, not a redesign.
- Production deployment would put this same process behind a real API
  gateway / load balancer for TLS and edge auth. The policy layer does not
  move; only the edge does.
