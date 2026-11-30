# 0019 — Kafka event streaming: the outbox, per-tenant partitioning, and a consumer with real jobs

**Status:** Accepted (2026-11-29)

## Context

The event seam (Phase 3, `app/events.py`) had two publishers:
`NullPublisher` (the default — events are dropped) and a GCP
Pub/Sub publisher behind `PUBSUB_TOPIC`. Two event types flow
through it: `conversation.completed` from the gateway and
`survey.completed` from the survey service. Delivery was
fire-and-forget by design — the ledger, not the stream, is the
record — and design-doc §12 named the cost honestly as gap **G-12**:
a crashed process loses the event, nothing downstream can replay
history, and no consumer workflow existed at all. The stream was a
log line with a network hop.

Two questions followed. First: what does the event layer look like
for a deployment that is *not* GCP-shaped — a second cloud, an
on-prem platform team, a customer whose standard is Kafka? Second:
what makes an event stream a *workflow* rather than a notification —
a consumer that does real work with the events, with delivery
semantics stated instead of implied?

## Decision

### 1. Kafka alongside Pub/Sub, behind the same seam

`KafkaOutboxPublisher` joins the seam, selected by
`EVENT_PUBLISHER=kafka` or by setting `KAFKA_BOOTSTRAP_SERVERS`
(the existing selection conventions: explicit selector wins, a
transport's own env var implies it, unset means Null — unchanged).
The wire format is identical to Pub/Sub's: the JSON envelope
`{"event_id", "event_type", "payload"}` with `event_type`,
`tenant`, and `event_id` duplicated as transport metadata
(attributes there, headers here), so a consumer written against one
transport reads the other.

**Pub/Sub stays the GCP default.** The deployed shape (design doc
§7) is Cloud Run + Pub/Sub: serverless, scale-to-zero, no broker to
operate, and the Terraform already provisions the topic. Kafka is
the answer where Pub/Sub is not available or not the platform
standard — multi-cloud deployments, on-prem, and platform teams
who run Kafka as shared infrastructure and want replay, retention,
and stream processing (Kafka Streams / ksqlDB / Flink) on the same
log. Neither transport leaks into call sites: the gateway still
calls `events.publish(...)`.

### 2. Client: kafka-python, not confluent-kafka

`kafka-python` is pure Python: no librdkafka native build, no
architecture-sensitive wheels in the demo image, and its
producer/consumer pair covers exactly this seam. Its throughput
ceiling is lower than confluent-kafka's, which is the honest
trade: at this platform's event volume (~1 KB events, one per
conversation turn) the client is never the bottleneck, and the ADR
records that a high-throughput production deployment should
revisit the choice — the seam is the publisher class, so the swap
is contained. The client is lazily imported and lives only in
`requirements-optional.txt`; core `requirements.txt` is untouched,
as with every Phase 3 seam.

### 3. Partitioning: the tenant is the message key

Every Kafka message is keyed by tenant (and carries the tenant as a
header). Kafka's partitioner therefore places all of a tenant's
events on one partition (for a fixed partition count), which buys
the two properties downstream jobs actually need: per-tenant
ordering is preserved, and a consumer can reason about one
tenant's stream without cross-partition joins. The topics are the
event types themselves — `conversation.completed`,
`survey.completed` — plus `agentgate.events.dead-letter`.

### 4. Delivery semantics, per mode — stated, not implied

| Mode | Semantics | What can be lost |
|---|---|---|
| Null | none (events dropped) | everything, by design — the demo posture |
| Pub/Sub | fire-and-forget publish; the transport retries internally | an event whose publish fails at the seam; the ledger remains the record |
| Kafka + outbox | **at-least-once** end to end | nothing silently: an event is durable in the outbox before the chat returns, relayed with bounded retries, and dead-lettered — never dropped — on exhaustion |

The Kafka path changes the durability contract, not the chat
path's failure isolation: `publish()` is a **transactional outbox
write** (SQLite — stdlib, one file, the miniature-scale analogue
of the production pattern: the outbox table inside the service's
own Postgres, written in the same transaction as the ledger row).
The gateway appends the ledger entry and emits the event from the
same completion path, joined by a stable event id (conversation
events derive it from the trace id), and the outbox row is durable
in that same step. What is *not* claimed: a distributed
transaction across the ledger store and the outbox store — in this
repo both are local, and the ADR names the seam-level atomicity
for what it is (tested: one chat ⇒ one ledger entry + one outbox
row, broker down throughout). A background relay (or an explicit
`relay_once()`) delivers pending rows through the Kafka producer
with broker acks waited on, bounded retries
(`KAFKA_OUTBOX_MAX_RETRIES`, default 3), and a dead-letter topic
copy — original event id intact — on exhaustion. If the DLQ write
itself fails, the row stays **pending**: the only durable copy is
never marked dead on a failed copy.

At-least-once means duplicates are a contract, not an accident:
**consumers must be idempotent on `event_id`**, and §5's consumer
is, provably.

### 5. The consumer workflow: three real jobs

`app/event_workflow.py` runs as its own process
(`python -m app.event_workflow`; compose profile service
`event-consumer`) with manual offset commits — offsets advance
only for events the workflow has folded, which is what
at-least-once means on the consuming side. It consumes both topics
and does three jobs:

