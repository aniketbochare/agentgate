"""Metrics: a small, dependency-free Prometheus registry (Chapter 4).

Why hand-rolled, when `prometheus_client` exists: the platform's
core stays dependency-free (invariant: the request path imports
nothing optional), and the Prometheus text exposition format is a
stable, simple standard — a counter is a line of text. What this
module deliberately does *not* do is replace the client libraries in
a production deployment: the seam is the registry object, and a
`prometheus_client`-backed registry can be dropped behind it without
touching an instrumentation call site. OpenTelemetry spans/metrics
live in `app/otel.py`, behind their own env gate; Grafana Alloy
collects both (ADR 0012).

What is instrumented (the names are a contract — alert rules and
dashboards in `infra/observability/` reference them, and tests assert
the rules reference only names emitted here):

- Gateway, from the ledger path (`Gateway._record` sees every
  attempt): requests by tenant/route/status, latency, tokens, cost,
  provider failures; plus fallbacks taken (a request served by a
  non-primary hop), and canary arms (ADR 0014: for tenants with a
  canary rollout, every attempt labelled canary vs incumbent by the
  arm that actually served it).
- RAG: request count + end-to-end latency at the API, vector-search
  latency inside the service.
- Agents: runs by outcome + duration at the API.
- Speech: requests by kind/provider/status + cost (API layer).
- Surveys: submissions + the running mean CSAT gauge.
- Transcript email (ADR 0020): delivery outcomes by tenant and
  status — sent, failed, blocked. Never labelled with a recipient.
- Event workflow (ADR 0019): the Kafka consumer's processed and
  duplicate-delivery counts, its per-partition lag gauges, and the
  dead-letter count shared by the outbox relay and the consumer.
- Evals: the last eval run's scores as gauges (`record_eval_scores`),
  fed by `app.evals.run` and reloaded at startup from
  `app/evals/last_scores.json` when present — the number the
  faithfulness-regression alert watches.
"""
from __future__ import annotations

import threading

# name -> (type, help). The single source of metric truth.
METRIC_SPECS: dict[str, tuple[str, str]] = {
    "agentgate_gateway_requests_total": ("counter", "Gateway call attempts by tenant, route and outcome."),
    "agentgate_gateway_request_latency_seconds": ("histogram", "Gateway provider-call latency in seconds."),
    "agentgate_gateway_tokens_total": ("counter", "Tokens through the gateway by direction."),
    "agentgate_gateway_cost_usd_total": ("counter", "Estimated gateway cost in USD."),
    "agentgate_gateway_fallbacks_total": ("counter", "Requests served by a non-primary hop (a fallback was taken)."),
    "agentgate_canary_requests_total": ("counter", "Gateway attempts for canary-configured tenants, by model, arm (canary vs incumbent) and outcome — the canary-vs-incumbent comparison the rollout alert watches (ADR 0014)."),
    "agentgate_provider_failures_total": ("counter", "Provider call failures by provider and model."),
    "agentgate_rag_requests_total": ("counter", "RAG queries by tenant and outcome."),
    "agentgate_rag_latency_seconds": ("histogram", "End-to-end RAG query latency in seconds."),
    "agentgate_vector_search_latency_seconds": ("histogram", "Vector store search latency in seconds."),
    "agentgate_agent_runs_total": ("counter", "Agent runs by tenant and outcome status."),
    "agentgate_agent_run_duration_seconds": ("histogram", "Agent run duration in seconds."),
    "agentgate_speech_requests_total": ("counter", "Speech calls by tenant, kind (stt/tts), provider and outcome."),
    "agentgate_speech_cost_usd_total": ("counter", "Estimated speech cost in USD."),
    "agentgate_surveys_total": ("counter", "Survey submissions by tenant."),
    "agentgate_survey_csat_mean": ("gauge", "Running mean CSAT (1-5) per tenant from submitted surveys."),
    "agentgate_eval_score": ("gauge", "Most recent eval-harness aggregate score by metric."),
    "agentgate_event_consumer_processed_total": ("counter", "Events folded by the event workflow consumer, by tenant and event type (ADR 0019)."),
    "agentgate_event_consumer_duplicates_total": ("counter", "At-least-once redeliveries absorbed by the event workflow consumer's event-id idempotency, by tenant and event type (ADR 0019)."),
    "agentgate_event_consumer_lag": ("gauge", "Event workflow consumer lag (records behind the partition head) by topic and partition (ADR 0019)."),
    "agentgate_event_consumer_dlq_total": ("counter", "Events dead-lettered after bounded outbox retries, by tenant, event type and source (ADR 0019)."),
    "agentgate_transcript_emails_total": ("counter", "Transcript email outcomes by tenant and status (sent, failed, blocked) (ADR 0020)."),
}
METRIC_NAMES = frozenset(METRIC_SPECS)

