"""Dataset builder: resolved conversations in, instruction-tuning
dataset out.

This is the curation layer of the fine-tuning pipeline — the part
that decides what the model is allowed to learn from. Inputs are
*resolution records*: conversations the platform actually resolved,
in the shape the resolution flywheel produces them (the agent runtime
and, from Chapter 3, the post-resolution survey loop are the signal
sources):

    {"tenant": "acme",
     "conversation_id": "conv-123",          # optional, carried through
     "user": "How do I reset my password?",
     "assistant": "You can reset it from ...",
     "system": "..."}                        # optional per-record system

Every record passes the platform's guardrail screen before it can
enter the dataset — the same seam that screens live traffic:

- A record whose content trips a *blocking* rule (a prompt-injection
  pattern sitting inside a "resolved" conversation is a data-poisoning
  attempt, not training data) is dropped and counted.
- PII shapes are redacted by the screen's rules path (or Presidio
  when `GUARDRAILS_PII=presidio`), and the redacted text is what gets
  written. Raw PII never reaches the dataset file.

The split is deterministic: a record lands in the eval split when the
first bytes of its content hash fall under `eval_fraction` — the same
dataset always splits the same way, so an eval comparison is a
comparison of models, not of luck. The manifest records counts and a
SHA-256 over the canonical kept records; the registry stores that
hash on the model entry, which is what makes "which data produced
this adapter?" an answerable question.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from ..gateway import Message
from ..guardrails import GuardrailScreen

DEFAULT_SYSTEM_PROMPT = (
    "You are a support assistant. Answer from the knowledge base, cite policy where "
    "relevant, and offer a human handoff when the customer is upset or the issue is "
    "outside policy."
)

_SPLIT_BUCKETS = 10_000


@dataclass
class DatasetResult:
    train: list[dict] = field(default_factory=list)  # {"messages": [...], "tenant": ..., "source_id": ...}
    eval: list[dict] = field(default_factory=list)
    manifest: dict = field(default_factory=dict)

    @property
    def all_records(self) -> list[dict]:
        return [*self.train, *self.eval]


def _content_hash(user: str, assistant: str) -> str:
    return hashlib.sha256(f"{user}\n---\n{assistant}".encode("utf-8")).hexdigest()


def build_dataset(
    records: list[dict],
    *,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    eval_fraction: float = 0.1,
    screen: GuardrailScreen | None = None,
    tenant: str | None = None,
) -> DatasetResult:
    """Curate resolution records into a train/eval instruction dataset.

    Pure and deterministic: same input, same output, same manifest.
    The screen is injectable so tests can count on the real rules path
    (the default) without a server.

    Tenant boundary (ADR 0015): when `tenant` is given, the dataset
    is built *for that tenant* and any record belonging to another
    tenant is refused with ValueError — not filtered. A mixed-tenant
    payload is a caller bug, and silently dropping the foreign
    records would hide it while producing a dataset whose provenance
    nobody can state. The check lives here, in the builder, so every
    caller (the API endpoint, the training CLI, a future flywheel
    job) gets the same refusal; before ADR 0015 it lived only in the
    API layer, and a non-API caller could mix tenants freely.
    """
    if not 0.0 <= eval_fraction < 1.0:
        raise ValueError(f"eval_fraction must be in [0, 1), got {eval_fraction}")
    if tenant is not None:
        foreign = sorted({r.get("tenant", "default") for r in records} - {tenant})
        if foreign:
            raise ValueError(
                f"records for other tenants present ({', '.join(foreign)}); "
                f"datasets are built per tenant (building for '{tenant}')"
            )
    screen = screen or GuardrailScreen()
    kept: list[dict] = []
    seen: set[str] = set()
    dropped_blocked = 0
    dropped_duplicates = 0
    redacted_records = 0

    for record in records:
        user = (record.get("user") or "").strip()
        assistant = (record.get("assistant") or "").strip()
        if not user or not assistant:
            dropped_blocked += 1
            continue
        digest = _content_hash(user, assistant)
        if digest in seen:
            dropped_duplicates += 1
            continue
        seen.add(digest)
        screened = screen.screen(
            [Message(role="user", content=user), Message(role="assistant", content=assistant)]
        )
        if screened.blocked:
            # Poisoned or policy-tripping content never becomes
            # training data. Counted, never echoed.
            dropped_blocked += 1
            continue
        if screened.redaction_rules:
            redacted_records += 1
        clean_user = screened.messages[0].content
        clean_assistant = screened.messages[1].content
        entry = {
            "messages": [
                {"role": "system", "content": record.get("system") or system_prompt},
                {"role": "user", "content": clean_user},
                {"role": "assistant", "content": clean_assistant},
            ],
            "tenant": record.get("tenant", "default"),
            "source_id": record.get("conversation_id") or digest[:12],
            "content_hash": digest,
        }
        kept.append(entry)

    eval_cutoff = int(eval_fraction * _SPLIT_BUCKETS)
    train, eval_split = [], []
    for entry in kept:
        bucket = int(entry["content_hash"][:8], 16) % _SPLIT_BUCKETS
        (eval_split if bucket < eval_cutoff else train).append(entry)

    canonical = json.dumps(
        [
            {"messages": e["messages"], "tenant": e["tenant"], "source_id": e["source_id"]}
            for e in sorted(kept, key=lambda e: e["content_hash"])
        ],
        sort_keys=True,
    )
    manifest = {
        "records_in": len(records),
        "records_kept": len(kept),
        "dropped_blocked_or_empty": dropped_blocked,
        "dropped_duplicates": dropped_duplicates,
        "redacted_records": redacted_records,
        "train_count": len(train),
        "eval_count": len(eval_split),
        "eval_fraction": eval_fraction,
        "tenants": sorted({e["tenant"] for e in kept}),
        "dataset_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "source": "resolution-records",
    }
    return DatasetResult(train=train, eval=eval_split, manifest=manifest)


def _public(entry: dict) -> dict:
    """The JSONL row: messages + provenance, without the internal hash
    field duplicated (it is in the manifest and the source_id)."""
    return {"messages": entry["messages"], "tenant": entry["tenant"], "source_id": entry["source_id"]}


def write_dataset(result: DatasetResult, out_dir: str | Path) -> dict:
    """Write train.jsonl / eval.jsonl / manifest.json. Returns the
    manifest with the file paths added."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "train.jsonl").write_text(
        "".join(json.dumps(_public(e)) + "\n" for e in result.train), encoding="utf-8"
    )
    (out / "eval.jsonl").write_text(
        "".join(json.dumps(_public(e)) + "\n" for e in result.eval), encoding="utf-8"
    )
    manifest = {**result.manifest, "files": {"train": "train.jsonl", "eval": "eval.jsonl"}}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def records_from_intake(rows: list[dict], *, tenant: str | None = None) -> list[dict]:
    """Builder-shaped records from the event workflow's intake sink.

    The Kafka consumer (ADR 0019, `app.event_workflow`) stages one
    tenant-tagged provenance row per conversation.completed event.
    Rows that carry screened resolution text (`user`/`assistant`)
    become builder records here; provenance-only rows (the current
    event schema carries no customer text, deliberately) are skipped
    — they exist so a deployment can join intake against its
    resolution record store by conversation id, not so the builder
    can invent training text. The tenant rule matches
    `build_dataset`'s: building for a tenant with foreign rows
    present is a caller bug and raises, it never silently filters.
    """
    if tenant is not None:
        foreign = sorted({r.get("tenant", "default") for r in rows} - {tenant})
        if foreign:
            raise ValueError(
                f"intake rows for other tenants present ({', '.join(foreign)}); "
                f"datasets are built per tenant (building for '{tenant}')"
            )
    records = []
    for row in rows:
        user = (row.get("user") or "").strip()
        assistant = (row.get("assistant") or "").strip()
        if not user or not assistant:
            continue
        record = {
            "tenant": row.get("tenant", "default"),
            "conversation_id": row.get("conversation_id"),
            "user": user,
            "assistant": assistant,
        }
        if row.get("system"):
            record["system"] = row["system"]
        records.append(record)
    return records


