"""Canary rollouts: a promoted model earns its traffic, it is not
handed all of it (ADR 0014).

A canary config says: for tenant T, `percent` of conversations go to
hop H — in practice the tenant's promoted fine-tuned model — and the
rest stay on the tenant's incumbent route. The split is a *routing*
concern, so it lives in the gateway package, beside the router that
consults it; the fine-tuning serving seam and the API are its writers.

Three properties are the whole design:

- **Deterministic bucketing.** The arm a conversation lands in is
  `sha256(tenant:model:bucket_key) % 100 < percent` — the same hash
  shape the Prompt Library's experiments use (app/prompts/store.py).
  Same key, same arm, every process, every time: no random flakiness
  in tests, no conversation flapping between models mid-incident, and
  a support engineer can reproduce exactly which arm a given
  conversation saw. The bucket key is the caller's conversation id
  when it has one (`bucket_key` on the chat endpoints); otherwise the
  router derives it from a hash of the conversation's messages.
- **Rollback is a config flip.** Setting the percent to 0 (or
  clearing the config) takes effect on the next request — no deploy,
  no restart, no route surgery. The config record is kept at 0% so
  the rollback itself is part of the audit trail.
- **Both arms are measured.** A config's existence is what turns on
  the `agentgate_canary_requests_total` metric for the tenant: every
  attempt is labelled with the arm that *actually served it* (a
  canary hop that fails and falls back is an incumbent serve with a
  canary error beside it), which is what makes the canary-vs-incumbent
  error-rate alert in infra/observability computable.

Percent 100 is the steady state of a completed rollout and is exactly
equivalent to the serving seam's original behaviour (promoted model
as primary, incumbent chain as fallback) — promotion installs a
canary config at the configured percent (default 100) rather than
rewriting the tenant's route, so one mechanism covers the whole
lifecycle: 5% -> watch -> ramp -> 100%, or -> 0% and investigate.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def bucket_for(tenant: str, model_id: str, bucket_key: str) -> int:
    """The conversation's bucket, 0..99. Deterministic across
    processes and runs — the same construction as the Prompt
    Library's experiment bucketing, with the model id in the hash so
    two different canaries over the same conversations bucket
    independently."""
    digest = hashlib.sha256(f"{tenant}:{model_id}:{bucket_key}".encode()).hexdigest()
    return int(digest[:8], 16) % 100


@dataclass
class CanaryConfig:
    tenant: str
    model_id: str
    percent: int
    provider: str = "finetuned"
    updated_by: str = ""
    updated_at: str = ""

    @property
    def hop(self) -> tuple[str, str]:
        return (self.provider, self.model_id)

    def as_dict(self) -> dict:
        return {
            "tenant": self.tenant,
            "model_id": self.model_id,
            "provider": self.provider,
            "percent": self.percent,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
        }


@dataclass
class CanaryDecision:
    """The router's view of one request: the config that applies and
    the arm this conversation bucketed into. `arm == "canary"` means
    the router prepends `config.hop` to the chain; either way, the
    config's existence means attempts get canary metrics."""

    config: CanaryConfig
    bucket: int

    @property
    def arm(self) -> str:
        return "canary" if self.bucket < self.config.percent else "incumbent"

    @property
    def hop(self) -> tuple[str, str]:
        return self.config.hop

    @property
    def model_id(self) -> str:
        return self.config.model_id


@dataclass
class CanaryManager:
    """In-memory canary configs, one per tenant. In-memory is
    deliberate, like the rest of the gateway's routing state: configs
    are re-derived at startup from the registry + env (the serving
    seam), and runtime changes through the API are operator actions
    whose durable record is the registry's promotion history plus the
    structured log the API emits per change."""

    configs: dict[str, CanaryConfig] = field(default_factory=dict)

    def set(
        self,
        tenant: str,
        model_id: str,
        percent: int,
        *,
        provider: str = "finetuned",
        actor: str = "",
    ) -> CanaryConfig:
        if not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100:
            raise ValueError(f"canary percent must be an integer 0..100, got {percent!r}")
        config = CanaryConfig(
            tenant=tenant,
            model_id=model_id,
            percent=percent,
            provider=provider,
            updated_by=actor,
            updated_at=_now(),
        )
        self.configs[tenant] = config
        return config

    def clear(self, tenant: str) -> bool:
        return self.configs.pop(tenant, None) is not None

    def get(self, tenant: str) -> CanaryConfig | None:
        return self.configs.get(tenant)

    def all(self) -> list[dict]:
        return [c.as_dict() for c in sorted(self.configs.values(), key=lambda c: c.tenant)]

    def decide(self, tenant: str, bucket_key: str) -> CanaryDecision | None:
        """None when the tenant has no canary config (the router then
        behaves exactly as it did before canaries existed). A config
        at 0% still returns a decision — arm always "incumbent" — so
        a rolled-back tenant keeps emitting arm-labelled metrics
        until the config is cleared."""
        config = self.configs.get(tenant)
        if config is None:
            return None
        return CanaryDecision(
            config=config, bucket=bucket_for(tenant, config.model_id, bucket_key)
        )
