"""ADR 0019: Kafka event streaming — the publisher behind the seam,
the transactional outbox, and the consumer workflow.

Everything here runs offline against fake transports, the same
discipline as the Pub/Sub seam tests: kafka-python is an optional
extra and is never imported by these tests. What is proven:

- the Kafka envelope matches the Pub/Sub wire format, with the
  tenant as message key AND header (per-tenant partitioning);
- publisher selection follows the existing env conventions and the
  defaults are byte-identical to before (NullPublisher);
- in Kafka mode publish() is a durable outbox write: a dead broker
  cannot fail or stall a chat, and the ledger entry and the outbox
  row for one completion exist together (seam-level atomicity);
- the relay delivers, retries with a bound, and dead-letters —
  and a failed DLQ write never marks the row dead;
- the consumer is idempotent on event_id: aggregates, the survey
  trigger, and the dataset intake each absorb a redelivery exactly
  once, across a consumer restart;
- /gateway/stats surfaces the consumer snapshot, tenant-filtered
  under enforcement like every other rollup (ADR 0015).
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import events as events_mod
from app.event_workflow import (
    EventWorkflowService,
    JsonlDatasetIntakeSink,
    JsonlSurveyTriggerSink,
    KafkaEventConsumerRunner,
    parse_event,
)
from app.events import (
    EVENT_CONVERSATION_COMPLETED,
    EVENT_SURVEY_COMPLETED,
    KAFKA_DLQ_TOPIC,
    EventOutbox,
    KafkaOutboxPublisher,
    KafkaPublisher,
    NullPublisher,
    build_event_publisher,
)
from app.finetuning.dataset import build_dataset, records_from_intake
from app.gateway import Gateway, Message, MockProvider
from app.main import create_app
from app.metrics import METRIC_NAMES, MetricsRegistry
from app.surveys import survey_instrument

ROOT = Path(__file__).resolve().parent.parent

CONV_PAYLOAD = {
    "tenant": "acme",
    "provider": "mock",
    "model": "mock-1",
    "tokens_in": 120,
    "tokens_out": 45,
    "cost_usd": 0.0042,
    "latency_ms": 12.0,
    "cached": False,
    "trace_id": "trace-kafka-1",
}


# ----------------------------------------------------------------------
# Fake transports
# ----------------------------------------------------------------------
class FakeFuture:
    def get(self, timeout=None):
        return {"offset": 0}


class FakeProducer:
    """kafka-python-shaped producer: records sends, can be told to
    fail per topic."""

    def __init__(self, fail_topics=()):
        self.sent = []  # (topic, key, value_bytes, headers list)
        self.fail_topics = set(fail_topics)
        self.flushed = False
        self.closed = False

    def send(self, topic, key=None, value=None, headers=None):
        if topic in self.fail_topics:
            raise RuntimeError(f"broker down for {topic}")
        self.sent.append((topic, key, value, headers or []))
        return FakeFuture()

    def flush(self, timeout=None):
        self.flushed = True

    def close(self, timeout=None):
        self.closed = True


def _headers_dict(headers):
    return {k: v.decode() for k, v in headers}


def _kafka_publisher(tmp_path, producer, **kw):
    return KafkaOutboxPublisher(
        "kafka:9092",
        producer=KafkaPublisher("kafka:9092", client=producer),
        outbox=EventOutbox(tmp_path / "outbox.sqlite3"),
        autostart=False,
        **kw,
    )


# ----------------------------------------------------------------------
# Publisher: envelope, key/header, transport shape
# ----------------------------------------------------------------------
def test_kafka_publisher_envelope_key_and_headers():
    producer = FakeProducer()
    publisher = KafkaPublisher("kafka:9092", client=producer)
    publisher.publish(EVENT_CONVERSATION_COMPLETED, dict(CONV_PAYLOAD))

    assert len(producer.sent) == 1
    topic, key, value, headers = producer.sent[0]
    assert topic == EVENT_CONVERSATION_COMPLETED  # topic == event type
    assert key == b"acme"  # tenant is the message key -> per-tenant partitioning
    envelope = json.loads(value)
    assert envelope["event_type"] == EVENT_CONVERSATION_COMPLETED
    # Conversation events derive their stable id from the trace id:
    # the join key between ledger, outbox and consumer dedup.
    assert envelope["event_id"] == "conversation.completed:trace-kafka-1"
    assert envelope["payload"]["event_id"] == envelope["event_id"]
    assert envelope["payload"]["tenant"] == "acme"
    hdrs = _headers_dict(headers)
    assert hdrs["tenant"] == "acme"
    assert hdrs["event_type"] == EVENT_CONVERSATION_COMPLETED
    assert hdrs["event_id"] == envelope["event_id"]


def test_kafka_publisher_survey_topic_and_explicit_id():
    producer = FakeProducer()
    publisher = KafkaPublisher("kafka:9092", client=producer)
    publisher.publish(
        EVENT_SURVEY_COMPLETED,
        {"tenant": "globex", "event_id": "survey-9", "csat": 5},
    )
    topic, key, value, _ = producer.sent[0]
    assert topic == EVENT_SURVEY_COMPLETED
    assert key == b"globex"
    assert json.loads(value)["event_id"] == "survey-9"  # explicit ids are never rewritten


# ----------------------------------------------------------------------
# Selection: existing conventions, unchanged defaults
# ----------------------------------------------------------------------
def test_selection_defaults_to_null(monkeypatch):
    for var in ("EVENT_PUBLISHER", "KAFKA_BOOTSTRAP_SERVERS", "PUBSUB_TOPIC"):
        monkeypatch.delenv(var, raising=False)
    assert isinstance(build_event_publisher(), NullPublisher)


def test_selection_kafka_via_env(monkeypatch, tmp_path):
    # The real producer is never constructed in tests: swap the
    # transport class for one backed by a fake client, keep the
    # selection + outbox wiring real.
    monkeypatch.setattr(
        events_mod,
        "KafkaPublisher",
        lambda servers, **kw: KafkaPublisher(servers, client=FakeProducer()),
    )
    monkeypatch.setenv("EVENT_PUBLISHER", "kafka")
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
    monkeypatch.setenv("KAFKA_OUTBOX_PATH", str(tmp_path / "ob.sqlite3"))
    monkeypatch.setenv("KAFKA_OUTBOX_AUTOSTART", "false")
    publisher = build_event_publisher()
    assert isinstance(publisher, KafkaOutboxPublisher)
    publisher.publish(EVENT_CONVERSATION_COMPLETED, dict(CONV_PAYLOAD))
    assert publisher.outbox.counts() == {"pending": 1}
    publisher.close()


def test_selection_kafka_via_bootstrap_only(monkeypatch, tmp_path):
    monkeypatch.setattr(
        events_mod,
        "KafkaPublisher",
        lambda servers, **kw: KafkaPublisher(servers, client=FakeProducer()),
    )
    monkeypatch.delenv("EVENT_PUBLISHER", raising=False)
    monkeypatch.delenv("PUBSUB_TOPIC", raising=False)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
    monkeypatch.setenv("KAFKA_OUTBOX_PATH", str(tmp_path / "ob.sqlite3"))
    monkeypatch.setenv("KAFKA_OUTBOX_AUTOSTART", "false")
    publisher = build_event_publisher()
    assert isinstance(publisher, KafkaOutboxPublisher)
    publisher.close()


def test_selection_unknown_publisher_fails_loudly(monkeypatch):
    monkeypatch.setenv("EVENT_PUBLISHER", "carrier-pigeon")
    with pytest.raises(RuntimeError, match="not a known publisher"):
        build_event_publisher()


# ----------------------------------------------------------------------
# Outbox: durability, relay, retry -> DLQ, seam-level atomicity
# ----------------------------------------------------------------------
def test_outbox_add_is_idempotent_on_event_id(tmp_path):
    outbox = EventOutbox(tmp_path / "ob.sqlite3")
    first = outbox.add(EVENT_CONVERSATION_COMPLETED, dict(CONV_PAYLOAD))
    second = outbox.add(EVENT_CONVERSATION_COMPLETED, dict(CONV_PAYLOAD))
    assert first["event_id"] == second["event_id"]
    assert outbox.counts() == {"pending": 1}  # one durable row, not two


def test_relay_success_marks_sent(tmp_path):
    producer = FakeProducer()
    publisher = _kafka_publisher(tmp_path, producer)
    publisher.publish(EVENT_CONVERSATION_COMPLETED, dict(CONV_PAYLOAD))
    result = publisher.relay_once()
    assert result == {"sent": 1, "dead_lettered": 0, "failed": 0}
    assert publisher.outbox.counts() == {"sent": 1}
    assert producer.sent[0][0] == EVENT_CONVERSATION_COMPLETED


def test_relay_retries_then_dead_letters(tmp_path):
    producer = FakeProducer(fail_topics={EVENT_CONVERSATION_COMPLETED})
    registry = MetricsRegistry()
    publisher = _kafka_publisher(tmp_path, producer, max_retries=3, metrics=registry)
    publisher.publish(EVENT_CONVERSATION_COMPLETED, dict(CONV_PAYLOAD))

    assert publisher.relay_once() == {"sent": 0, "dead_lettered": 0, "failed": 1}
    assert publisher.outbox.counts() == {"pending": 1}
    assert publisher.relay_once()["failed"] == 1
    third = publisher.relay_once()
    assert third == {"sent": 0, "dead_lettered": 1, "failed": 1}
    assert publisher.outbox.counts() == {"dead": 1}

    dlq_sends = [s for s in producer.sent if s[0] == KAFKA_DLQ_TOPIC]
    assert len(dlq_sends) == 1
    hdrs = _headers_dict(dlq_sends[0][3])
    assert hdrs["original_event_type"] == EVENT_CONVERSATION_COMPLETED
    assert hdrs["event_id"] == "conversation.completed:trace-kafka-1"  # id survives the DLQ copy
    assert "broker down" in hdrs["dlq_error"]
    assert registry.counter_value(
        "agentgate_event_consumer_dlq_total",
        {"tenant": "acme", "event_type": EVENT_CONVERSATION_COMPLETED, "source": "outbox"},
    ) == 1


def test_failed_dlq_write_keeps_row_pending(tmp_path):
    producer = FakeProducer(fail_topics={EVENT_CONVERSATION_COMPLETED, KAFKA_DLQ_TOPIC})
    publisher = _kafka_publisher(tmp_path, producer, max_retries=2)
    publisher.publish(EVENT_CONVERSATION_COMPLETED, dict(CONV_PAYLOAD))
    publisher.relay_once()
    publisher.relay_once()
    # Both the delivery and the DLQ copy failed: the only durable
    # copy must NOT be marked dead — it stays pending for a later pass.
    assert publisher.outbox.counts() == {"pending": 1}
    row = publisher.outbox.pending()[0]
    assert "DLQ failed" in row["last_error"]


def test_kafka_mode_chat_isolated_from_broker_and_atomic_with_ledger(tmp_path):
    # The broker is down for the event topic from the start. The chat
    # must still succeed (publish is an outbox write, not a send),
    # and the completion must exist in BOTH records: one ledger
    # entry, one outbox row, joined by the trace-derived event id.
    producer = FakeProducer(fail_topics={EVENT_CONVERSATION_COMPLETED})
    publisher = _kafka_publisher(tmp_path, producer)
    gateway = Gateway(
        providers={"mock": MockProvider()},
        event_publisher=publisher,
        metrics=MetricsRegistry(),
    )
    gateway.chat(
        "acme",
        [Message(role="user", content="hello")],
        trace_id="trace-atomic-1",
    )
    assert len(gateway.ledger) == 1
    assert gateway.ledger[0].tenant == "acme" and gateway.ledger[0].ok
    rows = publisher.outbox.pending()
    assert len(rows) == 1
    assert rows[0]["event_id"] == "conversation.completed:trace-atomic-1"
    assert rows[0]["envelope"]["payload"]["trace_id"] == "trace-atomic-1"
    # And when the broker recovers, the same row relays — no re-emit.
    producer.fail_topics.clear()
    assert publisher.relay_once()["sent"] == 1


# ----------------------------------------------------------------------
# Consumer: aggregates, survey trigger, intake — all idempotent
# ----------------------------------------------------------------------
def _service(tmp_path, trigger_mode="event", registry=None):
    return EventWorkflowService(
        dataset_intake=JsonlDatasetIntakeSink(tmp_path / "intake.jsonl"),
        survey_trigger=(
            JsonlSurveyTriggerSink(tmp_path / "triggers.jsonl")
            if trigger_mode == "event"
            else None
        ),
        trigger_mode=trigger_mode,
        metrics=registry or MetricsRegistry(),
        state_path=tmp_path / "consumer-state.json",
        snapshot_path=tmp_path / "snapshot.json",
    )


def _conv_event(tenant="acme", trace="trace-kafka-1", **over):
    payload = dict(CONV_PAYLOAD, tenant=tenant, trace_id=trace, **over)
    return parse_event(
        {"event_type": EVENT_CONVERSATION_COMPLETED, "payload": payload}
    )


def test_consumer_aggregates_and_side_jobs(tmp_path):
    service = _service(tmp_path)
    assert service.process(_conv_event()) == "processed"
    snap = service.public_snapshot()
    acme = snap["tenants"]["acme"]
    assert acme["completed_conversations"] == 1
    assert acme["tokens_in"] == 120 and acme["tokens_out"] == 45
    assert acme["cost_usd"] == pytest.approx(0.0042)
    assert acme["survey_triggers"] == 1

    intake = service.dataset_intake.load()
    assert len(intake) == 1
    assert intake[0]["tenant"] == "acme"  # tenant-tagged staging
    assert intake[0]["conversation_id"] == "trace-kafka-1"
    assert intake[0]["event_id"] == "conversation.completed:trace-kafka-1"

    triggers = service.survey_trigger.load()
    assert len(triggers) == 1
    assert triggers[0]["tenant"] == "acme"
    assert triggers[0]["offer"] == survey_instrument()  # same instrument as the direct path


def test_consumer_duplicate_delivery_changes_nothing(tmp_path):
    registry = MetricsRegistry()
    service = _service(tmp_path, registry=registry)
    event = _conv_event()
    assert service.process(event) == "processed"
    assert service.process(event) == "duplicate"
    snap = service.public_snapshot()
    assert snap["tenants"]["acme"]["completed_conversations"] == 1  # no double-count
    assert snap["duplicates"] == 1
    assert len(service.dataset_intake.load()) == 1  # no double-stage
    assert len(service.survey_trigger.load()) == 1  # no double-survey
    assert registry.counter_value(
        "agentgate_event_consumer_duplicates_total",
        {"tenant": "acme", "event_type": EVENT_CONVERSATION_COMPLETED},
    ) == 1
    assert registry.counter_value(
        "agentgate_event_consumer_processed_total",
        {"tenant": "acme", "event_type": EVENT_CONVERSATION_COMPLETED},
    ) == 1


def test_consumer_idempotency_survives_restart(tmp_path):
    service = _service(tmp_path)
    service.process(_conv_event())
    restarted = _service(tmp_path)  # same state + sink files
    assert restarted.process(_conv_event()) == "duplicate"
    assert restarted.public_snapshot()["tenants"]["acme"]["completed_conversations"] == 1
    assert len(restarted.dataset_intake.load()) == 1
    assert len(restarted.survey_trigger.load()) == 1


def test_consumer_survey_events_fold_into_csat(tmp_path):
    service = _service(tmp_path)
    service.process(_conv_event())
    survey = parse_event(
        {
            "event_type": EVENT_SURVEY_COMPLETED,
            "payload": {
                "tenant": "acme",
                "event_id": "survey-evt-1",
                "conversation_id": "trace-kafka-1",
                "csat": 4,
                "sentiment": "positive",
                "resolved_confirmed": True,
            },
        }
    )
    assert service.process(survey) == "processed"
    acme = service.public_snapshot()["tenants"]["acme"]
    assert acme["surveys"] == 1
    assert acme["mean_csat"] == 4.0
    assert acme["sentiment"]["positive"] == 1


def test_consumer_tenants_do_not_mix(tmp_path):
    service = _service(tmp_path)
    service.process(_conv_event(tenant="acme", trace="t-1"))
    service.process(_conv_event(tenant="globex", trace="t-2", cost_usd=1.5))
    snap = service.public_snapshot()["tenants"]
    assert snap["acme"]["completed_conversations"] == 1
    assert snap["globex"]["cost_usd"] == pytest.approx(1.5)
    intake_tenants = {row["tenant"] for row in service.dataset_intake.load()}
    assert intake_tenants == {"acme", "globex"}


def test_consumer_direct_mode_never_triggers_from_events(tmp_path):
    service = _service(tmp_path, trigger_mode="direct")
    assert service.survey_trigger is None
    assert service.process(_conv_event()) == "processed"
    assert service.public_snapshot()["tenants"]["acme"]["survey_triggers"] == 0
    assert not (tmp_path / "triggers.jsonl").exists()


def test_consumer_lag_gauge_from_record_metadata(tmp_path):
    registry = MetricsRegistry()
    service = _service(tmp_path, registry=registry)
    event = _conv_event()
    event.topic, event.partition, event.lag = EVENT_CONVERSATION_COMPLETED, 0, 7
    service.process(event)
    assert registry.gauge_value(
        "agentgate_event_consumer_lag",
        {"topic": EVENT_CONVERSATION_COMPLETED, "partition": "0"},
    ) == 7.0


def test_parse_event_from_kafka_record_shape():
    envelope = {
        "event_id": "conversation.completed:trace-9",
        "event_type": EVENT_CONVERSATION_COMPLETED,
        "payload": dict(CONV_PAYLOAD, trace_id="trace-9"),
    }
    event = parse_event(
        json.dumps(envelope).encode(),
        key=b"acme",
        headers=[
            ("event_type", EVENT_CONVERSATION_COMPLETED.encode()),
            ("tenant", b"acme"),
            ("event_id", b"conversation.completed:trace-9"),
        ],
        topic=EVENT_CONVERSATION_COMPLETED,
        partition=2,
        offset=41,
    )
    assert event.event_id == "conversation.completed:trace-9"
    assert event.tenant == "acme"
    assert event.conversation_id == "trace-9"
    assert event.partition == 2 and event.offset == 41


class _FakeTopicPartition:
    def __init__(self, topic, partition):
        self.topic, self.partition = topic, partition


class _FakeRecord:
    def __init__(self, envelope):
        self.value = json.dumps(envelope).encode()
        self.key = envelope["payload"]["tenant"].encode()
        self.headers = [
            ("event_type", envelope["event_type"].encode()),
            ("tenant", envelope["payload"]["tenant"].encode()),
            ("event_id", envelope["event_id"].encode()),
        ]
        self.topic = envelope["event_type"]
        self.partition = 0
        self.offset = 0


class _FakeConsumer:
    def __init__(self, records):
        self._records = records
        self.committed = False

    def poll(self, timeout_ms=1000):
        records, self._records = self._records, []
        if not records:
            return {}
        return {_FakeTopicPartition(records[0].topic, 0): records}

    def commit(self):
        self.committed = True

    def assignment(self):
        return []

    def close(self):
        pass


def test_runner_polls_processes_and_commits(tmp_path):
    envelope = {
        "event_id": "conversation.completed:trace-runner",
        "event_type": EVENT_CONVERSATION_COMPLETED,
        "payload": dict(CONV_PAYLOAD, trace_id="trace-runner"),
    }
    consumer = _FakeConsumer([_FakeRecord(envelope), _FakeRecord(envelope)])
    service = _service(tmp_path)
    runner = KafkaEventConsumerRunner(service, consumer=consumer)
    counts = runner.poll_once()
    # The same record delivered twice in one batch: one processed,
    # one absorbed as a duplicate — at-least-once end to end.
    assert counts == {"processed": 1, "duplicate": 1}
    assert consumer.committed is True
    assert service.public_snapshot()["tenants"]["acme"]["completed_conversations"] == 1


# ----------------------------------------------------------------------
# Dataset intake -> builder: tenant purity preserved
# ----------------------------------------------------------------------
def test_intake_records_feed_builder_with_tenant_purity(tmp_path):
    service = _service(tmp_path)
    rich = _conv_event(user="How do I reset my password?", assistant="Use Settings > Security.")
    service.process(rich)
    service.process(_conv_event(trace="trace-prov-only"))  # provenance-only row

    rows = service.dataset_intake.load()
    records = records_from_intake(rows, tenant="acme")
    # Only the row carrying resolution text becomes a builder record;
    # the provenance-only row is a join key, never invented text.
    assert len(records) == 1
    assert records[0]["tenant"] == "acme"
    result = build_dataset(records, tenant="acme")
    assert len(result.all_records) == 1

    foreign = rows + [{"tenant": "globex", "user": "q", "assistant": "a"}]
    with pytest.raises(ValueError, match="other tenants"):
        records_from_intake(foreign, tenant="acme")


# ----------------------------------------------------------------------
# /gateway/stats surfacing + tenant filtering (ADR 0015 pattern)
# ----------------------------------------------------------------------
def _write_snapshot(tmp_path):
    service = _service(tmp_path)
    service.process(_conv_event(tenant="acme", trace="t-a"))
    service.process(_conv_event(tenant="globex", trace="t-g"))
    snap_path = tmp_path / "snapshot.json"
    snap_path.write_text(json.dumps(service.public_snapshot()), encoding="utf-8")
    return snap_path


def test_stats_surface_consumer_snapshot(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTGATE_API_KEY", raising=False)
    monkeypatch.delenv("AGENTGATE_TENANT_KEYS", raising=False)
    monkeypatch.setenv("EVENT_CONSUMER_SNAPSHOT_PATH", str(_write_snapshot(tmp_path)))
    client = TestClient(create_app())
    stats = client.get("/gateway/stats").json()
    assert set(stats["event_consumer"]["tenants"]) == {"acme", "globex"}
    assert "seen_event_ids" not in stats["event_consumer"]  # internals never surface


def test_stats_consumer_snapshot_is_tenant_filtered(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTGATE_TENANT_KEYS", "acme=acme-secret,globex=globex-secret")
    monkeypatch.setenv("EVENT_CONSUMER_SNAPSHOT_PATH", str(_write_snapshot(tmp_path)))
    client = TestClient(create_app())
    stats = client.get(
        "/gateway/stats", headers={"Authorization": "Bearer acme-secret"}
    ).json()
    assert stats["tenant_view"] == "acme"
    assert set(stats["event_consumer"]["tenants"]) == {"acme"}


def test_stats_without_snapshot_has_no_consumer_section(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTGATE_API_KEY", raising=False)
    monkeypatch.delenv("AGENTGATE_TENANT_KEYS", raising=False)
    monkeypatch.setenv("EVENT_CONSUMER_SNAPSHOT_PATH", str(tmp_path / "absent.json"))
    client = TestClient(create_app())
    assert "event_consumer" not in client.get("/gateway/stats").json()


# ----------------------------------------------------------------------
# Metrics + dashboard contract (Chapter 4 convention)
# ----------------------------------------------------------------------
def test_event_metrics_are_registered():
    for name in (
        "agentgate_event_consumer_processed_total",
        "agentgate_event_consumer_duplicates_total",
        "agentgate_event_consumer_lag",
        "agentgate_event_consumer_dlq_total",
    ):
        assert name in METRIC_NAMES


def test_kafka_dashboard_panels_reference_only_emitted_metrics():
    dash = json.loads(
        (ROOT / "infra/observability/grafana/dashboards/platform-health.json").read_text()
    )
    titles = {p["title"] for p in dash["panels"]}
    assert "Event consumer lag (records)" in titles
    assert "Event workflow: processed vs duplicate deliveries" in titles
    assert "Event dead letters" in titles
