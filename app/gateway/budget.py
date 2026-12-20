"""Per-tenant budget caps: the spending limit beside the speed limit
(ADR 0016, closing design-doc gap G-1).

The rate limiter (`limiter.py`) throttles how *fast* a tenant may
spend; until this module, nothing limited how *much*. A malfunctioning
integration or an abusive tenant pointed at the premium rungs of the
cost ladder could spend without bound — every dollar ledgered and
visible in `/gateway/stats`, but nothing stopped it automatically.
A ledger a CFO can read is the reporting half of cost governance;
this is the control half.

Model:

- Budgets are configured per tenant in USD:
  `AGENTGATE_TENANT_BUDGETS=acme=25.00,globex=10.50` — resolved
  through the environment after the secrets overlay, exactly like
  the tenant keys (ADR 0015), so the OpenBao document can hold them.
  A tenant with no configured budget is uncapped; with no budgets
  configured at all, behaviour is byte-for-byte what it was before
  this module existed (the same opt-in philosophy as ADR 0015).
- The enforcer is *fed by the ledger*: the gateway reports every
  ledgered entry's cost to it (`record_spend`), so the number it
  enforces against is the same number `/gateway/stats` reports —
  one accounting, two readers. Spend is process-local by default,
  like the ledger itself. With `REDIS_URL` set (ADR 0021) every
  replica adds its spend to one shared counter and checks against
  the fleet-wide total, so N replicas cannot each spend a full cap;
  the 80%/100% events then fire once for the fleet, not once per
  replica. A Redis error falls back to this process's own view
  (counted, logged) — see `shared_state.py`.
- Enforcement is a **pre-flight check** in the gateway, before any
  provider is called: if the tenant's recorded spend plus a rough
  estimate of this call (input tokens priced both ways at the
  route's primary hop — an estimate, labelled as one) reaches the
  cap, the call is rejected with `BudgetExceeded`. A call that
  *starts* under the cap always completes and is ledgered at
  actuals, even when it lands over: there is no mid-flight kill,
  because a half-answered customer conversation is worse than a
  few cents of overshoot. The *next* call is the one refused.
- **Cache hits are free and are never blocked**: they cost $0 by
  construction (the provider is never called), so the gateway
  consults the cache before the budget. An exhausted tenant can
  still be served answers already paid for; it just cannot buy
  new ones.
- Crossing **80%** of a cap (the warning threshold) and crossing
  the cap itself each emit exactly one structured log event and
  one metric increment, so alerting can page a human *before* the
  refusals start. Every rejection is logged and counted too.

What this module deliberately does not do: downgrade-routing.
Silently serving a capped tenant a cheaper model changes the
product the tenant is getting without anyone deciding that; the
ADR records it as the considered-and-rejected alternative, and
the rejection here is loud (a distinct 402 at the API) precisely
so a human makes that call.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from ..observability import log_event

BUDGETS_ENV = "AGENTGATE_TENANT_BUDGETS"
WARNING_FRACTION = 0.8


class BudgetExceeded(Exception):
    """A tenant's configured budget is exhausted; the call was
    refused before any provider was called. Carries the numbers so
    the API layer can answer with them (the caller is the tenant's
    own operator — spend figures are their data, not a secret)."""

    def __init__(self, tenant: str, spent_usd: float, budget_usd: float):
        super().__init__(
            f"tenant '{tenant}' has spent ${spent_usd:.4f} of its ${budget_usd:.4f} budget"
        )
        self.tenant = tenant
        self.spent_usd = spent_usd
        self.budget_usd = budget_usd


def parse_tenant_budgets(raw: str | None) -> dict[str, float]:
    """`acme=25.00,globex=10.5` -> {tenant: cap_usd}. Malformed
    pairs and non-positive amounts are skipped rather than raising:
    a typo must not take the API down, and a skipped pair fails
    visibly (the tenant is simply uncapped, and the startup log
    lists which tenants *do* have budgets — the same posture as
    `parse_tenant_keys` in app.tenancy)."""
    out: dict[str, float] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        tenant, _, amount = pair.partition("=")
        tenant = tenant.strip()
        try:
            cap = float(amount.strip())
        except ValueError:
            continue
        if tenant and cap > 0:
            out[tenant] = cap
    return out


def tenant_budgets(env: dict | None = None) -> dict[str, float]:
    env = os.environ if env is None else env
    return parse_tenant_budgets(env.get(BUDGETS_ENV))


@dataclass
class BudgetStatus:
    tenant: str
    budget_usd: float
    spent_usd: float = 0.0
    warned: bool = False
    capped: bool = False

    @property
    def fraction(self) -> float:
        return self.spent_usd / self.budget_usd if self.budget_usd else 0.0

    def as_dict(self) -> dict:
        return {
            "tenant": self.tenant,
            "budget_usd": round(self.budget_usd, 6),
            "spent_usd": round(self.spent_usd, 6),
            "remaining_usd": round(max(0.0, self.budget_usd - self.spent_usd), 6),
            "fraction_used": round(self.fraction, 4),
            "state": "exceeded" if self.capped else ("warning" if self.warned else "ok"),
        }


@dataclass
class BudgetEnforcer:
    """Spend accounting + the pre-flight decision, fed by the ledger.

    `metrics` is the gateway's registry (duck-typed: inc/set_gauge),
    or None — metrics are observability, never the request path, so
    every emission is failure-isolated exactly like the gateway's.
    """

    budgets: dict[str, float] = field(default_factory=dict)
    metrics: object = None
    warning_fraction: float = WARNING_FRACTION
    # Shared store (ADR 0021): None = process-local spend (default).
    shared: object = None
    shared_errors: int = 0
    _status: dict[str, BudgetStatus] = field(default_factory=dict)

    @property
    def backend(self) -> str:
        return "redis" if self.shared is not None else "memory"

    def _shared_failed(self, exc: Exception) -> None:
        from .shared_state import record_shared_state_error

        self.shared_errors += 1
        record_shared_state_error(self.metrics, "budget", exc)

    def _crossed(self, tenant: str, flag: str) -> bool:
        """Has this crossing already been announced? Locally: the
        status flag. Shared: SET NX, so exactly one replica wins."""
        if self.shared is None:
            return True
        try:
            return self.shared.mark_once(tenant, flag)
        except Exception as exc:
            self._shared_failed(exc)
            return True  # announce locally rather than stay silent

    # ------------------------------------------------------------------
    # Accounting (called by the gateway for every ledgered entry)
    # ------------------------------------------------------------------
    def record_spend(self, tenant: str, cost_usd: float) -> None:
        cap = self.budgets.get(tenant)
        if cap is None or cost_usd <= 0:
            return
        status = self._status.setdefault(tenant, BudgetStatus(tenant=tenant, budget_usd=cap))
        shared_total = None
        if self.shared is not None:
            try:
                shared_total = self.shared.add_spend(tenant, cost_usd)
            except Exception as exc:
                self._shared_failed(exc)
        if shared_total is not None:
            # The fleet-wide total is the truth; the local mirror
            # tracks it so a later outage starts from the last known
            # shared figure rather than from this replica's share.
            status.spent_usd = round(shared_total, 8)
        else:
            status.spent_usd = round(status.spent_usd + cost_usd, 8)
        fraction = status.fraction
        if not status.warned and fraction >= self.warning_fraction:
            status.warned = True
            if self._crossed(tenant, "warned"):
                self._emit(tenant, "tenant_budget_warning", status)
        if not status.capped and fraction >= 1.0:
            status.capped = True
            if self._crossed(tenant, "capped"):
                self._emit(tenant, "tenant_budget_exceeded", status)
        try:
            if self.metrics is not None:
                self.metrics.set_gauge(
                    "agentgate_tenant_budget_spent_usd", {"tenant": tenant}, status.spent_usd
                )
                self.metrics.set_gauge(
                    "agentgate_tenant_budget_fraction", {"tenant": tenant}, round(fraction, 4)
                )
        except Exception:
            pass  # metrics are observability, never the request path

    def _emit(self, tenant: str, event: str, status: BudgetStatus) -> None:
        log_event(
            event,
            tenant=tenant,
            spent_usd=round(status.spent_usd, 6),
            budget_usd=status.budget_usd,
            fraction_used=round(status.fraction, 4),
        )
        try:
            if self.metrics is not None:
                kind = "warning" if event.endswith("warning") else "exceeded"
                self.metrics.inc("agentgate_tenant_budget_events_total", {"tenant": tenant, "event": kind})
        except Exception:
            pass

    # ------------------------------------------------------------------
    # The pre-flight decision
    # ------------------------------------------------------------------
    def check(self, tenant: str, projected_usd: float = 0.0) -> None:
        """Raise BudgetExceeded when the tenant's recorded spend
        plus this call's estimate reaches its cap. No configured
        budget -> never raises (the demo posture, unchanged)."""
        cap = self.budgets.get(tenant)
        if cap is None:
            return
        spent = self.spent_for(tenant)
        if spent + max(0.0, projected_usd) >= cap:
            log_event(
                "tenant_budget_rejected",
                tenant=tenant,
                spent_usd=round(spent, 6),
                budget_usd=cap,
                projected_usd=round(projected_usd, 6),
            )
            try:
                if self.metrics is not None:
                    self.metrics.inc("agentgate_tenant_budget_rejections_total", {"tenant": tenant})
            except Exception:
                pass
            raise BudgetExceeded(tenant, spent, cap)

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def budget_for(self, tenant: str) -> float | None:
        return self.budgets.get(tenant)

    def _local_spent(self, tenant: str) -> float:
        status = self._status.get(tenant)
        return status.spent_usd if status is not None else 0.0

    def spent_for(self, tenant: str) -> float:
        """Fleet-wide spend when shared (falling back to this
        replica's last known figure on a store error), else local."""
        if self.shared is not None and tenant in self.budgets:
            try:
                return self.shared.get_spend(tenant)
            except Exception as exc:
                self._shared_failed(exc)
        return self._local_spent(tenant)

    def snapshot(self) -> list[dict]:
        """Per-tenant budget state for /gateway/stats — one row per
        *configured* budget (an uncapped tenant has no row; its
        absence is the information)."""
        out = []
        for tenant, cap in sorted(self.budgets.items()):
            status = self._status.get(tenant) or BudgetStatus(tenant=tenant, budget_usd=cap)
            if self.shared is not None:
                # Another replica may have spent or crossed a
                # threshold; report the fleet's state, not ours.
                view = BudgetStatus(tenant=tenant, budget_usd=cap, spent_usd=self.spent_for(tenant))
                try:
                    view.warned = status.warned or self.shared.has_flag(tenant, "warned")
                    view.capped = status.capped or self.shared.has_flag(tenant, "capped")
                except Exception as exc:
                    self._shared_failed(exc)
                    view.warned, view.capped = status.warned, status.capped
                view.warned = view.warned or view.fraction >= self.warning_fraction
                view.capped = view.capped or view.fraction >= 1.0
                status = view
            out.append(status.as_dict())
        return out


def build_budget_enforcer(metrics=None, env: dict | None = None, shared=None) -> BudgetEnforcer:
    """Env-selected enforcer: budgets from AGENTGATE_TENANT_BUDGETS.
    None configured -> an enforcer with no budgets, which is a
    no-op on every path (the pre-chapter behaviour). `shared` is the
    ADR 0021 counter store, or None for process-local spend."""
    return BudgetEnforcer(budgets=tenant_budgets(env), metrics=metrics, shared=shared)
