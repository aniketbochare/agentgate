"""Kafka event workflow: the consumer with real jobs (ADR 0019).

The producer side answers "a conversation completed." This service
is the downstream half that makes the event stream a workflow
rather than a log line:

1. **Live per-tenant aggregates.** Conversation and survey events
   are folded into per-tenant counters (completed conversations,
   tokens, cost, cache hits, surveys, CSAT). The service writes an
   atomic JSON snapshot (`EVENT_CONSUMER_SNAPSHOT_PATH`); when the
   API is configured with the same path, `/gateway/stats` surfaces
   that snapshot as `event_consumer`, tenant-filtered like every
   other aggregate under ADR 0015.
2. **Event-driven survey triggers.** In `event` trigger mode, a
   conversation.completed event produces one survey offer for that
   tenant/conversation, through the same instrument and resolved-
   only rule as the direct path (`app.surveys.survey_instrument`).
   The direct path — the offer attached to an agent-run response —
   remains the default (`SURVEY_TRIGGER_MODE=direct`) because it is
   synchronous with the response the customer is already looking
   at and needs no broker. Event mode is for deployments that want
   survey delivery decoupled into this workflow; the compose
   `kafka` profile selects it for the consumer service.
3. **Fine-tuning dataset intake.** Conversation events are appended
   to a tenant-tagged JSONL staging sink. The event payload does
   not carry customer message text — deliberately: the stream is
   operational data, and training text belongs in the resolution
   record store, not on a general-purpose bus. The intake therefore
   stages *provenance* (event id, tenant, conversation/trace id,
   route, tokens, cost) that the dataset builder joins against
   resolution records by conversation id; if a future event schema
   carries screened user/assistant fields, they are preserved here
   and `records_from_intake` in the dataset builder returns them in
   builder shape. Tenant purity is preserved: every staged row
   carries exactly one tenant, and the builder still refuses mixed
   payloads in its core.
4. **Event-driven transcript delivery (ADR 0020).** In `event`
   transcript trigger mode, a conversation.completed event is the
   release signal for a transcript email the API *staged* at
   resolution time (`app.transcripts`): the payload carries no
   customer text or address — the rule above — so the staged store
   shared by the two processes carries the content, and this
   consumer discharges the tenant's oldest staged job per event
   (per-tenant FIFO, matching resolution order). Discharge deletes
   the job, so a redelivered event finds nothing to send twice;
   this service's own event-id dedupe is the second lock. The
   direct path remains the default (`TRANSCRIPT_TRIGGER_MODE`)
   for the same reason the survey's does.

Delivery is at-least-once (ADR 0019), so this consumer is
idempotent on `event_id`: processed ids and aggregates are kept in
an atomic JSON state file, the intake sink deduplicates on event
id, and the survey trigger sink deduplicates on event id. A
redelivered event changes nothing — proven by tests, not asserted.

The Kafka consumer client is lazily imported and injectable. All
workflow logic is exercised offline against parsed records and fake
clients; the broker itself is a compose profile, statically
validated in this repo's sandbox (see ADR 0019's honest limits).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .events import EVENT_CONVERSATION_COMPLETED, EVENT_SURVEY_COMPLETED
from .metrics import REGISTRY, MetricsRegistry

DEFAULT_TOPICS = (EVENT_CONVERSATION_COMPLETED, EVENT_SURVEY_COMPLETED)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decode(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


@dataclass
class ParsedEvent:
    event_id: str
    event_type: str
    payload: dict
    tenant: str
    topic: str = ""
    partition: int | None = None
    offset: int | None = None
    lag: int | None = None

    @property
    def conversation_id(self) -> str:
        return str(
            self.payload.get("conversation_id")
            or self.payload.get("bucket_key")
            or self.payload.get("trace_id")
            or self.event_id
        )


def parse_event(
    value,
    *,
    key=None,
    headers=None,
    topic: str = "",
    partition: int | None = None,
    offset: int | None = None,
    lag: int | None = None,
) -> ParsedEvent:
    """Normalize a Kafka record (or a plain dict, in tests) to an event.

    Accepts the canonical envelope, a bare payload dict, and JSON
    bytes/str. Header values (kafka-python's list-of-tuples shape)
    win over body fields for tenant/event id, because the producer
    writes them as the routing/dedup contract.
    """
    if isinstance(value, (bytes, str)):
        envelope = json.loads(_decode(value))
    else:
        envelope = dict(value)
    if "event_type" in envelope and isinstance(envelope.get("payload"), dict):
        event_type = str(envelope["event_type"])
        payload = dict(envelope["payload"])
        event_id = str(envelope.get("event_id") or payload.get("event_id") or "")
    else:
        payload = envelope
        event_type = str(payload.get("event_type") or topic or "")
        event_id = str(payload.get("event_id") or "")

    header_map: dict[str, str] = {}
    if headers:
        items = headers.items() if isinstance(headers, dict) else headers
        for name, raw in items:
            header_map[str(name)] = _decode(raw)
    tenant = header_map.get("tenant") or _decode(key) or str(payload.get("tenant", ""))
    event_id = header_map.get("event_id") or event_id
    event_type = header_map.get("event_type") or event_type
    if not event_id and payload.get("trace_id"):
        # Same derivation the producer applies (app.events.event_id_for):
        # a hand-built or reconstituted envelope dedups against the
        # relayed original instead of double-counting.
        from .events import event_id_for

        event_id = event_id_for(event_type, payload)
    if not event_id:
        canonical = json.dumps(
            {"event_type": event_type, "payload": payload}, sort_keys=True
        )
        event_id = f"{event_type}:{hashlib.sha256(canonical.encode()).hexdigest()}"
    payload.setdefault("tenant", tenant)
    payload["event_id"] = event_id
    return ParsedEvent(
        event_id=event_id,
        event_type=event_type,
        payload=payload,
        tenant=tenant,
        topic=topic or event_type,
        partition=partition,
        offset=offset,
        lag=lag,
    )


# ----------------------------------------------------------------------
# Sinks
# ----------------------------------------------------------------------
class JsonlDatasetIntakeSink:
    """Tenant-tagged staging sink for conversation events.

    Append is idempotent on event_id: the existing ids are loaded
    once and remembered, so an at-least-once redelivery (or a
    consumer restart between append and state save) cannot stage
    the same event twice.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ids = {row["event_id"] for row in self.load() if row.get("event_id")}

    def load(self) -> list[dict]:
        if not self.path.is_file():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def append(self, event: ParsedEvent) -> bool:
        """Stage one conversation event. Returns False for a duplicate."""
        record = {
            "event_id": event.event_id,
            "tenant": event.tenant,
            "conversation_id": event.conversation_id,
            "trace_id": event.payload.get("trace_id"),
            "provider": event.payload.get("provider"),
            "model": event.payload.get("model"),
            "tokens_in": event.payload.get("tokens_in", 0),
            "tokens_out": event.payload.get("tokens_out", 0),
            "cost_usd": event.payload.get("cost_usd", 0.0),
            "cached": bool(event.payload.get("cached", False)),
            "source": event.event_type,
            "staged_at": _now(),
        }
        # If a future screened event schema carries resolution text,
        # preserve it: records_from_intake() then yields builder rows.
        for name in ("user", "assistant", "system"):
            if event.payload.get(name):
                record[name] = event.payload[name]
        with self._lock:
            if event.event_id in self._ids:
                return False
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
            self._ids.add(event.event_id)
        return True


class JsonlSurveyTriggerSink:
    """The survey-delivery boundary for event trigger mode.

    Writing an offer here *is* the trigger in this miniature: a
    deployment's survey delivery (email/push/in-product) consumes
    this sink the way the dataset builder consumes the intake sink.
    Idempotent on event_id, like every other consumer job.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ids = {row["event_id"] for row in self.load() if row.get("event_id")}

    def load(self) -> list[dict]:
        if not self.path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def trigger(self, event: ParsedEvent, offer: dict) -> bool:
        record = {
            "event_id": event.event_id,
            "tenant": event.tenant,
            "conversation_id": event.conversation_id,
            "offer": offer,
            "triggered_at": _now(),
        }
        with self._lock:
            if event.event_id in self._ids:
                return False
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
            self._ids.add(event.event_id)
        return True


# ----------------------------------------------------------------------
# The workflow service
# ----------------------------------------------------------------------
def _empty_tenant_aggregate() -> dict:
    return {
        "completed_conversations": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "cache_hits": 0,
        "surveys": 0,
        "csat_sum": 0,
        "mean_csat": None,
        "survey_triggers": 0,
        "transcripts_sent": 0,
        "sentiment": {"positive": 0, "neutral": 0, "negative": 0, "none": 0},
    }


@dataclass
class EventWorkflowService:
    """Folds parsed events into aggregates + the two side jobs.

    State (seen ids + aggregates) persists to `state_path` as one
    atomic JSON rewrite after each newly processed event, so a
    restart resumes idempotency instead of recounting history.
    """

    dataset_intake: JsonlDatasetIntakeSink | None = None
    survey_trigger: JsonlSurveyTriggerSink | None = None
    trigger_mode: str = "direct"
    transcripts: object = None  # transcripts.TranscriptService (ADR 0020), event mode only
    transcript_trigger_mode: str = "direct"
    metrics: MetricsRegistry | None = None
    state_path: str | Path | None = None
    snapshot_path: str | Path | None = None
    _seen: set[str] = field(default_factory=set, init=False)
    _tenants: dict[str, dict] = field(default_factory=dict, init=False)
    _processed: int = field(default=0, init=False)
    _duplicates: int = field(default=0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def __post_init__(self):
        if self.trigger_mode not in ("direct", "event"):
            raise ValueError(
                f"trigger_mode must be 'direct' or 'event', got {self.trigger_mode!r}"
            )
        if self.transcript_trigger_mode not in ("direct", "event"):
            raise ValueError(
                "transcript_trigger_mode must be 'direct' or 'event', "
                f"got {self.transcript_trigger_mode!r}"
            )
        self.metrics = self.metrics or REGISTRY
        if self.state_path and Path(self.state_path).is_file():
            try:
                state = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
                self._seen = set(state.get("seen_event_ids", []))
                self._tenants = state.get("tenants", {})
                self._processed = int(state.get("processed", 0))
                self._duplicates = int(state.get("duplicates", 0))
            except Exception:
                # A corrupt state file degrades to a fresh fold; the
                # sinks still dedupe the side jobs, and the failure
                # mode is a recount, never a crash loop.
                pass

    # -- persistence -------------------------------------------------
    def _persist(self) -> None:
        state = self.snapshot()
        for path in (self.state_path, self.snapshot_path):
            if not path:
                continue
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, target)

    def snapshot(self) -> dict:
        tenants = {}
        for tenant, agg in sorted(self._tenants.items()):
            row = dict(agg)
            row["cost_usd"] = round(float(row["cost_usd"]), 8)
            row["mean_csat"] = (
                round(row["csat_sum"] / row["surveys"], 3) if row["surveys"] else None
            )
            tenants[tenant] = row
        return {
            "tenants": tenants,
            "processed": self._processed,
            "duplicates": self._duplicates,
            "trigger_mode": self.trigger_mode,
            "transcript_trigger_mode": self.transcript_trigger_mode,
            "seen_event_ids": sorted(self._seen),
            "updated_at": _now(),
        }

    def public_snapshot(self) -> dict:
        """The /gateway/stats shape: aggregates without the seen-id set."""
        snap = self.snapshot()
        snap.pop("seen_event_ids", None)
        return snap

    # -- processing --------------------------------------------------
    def process(self, event: ParsedEvent) -> str:
        """Process one event. Returns processed | duplicate | ignored."""
        with self._lock:
            if event.lag is not None and event.partition is not None:
                self.metrics.set_gauge(
                    "agentgate_event_consumer_lag",
                    {"topic": event.topic, "partition": str(event.partition)},
                    float(event.lag),
                )
            if event.event_id in self._seen:
                self._duplicates += 1
                self.metrics.inc(
                    "agentgate_event_consumer_duplicates_total",
                    {"tenant": event.tenant, "event_type": event.event_type},
                )
                self._persist()
                return "duplicate"

            agg = self._tenants.setdefault(event.tenant, _empty_tenant_aggregate())
            if event.event_type == EVENT_CONVERSATION_COMPLETED:
                if self.dataset_intake is not None:
                    self.dataset_intake.append(event)
                agg["completed_conversations"] += 1
                agg["tokens_in"] += int(event.payload.get("tokens_in") or 0)
                agg["tokens_out"] += int(event.payload.get("tokens_out") or 0)
                agg["cost_usd"] = float(agg["cost_usd"]) + float(
                    event.payload.get("cost_usd") or 0.0
                )
                if event.payload.get("cached"):
                    agg["cache_hits"] += 1
                if self.trigger_mode == "event" and self.survey_trigger is not None:
                    from .surveys import survey_instrument

                    # conversation.completed is the resolved signal
                    # in this event vocabulary; the instrument comes
                    # from the survey module so the two paths can
                    # never drift apart.
                    if self.survey_trigger.trigger(event, survey_instrument()):
                        agg["survey_triggers"] += 1
                if self.transcript_trigger_mode == "event" and self.transcripts is not None:
                    # Transcript delivery (ADR 0020): the event is
                    # the release signal for a delivery the API
                    # staged at resolution time. Discharge is
                    # per-tenant FIFO and removes the job, so a
                    # redelivered event — already absorbed by the
                    # event-id dedupe above in the common case —
                    # cannot produce a second email.
                    outcome = self.transcripts.discharge_staged(
                        event.tenant, event_id=event.event_id
                    )
                    if outcome.get("outcome") == "sent":
                        agg["transcripts_sent"] = agg.get("transcripts_sent", 0) + 1
            elif event.event_type == EVENT_SURVEY_COMPLETED:
                agg["surveys"] += 1
                csat = event.payload.get("csat")
                if isinstance(csat, (int, float)) and not isinstance(csat, bool):
                    agg["csat_sum"] += csat
                label = str(event.payload.get("sentiment") or "none")
                agg["sentiment"][label] = agg["sentiment"].get(label, 0) + 1
            else:
                return "ignored"

            self._seen.add(event.event_id)
            self._processed += 1
            self.metrics.inc(
                "agentgate_event_consumer_processed_total",
                {"tenant": event.tenant, "event_type": event.event_type},
            )
            self._persist()
            return "processed"

    def process_record(self, record) -> str:
        """Process one Kafka-client-shaped record (value/key/headers/
        topic/partition/offset attributes), as the runner receives it."""
        return self.process(
            parse_event(
                record.value,
                key=getattr(record, "key", None),
                headers=getattr(record, "headers", None),
                topic=getattr(record, "topic", ""),
                partition=getattr(record, "partition", None),
                offset=getattr(record, "offset", None),
            )
        )


def load_snapshot(path: str | Path | None) -> dict | None:
    """Read a consumer snapshot for /gateway/stats; None when absent
    or unreadable (stats must never fail over a side file)."""
    if not path:
        return None
    target = Path(path)
    if not target.is_file():
        return None
    try:
        snap = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
    snap.pop("seen_event_ids", None)
    return snap


def update_lag_metrics(consumer, metrics: MetricsRegistry) -> None:
    """Set lag gauges from a kafka-python-shaped consumer:
    end offset minus current position, per assigned partition."""
    partitions = list(consumer.assignment())
    if not partitions:
        return
    ends = consumer.end_offsets(partitions)
    for tp in partitions:
        lag = max(0, int(ends[tp]) - int(consumer.position(tp)))
        metrics.set_gauge(
            "agentgate_event_consumer_lag",
            {"topic": tp.topic, "partition": str(tp.partition)},
            float(lag),
        )


class KafkaEventConsumerRunner:
    """Poll loop over a lazily built kafka-python consumer.

    Manual commit after each poll batch: offsets advance only for
    events the workflow has folded, which is what at-least-once
    means on the consuming side. The service's idempotency absorbs
    the redeliveries that choice creates.
    """

    def __init__(
        self,
        service: EventWorkflowService,
        *,
        bootstrap_servers: str = "localhost:9092",
        group_id: str = "agentgate-event-workflow",
        topics: tuple[str, ...] = DEFAULT_TOPICS,
        consumer=None,
        metrics: MetricsRegistry | None = None,
    ):
        if consumer is None:
            try:
                from kafka import KafkaConsumer
            except ImportError as exc:
                raise RuntimeError(
                    "The event workflow consumer needs kafka-python; "
                    "install the optional extras (pip install -r requirements-optional.txt)"
                ) from exc
            consumer = KafkaConsumer(
                *topics,
                bootstrap_servers=[
                    s.strip() for s in bootstrap_servers.split(",") if s.strip()
                ],
                group_id=group_id,
                enable_auto_commit=False,
                auto_offset_reset="earliest",
                value_deserializer=lambda raw: raw,
                key_deserializer=lambda raw: raw,
            )
        self._consumer = consumer
        self.service = service
        self.metrics = metrics or service.metrics or REGISTRY

    def poll_once(self, timeout_ms: int = 1000) -> dict[str, int]:
        batches = self._consumer.poll(timeout_ms=timeout_ms)
        counts: dict[str, int] = {}
        for records in batches.values():
            for record in records:
                outcome = self.service.process_record(record)
                counts[outcome] = counts.get(outcome, 0) + 1
        if batches:
            self._consumer.commit()
        try:
            update_lag_metrics(self._consumer, self.metrics)
        except Exception:
            pass  # lag is observability; a metrics-shaped failure never stalls consumption
        return counts

    def run_forever(self) -> None:
        while True:
            self.poll_once(timeout_ms=1000)


def build_service_from_env(env: dict | None = None) -> EventWorkflowService:
    env = os.environ if env is None else env
    base = Path(env.get("EVENT_WORKFLOW_DATA_DIR", "data/event-workflow"))
    trigger_mode = (env.get("SURVEY_TRIGGER_MODE") or "direct").strip().lower()
    intake = JsonlDatasetIntakeSink(
        env.get("FINETUNING_EVENT_INTAKE_PATH", str(base / "dataset-intake.jsonl"))
    )
    trigger = (
        JsonlSurveyTriggerSink(
            env.get("SURVEY_TRIGGER_PATH", str(base / "survey-triggers.jsonl"))
        )
        if trigger_mode == "event"
        else None
    )
    transcript_mode = (env.get("TRANSCRIPT_TRIGGER_MODE") or "direct").strip().lower()
    if transcript_mode not in ("direct", "event"):
        raise ValueError(
            f"TRANSCRIPT_TRIGGER_MODE must be 'direct' or 'event', got {transcript_mode!r}"
        )
    transcripts = None
    if transcript_mode == "event":
        # The consumer-side transcript service: same env, same
        # stores as the API's — the staging store is the content
        # carrier between the two processes, the records store the
        # shared audit trail. This process has no gateway, so its
        # sends ledger into the service's own entry list; the
        # durable send record is the audit trail either way.
        from .transcripts import build_transcript_service

        transcripts = build_transcript_service(env)
    return EventWorkflowService(
        dataset_intake=intake,
        survey_trigger=trigger,
        trigger_mode=trigger_mode,
        transcripts=transcripts,
        transcript_trigger_mode=transcript_mode,
        state_path=env.get("EVENT_CONSUMER_STATE_PATH", str(base / "consumer-state.json")),
        snapshot_path=env.get("EVENT_CONSUMER_SNAPSHOT_PATH"),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.event_workflow",
        description="AgentGate Kafka event workflow consumer (ADR 0019).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="poll once and exit (smoke runs); default is the forever loop",
    )
    args = parser.parse_args(argv)
    service = build_service_from_env()
    runner = KafkaEventConsumerRunner(
        service,
        bootstrap_servers=os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
        group_id=os.environ.get("KAFKA_CONSUMER_GROUP", "agentgate-event-workflow"),
    )
    if args.once:
        runner.poll_once(timeout_ms=5000)
    else:
        runner.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
