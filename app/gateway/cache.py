"""Tenant-scoped, exact-match response cache for gateway chat calls.

Key = SHA-256 of (tenant, prompt name, prompt *version*, rendered messages,
model). Including the prompt version is the important detail: when a tenant
activates prompt v2, every v1 cache entry becomes unreachable automatically
— no invalidation pass needed, the key itself changed. (The stale entries
simply age out on TTL.)

Semantics:
- Only successful responses are stored (errors propagate before `put`).
- Only the non-streaming chat path uses the cache; streams are never cached.
- A hit returns the stored completion with cost zeroed — the provider was
  never called — while latency is still measured and logged.
- Entries expire after `ttl_seconds`; the clock is injectable for tests.

In-memory and per-process, like the rest of AgentGate's state. Production:
Redis with the same key shape, plus per-tenant eviction policies — and a
hard think about whether caching is safe for a given tenant's data policy
before enabling it.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Callable

from .models import Completion, Message

DEFAULT_TTL_SECONDS = 60.0


def make_cache_key(
    tenant: str,
    prompt_name: str | None,
    prompt_version: int | None,
    messages: list[Message],
    model: str,
) -> str:
    payload = {
        "tenant": tenant,
        "prompt_name": prompt_name,
        "prompt_version": prompt_version,
        "model": model,
        "messages": [{"role": m.role, "content": m.content} for m in messages],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@dataclass
class _Entry:
    completion: Completion
    stored_at: float


@dataclass
class ResponseCache:
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    time_fn: Callable[[], float] = time.monotonic
    _entries: dict[str, _Entry] = field(default_factory=dict)
    # Tenant attribution index (ADR 0017): keys are content hashes —
    # deliberately opaque — so without this side index a tenant's
    # entries could not be found for erasure. `put` records which
    # tenant an entry belongs to; the index is bookkeeping only and
    # never influences lookups (the key already contains the tenant).
    _key_tenants: dict[str, str] = field(default_factory=dict)
    hits: int = 0
    misses: int = 0

    def get(self, key: str) -> Completion | None:
        entry = self._entries.get(key)
        if entry is None:
            self.misses += 1
            return None
        if self.time_fn() - entry.stored_at > self.ttl_seconds:
            del self._entries[key]
            self._key_tenants.pop(key, None)
            self.misses += 1
            return None
        self.hits += 1
        return entry.completion

    def put(self, key: str, completion: Completion, tenant: str | None = None) -> None:
        # Store a copy so callers mutating the returned object can't poison it.
        self._entries[key] = _Entry(
            completion=Completion(
                text=completion.text,
                provider=completion.provider,
                model=completion.model,
                tokens_in=completion.tokens_in,
                tokens_out=completion.tokens_out,
                cost_usd=completion.cost_usd,
                latency_ms=completion.latency_ms,
            ),
            stored_at=self.time_fn(),
        )
        if tenant is not None:
            self._key_tenants[key] = tenant

    def purge_tenant(self, tenant: str) -> int:
        """Remove every entry attributed to `tenant` (tenant
        erasure, ADR 0017); returns how many were removed. Entries
        stored without attribution (none through the gateway —
        it always passes the tenant) are untouched: an unattributed
        entry cannot be proven to be the tenant's, and deleting
        another tenant's cached answers on a guess would be its
        own isolation bug."""
        keys = [k for k, t in self._key_tenants.items() if t == tenant]
        for key in keys:
            self._entries.pop(key, None)
            del self._key_tenants[key]
        return len(keys)

    def snapshot(self) -> dict:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "size": len(self._entries),
            "ttl_seconds": self.ttl_seconds,
        }
