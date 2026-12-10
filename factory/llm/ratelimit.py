"""Per-provider rate limiting (SPEC §9.1).

Each provider gets a token bucket refilled at ``requests_per_minute`` and a
semaphore of ``max_concurrent`` slots. The bucket holds at most one token, so
calls are spaced evenly (60 / rpm seconds apart) instead of bursting and then
hitting the provider's own limit. Waiters queue in arrival order: each caller
reserves the next free send time under the lock, then sleeps outside it.

A provider with ``tokens_per_minute`` also gets a sliding 60 s token window: a
request is sent only when its estimate (prompt tokens + ``max_tokens``) fits
next to what was used in the last 60 s; once the reply arrives the estimate is
replaced by the actual usage.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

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


WINDOW_S = 60.0


@dataclass
class _Use:
    at: float  # send time
    tokens: int


class TokenWindow:
    """Sliding 60 s window of model tokens (``tokens_per_minute``).

    Reservations are FIFO like the bucket: each one is sent no earlier than the
    one before it, so checking the window that ends at its own send time is
    enough. A request larger than the whole limit waits for an empty window and
    is then sent anyway (it cannot get smaller by waiting)."""

    def __init__(self, tokens_per_minute: int, *, clock: Clock = time.monotonic):
        if tokens_per_minute < 1:
            raise ValueError("tokens_per_minute must be >= 1")
        self.limit = tokens_per_minute
        self._clock = clock
        self._lock = threading.Lock()
        self._uses: list[_Use] = []  # ordered by send time

    def reserve(self, tokens: int) -> tuple[_Use, float]:
        """Reserve ``tokens`` at the earliest send time that fits; return the
        reservation and how long the caller must wait."""
        with self._lock:
            now = self._clock()
            self._uses = [u for u in self._uses if u.at > now - WINDOW_S]
            send_at = max([now] + [u.at for u in self._uses])
            while True:
                in_window = [u for u in self._uses if u.at > send_at - WINDOW_S]
                if not in_window or sum(u.tokens for u in in_window) + tokens <= self.limit:
                    break
                send_at = in_window[0].at + WINDOW_S  # wait for the oldest use to leave
            use = _Use(send_at, max(tokens, 0))
            self._uses.append(use)
            return use, send_at - now

    def record(self, use: _Use, tokens: int) -> None:
        """Replace a reservation's estimate with the tokens actually used."""
        with self._lock:
            use.tokens = max(tokens, 0)

    def used(self) -> int:
        """Tokens counted in the window ending now (reservations included)."""
        with self._lock:
            now = self._clock()
            return sum(u.tokens for u in self._uses if now - WINDOW_S < u.at <= now)


class Permit:
    """One request's right to send. ``waited``: seconds spent on the rate limits.
    Call ``record`` with the tokens the request actually used."""

    def __init__(self, waited: float, window: TokenWindow | None = None, use: _Use | None = None):
        self.waited = waited
        self._window = window
        self._use = use

    def record(self, tokens: int) -> None:
        if self._window is not None and self._use is not None:
            self._window.record(self._use, tokens)


class ProviderLimiter:
    """Concurrency slot + rate token (+ token window) for one provider."""

    def __init__(
        self,
        requests_per_minute: int,
        max_concurrent: int,
        tokens_per_minute: int | None = None,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = time.sleep,
    ):
        self.bucket = TokenBucket(requests_per_minute, clock=clock, sleep=sleep)
        self.window = TokenWindow(tokens_per_minute, clock=clock) if tokens_per_minute else None
        self.max_concurrent = max_concurrent
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._sleep = sleep

    @contextmanager
    def acquire(self, tokens: int = 0) -> Iterator[Permit]:
        """Hold a concurrency slot, wait for a rate token, then (with a token
        window) wait until ``tokens`` fit. The slot is held until exit."""
        with self._slots:
            waited = self.bucket.take()
            if self.window is None:
                yield Permit(waited)
                return
            use, wait = self.window.reserve(tokens)
            if wait > 0:
                self._sleep(wait)
            yield Permit(waited + wait, self.window, use)


class RateLimiter:
    """One ProviderLimiter per provider name, created on first use."""

    def __init__(self, *, clock: Clock = time.monotonic, sleep: Sleep = time.sleep):
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._providers: dict[str, ProviderLimiter] = {}

    def for_provider(self, name: str, requests_per_minute: int, max_concurrent: int,
                     tokens_per_minute: int | None = None) -> ProviderLimiter:
        with self._lock:
            limiter = self._providers.get(name)
            if limiter is None:
                limiter = ProviderLimiter(
                    requests_per_minute, max_concurrent, tokens_per_minute,
                    clock=self._clock, sleep=self._sleep,
                )
                self._providers[name] = limiter
            return limiter
