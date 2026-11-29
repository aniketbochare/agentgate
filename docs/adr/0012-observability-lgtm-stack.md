# 0012 — Observability: the Grafana LGTM stack, Alloy as collector

**Status:** Accepted (2026-11-29)

## Context

The platform had observability *ingredients* — structured JSON logs
with trace ids, a Langfuse seam, a cost ledger — but no monitoring
system: nothing scraped, nothing dashboarded, nothing alerted. The
production reference point is the stack the owner operated at
LivePerson and Cerner: **Grafana + Kibana (Elasticsearch) + Slack
alerts**. The question was what its modern, free, open-source
successor looks like in 2026, self-hosted, at $0, without disturbing
the demo's scale-to-zero posture.

Alternatives considered:

- **ELK, rebuilt as-is.** Faithful to history, wrong for this
  platform: Elasticsearch is the heaviest possible way to store
  structured logs whose queries are label-shaped (tenant? route?
  trace id?), and its resource floor breaks the demo's cost shape.
- **Datadog / hosted APM.** Excellent products, disqualified by the
  constraints: not free, not open source, not self-hosted, and a
  per-host bill for a demo.
- **Plain OpenTelemetry Collector (contrib) instead of Alloy.**
  Entirely viable — Alloy *is* an OTel collector distribution. Alloy
  wins on the Grafana-stack integration (native Prometheus
  scraping/remote-write and Loki sources in one config) and on being
  Grafana's current, maintained distribution (the Grafana Agent
  successor). The config surface differs; the signals and protocols
  are identical OTLP/Prometheus/Loki, so this choice is reversible.
- **prometheus_client for /metrics.** The app instead renders the
  Prometheus exposition from a small internal registry
  (`app/metrics.py`). Rationale: the core's dependency-free request
  path is an invariant worth more than the convenience; the format
  is a stable standard; and the registry object is the seam — a
  client-backed registry drops in behind it without touching an
  instrumentation call site. Instrumentation rides the ledger path
  (`Gateway._record` sees every attempt), so metrics and cost
  accounting can never disagree about what happened.

## Decision

Adopt the **Grafana LGTM stack**, profile-gated in compose
(`infra/observability/`):

- **Prometheus** for metrics (remote-written by Alloy; alert rules
  evaluated here), **Loki** for logs (label-indexed — Kibana's role,
  with the full-text trade-off stated in the stack README),
  **Tempo** for traces, **Grafana** as the one UI with three
  provisioned dashboards (Gateway & Cost · Quality · Platform
  Health), **Alertmanager → Slack** for alerting.
- **Grafana Alloy** is the collector: OTLP traces in → Tempo;
  `/metrics` scrape → remote-write → Prometheus; Docker logs →
  Loki.
- **OpenTelemetry** instruments the app for traces (`app/otel.py`,
  env-gated, optional extras, fails soft). The app's own trace ids
  remain the log/trace join key.
- **Alerts are contracts**: rules reference only metrics the app
  emits, and tests enforce it; thresholds mirror the platform's own
  numbers (the eval gate's 0.45 faithfulness floor, the sub-second
  p95 target, a 2× cost-per-request baseline breach).
- **Secrets and exposure follow the platform model**: the Slack
  webhook and Grafana admin password resolve through the secrets
  seam; Prometheus/Alertmanager/Loki/Tempo bind to localhost;
  Grafana requires its admin login; the committed Grafana password
  default is a flagged demo value.

## Consequences

- The observability profile is six more containers — which is
  precisely why it is a profile. Default demo: unchanged, $0,
  scale-to-zero. With the profile: a monitoring system whose
  dashboards and alerts are *code in the repo*, reviewable and
  testable like the rest.
- Eval scores became a watched production metric (gauges fed by the
  harness), which closes a conceptual loop: the CI gate and the
  on-call alert are the same threshold, seen from two sides.
- Honest limits, stated where they live: single-binary
  Loki/Tempo with 7-day retention is a demo shape; the hand-rolled
  exposition is a deliberate dependency choice, not a claim that
  client libraries are bad; and in this repo's sandbox the stack is
  validated statically (YAML/JSON, rule↔metric cross-checks) rather
  than booted — the runbook in `infra/observability/README.md` is
  the verification path on a Docker machine.
