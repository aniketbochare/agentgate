"""Circuit breakers, one per (provider, model).

The pattern (popularised by Netflix's Hystrix, now usually hand-rolled or
in a service mesh): when a dependency is failing, stop calling it for a
while instead of piling retries onto an outage and tying up your own
workers waiting for timeouts.

State machine per breaker:

    CLOSED --(N consecutive failures)--> OPEN
    OPEN   --(cooldown elapsed)--> HALF-OPEN (exactly one probe allowed)
    HALF-OPEN --(probe succeeds)--> CLOSED (counters reset)
    HALF-OPEN --(probe fails)--> OPEN (cooldown restarts)

While OPEN, `allow_request()` is False and the router skips straight to
the next hop in the fallback chain — no ledger "attempt" is even made.

The clock is injectable (`time_fn`) so tests can advance time without
sleeping: pass a fake clock, trip the breaker, move the clock, probe.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class CircuitBreaker:
    provider: str
    model: str
    failure_threshold: int = 3
    cooldown_seconds: float = 30.0
    time_fn: Callable[[], float] = time.monotonic

    state: str = "closed"  # closed | open | half_open
    consecutive_failures: int = 0
    total_failures: int = 0
    total_successes: int = 0
    rejected_requests: int = 0  # calls turned away while open
    opened_count: int = 0
    _opened_at: float = 0.0
    _probe_in_flight: bool = False

    def allow_request(self) -> bool:
        """Should the router attempt this (provider, model) right now?"""
        if self.state == "closed":
            return True
        if self.state == "open":
            if self.time_fn() - self._opened_at >= self.cooldown_seconds:
                # Cooldown over: move to half-open and let ONE probe through.
                self.state = "half_open"
                self._probe_in_flight = True
                return True
            self.rejected_requests += 1
            return False
        # half_open: only the single probe may pass; concurrent calls wait.
        if self._probe_in_flight:
            self.rejected_requests += 1
            return False
        self._probe_in_flight = True
        return True

    def record_success(self) -> None:
        self.total_successes += 1
        self.consecutive_failures = 0
        self._probe_in_flight = False
        if self.state == "half_open":
            self.state = "closed"

    def record_failure(self) -> None:
        self.total_failures += 1
        self.consecutive_failures += 1
        self._probe_in_flight = False
        if self.state == "half_open":
            self._open()
        elif self.state == "closed" and self.consecutive_failures >= self.failure_threshold:
            self._open()

    def _open(self) -> None:
        self.state = "open"
        self.opened_count += 1
        self._opened_at = self.time_fn()

    def snapshot(self) -> dict:
        return {
            "provider": self.provider,
            "model": self.model,
            "state": self.state,
            "consecutive_failures": self.consecutive_failures,
            "total_failures": self.total_failures,
            "total_successes": self.total_successes,
            "rejected_requests": self.rejected_requests,
            "opened_count": self.opened_count,
            "failure_threshold": self.failure_threshold,
            "cooldown_seconds": self.cooldown_seconds,
        }


@dataclass
class BreakerRegistry:
    """Lazily creates one breaker per (provider, model) the router touches."""

    failure_threshold: int = 3
    cooldown_seconds: float = 30.0
    time_fn: Callable[[], float] = time.monotonic
    _breakers: dict[tuple[str, str], CircuitBreaker] = field(default_factory=dict)

    def for_key(self, provider: str, model: str) -> CircuitBreaker:
        key = (provider, model)
        if key not in self._breakers:
            self._breakers[key] = CircuitBreaker(
                provider=provider,
                model=model,
                failure_threshold=self.failure_threshold,
                cooldown_seconds=self.cooldown_seconds,
                time_fn=self.time_fn,
            )
        return self._breakers[key]

    def state_for(self, provider: str, model: str) -> str:
        breaker = self._breakers.get((provider, model))
        return breaker.state if breaker else "closed"

    def snapshots(self) -> list[dict]:
        return [b.snapshot() for b in self._breakers.values()]
