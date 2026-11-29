# 0004 — Qdrant, with a managed Vertex option

**Status:** Accepted (Phase 2, 2026-11-29)

## Context

RAG needs a vector store with three properties: a tenant's documents must
never leak into another tenant's answers; the demo must run with no
infrastructure at all; and the same code must reach a real store in
production without call sites changing. The maintainer's production stack
is GCP, so the managed end-state matters as much as the local one.

## Decision

Define one store contract and implement it three ways:

- **In-memory store** (`app/rag/store.py`) — the default. Zero setup,
  deterministic, what the tests and the offline demo run against.
- **Qdrant** (`app/rag/qdrant_store.py`) — selected by setting
  `QDRANT_URL`: local Docker (`docker compose up qdrant`) for development,
  Qdrant Cloud for a hosted instance. Isolation is per-tenant
  *collections*: the default tenant keeps `agentgate_docs`, every other
  tenant gets `agentgate_docs_<tenant>`, resolved through the factory in
  `app/state.py` — never a module-level singleton.
- **Vertex AI Vector Search** — the documented managed path on GCP. It is
  a fourth implementation of the same contract, not a rewrite: the seam
  is the decision, and Vertex is where a GCP production deployment lands
  when it outgrows a self-run Qdrant.

Embeddings follow the same env logic on every store: Gemini embeddings
(`gemini-embedding-001`, 768-dim) when a Gemini key is set, the
deterministic hashing embedder otherwise — honest about not being
semantic, and measured by the eval gate either way.

## Consequences

- Tenant isolation is structural (separate collections / separate store
  instances), not a filter clause someone can forget — the property the
  console's knowledge-base injection relies on to be tenant-safe.
- Tests run Qdrant through its `:memory:` client, so the real store is
  covered with no server and no network.
- We run a database ourselves in the Docker path. That is the accepted
  cost of a portable, inspectable demo; the Vertex option exists
  precisely for deployments that don't want to.
- Collection naming is a convention, not an enforced schema. A future
  multi-region deployment would revisit it; nothing else in the codebase
  knows collection names exist.
