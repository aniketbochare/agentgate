"""Routing, fallback and the cost ledger.

The router holds a per-tenant routing table:

    tenant -> Route(primary=(provider, model), fallback=[(provider, model), ...])

On a provider error it retries the primary once, then walks the fallback
chain. Every attempt — success or failure — is written to the cost ledger so
/gateway/stats can report spend, latency and error rate per tenant/provider.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import Completion, LedgerEntry, Message
from .providers import BaseProvider, ProviderError, build_providers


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
    ):
        self.providers = providers or build_providers()
        self.routes = routes or dict(DEFAULT_ROUTES)
        # If live keys exist, make the default tenant prefer the live model but
        # keep mock as the safety net.
        if "openai" in self.providers:
            self.routes["*"] = Route(primary=("openai", "gpt-4o-mini"), fallback=[("mock", "mock-1")])
        elif "gemini" in self.providers:
            self.routes["*"] = Route(primary=("gemini", "gemini-1.5-flash"), fallback=[("mock", "mock-1")])
        self.ledger: list[LedgerEntry] = []

    def set_route(self, tenant: str, route: Route) -> None:
        self.routes[tenant] = route

    def route_for(self, tenant: str) -> Route:
        return self.routes.get(tenant) or self.routes["*"]

    def chat(self, tenant: str, messages: list[Message]) -> Completion:
        route = self.route_for(tenant)
        chain = [route.primary, *route.fallback]
        last_error: ProviderError | None = None
        for provider_name, model in chain:
            provider = self.providers.get(provider_name)
            if provider is None:
                continue
            # Retry the failing hop once before falling through the chain.
            for _attempt in range(2):
                try:
                    completion = provider.complete(messages, model, tenant)
                except ProviderError as exc:
                    last_error = exc
                    self.ledger.append(
                        LedgerEntry(tenant, provider_name, model, 0, 0, 0.0, 0.0, ok=False, error=str(exc))
                    )
                    continue
                self.ledger.append(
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
                return completion
        raise ProviderError(f"all providers failed for tenant '{tenant}': {last_error}")

    def stats(self) -> dict:
        """Aggregate the ledger per (tenant, provider, model)."""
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
        out = []
        for row in agg.values():
            ok_reqs = row["requests"] - row["errors"]
            row["error_rate"] = round(row["errors"] / row["requests"], 4) if row["requests"] else 0.0
            row["avg_latency_ms"] = round(row["_latency_sum"] / ok_reqs, 2) if ok_reqs else 0.0
            del row["_latency_sum"]
            out.append(row)
        return {"groups": out, "total_requests": len(self.ledger)}
