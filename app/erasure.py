"""Tenant erasure: one operation that removes a tenant everywhere
(ADR 0017, closing design-doc gap G-3).

Privacy law gives individuals erasure rights and enterprise
contracts carry deletion clauses. Before this module, a tenant's
data lived in half a dozen stores and exactly one thing could be
deleted through the API (a single knowledge-base article). "Delete
everything about customer X" was a manual engineering exercise.
This module makes it an operation: it walks every store seam —
the seams are enumerable by construction, which is the payoff of
the platform's shape — purges the tenant from each, and reports
per-store results. A store that fails is reported failed, with the
operation's overall status `partial`; erasure never reports a
silent, blanket success.

The stores, and what purge means in each:

- **Vector store + KB registry** — every document the tenant
  ingested or injected (the union of the KB article registry and
  the store's own document index) is deleted chunk by chunk
  through the store's existing `delete(doc_id)`.
- **Prompt Library** — all of the tenant's prompt records (every
  version, experiment and rollback history).
- **Surveys** — all records, in memory and in the durable sink
  (the sink file is rewritten without them, so a restart cannot
  resurrect them).
- **Transcript email (ADR 0020)** — the tenant's send records
  (memory and the durable sink, rewritten without them) and any
  staged, not-yet-delivered transcript jobs — the platform's one
  store that holds a raw customer address, deleted with the job.
- **Agent threads** — the tenant's LangGraph threads: checkpoints
  deleted through the saver's `delete_thread` where it offers one,
  and the runner's ownership registry cleared. Checkpoints a saver
  cannot delete are counted and reported, not hidden.
- **Response cache** — the tenant's cached answers, found through
  the cache's tenant-attribution index (cache keys are content
  hashes; the index is what makes them erasable).
- **Canary configs** — the tenant's rollout config.
- **Fine-tuning registry** — the tenant's whole registry section
  (models, evals, histories), saved to disk without it.
- **Dataset artifacts** — the tenant's dataset directory
  (`data/finetuning/<tenant>/`, the training CLI's convention).

**The ledger is the exception, and the exception is policy, not
oversight.** The cost ledger is the financial record — the
counterpart of an invoice, which no erasure regime deletes: tax
and accounting law require retaining it, and the platform's own
cost governance depends on it. So erasure does not delete ledger
entries; it **anonymizes** them. The tenant attribution on every
entry is replaced with the shared tombstone label `erased`
(amounts, provider, model and timing are retained — they are the
financial facts, and after anonymization they belong to no
identifiable tenant). Durable sink copies (JSONL/BigQuery) are
append-only warehouse records under the same retention policy;
they carry tenant name + amounts, never content. ADR 0017 states
this plainly so a reviewer does not have to infer it.

**Operator configuration is not tenant data.** Tenant keys, routes
and budget caps are the operator's own config about the tenant,
not the tenant's data; they stay (deleting a key would be an
account action, not an erasure). The ADR notes this boundary.

**Audit.** Every erasure appends one record to the erasure audit
log (JSONL; `ERASURE_AUDIT_PATH`, default `data/erasure-audit.jsonl`):
tenant, actor, timestamp, per-store *counts* and statuses. The
record contains no tenant content — no prompt text, no feedback,
no document text, no model ids — because an audit trail that
preserved what erasure removed would defeat the operation. If the
audit record cannot be written, the operation reports that as a
failure section: an unrecorded erasure is not a completed one.

Access: admin only, fail closed — the API endpoint sits behind
`require_promotion_key` (no admin key configured, no erasure, for
anyone). A tenant principal cannot erase itself or anyone else:
self-service erasure is a product decision this chapter
deliberately does not make (ADR 0017).
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .observability import log_event

AUDIT_ENV = "ERASURE_AUDIT_PATH"
LEDGER_TOMBSTONE = "erased"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_audit_path(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    configured = (env.get(AUDIT_ENV) or "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent.parent / "data" / "erasure-audit.jsonl"


def _run(section_fn) -> dict:
    """Execute one store's purge, isolating its failure: erasure
    continues across the remaining stores and reports this one
    failed — stopping at the first failure would leave the tenant
    half-erased *and* unreported."""
    try:
        return section_fn()
    except Exception as exc:  # noqa: BLE001 - reported, never hidden
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}


# ----------------------------------------------------------------------
# Per-store purges. Each returns a report section dict.
# ----------------------------------------------------------------------
def _purge_vector_store(st, tenant: str) -> dict:
    store = st.store_factory(tenant) if st.store_factory is not None else st.rag_store
    registry_entries = st.kb_articles.get(tenant, [])
    doc_ids = {a["id"] for a in registry_entries}
    store_index = getattr(store, "doc_ids", None)
    if store_index is not None:
        doc_ids |= set(store_index)
    chunks = 0
    for doc_id in sorted(doc_ids):
        chunks += store.delete(doc_id)
    st.kb_articles.pop(tenant, None)
    return {
        "status": "ok",
        "documents_removed": len(doc_ids),
        "chunks_removed": chunks,
        "kb_articles_removed": len(registry_entries),
    }


def _purge_prompts(st, tenant: str) -> dict:
    return {"status": "ok", "records_removed": st.prompts.purge_tenant(tenant)}


def _purge_surveys(st, tenant: str) -> dict:
    if st.surveys is None:
        return {"status": "not_configured", "records_removed": 0}
    return {"status": "ok", "records_removed": st.surveys.purge_tenant(tenant)}


def _purge_transcripts(st, tenant: str) -> dict:
    if st.transcripts is None:
        return {"status": "not_configured", "records_removed": 0, "staged_removed": 0}
    return {"status": "ok", **st.transcripts.purge_tenant(tenant)}


def _purge_agent_threads(st, tenant: str) -> dict:
    if st.agent_graph is None:
        return {"status": "not_configured", "threads_removed": 0}
    return {"status": "ok", **st.agent_graph.purge_tenant(tenant)}


def _purge_cache(st, tenant: str) -> dict:
    return {"status": "ok", "entries_removed": st.gateway.cache.purge_tenant(tenant)}


def _purge_canary(st, tenant: str) -> dict:
    existed = st.gateway.canary.get(tenant) is not None
    if existed:
        st.gateway.canary.clear(tenant)
    return {"status": "ok", "configs_removed": 1 if existed else 0}


def _purge_registry(st, tenant: str, actor: str) -> dict:
    registry = st.finetuning_registry
    if registry is None:
        return {"status": "not_configured", "models_removed": 0}
    result = registry.purge_tenant(tenant, actor=actor)
    return {"status": "ok", **result}


def _purge_dataset_artifacts(st, tenant: str) -> dict:
    """The tenant's dataset directory under the fine-tuning data
    root (the training CLI's `--dataset data/finetuning/<tenant>`
    convention). The tenant name must be a single path segment —
    anything else is refused as `skipped`, because an erasure
    operation must never become a path-traversal delete."""
    if tenant in ("", ".", "..") or "/" in tenant or "\\" in tenant:
        return {"status": "skipped", "files_removed": 0, "detail": "tenant name is not a safe path segment"}
    registry = st.finetuning_registry
    root = Path(registry.path).parent if registry is not None else (
        Path(__file__).resolve().parent.parent / "data" / "finetuning"
    )
    target = root / tenant
    if not target.is_dir():
        return {"status": "ok", "files_removed": 0}
    files = sum(1 for p in target.rglob("*") if p.is_file())
    shutil.rmtree(target)
    return {"status": "ok", "files_removed": files, "directory": str(target)}


def _anonymize_ledger(st, tenant: str) -> dict:
    """The financial-record policy (module docstring): entries are
    retained; their tenant attribution is replaced with the shared
    `erased` tombstone, so the amounts survive as un-attributed
    financial facts and no erased tenant can be distinguished from
    another in the ledger afterwards."""
    anonymized = 0
    for entry in st.gateway.ledger:
        if entry.tenant == tenant:
            entry.tenant = LEDGER_TOMBSTONE
            anonymized += 1
    return {
        "status": "retained_anonymized",
        "entries_anonymized": anonymized,
        "entries_retained": anonymized,
    }


# ----------------------------------------------------------------------
# The operation
# ----------------------------------------------------------------------
def erase_tenant(st, tenant: str, *, actor: str, audit_path: str | Path | None = None) -> dict:
    """Purge `tenant` from every store on the app state `st` and
    return the erasure report (also appended, counts-only, to the
    audit log). `actor` is the privileged caller's label — the API
    passes the promotion gate's actor; the CLI passes --actor."""
    stores = {
        "vector_store": _run(lambda: _purge_vector_store(st, tenant)),
        "prompts": _run(lambda: _purge_prompts(st, tenant)),
        "surveys": _run(lambda: _purge_surveys(st, tenant)),
        "transcripts": _run(lambda: _purge_transcripts(st, tenant)),
        "agent_threads": _run(lambda: _purge_agent_threads(st, tenant)),
        "response_cache": _run(lambda: _purge_cache(st, tenant)),
        "canary_config": _run(lambda: _purge_canary(st, tenant)),
        "finetuning_registry": _run(lambda: _purge_registry(st, tenant, actor)),
        "dataset_artifacts": _run(lambda: _purge_dataset_artifacts(st, tenant)),
        "ledger": _run(lambda: _anonymize_ledger(st, tenant)),
    }
    partial = any(s["status"] in ("failed", "skipped") for s in stores.values())

    report = {
        "tenant": tenant,
        "actor": actor,
        "erased_at": _now(),
        "status": "partial" if partial else "complete",
        "stores": stores,
        "ledger_policy": (
            "Ledger entries are retained as the financial record and anonymized "
            f"(tenant attribution replaced with '{LEDGER_TOMBSTONE}'); durable sink "
            "copies are append-only warehouse records under the same policy. "
            "See ADR 0017."
        ),
    }

    # Audit: counts and statuses only — never tenant content, never
    # model ids (the report above is for the operator's eyes in the
    # response; the durable record proves the operation happened
    # without preserving what it removed).
    audit_record = {
        "event": "tenant_erasure",
        "tenant": tenant,
        "actor": actor,
        "at": report["erased_at"],
        "status": report["status"],
        "stores": {
            name: {
                "status": section["status"],
                "removed": sum(
                    v for k, v in section.items() if k.endswith("_removed") and isinstance(v, int)
                ),
            }
            for name, section in stores.items()
        },
    }
    path = Path(audit_path) if audit_path is not None else default_audit_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(audit_record) + "\n")
        report["audit"] = {"written": True, "path": str(path)}
    except Exception as exc:  # noqa: BLE001 - reported in the response
        report["audit"] = {"written": False, "error": f"{type(exc).__name__}: {exc}"}
        report["status"] = "partial"
    log_event(
        "tenant_erasure",
        tenant=tenant,
        actor=actor,
        status=report["status"],
        audit_written=report["audit"]["written"],
    )
    return report


def main(argv: list[str] | None = None) -> int:
    """Operator CLI: `python -m app.erasure --tenant acme --actor ops`.

    Builds the real app state (so every seam — vector store kind,
    registry path, checkpointer — is the deployment's own) and runs
    the same operation the API endpoint runs. The actor is a
    required argument: an erasure with no named operator does not
    happen."""
    import argparse

    parser = argparse.ArgumentParser(description="Erase one tenant from every AgentGate store.")
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--actor", required=True, help="operator label recorded in the erasure audit")
    args = parser.parse_args(argv)

    from .state import build_state

    report = erase_tenant(build_state(), args.tenant, actor=args.actor)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