HISTOGRAM_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


def _label_key(labels: dict) -> tuple:
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _label_text(key: tuple) -> str:
    if not key:
        return ""
    inner = ",".join(f'{k}="{v}"' for k, v in key)
    return "{" + inner + "}"


class MetricsRegistry:
    """Thread-safe counters/gauges/histograms with a Prometheus text
    renderer. Label sets are small and bounded by construction
    (tenant/route/model vocabularies), which is what keeps a
    hand-rolled registry safe here."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counters: dict[str, dict[tuple, float]] = {}
        self._gauges: dict[str, dict[tuple, float]] = {}
        self._histograms: dict[str, dict[tuple, dict]] = {}

    def inc(self, name: str, labels: dict | None = None, amount: float = 1.0) -> None:
        with self._lock:
            series = self._counters.setdefault(name, {})
            key = _label_key(labels or {})
            series[key] = series.get(key, 0.0) + amount

    def set_gauge(self, name: str, labels: dict | None, value: float) -> None:
        with self._lock:
            self._gauges.setdefault(name, {})[_label_key(labels or {})] = float(value)

    def observe(self, name: str, labels: dict | None, value: float) -> None:
        with self._lock:
            series = self._histograms.setdefault(name, {})
            key = _label_key(labels or {})
            hist = series.setdefault(
                key, {"buckets": [0] * (len(HISTOGRAM_BUCKETS) + 1), "sum": 0.0, "count": 0}
            )
            for i, bound in enumerate(HISTOGRAM_BUCKETS):
                if value <= bound:
                    hist["buckets"][i] += 1
            hist["buckets"][-1] += 1  # +Inf
            hist["sum"] += value
            hist["count"] += 1

    def counter_value(self, name: str, labels: dict | None = None) -> float:
        with self._lock:
            return self._counters.get(name, {}).get(_label_key(labels or {}), 0.0)

    def gauge_value(self, name: str, labels: dict | None = None) -> float | None:
        with self._lock:
            return self._gauges.get(name, {}).get(_label_key(labels or {}))

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            for name, (kind, help_text) in METRIC_SPECS.items():
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} {kind}")
                if kind == "counter":
                    for key, value in sorted(self._counters.get(name, {}).items()):
                        lines.append(f"{name}{_label_text(key)} {value:g}")
                elif kind == "gauge":
                    for key, value in sorted(self._gauges.get(name, {}).items()):
                        lines.append(f"{name}{_label_text(key)} {value:g}")
                elif kind == "histogram":
                    for key, hist in sorted(self._histograms.get(name, {}).items()):
                        for bound, count in zip((*HISTOGRAM_BUCKETS, "+Inf"), hist["buckets"]):
                            bucket_labels = tuple(sorted((*key, ("le", str(bound)))))
                            lines.append(f"{name}_bucket{_label_text(bucket_labels)} {count}")
                        lines.append(f"{name}_sum{_label_text(key)} {hist['sum']:g}")
                        lines.append(f"{name}_count{_label_text(key)} {hist['count']}")
        return "\n".join(lines) + "\n"


# The process-wide registry: the gateway, services and API all record
# into it, and /metrics renders it.
REGISTRY = MetricsRegistry()


def record_gateway_entry(registry: MetricsRegistry, entry) -> None:
    """Translate one ledger entry (the gateway records every attempt
    in the ledger) into metrics. Duck-typed on the entry's fields so
    this module never imports the gateway."""
    labels = {"tenant": entry.tenant, "provider": entry.provider, "model": entry.model}
    registry.inc("agentgate_gateway_requests_total", {**labels, "status": "ok" if entry.ok else "error"})
    if entry.ok:
        registry.observe("agentgate_gateway_request_latency_seconds", labels, entry.latency_ms / 1000.0)
        if entry.tokens_in:
            registry.inc("agentgate_gateway_tokens_total", {**labels, "direction": "in"}, entry.tokens_in)
        if entry.tokens_out:
            registry.inc("agentgate_gateway_tokens_total", {**labels, "direction": "out"}, entry.tokens_out)
        if entry.cost_usd:
            registry.inc("agentgate_gateway_cost_usd_total", labels, entry.cost_usd)
    else:
        registry.inc("agentgate_provider_failures_total", {"provider": entry.provider, "model": entry.model})


def record_eval_scores(registry: MetricsRegistry, scores: dict) -> None:
    """Publish eval aggregates as gauges — the series the
    faithfulness-regression alert watches."""
    for metric, value in scores.items():
        registry.set_gauge("agentgate_eval_score", {"metric": metric}, float(value))