def records_from_golden(root: str | Path | None = None) -> list[dict]:
    """Resolution records derived from the eval harness's own sources.

    Each golden RAG case becomes one resolved conversation: the
    question, and the grounded answer the platform's extractive mock
    produces from the case's relevant document — the same answer the
    eval gate scores. This is a bootstrap source (a new deployment has
    no real resolution history yet); production records come from the
    agent runtime and the survey loop. Reads the golden set and sample
    docs directly — the same files `app.evals.run` loads.
    """
    from ..evals.run import load_cases, load_sample_docs  # lazy: evals.run imports app.state

    docs = {d["id"]: d for d in load_sample_docs()}
    records = []
    for case in load_cases():
        if case["type"] != "rag":
            continue
        context = "\n".join(docs[d]["text"] for d in case["relevant_docs"] if d in docs)
        prompt = f"<<CONTEXT>>\n{context}\n<<END_CONTEXT>>\n\nQuestion: {case['question']}"
        from ..gateway import MockProvider

        answer = MockProvider().complete(
            [Message(role="user", content=prompt)], "mock-1", "default"
        ).text
        records.append(
            {
                "tenant": "default",
                "conversation_id": f"golden-{case['id']}",
                "user": case["question"],
                "assistant": answer,
            }
        )
    return records
