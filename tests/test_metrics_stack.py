"""Chapter 4: observability — the metrics registry, gateway
instrumentation, the /metrics endpoint, eval gauges, the OTel seam's
graceful degradation, and the committed Grafana-stack artifacts
(alert rules + dashboards) validated against the metrics the app
actually emits.

No Docker in this environment, so the stack itself is validated the
way CI can: YAML/JSON parse, rule names and thresholds present, and
every metric referenced by a rule or a dashboard proven to be a
metric app/metrics.py emits — no dangling alerts, no dead panels.
promtool/amtool validation on a real machine is in
infra/observability/README.md.
"""
import json
import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.gateway import Gateway, Message, MockProvider, ProviderError
from app.gateway.router import Route
from app.main import create_app
from app.metrics import METRIC_NAMES, MetricsRegistry, record_eval_scores

ROOT = Path(__file__).resolve().parent.parent
OBS = ROOT / "infra" / "observability"

REQUIRED_ALERTS = {
    "EvalFaithfulnessRegression",
    "GatewayErrorRateHigh",
    "GatewayP95LatencyBreach",
    "ProviderFailureRateSpike",
    "CostPerConversationSpike",
}


def _referenced_metrics(text: str) -> set[str]:
    """Metric names referenced in a PromQL/LogQL string, normalized:
    histogram series (_bucket/_sum/_count) map to their base name."""
    found = set()
    for raw in re.findall(r"agentgate_[a-z_]+", text):
        for suffix in ("_bucket", "_sum", "_count"):
            if raw.endswith(suffix):
                raw = raw[: -len(suffix)]
                break
        found.add(raw)
    return found


# ---------------------------------------------------------------------------
# Registry + gateway instrumentation
# ---------------------------------------------------------------------------
def test_registry_render_is_prometheus_shaped():
    registry = MetricsRegistry()
    registry.inc("agentgate_gateway_requests_total", {"tenant": "acme", "provider": "mock", "model": "mock-1", "status": "ok"})
    registry.observe("agentgate_gateway_request_latency_seconds", {"tenant": "acme", "provider": "mock", "model": "mock-1"}, 0.2)
    registry.set_gauge("agentgate_eval_score", {"metric": "faithfulness"}, 0.94)
    text = registry.render()
    assert "# TYPE agentgate_gateway_requests_total counter" in text
    assert 'agentgate_gateway_requests_total{model="mock-1",provider="mock",status="ok",tenant="acme"} 1' in text
    assert 'agentgate_gateway_request_latency_seconds_bucket{le="0.25",model="mock-1",provider="mock",tenant="acme"} 1' in text
    assert 'agentgate_eval_score{metric="faithfulness"} 0.94' in text


def test_gateway_records_metrics_from_the_ledger_path():
    registry = MetricsRegistry()
    gateway = Gateway(providers={"mock": MockProvider()}, metrics=registry)
    gateway.chat("acme", [Message(role="user", content="hello")])
    labels = {"tenant": "acme", "provider": "mock", "model": "mock-1", "status": "ok"}
    assert registry.counter_value("agentgate_gateway_requests_total", labels) == 1
    assert registry.counter_value(
        "agentgate_gateway_tokens_total", {"tenant": "acme", "provider": "mock", "model": "mock-1", "direction": "out"}
    ) > 0


def test_gateway_fallback_and_failure_metrics():
    class DownProvider(MockProvider):
        name = "down"

        def complete(self, messages, model, tenant):
            raise ProviderError("down is down")

    registry = MetricsRegistry()
    gateway = Gateway(
        providers={"down": DownProvider(), "mock": MockProvider()},
        routes={"*": Route(primary=("down", "d1"), fallback=[("mock", "mock-1")])},
        metrics=registry,
    )
    gateway.chat("acme", [Message(role="user", content="hi")])
    assert registry.counter_value("agentgate_provider_failures_total", {"provider": "down", "model": "d1"}) >= 1
    assert registry.counter_value(
        "agentgate_gateway_fallbacks_total", {"tenant": "acme", "provider": "mock", "model": "mock-1"}
    ) == 1


def test_metrics_endpoint_serves_the_registry(monkeypatch):
    monkeypatch.delenv("AGENTGATE_API_KEY", raising=False)
    client = TestClient(create_app())
    client.post("/gateway/chat", json={"tenant": "metrics-tenant", "user_message": "hello"})
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "agentgate_gateway_requests_total" in resp.text
    assert 'tenant="metrics-tenant"' in resp.text
    # Eval gauges are seeded from the harness's last run at startup.
    assert "agentgate_eval_score" in resp.text


