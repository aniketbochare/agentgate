# 0017 — Tenant erasure: one operation, every store, an honest ledger policy

**Status:** Accepted (2026-11-29)

## Context

Design-doc gap G-3 (High, new in the 2026-11-29 audit): privacy
law gives individuals erasure rights and enterprise contracts
carry deletion clauses, but AgentGate had exactly one delete
endpoint — a single knowledge-base article. A tenant's data lived
in the vector store, the prompt library, survey records, agent
checkpoints, the response cache, canary configs, the fine-tuning
registry and dataset files on disk, and "delete everything about
customer X" was a manual engineering exercise. That blocks
regulated tenants from putting real data here, and it gets harder
with every store the platform adds — which is why it was designed
now, while the store list is short and enumerable by construction.

## Decision

### 1. One operation walks every store seam

`app/erasure.py::erase_tenant(state, tenant, actor=...)` purges,
in order: vector store + KB registry (documents deleted through
each store's existing `delete(doc_id)`, over the union of the KB
registry and the store's own document index — so ingested
documents the registry never saw are still found); Prompt Library
(new `purge_tenant`); surveys (new `purge_tenant`, memory and
sink); agent threads (checkpoints via the saver's `delete_thread`
where offered, plus the runner's ownership registry); response
cache (new tenant-attribution index — §3); canary config;
fine-tuning registry (new `purge_tenant`, file saved without the
tenant's section); dataset artifacts (the tenant's
`data/finetuning/<tenant>/` directory, the training CLI's
convention — with a path-safety check: a tenant name that is not
a single path segment is refused as `skipped`, because an erasure
operation must never become a path-traversal delete).

Supporting changes were kept minimal and in the owning classes:
`PromptLibrary.purge_tenant`, `ModelRegistry.purge_tenant`,
`GraphAgentRunner.purge_tenant`/`threads_for_tenant`,
`SurveyService.purge_tenant`, `ResponseCache.purge_tenant`.

### 2. Partial failure is a reported state, never a silent success

Each store's purge is failure-isolated: one store raising does not
stop the rest (stopping would leave the tenant half-erased *and*
unreported), and the report carries per-store status —
`ok` / `failed` (with the error) / `not_configured` / `skipped` —
plus counts. The overall status is `complete` only when every
store is ok or genuinely not configured. Checkpoints a saver
cannot delete are counted (`checkpoints_undeletable`), not hidden.

### 3. The cache needed an index to become erasable

Response-cache keys are SHA-256 content hashes — deliberately
opaque, and the tenant is *inside* the hash, which is what makes
cross-tenant hits impossible. It also makes a tenant's entries
unfindable. `ResponseCache.put` now records a side index
(key → tenant; the gateway always passes it) used only by
erasure. The index never influences lookups. Entries stored
without attribution cannot be proven to be a tenant's, and are
left alone: deleting another tenant's cached answers on a guess
would be its own isolation bug.

### 4. The ledger policy: retained and anonymized, stated plainly

The one store erasure does **not** delete from is the cost
ledger, and the reason is policy, not convenience. The ledger is
the financial record — the counterpart of an invoice. Tax and
accounting regimes require retaining financial records, and no
erasure regime deletes them; the platform's cost governance also
depends on the totals being real. So erasure **anonymizes**: the
tenant attribution on every entry is replaced with the shared
tombstone label `erased`. Amounts, provider, model and timing are
retained — they are the financial facts — and after anonymization
they belong to no identifiable tenant (one erased tenant is
indistinguishable from another in the ledger, by construction).
Durable sink copies (JSONL / BigQuery) are append-only warehouse
records under the same retention policy; they carry tenant name
and amounts, never content. This is stated here, in the README,
and in the erasure report itself (`ledger_policy`), so no
reviewer has to infer it — and a deployment whose counsel reads
the policy differently changes one function
(`_anonymize_ledger`), not the operation's shape.

### 5. The audit record proves the operation without preserving the data

Every erasure appends one JSON line to the erasure audit log
(`ERASURE_AUDIT_PATH`, default `data/erasure-audit.jsonl`):
tenant, actor, timestamp, overall status, and per-store
*counts and statuses only*. No prompt text, no feedback text, no
document content, no model ids — an audit trail that preserved
what erasure removed would defeat the operation. (The live report
returned to the operator does include model ids; the durable
record deliberately does not.) If the audit write fails, the
report says so and the status becomes `partial`: an unrecorded
erasure is not a completed one.

### 6. Admin only, fail closed — and not self-service

The endpoint `POST /admin/tenants/{tenant}/erase` sits behind
`require_promotion_key` — the same gate as model promotion: with
no `AGENTGATE_API_KEY` configured it refuses everyone, demo mode
included, and a per-tenant key (ADR 0015) never satisfies it. A
tenant principal therefore cannot erase itself or anyone else.
Self-service erasure (a tenant invoking its own deletion, with
the contractual notice periods that usually attach) is a product
decision this chapter deliberately does not make. A CLI
(`python -m app.erasure --tenant X --actor Y`) runs the identical
operation over the real app state for operators on the box; the
actor argument is required — an erasure with no named operator
does not happen.

### 7. Operator configuration is not tenant data

Tenant keys, gateway routes and budget caps are the operator's
own configuration *about* a tenant, not the tenant's data, and
erasure leaves them. Revoking a key is an account action with its
own process; folding it into erasure would conflate two
operations an auditor wants to see separately. This boundary is
the one a reviewer is most likely to question, so it is stated
rather than implied.

## Consequences

- Erasure is verified end-to-end by 5 tests
  (`tests/test_erasure.py`): a fully seeded two-tenant app where
  erasing one tenant leaves the other **byte-identical** (prompts,
  articles, survey records and summary, registry, ledger, canary,
  thread ownership compared as serialized snapshots), the erased
  tenant leaves no retrievable residue (including RAG retrieval,
  cache behaviour, thread resume, sink rebuild, on-disk registry),
  a forced store failure reports `partial` while the other stores
  still purge, and the gate refuses anonymous callers, wrong keys,
  tenant principals, and everyone when no admin key exists.
- Known limits, stated: threads restored from a checkpointer
  after a restart that this process never saw are found by the
  ownership check but are not enumerable from the run registry —
  a checkpoint-store sweep is the production completion. Erasing
  a tenant does not stop *new* activity under that name (a fresh
  request ledgers fresh data): erasure removes what existed, it
  is not an account closure. Adapter files at a serving endpoint
  (vLLM/hosted) are outside this process's reach — the registry
  entry and route config are removed here; deleting the weights
  at the endpoint is an operator runbook step.
- Suite: 335 → 340 on this ADR (with ADR 0016); eval gate
  unchanged (0.940 / 0.938 / 0.552 / 0.869).
