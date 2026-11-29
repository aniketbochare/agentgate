"""Trace ids and structured (JSON-lines) logging — deliberately lightweight.

Every HTTP request gets a `trace_id` (uuid4, or the caller's `X-Trace-Id`
header when supplied). The id is:

- returned on every response as the `X-Trace-Id` header (middleware in
  `app/main.py`),
- embedded in the response bodies of the gateway / RAG / agent endpoints,
- stamped on every structured log line, so one request can be followed
  across gateway, RAG and agent calls.

Logs are emitted as single-line JSON through the stdlib `logging` module
(logger name "agentgate") — the shape a production system would ship to
Loki/ELK/CloudWatch — and also kept in a small in-memory ring buffer so
tests (and curious readers) can inspect them without a log pipeline.

Production swap: this module is the seam where OpenTelemetry would go —
span creation in the middleware, trace context propagated to provider
calls, logs exported via the OTEL collector. The `trace_id` plumbing here
is exactly what OTEL automates.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from collections import deque

logger = logging.getLogger("agentgate")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)
logger.propagate = False

# Ring buffer of the most recent structured records (tests + debugging).
_recent: deque[dict] = deque(maxlen=500)


def new_trace_id() -> str:
    return uuid.uuid4().hex


def log_event(event: str, **fields) -> dict:
    """Emit one structured log record (JSON line) and keep it in the buffer."""
    record = {"ts": round(time.time(), 3), "event": event, **fields}
    _recent.append(record)
    logger.info(json.dumps(record, default=str))
    return record


def log_gateway_call(
    *,
    trace_id: str,
    tenant: str,
    provider: str,
    model: str,
    tokens_in: int,
    tokens_out: int,
    cost_usd: float,
    latency_ms: float,
    cache_hit: bool,
    breaker_state: str,
    ok: bool = True,
    streamed: bool = False,
) -> dict:
    """The one log line every gateway call produces, success or failure."""
    return log_event(
        "gateway_call",
        trace_id=trace_id,
        tenant=tenant,
        provider=provider,
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        cache_hit=cache_hit,
        breaker_state=breaker_state,
        ok=ok,
        streamed=streamed,
    )


def recent_logs(limit: int = 50) -> list[dict]:
    """Most recent structured records, oldest first (test/debug helper)."""
    return list(_recent)[-limit:]


def clear_logs() -> None:
    _recent.clear()


# ---------------------------------------------------------------------------
# Langfuse tracing (Phase 2, env-gated)
#
# When LANGFUSE_PUBLIC_KEY + LANGFUSE_SECRET_KEY (+ optional LANGFUSE_HOST)
# are set, LangChain/LangGraph runs get a Langfuse callback handler and
# gateway calls get wrapped in Langfuse spans, so a whole conversation —
# prompt, retrieval, model call, cost — is inspectable in one trace.
# When unset, every helper below returns None / a no-op context manager
# and the platform runs exactly as before, with zero errors and zero
# overhead beyond an env lookup. Langfuse was chosen over LangSmith for
# this project because it is open-source, self-hostable and has a usable
# free tier; LangSmith is the more polished hosted option and the
# callback seam below is where it would attach instead (one handler swap
# — LangChain treats both as callbacks).
# ---------------------------------------------------------------------------

import contextlib
import os

_langfuse_client = None
_langfuse_callback = None
_langfuse_resolved = False


def langfuse_enabled() -> bool:
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def get_langfuse_client():
    """The shared Langfuse client, or None when tracing is not configured."""
    global _langfuse_client, _langfuse_resolved
    if not langfuse_enabled():
        return None
    if not _langfuse_resolved:
        _langfuse_resolved = True
        try:
            from langfuse import Langfuse

            _langfuse_client = Langfuse()
        except Exception:
            _langfuse_client = None
    return _langfuse_client


def get_langfuse_callback():
    """A LangChain callback handler for Langfuse, or None when unset.

    Attach via `config={"callbacks": [handler]}` on any LangChain /
    LangGraph invoke — chains and graphs built in this repo do exactly
    that through `langchain_config()` below.
    """
    global _langfuse_callback
    if not langfuse_enabled():
        return None
    if _langfuse_callback is None:
        try:
            from langfuse.langchain import CallbackHandler

            _langfuse_callback = CallbackHandler()
        except Exception:
            return None
    return _langfuse_callback


def langchain_config(trace_id: str | None = None, tenant: str | None = None) -> dict:
    """Invoke-config for LangChain/LangGraph runs: the observability
    callbacks (Langfuse when configured, LangSmith per-tenant tracer
    when configured — both may ride the same run), plus trace_id and
    tenant as metadata. Empty of callbacks when neither is set, which
    is the offline default and changes nothing."""
    config: dict = {}
    callbacks = []
    handler = get_langfuse_callback()
    if handler is not None:
        callbacks.append(handler)
    tracer = get_langsmith_tracer(tenant)
    if tracer is not None:
        callbacks.append(tracer)
    if callbacks:
        config["callbacks"] = callbacks
    metadata = {}
    if trace_id:
        metadata["trace_id"] = trace_id
    if tenant:
        metadata["tenant"] = tenant
    if metadata:
        config["metadata"] = metadata
    return config


@contextlib.contextmanager
def trace_span(name: str, **metadata):
    """Wrap a block in a Langfuse span when tracing is on; a no-op otherwise.

    Used around gateway calls so raw provider traffic shows up in the
    same trace tree as the LangChain runs that triggered it.
    """
    client = get_langfuse_client()
    if client is None:
        yield None
        return
    try:
        with client.start_as_current_observation(name=name, as_type="span", metadata=metadata) as span:
            yield span
    except Exception:
        # Tracing must never break the product path.
        yield None


# ---------------------------------------------------------------------------
# LangSmith (Chapter 5, ADR 0013) — the hosted LLM observatory.
#
# LangSmith is LangChain's own tracing + evaluation platform. It is a
# hosted SaaS (free tier): enabling it sends run data — prompts,
# inputs, outputs — to LangSmith's cloud. That is a deliberate,
# documented trade (SECURITY.md), never a silent default: with no
# LANGSMITH_API_KEY, nothing in this section activates and every run
# behaves exactly as before. The key resolves through the secrets
# seam (env or the OpenBao document) like every other credential.
#
# Division of labour with the rest of the observability story:
# Langfuse is the self-hosted LLM-tracing option behind the same
# callback seam; OTel/LGTM (Chapter 4) sees system metrics/logs/
# traces; LangSmith sees LLM runs and hosts the eval *dataset* —
# while the local harness remains the CI gate. LangSmith is an
# observatory, never a dependency: nothing in CI or the request path
# requires it.
# ---------------------------------------------------------------------------
def langsmith_enabled(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return bool((env.get("LANGSMITH_API_KEY") or "").strip())


def langsmith_project_for(tenant: str | None) -> str:
    """One LangSmith project per tenant — a tenant's runs are never
    mixed into another tenant's observatory view."""
    return f"agentgate-{tenant or 'default'}"