1. **Live per-tenant aggregates** — completed conversations,
   tokens, cost, cache hits, surveys, CSAT — folded into an atomic
   JSON snapshot. The integration with the API is deliberately the
   simpler honest one: no new RPC surface; when
   `EVENT_CONSUMER_SNAPSHOT_PATH` is configured on both processes,
   `/gateway/stats` surfaces the snapshot as `event_consumer`,
   tenant-filtered under ADR 0015 exactly like the ledger rollups.
2. **Event-driven survey triggers** — in `event` trigger mode, a
   `conversation.completed` event produces one survey offer (the
   same instrument as the direct path, from `app.surveys`, so the
   two paths cannot drift) into a delivery sink. **The direct path
   remains the default** (`SURVEY_TRIGGER_MODE=direct`): it is
   synchronous with the response the customer is already looking
   at and needs no broker. Event mode — selected by the compose
   `kafka` profile for the consumer — is for deployments that want
   survey delivery decoupled (batching, quiet hours, a separate
   delivery service). Both paths existing is the point: the trigger
   is a policy, the event is the mechanism.
3. **Fine-tuning dataset intake** — conversation events are
   appended to a tenant-tagged JSONL staging sink the dataset
   builder consumes (`records_from_intake`). Honesty constraint:
   the event payload carries **no customer message text**, by
   design — the stream is operational data, and training text
   belongs in the resolution record store, not on a general-purpose
   bus. The intake therefore stages *provenance* (event id, tenant,
   conversation/trace id, route, tokens, cost) to join against
   resolution records by conversation id; rows that do carry
   screened text become builder records, and the builder's
   tenant-purity refusal (ADR 0015) applies unchanged.

**Idempotency is structural, not hopeful:** processed event ids
and aggregates persist in one atomic state file; the intake and
trigger sinks each deduplicate on event id independently (so a
crash between sink append and state save still cannot double-stage
or double-survey). Tests deliver the same event twice — including
across a consumer restart — and assert aggregates, intake, and
triggers each move exactly once, with the duplicate counted
(`agentgate_event_consumer_duplicates_total`).

### 6. Broker: single-node KRaft in a compose profile

`docker compose --profile kafka` runs **Apache Kafka 3.9 in KRaft
mode** (broker+controller in one node, no Zookeeper), bound to
127.0.0.1 like the other data-plane profiles, with a one-shot
topic-creation service and the consumer service. Demo-grade by
label: replication factor 1, no auth on the localhost listener.
The production shape — ≥3 brokers, RF ≥ 3, min ISR 2, SASL/TLS,
per-tenant quotas — is a deployment concern the ADR names rather
than a compose file pretends at.

### 7. Observability

Four metrics join the Chapter 4 registry (`app/metrics.py`, the
single source dashboards and alerts are tested against):
`agentgate_event_consumer_processed_total`,
`agentgate_event_consumer_duplicates_total`,
`agentgate_event_consumer_lag` (per topic/partition, from broker
offsets), and `agentgate_event_consumer_dlq_total` (shared by the
outbox relay and any future DLQ writer, labelled by source). The
platform-health Grafana dashboard gains three panels — consumer
lag, processed-vs-duplicate rate, dead letters — and the existing
dashboard test proves every referenced metric is one the code
emits.

## Alternatives considered

- **Redpanda** — Kafka-API-compatible, single binary, no JVM, and
  arguably the nicer *demo* broker. Rejected for this chapter on
  the user's explicit call: the chapter exists to showcase
  **Kafka**, and "Kafka-compatible" invites a footnote in every
  conversation the demo is meant to start. The seam makes a
  Redpanda deployment a bootstrap-servers change, not a code
  change — the protocol is Kafka's either way.
- **confluent-kafka** — see §2: the production-throughput choice,
  rejected here for the native build in a zero-config demo image;
  recorded as the revisit-at-scale option.
- **Kafka as the only transport (replace Pub/Sub)** — rejected:
  it would make the GCP deployment operate a broker it does not
  need and break the scale-to-zero cost story for a capability the
  default deployment does not use.
- **Direct producer in the gateway (no outbox)** — rejected: it
  re-creates G-12 with a different logo. A broker outage would
  either fail chats (unacceptable) or drop events silently (the
  gap being closed).
- **Exactly-once semantics (Kafka transactions + read-committed
  consumers)** — rejected as disproportionate: the consumers'
  jobs are folds and appends that are naturally idempotent on
  event id, and EOS would couple the gateway's chat path to
  transaction coordination to protect against duplicates the
  design already absorbs.
- **Redis Streams / NATS** — fine transports, wrong showcase: the
  requirement was the platform-standard log with replay and an
  ecosystem of stream processors, which is Kafka's home ground.

## Honest limits

- **Not run live in this repo's sandbox.** There is no Docker
  here: the compose profile is statically validated (YAML parsed,
  profile/port assertions in tests), the publisher/consumer/relay
  are proven against fake transports and parsed records, and the
  end-to-end broker run is the reader's `docker compose --profile
  kafka up` — labelled as such in the README and design doc, the
  same standard as the Chapter 4 observability stack.
- The outbox is SQLite and the consumer state is JSON files:
  correct for one process on one host, and the seams (an outbox
  class, a state snapshot) are where Postgres/compacted-topic
  state stores attach in production. Multi-replica relay/consumer
  deployments need the usual coordination (partition assignment
  handles consumers; relay leaders need election or a
  partitioned outbox).
- G-12 is marked FIXED **for Kafka mode**. Pub/Sub mode keeps its
  documented semantics (the ledger is the record); giving Pub/Sub
  the same outbox is a mechanical follow-up the seam now makes
  small, and it is not claimed here.
