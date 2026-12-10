import threading

import pytest

from factory.llm.ratelimit import ProviderLimiter, RateLimiter, TokenBucket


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