def configure_langsmith(env: dict | None = None) -> bool:
    """Turn on LangChain's LangSmith tracing when a key is present.

    Sets LANGSMITH_TRACING for the process (LangChain's own switch)
    unless the operator already set it explicitly. Returns whether
    LangSmith is active. Called once from app.state after the secrets
    overlay, so a vault-held key activates it exactly like an env one.
    """
    env = os.environ if env is None else env
    if not langsmith_enabled(env):
        return False
    if not (env.get("LANGSMITH_TRACING") or "").strip():
        os.environ["LANGSMITH_TRACING"] = "true"
    log_event("langsmith_configured", project_pattern="agentgate-<tenant>")
    return True


# Injectable tracer factory: tests substitute a stub so no SDK client
# (and no network) is involved; production builds the real tracer.
_langsmith_tracer_factory = None


def get_langsmith_tracer(tenant: str | None = None):
    """A LangChainTracer bound to the tenant's LangSmith project, or
    None when LangSmith is not configured (or the SDK is absent —
    langsmith is an optional extra, lazily imported)."""
    if not langsmith_enabled():
        return None
    if _langsmith_tracer_factory is not None:
        return _langsmith_tracer_factory(langsmith_project_for(tenant))
    try:
        from langchain_core.tracers import LangChainTracer

        return LangChainTracer(project_name=langsmith_project_for(tenant))
    except Exception:
        return None
