# Observability stack (Chapter 4)

The modern, free, open-source successor to the monitoring setup this
project's owner ran in production — **Grafana + Kibana +
Slack alerts** — rebuilt on the current Grafana stack:

| Then (production, LivePerson/Cerner era) | Now (this repo) | Why |
|---|---|---|
| Grafana dashboards over metrics | **Grafana** with provisioned dashboards (this directory) | Same surface, but dashboards are code: committed JSON + provisioning, reviewed like everything else |
| Kibana / Elasticsearch for logs | **Loki** | Loki indexes labels, not full text — dramatically cheaper to run, and the right shape for structured JSON logs with a handful of high-value labels (tenant, container, level). The honest trade: ad-hoc full-text search is weaker than Elasticsearch; for this platform's log volume and query shapes (tenant? route? trace id?) that trade wins. Full-text stays one datasource swap away |
| (traces: not part of that stack) | **Tempo** | The gap in the old stack, closed: OTel traces join logs by `trace_id` in both directions |
| Metrics in a TSDB | **Prometheus** | Alert rules are Prometheus rules, evaluated where the metrics live |
| Slack alert notifications | **Alertmanager → Slack** | Same destination, declarative routing; the webhook URL is a secret (secrets seam), never a committed value |
| (collection: agents + Beats) | **Grafana Alloy** | Grafana's current OpenTelemetry collector distribution (the Grafana Agent successor): one collector for traces (OTLP in), metrics (scrape + remote-write) and logs (Docker → Loki) |

Everything is free and open source, self-hosted, and **profile-gated**:
the default demo never starts any of it, so the scale-to-zero cost
story is untouched.

## Run it

```bash
# Optional: real Slack alerts (otherwise a placeholder that delivers nowhere)
export SLACK_ALERT_WEBHOOK_URL="https://hooks.slack.com/services/..."   # or via OpenBao
export GRAFANA_ADMIN_PASSWORD="<something better than the demo default>"

docker compose --profile observability up -d
OTEL_EXPORTER_OTLP_ENDPOINT=http://alloy:4318 docker compose up -d agentgate  # traces on
```

- Grafana: http://localhost:3000 — three provisioned dashboards under
  the **AgentGate** folder (Gateway & Cost · Quality · Platform
  Health, the last with a Loki log panel filtered by tenant).
- Prometheus (:9090), Alertmanager (:9093), Loki (:3100), Tempo
  (:3200) bind to **localhost only**.

## What's wired

- **Metrics**: the app renders its own dependency-free Prometheus
  exposition at `GET /metrics` (`app/metrics.py`) — gateway
  requests/latency/tokens/cost by tenant/route/model, fallbacks,
  provider failures, RAG + vector-search latency, agent runs, speech,
  surveys, and the eval scores as gauges. Alloy scrapes it and
  remote-writes to Prometheus.
- **Traces**: with `OTEL_EXPORTER_OTLP_ENDPOINT` set and the OTel
  extras installed, FastAPI spans flow app → Alloy → Tempo
  (`app/otel.py`). Without them, nothing breaks and one log line
  says why.
- **Logs**: the app's structured JSON logs (trace id on every line)
  ship from Docker via Alloy to Loki; Grafana's Loki datasource has
  a derived `trace_id` field linking to Tempo, and Tempo links back.
- **Alerts** (`prometheus/alerts.yml`): eval faithfulness regression
  below the gate floor, gateway error rate > 5%, p95 latency > 1s,
  provider failure-rate spike, cost-per-request doubling vs the
  rolling baseline, plus a CSAT-drop warning. Rules reference only
  metrics the app emits — `tests/test_metrics_stack.py` proves it.

## Validate the configs (no Docker needed for the first two)

```bash
python -m pytest -q tests/test_metrics_stack.py   # rules/dashboards/compose vs emitted metrics
promtool check rules infra/observability/prometheus/alerts.yml        # if promtool is installed
promtool check config infra/observability/prometheus/prometheus.yml
amtool check-config infra/observability/alertmanager/alertmanager.yml # if amtool is installed
docker compose --profile observability config     # full compose render
```

## Honest limits

- Single-binary Loki/Tempo with filesystem storage and 7-day
  retention: a demo shape. The production shapes (object storage,
  Mimir for metrics at scale, HA) are config changes on the same
  contracts, not redesigns.
- The app's metrics registry is hand-rolled text exposition (see
  ADR 0012 for why); label cardinality is bounded by the
  tenant/route/model vocabularies by construction.
- Alertmanager expands `${SLACK_ALERT_WEBHOOK_URL}` from its
  environment at load; if the variable is unset the placeholder
  default in compose delivers nowhere and says so in its log.
