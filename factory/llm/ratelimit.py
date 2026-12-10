"""Per-provider rate limiting (SPEC §9.1).

Each provider gets a token bucket refilled at ``requests_per_minute`` and a
semaphore of ``max_concurrent`` slots. The bucket holds at most one token, so
calls are spaced evenly (60 / rpm seconds apart) instead of bursting and then
hitting the provider's own limit. Waiters queue in arrival order: each caller
reserves the next free send time under the lock, then sleeps outside it.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

Clock = Callable[[], float]
Sleep = Callable[[float], None]


class TokenBucket:
    """Token bucket with capacity 1, refilled at ``rate_per_minute``."""

    def __init__(self, rate_per_minute: int, *, clock: Clock = time.monotonic, sleep: Sleep = time.sleep):
        if rate_per_minute < 1:
            raise ValueError("rate_per_minute must be >= 1")
        self.interval = 60.0 / rate_per_minute
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_free: float | None = None  # earliest time the next request may be sent

    def reserve(self) -> float:
        """Reserve the next send time; return how long the caller must wait."""
        with self._lock:
            now = self._clock()
            send_at = now if self._next_free is None else max(now, self._next_free)
            self._next_free = send_at + self.interval
            return send_at - now

    def take(self) -> float:
        """Block until a token is available. Returns the seconds waited."""
        wait = self.reserve()
        if wait > 0:
            self._sleep(wait)
        return wait


class ProviderLimiter:
    """Concurrency slot + rate token for one provider."""

    def __init__(
        self,
        requests_per_minute: int,
        max_concurrent: int,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = time.sleep,
    ):
        self.bucket = TokenBucket(requests_per_minute, clock=clock, sleep=sleep)
        self.max_concurrent = max_concurrent
        self._slots = threading.BoundedSemaphore(max_concurrent)

    @contextmanager
    def acquire(self) -> Iterator[float]:
        """Hold a concurrency slot, then wait for a rate token. Yields the
        seconds spent waiting for the token. The slot is held until exit."""
        with self._slots:
            yield self.bucket.take()


class RateLimiter:
    """One ProviderLimiter per provider name, created on first use."""

    def __init__(self, *, clock: Clock = time.monotonic, sleep: Sleep = time.sleep):
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._providers: dict[str, ProviderLimiter] = {}

    def for_provider(self, name: str, requests_per_minute: int, max_concurrent: int) -> ProviderLimiter:
        with self._lock:
            limiter = self._providers.get(name)
            if limiter is None:
                limiter = ProviderLimiter(
                    requests_per_minute, max_concurrent, clock=self._clock, sleep=self._sleep
                )
                self._providers[name] = limiter
            return limiter
