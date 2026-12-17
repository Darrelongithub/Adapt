"""Failed-auth rate limiting, per client IP, shared when Redis answers.

Two layers, one rule: **a credential-guessing brake must not be multiplied by
the number of replicas.** With an in-process window, N processes grant N times the
budget and a restart clears it (KNOWN_GAPS §3, §6). So the window lives in
Redis when Redis is reachable, and the in-process window is the documented
fallback rather than the design.

The fallback is deliberate and its shape matters:

* **Availability beats a perfect count.** Authentication is the door to every
  other route; a limiter that fails closed when its cache is down would turn a
  Redis outage into an outage of the product.
* **Falling back is not opening the door.** The local window still applies, so
  a replica whose Redis connection is broken refuses the same 20 failures per
  minute that it always did. What is lost is only the *shared* budget — and the
  counter in `status()` says so, so an operator can see the degradation rather
  than infer it.
* **A breaker stops paying the timeout.** After three consecutive Redis errors
  the shared window is skipped for thirty seconds, so a dead cache costs one
  connection attempt, not one per failed login.

Privacy: the client address never becomes a Redis key. The key is a SHA-256 of
the address, because a cache is a second copy of data and an IP address in a
key name is an address at rest.

Semantics of the window are unchanged from the local implementation: a sorted
set of failure timestamps per address, pruned to `window_seconds`, and a
`code`-free `retry_after_seconds` computed from the oldest surviving failure.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import NoReturn, Protocol, cast

import redis

from adapt_engine.clock import Clock

#: Failures allowed per IP inside the window before 429s start.
DEFAULT_MAX_FAILURES = 20
DEFAULT_WINDOW_SECONDS = 60.0

#: How many consecutive Redis errors open the circuit, and for how long.
BREAKER_AFTER = 3
BREAKER_SECONDS = 30.0

#: Redis key namespace. The suffix is a digest, never the address.
KEY_PREFIX = "adapt:authfail:"


class SharedFailureWindow(Protocol):
    """The three questions a shared window must answer."""

    def record(self, origin: str, *, now: float) -> None: ...

    def count(self, origin: str, *, now: float) -> int: ...

    def oldest(self, origin: str, *, now: float) -> float | None: ...


def key_for(origin: str) -> str:
    """A stable, non-reversible key for one source address."""
    return KEY_PREFIX + hashlib.sha256(origin.encode("utf-8")).hexdigest()[:32]


class SharedWindowUnavailable(RuntimeError):
    """Redis could not answer, or the breaker is open."""


class RedisFailureWindow:
    """A sliding window of failure timestamps in a Redis sorted set.

    Scores are the failure instants from the injected clock; members are unique
    per failure so two failures in the same microsecond still count twice. The
    TTL is a garbage collector for idle addresses, not the window itself — the
    prune is what enforces the window, so a clock skew cannot silently extend
    it.
    """

    def __init__(
        self,
        client: redis.Redis,
        *,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        breaker_after: int = BREAKER_AFTER,
        breaker_seconds: float = BREAKER_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._window = window_seconds
        self._breaker_after = breaker_after
        self._breaker_seconds = breaker_seconds
        self._monotonic = monotonic
        self._failures = 0
        self._open_until = 0.0
        self._lock = threading.Lock()
        self._member_counter = 0
        self._degraded_since: float | None = None

    def _now_monotonic(self) -> float:
        return float(self._monotonic())

    def _allow_attempt(self) -> None:
        with self._lock:
            if self._now_monotonic() < self._open_until:
                raise SharedWindowUnavailable("redis breaker open")

    def _failed(self, exc: Exception) -> NoReturn:
        with self._lock:
            self._failures += 1
            if self._degraded_since is None:
                self._degraded_since = self._now_monotonic()
            if self._failures >= self._breaker_after:
                self._open_until = self._now_monotonic() + self._breaker_seconds
                self._failures = 0
        raise SharedWindowUnavailable(str(exc)) from exc

    def _succeeded(self) -> None:
        with self._lock:
            self._failures = 0
            self._degraded_since = None

    def record(self, origin: str, *, now: float) -> None:
        self._allow_attempt()
        key = key_for(origin)
        member = f"{now:.6f}:{self._unique()}"
        try:
            pipe = self._client.pipeline(transaction=False)
            pipe.zremrangebyscore(key, "-inf", now - self._window)
            pipe.zadd(key, {member: now})
            pipe.expire(key, int(self._window * 2))
            pipe.execute()
        except Exception as exc:
            self._failed(exc)
        else:
            self._succeeded()

    def count(self, origin: str, *, now: float) -> int:
        self._allow_attempt()
        key = key_for(origin)
        try:
            self._client.zremrangebyscore(key, "-inf", now - self._window)
            count = int(cast(int, self._client.zcount(key, now - self._window, now)))
        except Exception as exc:
            self._failed(exc)
        else:
            self._succeeded()
        return count

    def oldest(self, origin: str, *, now: float) -> float | None:
        self._allow_attempt()
        key = key_for(origin)
        try:
            self._client.zremrangebyscore(key, "-inf", now - self._window)
            rows = cast(list[tuple[str, float]], self._client.zrange(key, 0, 0, withscores=True))
        except Exception as exc:
            self._failed(exc)
        else:
            self._succeeded()
        if not rows:
            return None
        member, score = rows[0]
        del member
        return float(score)

    @property
    def degraded_since(self) -> float | None:
        """When the window first failed to reach Redis, or ``None``."""
        return self._degraded_since

    def _unique(self) -> str:
        # A per-instance counter, not randomness: deterministic, ordered, and
        # sufficient because two failures can never share a clock reading *and*
        # a sequence number.
        with self._lock:
            self._member_counter += 1
            return str(self._member_counter)


class FailureLimiter:
    """Sliding window of failure timestamps per key (the client IP).

    With a ``shared`` window the budget is cluster-wide; without one, or when
    Redis cannot answer, it is per process and `shared_degraded` says so.
    """

    def __init__(
        self,
        *,
        clock: Clock,
        max_failures: int = DEFAULT_MAX_FAILURES,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        shared: SharedFailureWindow | None = None,
    ) -> None:
        if max_failures < 1:
            raise ValueError("max_failures must be at least 1")
        self._clock = clock
        self._max_failures = max_failures
        self._window = window_seconds
        self._shared = shared
        self._shared_degraded = False
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _now(self) -> float:
        return self._clock.now().timestamp()

    def _prune(self, key: str, now: float) -> deque[float]:
        bucket = self._failures.setdefault(key, deque())
        cutoff = now - self._window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        return bucket

    @property
    def shared_degraded(self) -> bool:
        """True once a shared window failed and the local one took over."""
        return self._shared_degraded

    def is_blocked(self, key: str) -> bool:
        now = self._now()
        if self._shared is not None:
            try:
                return self._shared.count(key, now=now) >= self._max_failures
            except Exception:
                self._shared_degraded = True
        with self._lock:
            bucket = self._prune(key, now)
            return len(bucket) >= self._max_failures

    def record_failure(self, key: str) -> None:
        now = self._now()
        if self._shared is not None:
            try:
                self._shared.record(key, now=now)
                return
            except Exception:
                self._shared_degraded = True
        with self._lock:
            self._prune(key, now).append(now)

    def retry_after_seconds(self, key: str) -> int:
        """Seconds until the oldest failure leaves the window."""
        now = self._now()
        if self._shared is not None:
            try:
                oldest = self._shared.oldest(key, now=now)
            except Exception:
                self._shared_degraded = True
            else:
                if oldest is None:
                    return 0
                remaining = self._window - (now - oldest)
                if remaining <= 0:
                    return 0
                return max(1, int(remaining) + 1)
        with self._lock:
            bucket = self._prune(key, now)
            if not bucket:
                return 0
            remaining = self._window - (now - bucket[0])
            if remaining <= 0:
                return 0
            return max(1, int(remaining) + 1)

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._failures.clear()
            else:
                self._failures.pop(key, None)


def make_shared_window(
    redis_url: str,
    *,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
) -> RedisFailureWindow:
    """A shared window over a lazily connecting Redis client.

    Construction performs no I/O: a client object is cheap, and a deployment
    that has never had a failed login should never have opened a socket.
    """
    client = redis.Redis.from_url(
        redis_url,
        socket_connect_timeout=1,
        socket_timeout=1,
        decode_responses=True,
    )
    return RedisFailureWindow(client, window_seconds=window_seconds)
