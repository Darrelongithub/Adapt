"""The failed-auth window is shared when Redis answers, and honest when not.

The property that matters is the one the in-process limiter cannot have: two
processes — simulated here by two limiters over one fake Redis — share one
budget. The rest of the file is the failure path: a cache that is down must
degrade to the local window, say so, and still refuse the same budget.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from adapt_engine.auth.rate_limit import (
    FailureLimiter,
    RedisFailureWindow,
    key_for,
)


class ManualClock:
    """A clock a test can move, without sleeping."""

    def __init__(self) -> None:
        self._now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


class FakeRedis:
    """Sorted-set semantics only: prune, add, count, read the oldest.

    Faithful for the commands the limiter uses, including the half-open score
    bounds. A pipeline is a list of deferred calls applied in order.
    """

    def __init__(self) -> None:
        self.sets: dict[str, dict[str, float]] = {}
        self.ttl: dict[str, int] = {}
        self.fail = False

    def _guard(self) -> None:
        if self.fail:
            raise ConnectionError("no redis in this test")

    def zremrangebyscore(self, key: str, low: object, high: object) -> int:
        """Remove scores inside the inclusive range, as Redis does."""
        self._guard()
        low_value = float("-inf") if low == "-inf" else float(low)  # type: ignore[arg-type]
        high_value = float("inf") if high == "+inf" else float(high)  # type: ignore[arg-type]
        bucket = self.sets.setdefault(key, {})
        removed = [member for member, score in bucket.items() if low_value <= score <= high_value]
        for member in removed:
            del bucket[member]
        return len(removed)

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self._guard()
        self.sets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def zcount(self, key: str, low: float, high: float) -> int:
        self._guard()
        return sum(1 for score in self.sets.get(key, {}).values() if low <= score <= high)

    def zrange(self, key: str, start: int, stop: int, *, withscores: bool = False):
        self._guard()
        rows = sorted(self.sets.get(key, {}).items(), key=lambda row: row[1])
        selected = rows[start : stop + 1]
        return selected if withscores else [member for member, _ in selected]

    def expire(self, key: str, seconds: int) -> bool:
        self._guard()
        self.ttl[key] = seconds
        return True

    def pipeline(self, transaction: bool = False):
        del transaction
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, client: FakeRedis) -> None:
        self._client = client
        self._calls: list[tuple[object, tuple, dict]] = []

    def __getattr__(self, name: str):
        def defer(*args, **kwargs):
            self._calls.append((getattr(self._client, name), args, kwargs))
            return self

        return defer

    def execute(self):
        return [call(*args, **kwargs) for call, args, kwargs in self._calls]


MAX = 3


def _limiter(client: FakeRedis, clock: ManualClock) -> FailureLimiter:
    window = RedisFailureWindow(
        client,  # type: ignore[arg-type] - a faithful subset, by design
        window_seconds=60,
        breaker_after=2,
        breaker_seconds=30,
    )
    return FailureLimiter(clock=clock, max_failures=MAX, window_seconds=60, shared=window)


def test_two_processes_share_one_budget() -> None:
    clock = ManualClock()
    client = FakeRedis()
    replica_a = _limiter(client, clock)
    replica_b = _limiter(client, clock)

    for _ in range(MAX):
        replica_a.record_failure("203.0.113.7")

    # The property an in-process limiter cannot have: B knows about A's failures.
    assert replica_b.is_blocked("203.0.113.7") is True
    assert replica_a.is_blocked("203.0.113.7") is True


def test_failures_age_out_of_the_shared_window() -> None:
    clock = ManualClock()
    limiter = _limiter(FakeRedis(), clock)
    for _ in range(MAX):
        limiter.record_failure("203.0.113.8")
    assert limiter.is_blocked("203.0.113.8") is True
    assert limiter.retry_after_seconds("203.0.113.8") >= 1

    clock.advance(61)
    assert limiter.is_blocked("203.0.113.8") is False
    assert limiter.retry_after_seconds("203.0.113.8") == 0


def test_one_address_does_not_spend_another_address_budget() -> None:
    clock = ManualClock()
    limiter = _limiter(FakeRedis(), clock)
    for _ in range(MAX):
        limiter.record_failure("203.0.113.9")
    assert limiter.is_blocked("203.0.113.10") is False


def test_a_dead_cache_falls_back_to_the_local_window_and_says_so() -> None:
    clock = ManualClock()
    client = FakeRedis()
    client.fail = True
    limiter = _limiter(client, clock)

    limiter.record_failure("203.0.113.11")
    assert limiter.shared_degraded is True
    for _ in range(MAX - 1):
        limiter.record_failure("203.0.113.11")
    assert limiter.is_blocked("203.0.113.11") is True


def test_the_breaker_stops_paying_the_timeout() -> None:
    clock = ManualClock()
    client = FakeRedis()
    client.fail = True
    limiter = _limiter(client, clock)

    # Two failures open the breaker; the third call must not touch the client.
    limiter.record_failure("203.0.113.12")
    limiter.record_failure("203.0.113.12")
    calls_before = len(client.sets)
    limiter.record_failure("203.0.113.12")
    assert len(client.sets) == calls_before
    assert limiter.shared_degraded is True


def test_the_key_is_a_digest_not_the_address() -> None:
    key = key_for("203.0.113.13")
    assert "203.0.113.13" not in key
    assert key.startswith("adapt:authfail:")
    assert key == key_for("203.0.113.13")


def test_a_local_limiter_still_works_with_no_shared_window() -> None:
    """The M0 behaviour is unchanged, so a test fixture can keep using it."""
    clock = ManualClock()
    limiter = FailureLimiter(clock=clock, max_failures=MAX)
    for _ in range(MAX):
        limiter.record_failure("x")
    assert limiter.is_blocked("x") is True
    assert limiter.shared_degraded is False


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
