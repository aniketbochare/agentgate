# 0004 — Qdrant, with a managed Vertex option

**Status:** Accepted (Phase 2, 2026-11-29); amended 2026-11-29 (cheap-first
ordering, Pinecone + Elastic stores, Vertex explicit-only — see the
amendment at the end of this record)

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

## Amendment — 2026-11-29: cheap-first ordering, two more stores

The Phase 3 deployment work priced the options, and the maintainer's
directive followed: **keep vector storage cheap; the expensive
pay-as-you-go option stays out of the default path.** A deployed
Vertex Vector Search endpoint bills ≈ $0.30/hr (≈ $220/mo) for merely
existing — the one line item that can eat the project's $100 ceiling
unattended (docs/deployment.md §2). The decision above stands (one
contract, Qdrant as the default real store, Vertex as the managed GCP
end-state), with three changes:

1. **Two more implementations of the same contract**, both on the
   cheap side of the line:
   - **Pinecone serverless** (`app/rag/pinecone_store.py`) — the
     hosted option: free tier / per-request pricing, no hourly
     endpoint. Tenant isolation via *namespaces* (tenant id =
     namespace); citation metadata is stored on the vectors and
     returns with query results, so — unlike the Vertex seam — no
     chunk text is process-local.
   - **Elasticsearch / OpenSearch** (`app/rag/elastic_store.py`) —
     the other $0 self-hosted option (one Docker container), and the
     store whose production behaviour the maintainer knows best.
     Tenant isolation via an *index per tenant* (the same naming as
     the Qdrant collections), chosen over a shared index + tenant
     filter field for the same reason this record chose per-tenant
     collections: isolation stays structural, with no filter clause
     on the query path to forget. At hundreds of tenants the shared
     index + filter design wins on index overhead; that is the named
     condition for revisiting this choice.
2. **Selection is one explicit function** (`app.state.selected_store_kind`):
   an explicit `VECTOR_STORE` (`qdrant|pinecone|elastic|vertex|memory`)
   always wins; else Qdrant when `QDRANT_URL` is set; else in-memory.
3. **Vertex is explicit-only, never inferred.** Phase 3 originally
   selected the Vertex store whenever `VERTEX_INDEX_ENDPOINT` was
   set. That inference is removed: leftover env from a bounded
   experiment must not be able to switch on an hourly-billing store.
   Vertex remains a full implementation of the contract, chosen
   deliberately per deployment — a seam, not a default.

Core requirements are unchanged: both new clients are optional extras
in requirements-optional.txt, lazily imported at their seams, and
fake-tested like the Vertex store before them.
