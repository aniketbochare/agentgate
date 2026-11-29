# 0018 — Survey durability: the ledger's sink treatment for the flywheel's fuel

**Status:** Accepted (2026-11-29)

## Context

Design-doc gap G-4 (High; the parent issue — in-memory state — was
documented, the survey-specific hole was new in the audit):
restart the service and its in-memory records are gone. The cost
ledger has an escape hatch — an env-gated sink (JSONL file or
BigQuery) mirroring every entry somewhere durable. Survey records
had **no equivalent at all**: they existed only in a process-local
dict, and a restart silently deleted the CSAT dataset — the very
data the fine-tuning flywheel (ADR 0010/0011) curates into the
next adapter. "Silently" is the operative word: nothing errored,
nothing logged; the data was simply not there anymore.

## Decision

### 1. Give surveys the ledger sink's exact treatment

`app/surveys.py` gains a `SurveySink` seam with one implementation:

- `JsonlSurveySink` — one JSON object per line on local disk,
  selected with `SURVEY_JSONL_PATH`. Appends open the file per
  write (crash-safe without fsync bookkeeping — the
  `JsonlLedgerSink` argument, verbatim). No new dependencies.
- `build_survey_sink()` returns None when the env var is unset,
  reproducing the pre-chapter in-memory behaviour exactly — the
  same env-gated, inert-by-default posture as every Phase 3 seam.

`SurveyService` accepts an explicit `sink=` (tests inject fakes)
and otherwise consults the env factory. On construction it
**reloads** from the sink (`_restore`), so durability is not
write-only: a restarted process comes back with its survey
history, still tenant-scoped, and summaries are continuous across
the restart.

### 2. Failure posture is the ledger's: counted, never raised

A sink append failure increments `service.sink_errors` and the
submission succeeds — the record is safe in memory, the durable
copy has a gap, and the counter is how an operator knows. A
customer who just rated a resolution must not see an error
because a disk write failed; durability plumbing is
observability-grade, not request-path. A sink that fails to
*load* at startup degrades the same way (empty start, error
counted) rather than taking the API down over surveys.

The one place failure **does** propagate is erasure
(ADR 0017): `purge_tenant` rewrites the sink file without the
tenant's records (temp file + rename, the registry's atomic-write
pattern), and a failed rewrite raises into the erasure report —
because erasure reporting success for a durable copy it failed to
purge would be a compliance falsehood, not a posture.

### 3. What was deliberately not given a sink in this chapter

The task's rule was: the identical seam, small, or it is noted as
remaining. Assessed honestly:

- **KB article registry** (`state.kb_articles`): the registry is
  an index of what was ingested; the *content* lives in the
  vector store, whose durability is the store backend's own story
  (Qdrant/Pinecone/Elastic persist; the in-memory store is the
  demo default). Persisting the registry alone would restore the
  index without the content on the memory backend — a misleading
  half-fix. **Remaining**, recorded here rather than papered over:
  the fix is a document store behind the same factory seam, not
  a JSONL mirror of the index.
- **Prompt Library, limiter, cache, canary configs**: all
  process-local by documented design (§6.7 of the design doc);
  canary configs are re-derived at startup from the registry +
  env, prompts are configuration-grade data whose production home
  is the documented Postgres swap. None is a silent-data-loss
  hole of the survey kind — surveys were unique in being
  *irreplaceable customer-generated data* with no other copy.
  **Remaining**, as documented trade-offs, not new holes.

## Consequences

- 6 tests (`tests/test_survey_durability.py`): sink roundtrip
  (append/load/replace), records surviving a service rebuild
  tenant-scoped with summaries intact, env selection, the
  no-sink default, a failing sink counted-and-never-raised, and
  purge rewriting the sink so a restart cannot resurrect an
  erased tenant (the ADR 0017 interaction).
- The flywheel's data path is now: submission → memory + JSONL
  (when configured) → reload on boot → dataset builder. The
  production step is a Postgres `SurveySink` behind the same
  contract — a construction change, like every other seam here.
- Suite: 340 → 346 on this ADR; eval gate unchanged
  (0.940 / 0.938 / 0.552 / 0.869).
