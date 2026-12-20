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

Budget caps (ADR 0016) are the dollar sibling of the rate limit: a
per-tenant spend ceiling fed by this ledger (see budget.py), enforced
pre-flight inside `chat`/`chat_stream` — after the cache, because a
cache hit costs nothing and is never blocked. Rejection raises
`BudgetExceeded`, which the API layer maps to 402.

Canary rollouts (ADR 0014) sit in front of the chain as well: when a
tenant has a canary config (app.gateway.canary), a deterministic
bucket of its conversations is prepended the canary hop — a promoted
fine-tuned model earning its traffic — and every attempt is labelled
with the arm that actually served it, so the rollout is measurable
against the incumbent it is replacing.

Every call — hit, success, failure, stream — emits one structured log
line via app.observability with the request's trace_id.
"""
from __future__ import annotations

import dataclasses
import hashlib
import os
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator

from ..events import EVENT_CONVERSATION_COMPLETED, build_event_publisher
from ..observability import log_gateway_call, new_trace_id, trace_span
from .breaker import BreakerRegistry
from .budget import BudgetEnforcer, BudgetExceeded, build_budget_enforcer
from .cache import ResponseCache
from .canary import CanaryDecision, CanaryManager
from .limiter import TokenBucketLimiter
from .models import SELF_HOSTED_PRICE_PER_1M, Completion, LedgerEntry, Message, estimate_tokens, price_for, register_price
from .providers import (
    BaseProvider,
    ProviderError,
    build_providers,
    default_fireworks_model,
    default_gemini_model,
    default_groq_model,
    default_nebius_model,
    default_ollama_model,
    default_self_hosted_model,
    default_together_model,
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
        metrics=None,
        canary: CanaryManager | None = None,
        budgets: dict[str, float] | None = None,
        output_screen=None,
    ):
        self.providers = providers or build_providers()
        self.routes = routes or dict(DEFAULT_ROUTES)
        # Canary rollouts (ADR 0014): an empty manager by default, so
        # decide() returns None for every tenant and routing behaves
        # exactly as it did before canaries existed. The serving seam
        # and the API write configs into this manager.
        self.canary = canary if canary is not None else CanaryManager()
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
        # Metrics (Chapter 4): every ledger entry is also a metric
        # sample — see app.metrics. Defaults to the process-wide
        # registry; tests inject their own.
        from ..metrics import REGISTRY as _METRICS_REGISTRY

        self.metrics = metrics if metrics is not None else _METRICS_REGISTRY
        # Per-tenant budget caps (ADR 0016): fed by the ledger in
        # _record, enforced pre-flight in chat/chat_stream. An
        # explicit `budgets` dict wins; otherwise the env var is
        # read (AGENTGATE_TENANT_BUDGETS). No budgets anywhere ->
        # the enforcer is a no-op and behaviour is unchanged.
        self.budget: BudgetEnforcer = (
            BudgetEnforcer(budgets=dict(budgets), metrics=self.metrics)
            if budgets is not None
            else build_budget_enforcer(metrics=self.metrics)
        )
        # Output guardrails (ADR 0022): every completion this gateway
        # returns is screened under the tenant's policy pack — on by
        # default, `standard` for unassigned tenants. app.state injects
        # a screen built on the env-configured registry; the default
        # here is built-in packs only. Imported lazily: the guardrails
        # package imports gateway types.
        if output_screen is None:
            from ..guardrails.output import OutputScreen

            output_screen = OutputScreen(metrics=self.metrics)
        self.output_screen = output_screen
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
            nebius_hop = ("litellm", f"nebius/{default_nebius_model()}")
            together_hop = ("litellm", f"together_ai/{default_together_model()}")
            fireworks_hop = ("litellm", f"fireworks_ai/{default_fireworks_model()}")
            # The open-inference market: the same Llama 3.3 70B-class
            # model on three competing inference clouds, ordered by the
            # price table (Nebius -> Together -> Fireworks). Whichever
            # subset has keys becomes the "open-market" tenant — a
            # like-for-like comparison where the ledger shows which
            # provider served, at what price and latency, and fallback
            # walks the market when one provider fails.
            open_market: list[tuple[str, str]] = []
            if os.environ.get("NEBIUS_API_KEY"):
                open_market.append(nebius_hop)
            if os.environ.get("TOGETHER_API_KEY"):
                open_market.append(together_hop)
            if os.environ.get("FIREWORKS_API_KEY"):
                open_market.append(fireworks_hop)
            if open_market:
                self.routes.setdefault(
                    "open-market",
                    Route(primary=open_market[0], fallback=[*open_market[1:], ("mock", "mock-1")]),
                )
            if os.environ.get("GROQ_API_KEY"):
                # The cost ladder, cheapest first: free open-weight
                # (Groq, free tier) -> cheapest paid open-weight
                # (Nebius, when keyed) -> credit-backed (Gemini) ->
                # premium pay-as-you-go (Claude, then Grok) -> offline
                # mock.
                ladder = [groq_hop]
                if os.environ.get("NEBIUS_API_KEY"):
                    ladder.append(nebius_hop)
                ladder += [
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
        if "selfhosted" in self.providers:
            # Our own weights on our own GPU (ADR 0014): the vLLM
            # server's base model as a first-class route — not through
            # the LiteLLM transport, because vLLM's endpoint is a
            # dedicated provider with its own operational shape (a
            # base URL, an optional key, a modelled price). The
            # estimate is registered for whatever model id config
            # names, since that id is a runtime fact.
            model = default_self_hosted_model()
            register_price("selfhosted", model, *SELF_HOSTED_PRICE_PER_1M)
            self.routes.setdefault(
                "self-hosted",
                Route(primary=("selfhosted", model), fallback=[("mock", "mock-1")]),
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
        try:
            from ..metrics import record_gateway_entry

            record_gateway_entry(self.metrics, entry)
        except Exception:
            pass  # metrics are observability, never the request path
        # Budget accounting (ADR 0016): the enforcer is fed by the
        # ledger itself, so the spend it enforces against is the
        # same spend /gateway/stats reports. Zero-cost entries
        # (errors, cache hits) are no-ops inside record_spend.
        try:
            self.budget.record_spend(entry.tenant, entry.cost_usd)
        except Exception:
            pass  # budget accounting must never break the request path

    # ------------------------------------------------------------------
    # Canary rollouts (ADR 0014)
    # ------------------------------------------------------------------
    @staticmethod
    def _bucket_key_for(tenant: str, messages: list[Message], bucket_key: str | None) -> str:
        """The conversation's bucket key: the caller's, when supplied
        (the chat API's `bucket_key`, a conversation/thread id), else
        a hash of the conversation itself. Deterministic either way —
        the same conversation always lands in the same arm."""
        if bucket_key:
            return bucket_key
        joined = "\n".join(f"{m.role}:{m.content}" for m in messages)
        return hashlib.sha256(f"{tenant}\n{joined}".encode()).hexdigest()

    def _canary_decision(
        self, tenant: str, messages: list[Message], bucket_key: str | None
    ) -> CanaryDecision | None:
        if not self.canary.configs:
            return None
        return self.canary.decide(tenant, self._bucket_key_for(tenant, messages, bucket_key))

    def _record_canary(
        self, decision: CanaryDecision, tenant: str, hop: tuple[str, str], *, ok: bool
    ) -> None:
        """Label one attempt with the arm that actually served it: a
        canary hop that succeeded is a canary serve; anything else —
        including the fallback that rescued a failed canary hop — is
        an incumbent serve. That labelling is what makes the canary
        error-rate alert an honest comparison."""
        arm = "canary" if hop == decision.hop else "incumbent"
        try:
            self.metrics.inc(
                "agentgate_canary_requests_total",
                {
                    "tenant": tenant,
                    "model": decision.model_id,
                    "arm": arm,
                    "outcome": "ok" if ok else "error",
                },
            )
        except Exception:
            pass  # metrics are observability, never the request path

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
        bucket_key: str | None = None,
    ) -> Completion:
        trace_id = trace_id or new_trace_id()
        decision = self._canary_decision(tenant, messages, bucket_key)
        # A canary-bucketed conversation must actually reach the
        # canary model. The response cache is keyed to the route's
        # primary (the incumbent), so a cache read would hand the
        # canary arm an incumbent answer, and a cache write would
        # store a canary answer under the incumbent's key — both
        # poison the comparison the rollout exists to make. Canary
        # traffic therefore bypasses the cache in both directions.
        canary_arm = decision is not None and decision.arm == "canary"
        if cache_key is not None and use_cache and not canary_arm:
            hit = self._cache_lookup(cache_key, tenant, trace_id)
            if hit is not None:
                # Hits are screened too (ADR 0022): the cache holds what
                # the provider returned, so a pack change applies on the
                # next request rather than after the TTL.
                hit = self._screen_output(tenant, messages, hit)
                self._emit_completed(tenant, hit, trace_id)
                return hit
        # Budget pre-flight (ADR 0016) sits *after* the cache on
        # purpose: a hit costs $0 and is served even to a tenant
        # whose budget is exhausted — it cannot buy new answers,
        # but answers already paid for stay available. A miss (or a
        # cache bypass) must pass the budget check before any
        # provider is called. Raises BudgetExceeded.
        self._enforce_budget(tenant, messages)
        with trace_span("gateway.chat", tenant=tenant, trace_id=trace_id):
            completion = self._route_and_call(tenant, messages, trace_id, decision=decision)
        if cache_key is not None and not canary_arm:
            # Only successes reach this line — errors raise out of
            # _route_and_call — so the cache can never store a failure.
            self.cache.put(cache_key, completion, tenant=tenant)
        # Screen after ledgering and caching: the tokens were spent, so
        # a blocked answer is still ledgered at actuals (ADR 0022).
        completion = self._screen_output(tenant, messages, completion)
        self._emit_completed(tenant, completion, trace_id)
        return completion

    def _screen_output(self, tenant: str, messages: list[Message], completion: Completion) -> Completion:
        """Output guardrails (ADR 0022). Returns `completion` untouched
        when no rule fires, else a copy with redacted/refused text and
        the fired rule ids."""
        if self.output_screen is None:
            return completion
        verdict = self.output_screen.screen(tenant, completion.text, messages)
        if not verdict.rules:
            return completion
        return dataclasses.replace(
            completion,
            text=verdict.text,
            guardrail_output_rules=tuple(verdict.rules),
            guardrail_output_blocked=verdict.blocked,
        )

    def _enforce_budget(self, tenant: str, messages: list[Message]) -> None:
        """The budget pre-flight (ADR 0016): refuse before spending.

        The projection is an estimate and says so: input tokens
        priced both ways at the route's primary hop (output length
        is the unknown; input-priced-both-ways is the cheap,
        deterministic stand-in). The ledger remains the record of
        actuals — a call that starts under the cap completes and
        is ledgered at its real cost even if it lands over; the
        next call is the one refused."""
        if not self.budget.budgets:
            return
        provider_name, model = self.route_for(tenant).primary
        est_in = sum(estimate_tokens(m.content) for m in messages)
        self.budget.check(tenant, price_for(provider_name, model, est_in, est_in))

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

    def _route_and_call(
        self,
        tenant: str,
        messages: list[Message],
        trace_id: str,
        decision: CanaryDecision | None = None,
    ) -> Completion:
        route = self.route_for(tenant)
        chain = [route.primary, *route.fallback]
        if (
            decision is not None
            and decision.arm == "canary"
            and decision.hop[0] in self.providers
            and decision.hop not in chain
        ):
            # The canary hop goes first; the tenant's whole incumbent
            # chain stays behind it as fallback, so a canary outage
            # degrades to the incumbent instead of to silence.
            chain = [decision.hop, *chain]
        last_error: ProviderError | None = None
        for hop_index, (provider_name, model) in enumerate(chain):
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
                    if decision is not None:
                        self._record_canary(decision, tenant, (provider_name, model), ok=False)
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
                if decision is not None:
                    self._record_canary(decision, tenant, (provider_name, model), ok=True)
                if hop_index > 0:
                    self.metrics.inc(
                        "agentgate_gateway_fallbacks_total",
                        {"tenant": tenant, "provider": provider_name, "model": model},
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
        bucket_key: str | None = None,
    ) -> Iterator[dict]:
        """Yield {"type": "token", "text": ...} events, then one terminal
        {"type": "done", ...usage...} or {"type": "error", ...} event.

        Fallback works only until the first token is sent — after that the
        client already has partial output, so a mid-stream failure ends
        the stream with an error event instead of silently switching
        providers. That constraint is the honest physics of streaming and
        worth saying out loud in an interview.

        Usage accounting: the ledger entry is written once, at stream
        completion, from the Completion the provider returns as its
        generator's return value — for native streamers that carries
        the provider's own usage (OpenAI's final usage chunk,
        Anthropic's message_delta), for chunked completions the
        finished call's usage. A stream is never cached.
        """
        trace_id = trace_id or new_trace_id()
        # Budget pre-flight (ADR 0016): streams are never cached, so
        # there is no free path to consult first — the check runs
        # before the first hop, on the same estimate as chat(), and
        # a refusal is a terminal error event (the stream's existing
        # way of saying "nothing was served"), never a partial answer.
        try:
            self._enforce_budget(tenant, messages)
        except BudgetExceeded as exc:
            yield {
                "type": "error",
                "error": "budget_exceeded",
                "detail": str(exc),
                "trace_id": trace_id,
            }
            return
        decision = self._canary_decision(tenant, messages, bucket_key)
        route = self.route_for(tenant)
        chain = [route.primary, *route.fallback]
        if (
            decision is not None
            and decision.arm == "canary"
            and decision.hop[0] in self.providers
            and decision.hop not in chain
        ):
            chain = [decision.hop, *chain]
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
            # Output guardrails (ADR 0022): tokens pass through a
            # holdback-window screen, so the client only ever receives
            # screened text. A block stops reading the provider.
            oscreen = self.output_screen.stream(tenant, messages) if self.output_screen is not None else None
            blocked_rule: str | None = None
            try:
                while True:
                    try:
                        chunk = next(gen)
                    except StopIteration as stop:
                        completion = stop.value
                        break
                    chunks_sent += 1
                    if oscreen is None:
                        yield {"type": "token", "text": chunk}
                        continue
                    step = oscreen.feed(chunk)
                    if step.blocking_rule is not None:
                        blocked_rule = step.blocking_rule
                        gen.close()
                        break
                    if step.text:
                        yield {"type": "token", "text": step.text}
            except ProviderError as exc:
                last_error = exc
                breaker.record_failure()
                self._record(
                    LedgerEntry(tenant, provider_name, model, 0, 0, 0.0, 0.0, ok=False, error=str(exc))
                )
                if decision is not None:
                    self._record_canary(decision, tenant, (provider_name, model), ok=False)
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
                # returned), or a stream the output screen stopped early:
                # account with estimates rather than crashing. A stopped
                # stream is priced on what the provider had produced —
                # an estimate, labelled as one by the ledger's own rule.
                prompt_text = "\n".join(m.content for m in messages)
                produced = oscreen.raw if oscreen is not None else ""
                tokens_in = estimate_tokens(prompt_text)
                tokens_out = estimate_tokens(produced) if produced else 0
                completion = Completion(
                    text=produced,
                    provider=provider_name,
                    model=model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=price_for(provider_name, model, tokens_in, tokens_out) if produced else 0.0,
                    latency_ms=0.0,
                )
            if oscreen is not None and blocked_rule is None:
                step = oscreen.finish()
                if step.blocking_rule is not None:
                    blocked_rule = step.blocking_rule
                elif step.text:
                    yield {"type": "token", "text": step.text}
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
            if decision is not None:
                self._record_canary(decision, tenant, (provider_name, model), ok=True)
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
            if blocked_rule is not None:
                # Terminal, same shape as the budget refusal: whatever
                # was sent before this point was screened and clean.
                yield {
                    "type": "error",
                    "error": "guardrail_output_blocked",
                    "rule": blocked_rule,
                    "detail": "response withheld by output guardrails; the content is not echoed back",
                    "trace_id": trace_id,
                }
                return
            self._emit_completed(tenant, completion, trace_id)
            yield {
                "type": "done",
                "guardrail_output_rules": oscreen.rules if oscreen is not None else [],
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
            "canary": self.canary.all(),
            "budgets": self.budget.snapshot(),
        }
