"""Routing, fallback, resilience and the cost ledger.

The router holds a per-tenant routing table:

    tenant -> Route(primary=(provider, model), fallback=[(provider, model), ...])

Three resilience mechanisms sit in front of provider selection, in the
order a request meets them:

1. **Response cache** (optional, key supplied by the caller): an exact-match
   hit returns immediately at zero provider cost — the provider, the
   breaker and the ledger's error counters are never touched.
2. **Circuit breaker** per (provider, model): a hop whose breaker is open
   is skipped entirely; the router goes straight to the next fallback.
3. **Retry-once + fallback**: a failing hop is retried once, then the
   chain walks on. Every attempt — success or failure — is written to the
   cost ledger so /gateway/stats can report spend, latency and error rate
   per tenant/provider.

Rate limiting is also owned here (a token bucket per tenant) but enforced
by the API layer before it calls in, since rejection is an HTTP concern
(429 + Retry-After), not a routing one.

Every call — hit, success, failure, stream — emits one structured log
line via app.observability with the request's trace_id.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator

from ..events import EVENT_CONVERSATION_COMPLETED, build_event_publisher
from ..observability import log_gateway_call, new_trace_id, trace_span
from .breaker import BreakerRegistry
from .cache import ResponseCache
from .limiter import TokenBucketLimiter
from .models import Completion, LedgerEntry, Message, estimate_tokens
from .providers import (
    BaseProvider,
    ProviderError,
    build_providers,
    default_gemini_model,
    default_groq_model,
    default_ollama_model,
)
from .sinks import build_ledger_sink


@dataclass
class Route:
    primary: tuple[str, str]
    fallback: list[tuple[str, str]] = field(default_factory=list)


DEFAULT_ROUTES: dict[str, Route] = {
    # Every tenant not listed explicitly lands here: mock-only, always works offline.
    "*": Route(primary=("mock", "mock-1")),
    # Demo tenant whose primary is deliberately broken, to show fallback working.
    "flaky": Route(primary=("mock", "mock-unstable"), fallback=[("mock", "mock-1")]),
}


class Gateway:
    def __init__(
        self,
        providers: dict[str, BaseProvider] | None = None,
        routes: dict[str, Route] | None = None,
        *,
        breaker_threshold: int = 3,
        breaker_cooldown_seconds: float = 30.0,
        tenant_rate_limits: dict[str, tuple[float, int]] | None = None,
        default_rate_per_sec: float = 10.0,
        default_burst: int = 20,
        cache_ttl_seconds: float = 60.0,
        time_fn: Callable[[], float] = time.monotonic,
        ledger_sink=None,
        event_publisher=None,
    ):
        self.providers = providers or build_providers()
        self.routes = routes or dict(DEFAULT_ROUTES)
        self._install_live_routes()
        self.ledger: list[LedgerEntry] = []
        # Phase 3 seams, both env-selected and both inert by default:
        # a ledger sink (JSONL / BigQuery) mirrors every entry somewhere
        # durable, and an event publisher emits conversation.completed
        # per finished turn. Explicit constructor arguments win over env
        # (that is how tests inject fakes).
        self.ledger_sink = ledger_sink if ledger_sink is not None else build_ledger_sink()
        self.ledger_sink_errors = 0
        self.events = event_publisher if event_publisher is not None else build_event_publisher()
        self.breakers = BreakerRegistry(
            failure_threshold=breaker_threshold,
            cooldown_seconds=breaker_cooldown_seconds,
            time_fn=time_fn,
        )
        self.limiter = TokenBucketLimiter(
            default_rate_per_sec=default_rate_per_sec,
            default_burst=default_burst,
            tenant_limits=dict(tenant_rate_limits or {}),
            time_fn=time_fn,
        )
        self.cache = ResponseCache(ttl_seconds=cache_ttl_seconds, time_fn=time_fn)

    def _install_live_routes(self) -> None:
        """Wire the live-provider routes when keys are present.

        The user's stated preference (he holds substantial Gemini credits
        and Gemini Flash is the cheapest real route in the cost table):
        **Gemini first, then Claude, then Grok, then the offline mock.**
        The "*" default route and the example "acme" tenant both follow
        that order with whatever subset of providers is actually live, so
        the chain degrades gracefully as keys are added or removed. The
        named demo tenants pin one provider each, which is how you show
        routing itself in a demo: same question, three tenants, three
        providers, three lines in the cost ledger.
        """
        chain: list[tuple[str, str]] = []
        if "gemini" in self.providers:
            chain.append(("gemini", default_gemini_model()))
        if "anthropic" in self.providers:
            chain.append(("anthropic", "claude-haiku-4-5"))
        if "xai" in self.providers:
            chain.append(("xai", "grok-4"))
        if "openai" in self.providers:
            chain.append(("openai", "gpt-4o-mini"))
        if chain:
            self.routes["*"] = Route(primary=chain[0], fallback=[*chain[1:], ("mock", "mock-1")])
            self.routes.setdefault("acme", Route(primary=chain[0], fallback=[*chain[1:], ("mock", "mock-1")]))
        if "gemini" in self.providers:
            self.routes.setdefault("gemini-live", Route(primary=("gemini", default_gemini_model()), fallback=[("mock", "mock-1")]))
        if "anthropic" in self.providers:
            self.routes.setdefault("claude-live", Route(primary=("anthropic", "claude-haiku-4-5"), fallback=[("mock", "mock-1")]))
        if "xai" in self.providers:
            self.routes.setdefault("grok-live", Route(primary=("xai", "grok-4"), fallback=[("mock", "mock-1")]))
        if "litellm" in self.providers:
            # "Any LLM per tenant": routes whose hops are LiteLLM model
            # strings. The router still owns the policy — order, fallback,
            # breaker, ledger — LiteLLM is only the transport carrying
            # each hop. The mock tail keeps the platform's safety net.
            gemini_str = f"gemini/{default_gemini_model()}"
            groq_hop = ("litellm", f"groq/{default_groq_model()}")
            if os.environ.get("GROQ_API_KEY"):
                # The cost ladder, cheapest first: free open-weight
                # (Groq, free tier) -> credit-backed (Gemini) -> premium
                # pay-as-you-go (Claude, then Grok) -> offline mock.
                ladder = [
                    groq_hop,
                    ("litellm", gemini_str),
                    ("litellm", "anthropic/claude-haiku-4-5"),
                    ("litellm", "xai/grok-4"),
                    ("mock", "mock-1"),
                ]
                self.routes["acme"] = Route(primary=ladder[0], fallback=ladder[1:])
                # The default route gets the free hop in front as well.
                current = self.routes["*"]
                existing = [current.primary, *current.fallback]
                if groq_hop not in existing:
                    self.routes["*"] = Route(primary=groq_hop, fallback=existing)
            else:
                self.routes["acme"] = Route(
                    primary=("litellm", gemini_str),
                    fallback=[("litellm", "anthropic/claude-haiku-4-5"), ("mock", "mock-1")],
                )
            # Open-weight only: every LLM hop is an open-weight model on Groq.
            self.routes.setdefault(
                "open-weight",
                Route(
                    primary=groq_hop,
                    fallback=[("litellm", "groq/openai/gpt-oss-20b"), ("mock", "mock-1")],
                ),
            )
            self.routes.setdefault(
                "globex",
                Route(
                    primary=("litellm", "xai/grok-4"),
                    fallback=[("litellm", gemini_str), ("mock", "mock-1")],
                ),
            )
            self.routes.setdefault(
                "initech",
                Route(
                    primary=("litellm", "anthropic/claude-haiku-4-5"),
                    fallback=[("mock", "mock-1")],
                ),
            )
            if os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("VERTEXAI_PROJECT"):
                # Vertex AI serving of the same Gemini model: the route
                # differs from globex/acme only in the model string's
                # prefix, which is the whole point of the transport —
                # "run it on Vertex" is a config decision, not a code
                # change. Auth is ADC, not an API key (Phase 3).
                self.routes.setdefault(
                    "vertex",
                    Route(
                        primary=("litellm", f"vertex_ai/{default_gemini_model()}"),
                        fallback=[("mock", "mock-1")],
                    ),
                )
            if os.environ.get("OLLAMA_HOST"):
                # The any-model claim extends to a laptop: a tenant
                # whose primary is a local Ollama server. No key, no
                # cloud, no metered cost — the fallback to the mock is
                # what answers when the laptop is asleep (Phase 3).
                self.routes.setdefault(
                    "offline-local",
                    Route(
                        primary=("litellm", f"ollama/{default_ollama_model()}"),
                        fallback=[("mock", "mock-1")],
                    ),
                )

    def set_route(self, tenant: str, route: Route) -> None:
        self.routes[tenant] = route

    def route_for(self, tenant: str) -> Route:
        return self.routes.get(tenant) or self.routes["*"]

    def _record(self, entry: LedgerEntry) -> None:
        """Append to the in-memory ledger (stats roll it up) and mirror
        to the configured sink. A sink failure is counted, never raised:
        cost persistence is observability, not the request path."""
        self.ledger.append(entry)
        if self.ledger_sink is not None:
            try:
                self.ledger_sink.append(entry)
            except Exception:
                self.ledger_sink_errors += 1

    def _emit_completed(self, tenant: str, completion: Completion, trace_id: str) -> None:
        """Emit conversation.completed for a finished turn. Fire-and-
        forget: publisher failures are swallowed for the same reason
        sink failures are — the answer is already computed."""
        try:
            self.events.publish(
                EVENT_CONVERSATION_COMPLETED,
                {
                    "tenant": tenant,
                    "provider": completion.provider,
                    "model": completion.model,
                    "tokens_in": completion.tokens_in,
                    "tokens_out": completion.tokens_out,
                    "cost_usd": completion.cost_usd,
                    "latency_ms": completion.latency_ms,
                    "cached": completion.cached,
                    "trace_id": trace_id,
                },
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Non-streaming chat
    # ------------------------------------------------------------------
    def chat(
        self,
        tenant: str,
        messages: list[Message],
        *,
        cache_key: str | None = None,
        use_cache: bool = True,
        trace_id: str | None = None,
    ) -> Completion:
        trace_id = trace_id or new_trace_id()
        if cache_key is not None and use_cache:
            hit = self._cache_lookup(cache_key, tenant, trace_id)
            if hit is not None:
                self._emit_completed(tenant, hit, trace_id)
                return hit
        with trace_span("gateway.chat", tenant=tenant, trace_id=trace_id):
            completion = self._route_and_call(tenant, messages, trace_id)
        if cache_key is not None:
            # Only successes reach this line — errors raise out of
            # _route_and_call — so the cache can never store a failure.
            self.cache.put(cache_key, completion)
        self._emit_completed(tenant, completion, trace_id)
        return completion

    def _cache_lookup(self, cache_key: str, tenant: str, trace_id: str) -> Completion | None:
        started = time.perf_counter()
        stored = self.cache.get(cache_key)
        if stored is None:
            return None
        # The provider was never called: zero cost, but latency is still
        # measured and the call is still ledgered + logged as a served
        # request (marked cached, so cost rollups stay honest).
        latency_ms = max(0.01, round((time.perf_counter() - started) * 1000, 2))
        completion = Completion(
            text=stored.text,
            provider=stored.provider,
            model=stored.model,
            tokens_in=stored.tokens_in,
            tokens_out=stored.tokens_out,
            cost_usd=0.0,
            latency_ms=latency_ms,
            cached=True,
        )
        self._record(
            LedgerEntry(tenant, stored.provider, stored.model, stored.tokens_in, stored.tokens_out, 0.0, latency_ms, ok=True, cached=True)
        )
        log_gateway_call(
            trace_id=trace_id,
            tenant=tenant,
            provider=stored.provider,
            model=stored.model,
            tokens_in=stored.tokens_in,
            tokens_out=stored.tokens_out,
            cost_usd=0.0,
            latency_ms=latency_ms,
            cache_hit=True,
            breaker_state=self.breakers.state_for(stored.provider, stored.model),
        )
        return completion

    def _route_and_call(self, tenant: str, messages: list[Message], trace_id: str) -> Completion:
        route = self.route_for(tenant)
        chain = [route.primary, *route.fallback]
        last_error: ProviderError | None = None
        for provider_name, model in chain:
            provider = self.providers.get(provider_name)
            if provider is None:
                continue
            breaker = self.breakers.for_key(provider_name, model)
            # Retry the failing hop once before falling through the chain —
            # but never into an open breaker: if allow_request() says no
            # (open, or the half-open probe is taken), skip the hop.
            for _attempt in range(2):
                if not breaker.allow_request():
                    break
                try:
                    completion = provider.complete(messages, model, tenant)
                except ProviderError as exc:
                    last_error = exc
                    breaker.record_failure()
                    self._record(
                        LedgerEntry(tenant, provider_name, model, 0, 0, 0.0, 0.0, ok=False, error=str(exc))
                    )
                    log_gateway_call(
                        trace_id=trace_id,
                        tenant=tenant,
                        provider=provider_name,
                        model=model,
                        tokens_in=0,
                        tokens_out=0,
                        cost_usd=0.0,
                        latency_ms=0.0,
                        cache_hit=False,
                        breaker_state=breaker.state,
                        ok=False,
                    )
                    continue
                breaker.record_success()
                self._record(
                    LedgerEntry(
                        tenant,
                        provider_name,
                        model,
                        completion.tokens_in,
                        completion.tokens_out,
                        completion.cost_usd,
                        completion.latency_ms,
                        ok=True,
                    )
                )
                log_gateway_call(
                    trace_id=trace_id,
                    tenant=tenant,
                    provider=provider_name,
                    model=model,
                    tokens_in=completion.tokens_in,
                    tokens_out=completion.tokens_out,
                    cost_usd=completion.cost_usd,
                    latency_ms=completion.latency_ms,
                    cache_hit=False,
                    breaker_state=breaker.state,
                )
                return completion
        raise ProviderError(f"all providers failed for tenant '{tenant}': {last_error}")

    # ------------------------------------------------------------------
    # Streaming chat (SSE upstream events; never cached)
    # ------------------------------------------------------------------
    def chat_stream(
        self,
        tenant: str,
        messages: list[Message],
        *,
        trace_id: str | None = None,
    ) -> Iterator[dict]:
        """Yield {"type": "token", "text": ...} events, then one terminal
        {"type": "done", ...usage...} or {"type": "error", ...} event.

        Fallback works only until the first token is sent — after that the
        client already has partial output, so a mid-stream failure ends
        the stream with an error event instead of silently switching
        providers. That constraint is the honest physics of streaming and
        worth saying out loud in an interview.
        """
        trace_id = trace_id or new_trace_id()
        route = self.route_for(tenant)
        chain = [route.primary, *route.fallback]
        last_error: ProviderError | None = None
        for provider_name, model in chain:
            provider = self.providers.get(provider_name)
            if provider is None:
                continue
            breaker = self.breakers.for_key(provider_name, model)
            if not breaker.allow_request():
                continue
            gen = provider.stream_complete(messages, model, tenant)
            completion: Completion | None = None
            chunks_sent = 0
            try:
                while True:
                    try:
                        chunk = next(gen)
                    except StopIteration as stop:
                        completion = stop.value
                        break
                    chunks_sent += 1
                    yield {"type": "token", "text": chunk}
            except ProviderError as exc:
                last_error = exc
                breaker.record_failure()
                self._record(
                    LedgerEntry(tenant, provider_name, model, 0, 0, 0.0, 0.0, ok=False, error=str(exc))
                )
                log_gateway_call(
                    trace_id=trace_id,
                    tenant=tenant,
                    provider=provider_name,
                    model=model,
                    tokens_in=0,
                    tokens_out=0,
                    cost_usd=0.0,
                    latency_ms=0.0,
                    cache_hit=False,
                    breaker_state=breaker.state,
                    ok=False,
                    streamed=True,
                )
                if chunks_sent == 0:
                    continue  # nothing sent yet: the next hop can still serve
                yield {
                    "type": "error",
                    "detail": f"stream failed mid-response from {provider_name}/{model}: {exc}",
                    "trace_id": trace_id,
                }
                return
            if completion is None:
                # A provider that breaks the stream contract (no Completion
                # returned): account with estimates rather than crashing.
                prompt_text = "\n".join(m.content for m in messages)
                completion = Completion(
                    text="",
                    provider=provider_name,
                    model=model,
                    tokens_in=estimate_tokens(prompt_text),
                    tokens_out=0,
                    cost_usd=0.0,
                    latency_ms=0.0,
                )
            breaker.record_success()
            self._record(
                LedgerEntry(
                    tenant,
                    provider_name,
                    model,
                    completion.tokens_in,
                    completion.tokens_out,
                    completion.cost_usd,
                    completion.latency_ms,
                    ok=True,
                )
            )
            log_gateway_call(
                trace_id=trace_id,
                tenant=tenant,
                provider=provider_name,
                model=model,
                tokens_in=completion.tokens_in,
                tokens_out=completion.tokens_out,
                cost_usd=completion.cost_usd,
                latency_ms=completion.latency_ms,
                cache_hit=False,
                breaker_state=breaker.state,
                streamed=True,
            )
            self._emit_completed(tenant, completion, trace_id)
            yield {
                "type": "done",
                "provider": completion.provider,
                "model": completion.model,
                "tokens_in": completion.tokens_in,
                "tokens_out": completion.tokens_out,
                "cost_usd": completion.cost_usd,
                "latency_ms": completion.latency_ms,
                "trace_id": trace_id,
            }
            return
        yield {
            "type": "error",
            "detail": f"all providers failed for tenant '{tenant}': {last_error}",
            "trace_id": trace_id,
        }

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------
    def stats(self) -> dict:
        """Ledger rollup plus the live state of breaker / limiter / cache."""
        agg: dict[tuple[str, str, str], dict] = {}
        for e in self.ledger:
            key = (e.tenant, e.provider, e.model)
            row = agg.setdefault(
                key,
                {
                    "tenant": e.tenant,
                    "provider": e.provider,
                    "model": e.model,
                    "requests": 0,
                    "errors": 0,
                    "cache_hits": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "cost_usd": 0.0,
                    "_latency_sum": 0.0,
                },
            )
            row["requests"] += 1
            row["tokens_in"] += e.tokens_in
            row["tokens_out"] += e.tokens_out
            row["cost_usd"] = round(row["cost_usd"] + e.cost_usd, 8)
            row["_latency_sum"] += e.latency_ms
            if not e.ok:
                row["errors"] += 1
            if e.cached:
                row["cache_hits"] += 1
        out = []
        for row in agg.values():
            ok_reqs = row["requests"] - row["errors"]
            row["error_rate"] = round(row["errors"] / row["requests"], 4) if row["requests"] else 0.0
            row["avg_latency_ms"] = round(row["_latency_sum"] / ok_reqs, 2) if ok_reqs else 0.0
            del row["_latency_sum"]
            out.append(row)
        return {
            "groups": out,
            "total_requests": len(self.ledger),
            "ledger_sink": type(self.ledger_sink).__name__ if self.ledger_sink is not None else None,
            "ledger_sink_errors": self.ledger_sink_errors,
            "circuit_breakers": self.breakers.snapshots(),
            "rate_limiter": self.limiter.snapshot(),
            "cache": self.cache.snapshot(),
        }
