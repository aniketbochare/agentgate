"""Per-tenant rate limiting: a token bucket per tenant.

Why a token bucket (and not a fixed window): it allows short bursts up to
`burst` tokens while capping the sustained rate at `rate_per_sec` — the
shape real LLM traffic has (a user pastes a doc, then reads for a while).
Fixed windows either clip legitimate bursts or let 2x-rate spikes through
at window boundaries.

Each bucket refills continuously: tokens = min(burst, tokens + rate * dt).
A request costs 1 token. When the bucket is empty the caller is told how
long to wait for the next token, which becomes the `Retry-After` header.

State is in-memory and per-process — the teaching simplification. In
production this lives in Redis (or the API gateway / service mesh) so
every replica shares one bucket per tenant.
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
    _buckets: dict[str, _Bucket] = field(default_factory=dict)

    def set_limit(self, tenant: str, rate_per_sec: float, burst: int) -> None:
        """Override (or change) one tenant's limits; its bucket resets."""
        self.tenant_limits[tenant] = (rate_per_sec, burst)
        self._buckets.pop(tenant, None)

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
        bucket = self._bucket_for(tenant)
        self._refill(tenant, bucket)
        if bucket.tokens >= 1.0:
            bucket.tokens -= 1.0
            bucket.allowed += 1
            return True, 0.0
        bucket.rejected += 1
        rate, _burst = self.limits_for(tenant)
        if rate <= 0:
            return False, 60.0
        retry_after = (1.0 - bucket.tokens) / rate
        return False, max(0.01, retry_after)

    def snapshot(self) -> dict:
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
        return {
            "defaults": {"rate_per_sec": self.default_rate_per_sec, "burst": self.default_burst},
            "tenants": tenants,
        }


def retry_after_header(seconds: float) -> str:
    """Retry-After is whole seconds on the wire."""
    return str(max(1, math.ceil(seconds)))
