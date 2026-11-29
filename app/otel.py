"""OpenTelemetry: the env-gated tracing seam (Chapter 4, ADR 0012).

Two observability planes, two transports, one collector:

- **Metrics** are the app's own dependency-free Prometheus registry
  (`app/metrics.py`), scraped by Grafana Alloy and remote-written to
  Prometheus. No SDK is needed for a text format.
- **Traces** are OpenTelemetry's job. When
  `OTEL_EXPORTER_OTLP_ENDPOINT` is set *and* the OTel SDK (an
  optional extra) is installed, `init_otel` builds a TracerProvider
  with an OTLP exporter and instruments FastAPI, so request spans
  flow to Alloy → Tempo. The app's structured JSON logs already
  carry the request trace id, which is the join key Grafana uses
  between Tempo traces and Loki logs.

Everything here fails soft by design: no endpoint configured, no SDK
installed, exporter unreachable at startup — the app runs exactly as
before and logs one structured line saying which. Observability must
never be a startup dependency; that is the same rule the secrets
overlay and the Langfuse seam follow.
"""
from __future__ import annotations

import os

from .observability import log_event

_configured = False


def otel_enabled() -> bool:
    return _configured


def init_otel(app=None, env: dict | None = None) -> bool:
    """Configure OTLP tracing (+ FastAPI instrumentation) when asked
    and able. Returns True when tracing is live."""
    global _configured
    if _configured:
        return True
    env = os.environ if env is None else env
    endpoint = (env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    if not endpoint:
        return False
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        log_event(
            "otel_not_configured",
            level="warning",
            detail="OTEL_EXPORTER_OTLP_ENDPOINT is set but the OpenTelemetry SDK is not "
            "installed; install the optional extras (pip install -r requirements-optional.txt) "
            "to enable tracing. Metrics and logs are unaffected.",
        )
        return False
    provider = TracerProvider(resource=Resource.create({"service.name": "agentgate"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    if app is not None:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app)
        except ImportError:
            log_event(
                "otel_fastapi_instrumentation_missing",
                level="warning",
                detail="opentelemetry-instrumentation-fastapi is not installed; "
                "tracer provider is set but no request spans will be produced.",
            )
    _configured = True
    log_event("otel_configured", endpoint=endpoint)
    return True
