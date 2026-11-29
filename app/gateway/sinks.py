"""Persistence sinks for the cost ledger (Phase 3 seam).

The gateway's ledger is an in-memory list: `Gateway.stats()` rolls it
up, and process exit discards it. That is the right default for a demo —
zero dependencies, zero setup — but it makes spend invisible across
restarts and replicas. A *sink* is the seam where entries additionally
go somewhere durable:

- `JsonlLedgerSink` — one JSON object per line on local disk. Selected
  with `LEDGER_JSONL_PATH`. No dependencies; the honest local option.
- `BigQueryLedgerSink` — batches entries into a BigQuery table.
  Selected with `BIGQUERY_DATASET`. `google-cloud-bigquery` is an
  optional extra (requirements-optional.txt), lazily imported here and
  nowhere else; without it, constructing the sink raises a RuntimeError
  that names the fix, at boot, before any traffic is served.

`build_ledger_sink()` returns None when neither env var is set, which
reproduces the pre-Phase-3 behaviour exactly.

Failure posture, deliberate: a sink is observability, not the request
path. `Gateway._record` swallows sink exceptions and counts them
(`gateway.ledger_sink_errors`) rather than failing a chat because a
metrics write failed. The BigQuery sink likewise records insert errors
on `sink.insert_errors` and drops the batch — a dropped batch is a gap
in a cost report, not an outage. Both choices are the demo posture;
production would put a queue with retries between the gateway and the
warehouse.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .models import LedgerEntry


def _row_for(entry: LedgerEntry) -> dict:
    row = asdict(entry)
    row["recorded_at"] = datetime.now(timezone.utc).isoformat()
    return row


class LedgerSink:
    """Sink contract: append-only, plus flush/close for batching sinks."""

    def append(self, entry: LedgerEntry) -> None:
        raise NotImplementedError

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.flush()


class JsonlLedgerSink(LedgerSink):
    """Append each entry as one JSON line. The file is opened per append:
    slower than a kept handle, but crash-safe without fsync bookkeeping
    and immune to rotation-by-hand — the right trade at demo volume."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, entry: LedgerEntry) -> None:
        line = json.dumps(_row_for(entry))
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


class BigQueryLedgerSink(LedgerSink):
    """Batched inserts into `<dataset>.ledger_entries`.

    The client is injectable (`client=`) so tests drive the sink with a
    fake — no google-cloud-bigquery install, no credentials, no network.
    The real client is created lazily in __init__ only when no client is
    injected, which is also the moment the optional dependency is needed.
    """

    TABLE = "ledger_entries"

    def __init__(
        self,
        dataset: str,
        client=None,
        *,
        project: str | None = None,
        batch_size: int = 50,
    ):
        if client is None:
            try:
                from google.cloud import bigquery
            except ImportError as exc:
                raise RuntimeError(
                    "BIGQUERY_DATASET is set but google-cloud-bigquery is not installed; "
                    "install the optional extras (pip install -r requirements-optional.txt) "
                    "or unset BIGQUERY_DATASET"
                ) from exc
            client = bigquery.Client(project=project or os.environ.get("GOOGLE_CLOUD_PROJECT"))
        self._client = client
        self.table = f"{dataset}.{self.TABLE}"
        self.batch_size = batch_size
        self._buffer: list[dict] = []
        self._lock = threading.Lock()
        self.insert_errors: list = []  # errors from the most recent failed insert
        self.dropped_batches = 0

    def append(self, entry: LedgerEntry) -> None:
        with self._lock:
            self._buffer.append(_row_for(entry))
            should_flush = len(self._buffer) >= self.batch_size
        if should_flush:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            rows, self._buffer = self._buffer, []
        if not rows:
            return
        errors = self._client.insert_rows_json(self.table, rows)
        if errors:
            # Best-effort posture (see module docstring): record and drop.
            self.insert_errors = list(errors)
            self.dropped_batches += 1


def build_ledger_sink() -> LedgerSink | None:
    """Env-selected sink factory. BigQuery wins when both are set: the
    warehouse is the system of record, the file is the local fallback."""
    dataset = os.environ.get("BIGQUERY_DATASET")
    if dataset:
        return BigQueryLedgerSink(dataset)
    path = os.environ.get("LEDGER_JSONL_PATH")
    if path:
        return JsonlLedgerSink(path)
    return None
