"""Per-tenant rate limiting: a token bucket per tenant.

Why a token bucket (and not a fixed window): it allows short bursts up to
`burst` tokens while capping the sustained rate at `rate_per_sec` — the
shape real LLM traffic has (a user pastes a doc, then reads for a while).
Fixed windows either clip legitimate bursts or let 2x-rate spikes through
at window boundaries.

Each bucket refills continuously: tokens = min(burst, tokens + rate * dt).
A request costs 1 token. When the bucket is empty the caller is told how
long to wait for the next token, which becomes the `Retry-After` header.

State is in-memory and per-process by default. With `REDIS_URL` set
(ADR 0021) the gateway hands the limiter a shared store and every
replica spends from one bucket per tenant, refilled atomically on the
Redis clock (see `shared_state.py`). If Redis errors, the call falls
back to this process's own bucket and the error is counted: limits
degrade to per-replica for the outage, they never disappear.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Callable

DEFAULT_RATE_PER_SEC = 10.0
DEFAULT_BURST = 20


@dataclass
class _Bucket:
    tokens: float
    updated_at: float
    allowed: int = 0
    rejected: int = 0


@dataclass
class TokenBucketLimiter:
    default_rate_per_sec: float = DEFAULT_RATE_PER_SEC
    default_burst: int = DEFAULT_BURST
    tenant_limits: dict[str, tuple[float, int]] = field(default_factory=dict)
    time_fn: Callable[[], float] = time.monotonic
    # Shared store (ADR 0021): None = in-process buckets only, the
    # default. `metrics` is the gateway's registry, used only to
    # count shared-store errors.
    shared: object = None
    metrics: object = None
    shared_errors: int = 0
    _buckets: dict[str, _Bucket] = field(default_factory=dict)
    _seen: set = field(default_factory=set)

    @property
    def backend(self) -> str:
        return "redis" if self.shared is not None else "memory"

    def set_limit(self, tenant: str, rate_per_sec: float, burst: int) -> None:
        """Override (or change) one tenant's limits; its bucket resets
        (the shared one too — limits are config every replica shares,
        so a stale bucket sized for the old burst must not linger)."""
        self.tenant_limits[tenant] = (rate_per_sec, burst)
        self._buckets.pop(tenant, None)
        if self.shared is not None:
            try:
                self.shared.reset_bucket(tenant)
            except Exception as exc:
                self._shared_failed(exc)

    def _shared_failed(self, exc: Exception) -> None:
        from .shared_state import record_shared_state_error

        self.shared_errors += 1
        record_shared_state_error(self.metrics, "rate_limiter", exc)

    def limits_for(self, tenant: str) -> tuple[float, int]:
        return self.tenant_limits.get(tenant, (self.default_rate_per_sec, self.default_burst))

    def _bucket_for(self, tenant: str) -> _Bucket:
        bucket = self._buckets.get(tenant)
        if bucket is None:
            _rate, burst = self.limits_for(tenant)
            bucket = _Bucket(tokens=float(burst), updated_at=self.time_fn())
            self._buckets[tenant] = bucket
        return bucket

    def _refill(self, tenant: str, bucket: _Bucket) -> None:
        rate, burst = self.limits_for(tenant)
        now = self.time_fn()
        elapsed = max(0.0, now - bucket.updated_at)
        bucket.tokens = min(float(burst), bucket.tokens + rate * elapsed)
        bucket.updated_at = now

    def allow(self, tenant: str) -> tuple[bool, float]:
        """Try to spend one token for `tenant`.

        Returns (allowed, retry_after_seconds). retry_after is 0 when allowed.
        """
        if self.shared is not None:
            self._seen.add(tenant)
            rate, burst = self.limits_for(tenant)
            try:
                allowed, tokens = self.shared.take_token(tenant, rate, burst)
            except Exception as exc:
                self._shared_failed(exc)  # degrade to this replica's bucket
            else:
                if allowed:
                    return True, 0.0
                return False, self._retry_after(rate, tokens)
        bucket = self._bucket_for(tenant)
        self._refill(tenant, bucket)
        if bucket.tokens >= 1.0:
            bucket.tokens -= 1.0
            bucket.allowed += 1
            return True, 0.0
        bucket.rejected += 1
        rate, _burst = self.limits_for(tenant)
        return False, self._retry_after(rate, bucket.tokens)

    @staticmethod
    def _retry_after(rate: float, tokens: float) -> float:
        if rate <= 0:
            return 60.0
        return max(0.01, (1.0 - tokens) / rate)

    def _shared_snapshot(self) -> list[dict] | None:
        """Fleet-wide rows for the tenants this replica has seen or
        configured. None on a store error (the local view is shown)."""
        names = sorted(self._seen | set(self._buckets))
        rows = []
        try:
            for tenant in names:
                rate, burst = self.limits_for(tenant)
                _ok, tokens = self.shared.take_token(tenant, rate, burst, cost=0)
                allowed, rejected = self.shared.bucket_counts(tenant)
                rows.append(
                    {
                        "tenant": tenant,
                        "tokens_available": round(tokens, 2),
                        "rate_per_sec": rate,
                        "burst": burst,
                        "allowed": allowed,
                        "rejected": rejected,
                    }
                )
        except Exception as exc:
            self._shared_failed(exc)
            return None
        return rows

    def snapshot(self) -> dict:
        base = {
            "defaults": {"rate_per_sec": self.default_rate_per_sec, "burst": self.default_burst},
            "backend": self.backend,
            "shared_state_errors": self.shared_errors,
        }
        if self.shared is not None:
            rows = self._shared_snapshot()
            if rows is not None:
                return {**base, "tenants": rows}
        tenants = []
        for tenant, bucket in self._buckets.items():
            self._refill(tenant, bucket)
            rate, burst = self.limits_for(tenant)
            tenants.append(
                {
                    "tenant": tenant,
                    "tokens_available": round(bucket.tokens, 2),
                    "rate_per_sec": rate,
                    "burst": burst,
                    "allowed": bucket.allowed,
                    "rejected": bucket.rejected,
                }
            )
        return {**base, "tenants": tenants}


def retry_after_header(seconds: float) -> str:
    """Retry-After is whole seconds on the wire."""
    return str(max(1, math.ceil(seconds)))
