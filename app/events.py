"""Event publication seam (Phase 3).

The gateway emits one event per completed conversation turn —
`conversation.completed` — carrying the same fields the cost ledger
records (tenant, provider, model, tokens, cost, cache flag, trace id).
Emission is fire-and-forget and failure-isolated: a publisher exception
never fails a chat, because the event stream is an integration surface
for downstream consumers (eval triggers, billing rollups, analytics),
not part of the answer path.

Publishers:

- `NullPublisher` — the default. Discards events; zero dependencies,
  zero behaviour. Selected whenever `PUBSUB_TOPIC` is unset, which
  includes the entire offline demo and test suite.
- `PubSubPublisher` — Google Cloud Pub/Sub. Selected with
  `PUBSUB_TOPIC` (a bare topic name, resolved against
  `GOOGLE_CLOUD_PROJECT`, or a full `projects/<p>/topics/<t>` path).
  `google-cloud-pubsub` is an optional extra
  (requirements-optional.txt), lazily imported here only.

The wire format is a JSON envelope `{"event_type": ..., "payload": ...}`
with `event_type` and `tenant` duplicated as message attributes, so a
subscription can filter without parsing the body.
"""
from __future__ import annotations

import json
import os

EVENT_CONVERSATION_COMPLETED = "conversation.completed"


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
        body = json.dumps({"event_type": event_type, "payload": payload}).encode("utf-8")
        self._client.publish(
            self.topic_path,
            body,
            event_type=event_type,
            tenant=str(payload.get("tenant", "")),
        )


def build_event_publisher() -> EventPublisher:
    topic = os.environ.get("PUBSUB_TOPIC")
    if topic:
        return PubSubPublisher(topic)
    return NullPublisher()
