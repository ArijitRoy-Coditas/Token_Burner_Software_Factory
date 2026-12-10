import threading

import pytest

from factory.llm.ratelimit import ProviderLimiter, RateLimiter, TokenBucket, TokenWindow


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def test_bucket_spaces_requests_at_rpm() -> None:
    clock = FakeClock()
    bucket = TokenBucket(2, clock=clock, sleep=clock.sleep)  # one every 30 s
    assert [bucket.take() for _ in range(3)] == [0.0, 30.0, 60.0]  # queued in order
    assert clock.slept == [30.0, 60.0]


def test_bucket_refills_after_idle_without_burst() -> None:
    clock = FakeClock()
    bucket = TokenBucket(60, clock=clock, sleep=clock.sleep)  # one per second
    bucket.take()
    clock.now += 100  # long idle: still only one immediate token (capacity 1)
    assert bucket.take() == 0.0
    assert bucket.take() == pytest.approx(1.0)


def test_bucket_rejects_zero_rate() -> None:
    with pytest.raises(ValueError):
        TokenBucket(0)


def test_max_concurrent_blocks_extra_callers() -> None:
    limiter = ProviderLimiter(6000, 1, sleep=lambda s: None)
    entered = threading.Event()
    release = threading.Event()
    second_in = threading.Event()

    def first() -> None:
        with limiter.acquire():
            entered.set()
            release.wait(5)

    def second() -> None:
        with limiter.acquire():
            second_in.set()

    t1 = threading.Thread(target=first)
    t1.start()
    assert entered.wait(5)
    t2 = threading.Thread(target=second)
    t2.start()
    assert not second_in.wait(0.2)  # blocked while the only slot is held
    release.set()
    assert second_in.wait(5)
    t1.join()
    t2.join()


def test_registry_shares_one_limiter_per_provider() -> None:
    limits = RateLimiter()
    assert limits.for_provider("main", 30, 2) is limits.for_provider("main", 30, 2)
    assert limits.for_provider("main", 30, 2) is not limits.for_provider("second", 30, 2)


# --- tokens_per_minute window ------------------------------------------------


def test_window_waits_until_estimate_fits() -> None:
    clock = FakeClock()
    window = TokenWindow(8000, clock=clock)
    _, first = window.reserve(5000)
    _, second = window.reserve(5000)  # 10000 > 8000: wait for the first to leave the window
    assert first == 0.0 and second == pytest.approx(60.0)


def test_window_slides_one_use_at_a_time() -> None:
    clock = FakeClock()
    window = TokenWindow(8000, clock=clock)
    window.reserve(3000)
    clock.now += 10
    window.reserve(3000)
    clock.now += 10
    _, wait = window.reserve(4000)  # fits once the t=0 use leaves (3000 + 4000), at t=60
    assert wait == pytest.approx(40.0)


def test_actual_usage_replaces_the_estimate() -> None:
    clock = FakeClock()
    window = TokenWindow(8000, clock=clock)
    use, _ = window.reserve(5000)  # prompt + max_tokens
    window.record(use, 1200)  # the reply was short
    assert window.used() == 1200
    _, wait = window.reserve(5000)
    assert wait == 0.0


def test_window_forgets_old_uses() -> None:
    clock = FakeClock()
    window = TokenWindow(8000, clock=clock)
    window.reserve(8000)
    clock.now += 60.5
    assert window.used() == 0 and window.reserve(8000)[1] == 0.0


def test_request_larger_than_limit_waits_for_empty_window() -> None:
    clock = FakeClock()
    window = TokenWindow(8000, clock=clock)
    assert window.reserve(9000)[1] == 0.0  # empty window: sent anyway
    assert window.reserve(100)[1] == pytest.approx(60.0)
    clock.now += 30
    assert window.reserve(9000)[1] == pytest.approx(90.0)  # after the 100-token use leaves


def test_window_rejects_zero_limit() -> None:
    with pytest.raises(ValueError):
        TokenWindow(0)


def test_limiter_without_tpm_ignores_tokens() -> None:
    clock = FakeClock()
    limiter = ProviderLimiter(60, 1, clock=clock, sleep=clock.sleep)
    with limiter.acquire(10**9) as permit:
        permit.record(10**9)  # no window: a no-op
    assert permit.waited == 0.0 and limiter.window is None and clock.slept == []


def test_limiter_adds_window_wait_to_rate_wait() -> None:
    clock = FakeClock()

    def sleep(seconds: float) -> None:  # time passes while sleeping
        clock.sleep(seconds)
        clock.now += seconds

    limiter = ProviderLimiter(60, 1, 1000, clock=clock, sleep=sleep)
    with limiter.acquire(800) as first:
        first.record(700)
    with limiter.acquire(800) as second:  # 1 s rpm spacing, then the window (700 + 800 > 1000)
        pass
    assert first.waited == 0.0
    assert clock.slept == [pytest.approx(1.0), pytest.approx(59.0)]
    assert second.waited == pytest.approx(60.0)


def test_registry_passes_tokens_per_minute() -> None:
    limits = RateLimiter()
    assert limits.for_provider("groq", 30, 1, 8000).window is not None
    assert limits.for_provider("other", 30, 1).window is None
