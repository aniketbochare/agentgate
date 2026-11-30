"""Event publication seam (Phase 3; Kafka mode added by ADR 0019).

The gateway emits one event per completed conversation turn —
`conversation.completed` — carrying the same fields the cost ledger
records (tenant, provider, model, tokens, cost, cache flag, trace id).
The survey service emits `survey.completed` through the same seam.

Publishers:

- `NullPublisher` — the default. Discards events; zero dependencies,
  zero behaviour. Selected whenever no event transport is configured,
  which includes the entire offline demo and test suite.
- `PubSubPublisher` — Google Cloud Pub/Sub. Selected with
  `EVENT_PUBLISHER=pubsub` or `PUBSUB_TOPIC` (a bare topic name,
  resolved against `GOOGLE_CLOUD_PROJECT`, or a full
  `projects/<p>/topics/<t>` path). `google-cloud-pubsub` is an
  optional extra (requirements-optional.txt), lazily imported here
  only. Delivery remains fire-and-forget: publish does not wait on
  the returned future, and callers isolate failures from the answer
  path. The ledger, not this stream, is the record in Pub/Sub mode.
- `KafkaOutboxPublisher` — Apache Kafka with a transactional local
  outbox (ADR 0019). Selected with `EVENT_PUBLISHER=kafka` or by
  setting `KAFKA_BOOTSTRAP_SERVERS`. `publish()` writes a durable
  SQLite outbox row and returns; a background relay (or an explicit
  `relay_once()` in tests/jobs) delivers it through
  `KafkaPublisher`, with bounded retries and a dead-letter topic.
  This is at-least-once delivery: the stable `event_id` in every
  envelope is the consumer's idempotency key.

The wire format is a JSON envelope
`{"event_id": ..., "event_type": ..., "payload": ...}` with
`event_type`, `tenant`, and `event_id` duplicated as transport-level
attributes/headers, so a subscription or consumer can route and
deduplicate without parsing the body. Kafka additionally uses the
tenant as the message key, which makes Kafka's partition assignment
tenant-stable: all events for one tenant land on one partition (for
a given partition count) and retain publish order there.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

EVENT_CONVERSATION_COMPLETED = "conversation.completed"
EVENT_SURVEY_COMPLETED = "survey.completed"
KAFKA_DLQ_TOPIC = "agentgate.events.dead-letter"


def event_id_for(event_type: str, payload: dict) -> str:
    """Return the payload's stable event id, or mint one.

    Conversation events use their trace id when no explicit id was
    supplied: a chat call has one trace, one completion, and one
    ledgered success, so the trace is the natural join key between
    the ledger and the outbox. Other events get a UUID. Once minted,
    an id is never changed by retries or by the DLQ copy — that is
    what makes it usable as an idempotency key downstream.
    """
    existing = payload.get("event_id")
    if existing:
        return str(existing)
    trace_id = payload.get("trace_id")
    if event_type == EVENT_CONVERSATION_COMPLETED and trace_id:
        return f"{event_type}:{trace_id}"
    return f"{event_type}:{uuid.uuid4()}"


def event_envelope(event_type: str, payload: dict, event_id: str | None = None) -> dict:
    """Build the canonical wire envelope without mutating `payload`."""
    body = dict(payload)
    resolved_id = event_id or event_id_for(event_type, body)
    body["event_id"] = resolved_id
    return {"event_id": resolved_id, "event_type": event_type, "payload": body}


class EventPublisher:
    def publish(self, event_type: str, payload: dict) -> None:
        raise NotImplementedError


class NullPublisher(EventPublisher):
    def publish(self, event_type: str, payload: dict) -> None:
        return None


class PubSubPublisher(EventPublisher):
    """Pub/Sub publisher with an injectable client (tests use a fake).

    The real client is built lazily in __init__ only when no client is
    injected — the same moment the optional dependency is required.
    publish() does not wait on the returned future: delivery is the
    transport's problem, and a slow broker must not add latency to a
    completed chat."""

    def __init__(self, topic: str, client=None, *, project: str | None = None):
        if client is None:
            try:
                from google.cloud import pubsub_v1
            except ImportError as exc:
                raise RuntimeError(
                    "PUBSUB_TOPIC is set but google-cloud-pubsub is not installed; "
                    "install the optional extras (pip install -r requirements-optional.txt) "
                    "or unset PUBSUB_TOPIC"
                ) from exc
            client = pubsub_v1.PublisherClient()
        self._client = client
        if topic.startswith("projects/"):
            self.topic_path = topic
        else:
            project = project or os.environ.get("GOOGLE_CLOUD_PROJECT")
            if not project:
                raise RuntimeError(
                    "PUBSUB_TOPIC is a bare topic name but no project is known; "
                    "set GOOGLE_CLOUD_PROJECT or use a full projects/<p>/topics/<t> path"
                )
            self.topic_path = client.topic_path(project, topic)

    def publish(self, event_type: str, payload: dict) -> None:
        envelope = event_envelope(event_type, payload)
        body = json.dumps(envelope).encode("utf-8")
        self._client.publish(
            self.topic_path,
            body,
            event_type=event_type,
            tenant=str(payload.get("tenant", "")),
            event_id=envelope["event_id"],
        )


class KafkaPublisher(EventPublisher):
    """Direct Apache Kafka publisher, with an injectable producer.

    `kafka-python` is the client (ADR 0019): it is pure Python, has
    no native librdkafka build step, and its producer/consumer pair
    covers this seam without making the demo image architecture-
    sensitive. It is imported lazily here and lives only in
    requirements-optional.txt.

    This class is the transport used by the outbox relay. Calling it
    directly gives ordinary Kafka producer semantics; the durable,
    retrying behaviour lives in `KafkaOutboxPublisher`, not here.
    """

    def __init__(
        self,
        bootstrap_servers: str = "localhost:9092",
        *,
        client=None,
        dlq_topic: str = KAFKA_DLQ_TOPIC,
    ):
        if client is None:
            try:
                from kafka import KafkaProducer
            except ImportError as exc:
                raise RuntimeError(
                    "Kafka event publishing is selected but kafka-python is not installed; "
                    "install the optional extras (pip install -r requirements-optional.txt) "
                    "or unset EVENT_PUBLISHER/KAFKA_BOOTSTRAP_SERVERS"
                ) from exc
            client = KafkaProducer(
                bootstrap_servers=[s.strip() for s in bootstrap_servers.split(",") if s.strip()],
                acks="all",
                enable_idempotence=True,
                retries=3,
                linger_ms=5,
            )
        self._client = client
        self.bootstrap_servers = bootstrap_servers
        self.dlq_topic = dlq_topic

    @staticmethod
    def topic_for(event_type: str) -> str:
        # Topic names are the event types themselves. Dots are legal
        # Kafka topic characters and keep the topic list readable in
        # every Kafka tool: conversation.completed, survey.completed.
        return event_type

    def _send(self, topic: str, envelope: dict, extra_headers: dict | None = None) -> None:
        payload = envelope["payload"]
        tenant = str(payload.get("tenant", ""))
        headers = {
            "event_type": envelope["event_type"],
            "tenant": tenant,
            "event_id": envelope["event_id"],
        }
        if extra_headers:
            headers.update(extra_headers)
        future = self._client.send(
            topic,
            key=tenant.encode("utf-8"),
            value=json.dumps(envelope).encode("utf-8"),
            headers=[(k, str(v).encode("utf-8")) for k, v in headers.items()],
        )
        # The relay is not the chat path: waiting for the broker ack
        # here is exactly what turns a send into a retryable outbox
        # outcome instead of an invisible loss. A fake producer may
        # return None or a future-like object; both are supported.
        if future is not None and hasattr(future, "get"):
            future.get(timeout=10)

    def publish(self, event_type: str, payload: dict) -> None:
        self.publish_envelope(event_envelope(event_type, payload))

    def publish_envelope(self, envelope: dict) -> None:
        self._send(self.topic_for(envelope["event_type"]), envelope)

    def publish_dlq(self, envelope: dict, error: str) -> None:
        self._send(
            self.dlq_topic,
            envelope,
            extra_headers={
                "original_event_type": envelope["event_type"],
                "dlq_error": error[:500],
            },
        )

    def flush(self) -> None:
        if hasattr(self._client, "flush"):
            self._client.flush(timeout=10)

    def close(self) -> None:
        if hasattr(self._client, "close"):
            self._client.close(timeout=10)


class EventOutbox:
    """SQLite transactional outbox for Kafka mode.

    SQLite is a deliberate miniature-scale choice: it is in the
    standard library, one file, and its transaction is the seam-level
    atomicity this chapter promises — an event row is either durable
    with its final envelope and stable id, or it does not exist.
    The gateway's corresponding ledger entry is appended immediately
    before the completed event is emitted (see Gateway._record and
    Gateway._emit_completed), and the shared trace/event id joins
    the two records. A multi-store distributed transaction is not
    claimed; ADR 0019 states that boundary.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS event_outbox (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    tenant TEXT NOT NULL,
                    envelope_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    delivered_at REAL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def add(self, event_type: str, payload: dict) -> dict:
        envelope = event_envelope(event_type, payload)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO event_outbox
                    (event_id, event_type, tenant, envelope_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    envelope["event_id"],
                    event_type,
                    str(envelope["payload"].get("tenant", "")),
                    json.dumps(envelope, sort_keys=True),
                    time.time(),
                ),
            )
        return envelope

    def pending(self, limit: int = 100) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM event_outbox
                WHERE status = 'pending'
                ORDER BY created_at, event_id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row(row) for row in rows]

    def get(self, event_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM event_outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
        return self._row(row) if row else None

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        out = dict(row)
        out["envelope"] = json.loads(out.pop("envelope_json"))
        return out

    def mark_sent(self, event_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE event_outbox
                SET status = 'sent', delivered_at = ?, last_error = ''
                WHERE event_id = ?
                """,
                (time.time(), event_id),
            )

    def record_failure(self, event_id: str, error: str, *, dead: bool = False) -> int:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE event_outbox
                SET attempts = attempts + 1,
                    last_error = ?,
                    status = ?
                WHERE event_id = ?
                """,
                (error[:1000], "dead" if dead else "pending", event_id),
            )
            row = conn.execute(
                "SELECT attempts FROM event_outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
        return int(row["attempts"]) if row else 0

    def counts(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM event_outbox GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["n"]) for row in rows}


class OutboxRelay:
    """Bounded-retry relay from the outbox to Kafka, then the DLQ."""

    def __init__(
        self,
        outbox: EventOutbox,
        publisher: KafkaPublisher,
        *,
        max_retries: int = 3,
        metrics=None,
    ):
        if max_retries < 1:
            raise ValueError("max_retries must be at least 1")
        self.outbox = outbox
        self.publisher = publisher
        self.max_retries = max_retries
        self.metrics = metrics
        self.relayed = 0
        self.dead_lettered = 0
        self.failures = 0

    def relay_once(self, limit: int = 100) -> dict:
        sent = dead = failed = 0
        for row in self.outbox.pending(limit=limit):
            envelope = row["envelope"]
            try:
                self.publisher.publish_envelope(envelope)
            except Exception as exc:
                failed += 1
                self.failures += 1
                attempts = int(row["attempts"]) + 1
                if attempts >= self.max_retries:
                    try:
                        self.publisher.publish_dlq(envelope, str(exc))
                    except Exception as dlq_exc:
                        # The DLQ copy did not land either. Keep the
                        # row pending and say so in its error; calling
                        # it dead would lose the only durable copy.
                        self.outbox.record_failure(
                            row["event_id"], f"delivery failed: {exc}; DLQ failed: {dlq_exc}"
                        )
                        continue
                    self.outbox.record_failure(row["event_id"], str(exc), dead=True)
                    dead += 1
                    self.dead_lettered += 1
                    if self.metrics is not None:
                        self.metrics.inc(
                            "agentgate_event_consumer_dlq_total",
                            {
                                "tenant": envelope["payload"].get("tenant", ""),
                                "event_type": envelope["event_type"],
                                "source": "outbox",
                            },
                        )
                else:
                    self.outbox.record_failure(row["event_id"], str(exc))
                continue
            self.outbox.mark_sent(row["event_id"])
            sent += 1
            self.relayed += 1
        return {"sent": sent, "dead_lettered": dead, "failed": failed}


class KafkaOutboxPublisher(EventPublisher):
    """The publisher the gateway sees in Kafka mode.

    publish() is deliberately *not* a Kafka send: it is a durable
    outbox write. That preserves the chat path's failure isolation
    (a broker outage cannot fail or stall a completed answer) while
    changing the durability contract — the event now survives the
    process and is relayed at-least-once in the background.
    """

    def __init__(
        self,
        bootstrap_servers: str = "localhost:9092",
        *,
        producer: KafkaPublisher | None = None,
        producer_client=None,
        outbox: EventOutbox | None = None,
        outbox_path: str | Path | None = None,
        max_retries: int = 3,
        relay_interval_seconds: float = 0.25,
        autostart: bool = True,
        metrics=None,
    ):
        self.publisher = producer or KafkaPublisher(
            bootstrap_servers, client=producer_client
        )
        self.outbox = outbox or EventOutbox(
            outbox_path or os.environ.get("KAFKA_OUTBOX_PATH", "data/event-outbox.sqlite3")
        )
        self.relay = OutboxRelay(
            self.outbox, self.publisher, max_retries=max_retries, metrics=metrics
        )
        self.relay_interval_seconds = relay_interval_seconds
        self.autostart = autostart
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if autostart:
            self.start()

    def publish(self, event_type: str, payload: dict) -> None:
        self.outbox.add(event_type, payload)
        if self.autostart:
            self.start()

    def relay_once(self, limit: int = 100) -> dict:
        return self.relay.relay_once(limit=limit)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.relay_once()
                except Exception:
                    # The relay is background plumbing. Rows remain
                    # pending and the next pass retries them; a relay
                    # exception must never take down the API process.
                    pass
                self._stop.wait(self.relay_interval_seconds)

        self._thread = threading.Thread(
            target=loop, name="agentgate-kafka-outbox-relay", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.publisher.close()


def build_event_publisher() -> EventPublisher:
    selected = (os.environ.get("EVENT_PUBLISHER") or "").strip().lower()
    bootstrap = (os.environ.get("KAFKA_BOOTSTRAP_SERVERS") or "").strip()
    if selected == "kafka" or (not selected and bootstrap):
        return KafkaOutboxPublisher(
            bootstrap or "localhost:9092",
            outbox_path=os.environ.get("KAFKA_OUTBOX_PATH", "data/event-outbox.sqlite3"),
            max_retries=int(os.environ.get("KAFKA_OUTBOX_MAX_RETRIES", "3")),
            relay_interval_seconds=float(
                os.environ.get("KAFKA_OUTBOX_RELAY_INTERVAL_SECONDS", "0.25")
            ),
            autostart=(os.environ.get("KAFKA_OUTBOX_AUTOSTART", "true").lower() != "false"),
        )
    if selected == "null":
        return NullPublisher()
    topic = os.environ.get("PUBSUB_TOPIC")
    if selected == "pubsub" or topic:
        if not topic:
            raise RuntimeError("EVENT_PUBLISHER=pubsub requires PUBSUB_TOPIC")
        return PubSubPublisher(topic)
    if selected:
        raise RuntimeError(
            f"EVENT_PUBLISHER={selected!r} is not a known publisher; expected kafka, pubsub, or null"
        )
    return NullPublisher()