def test_record_eval_scores_sets_gauges():
    registry = MetricsRegistry()
    record_eval_scores(registry, {"faithfulness": 0.94, "judge": 0.87})
    assert registry.gauge_value("agentgate_eval_score", {"metric": "faithfulness"}) == 0.94


def test_otel_seam_degrades_gracefully():
    from app import otel

    assert otel.init_otel(env={}) is False  # no endpoint -> off, silently
    # With an endpoint set the seam either configures (SDK present in
    # this venv) or reports False — it never raises.
    result = otel.init_otel(env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318"})
    assert result in (True, False)
    otel._configured = False  # reset the process flag for other tests


# ---------------------------------------------------------------------------
# Alert rules: present, thresholded, and referencing real metrics
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def alert_groups():
    return yaml.safe_load((OBS / "prometheus" / "alerts.yml").read_text())["groups"]


def test_alert_rules_cover_the_required_five(alert_groups):
    names = {rule["alert"] for group in alert_groups for rule in group["rules"]}
    assert REQUIRED_ALERTS <= names
    for group in alert_groups:
        for rule in group["rules"]:
            assert rule["expr"] and rule["for"] and rule["labels"]["severity"]
            assert rule["annotations"]["summary"]


def test_alert_rules_reference_only_emitted_metrics(alert_groups):
    for group in alert_groups:
        for rule in group["rules"]:
            referenced = _referenced_metrics(rule["expr"])
            assert referenced, f"{rule['alert']} references no agentgate metric"
            assert referenced <= METRIC_NAMES, f"{rule['alert']} dangles: {referenced - METRIC_NAMES}"


def test_alertmanager_routes_to_slack_via_env_secret():
    config = (OBS / "alertmanager" / "alertmanager.yml").read_text()
    assert "${SLACK_ALERT_WEBHOOK_URL}" in config  # injected, never a literal URL
    assert "hooks.slack.com/services/T" not in config  # no real-looking webhook committed
    parsed = yaml.safe_load(config)
    assert parsed["route"]["receiver"] == "slack-default"


# ---------------------------------------------------------------------------
# Dashboards + provisioning + compose
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "filename,required_titles",
    [
        ("gateway-cost.json", ["Requests / sec by route", "Cost rate ($/min) by route", "Latency p50 / p95 / p99 (s)"]),
        ("quality.json", ["Eval scores (latest run)", "Mean CSAT by tenant"]),
        ("platform-health.json", ["Provider failures / sec", "Fallbacks taken / sec", "App logs (filter by tenant / route in the query)"]),
    ],
)
def test_dashboards_parse_and_reference_real_metrics(filename, required_titles):
    dash = json.loads((OBS / "grafana" / "dashboards" / filename).read_text())
    titles = {p["title"] for p in dash["panels"]}
    assert set(required_titles) <= titles
    blob = json.dumps(dash)
    assert _referenced_metrics(blob) <= METRIC_NAMES


def test_grafana_provisioning_is_wired():
    datasources = yaml.safe_load((OBS / "grafana" / "provisioning" / "datasources" / "datasources.yml").read_text())
    uids = {ds["uid"] for ds in datasources["datasources"]}
    assert uids == {"prometheus", "loki", "tempo"}
    providers = yaml.safe_load((OBS / "grafana" / "provisioning" / "dashboards" / "dashboards.yml").read_text())
    assert providers["providers"][0]["options"]["path"] == "/etc/grafana/dashboards"


def test_compose_observability_profile_is_complete_and_localhost_bound():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    for name in ("alloy", "prometheus", "alertmanager", "loki", "tempo", "grafana"):
        assert "observability" in (services[name].get("profiles") or []), name
    # The data-plane services bind to localhost only; Grafana is the
    # one UI surface and it requires its (env-set) admin login.
    for name in ("prometheus", "alertmanager", "loki", "tempo"):
        for port in services[name]["ports"]:
            assert str(port).startswith("127.0.0.1:"), f"{name} exposes {port}"
    grafana_env = services["grafana"]["environment"]
    assert "GRAFANA_ADMIN_PASSWORD" in str(grafana_env)
