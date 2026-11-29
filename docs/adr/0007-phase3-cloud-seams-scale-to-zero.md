# 0007 — Phase 3: cloud seams, env-gated, scale-to-zero or not at all

**Status:** Accepted (Phase 3, 2026-11-29)

## Context

The platform needed a deployment story and Google Cloud integrations —
a Vertex AI route and vector store, a durable cost ledger, an event
surface, a stronger PII engine, an MCP server — under two constraints
that pull against each other:

- The operator's budget for the entire project is **under $100**, and
  the artifact is a demo: idle most of the time, bursty when shown.
- The maintainer's stated principle: *demo fast and cheap — the fewer
  dependencies the better.* Core `requirements.txt` is a design
  surface, not a dumping ground.

The obvious implementation — install the Google client libraries, add
the services, deploy something always-on — violates both: `google-cloud-*`
plus Presidio plus an MCP SDK would roughly triple the dependency
footprint, and the single most "managed" component, a Vertex AI Vector
Search endpoint, bills ~$0.30/hr (~$220/mo) for existing.

## Decision

Every Phase 3 integration is a **seam behind an env var, off by
default, with its dependency in `requirements-optional.txt`, lazily
imported at the seam and nowhere else**:

- Vertex route: a LiteLLM model string (`vertex_ai/…`) in a tenant
  route — no new provider class (ADR 0002 pays off again).
- VertexVectorStore: the existing store contract over aiplatform_v1,
  behind a thin wrapper client so it is fake-testable.
- Ledger sinks: JSONL locally, BigQuery batched remotely; the in-memory
  ledger stays the default and the live source for stats.
- Pub/Sub events: a publisher abstraction; NullPublisher by default;
  emission is fire-and-forget and failure-isolated from the chat path.
- Presidio: an alternative PII engine inside the existing guardrail
  screen, same rule-id contract, with a loud fallback to rules when
  the package or its model is absent.
- MCP server: a separate directory whose handlers call the service
  layer in-process; the SDK is imported only in its wiring module.

Deployment matches the seams: Cloud Run at min-instances 0 /
max-instances 2, Terraform for infrastructure, a manual-dispatch
GitHub Actions workflow authenticated by Workload Identity Federation
(no key files), and the eval gate required in CI. Vertex Vector Search
is **excluded from Terraform by decision**: it is created manually for
bounded experiments and undeployed the same day.

## Consequences

- The offline invariant survives intact: with no env vars set and no
  optional packages installed, the test suite, eval gate, demo and
  deployed image behave exactly as they did at Phase 2. CI installs
  core requirements only, which is what keeps this honest — a seam
  that secretly needs its extra fails CI, not the demo.
- Every seam is verified against a fake, and none against the live
  service. That is stated in each module rather than implied: the
  contracts are proven, the Google-side behaviour is not, and the
  first real deploy (§4 of `docs/deployment.md`) is the verification
  event for the small, deliberately thin live surface.
- Enabling a seam in the deployed image is a build change (layer the
  optional requirements in), not an env flip. Accepted: it makes
  "what is this deployment capable of spending on" a reviewed property
  of the image.
- The budget's residual risks are enumerated, not eliminated: a Vertex
  endpoint left deployed (~$7/day, caught by a $50 budget alert), and
  public-URL abuse bounded by rate limits and max-instances. Both are
  in `docs/deployment.md` §6.
