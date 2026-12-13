"""Broker rate limiting (blueprint §2.4): a token bucket with priority queues.

Priority: kill / cancel (0) > risk-reducing (1) > replace (2) > new risk (3). Within a priority, first in,
first out. On a 429 / rate error the bucket honours Retry-After (nothing is sent before it) and halves its
rate for 60 s. Time is passed in, never read, so tests are deterministic.
"""

from __future__ import annotations

import datetime as dt
import heapq
from dataclasses import dataclass, field
from typing import Any

P_CANCEL = 0
P_REDUCE = 1
P_REPLACE = 2
P_NEW = 3


@dataclass
class TokenBucket:
    rate_per_s: float
    burst: float
    penalty_s: float = 60.0

    def __post_init__(self) -> None:
        self.tokens = self.burst
        self.updated: dt.datetime | None = None
        self.blocked_until: dt.datetime | None = None
        self.slow_until: dt.datetime | None = None
        self.penalties = 0

    def _rate(self, now: dt.datetime) -> float:
        return self.rate_per_s / 2 if self.slow_until is not None and now < self.slow_until else self.rate_per_s

    def _refill(self, now: dt.datetime) -> None:
        if self.updated is not None and now > self.updated:
            self.tokens = min(self.burst, self.tokens + (now - self.updated).total_seconds() * self._rate(now))
        self.updated = now if self.updated is None or now > self.updated else self.updated

    def try_take(self, now: dt.datetime) -> bool:
        if self.blocked_until is not None and now < self.blocked_until:
            return False
        self._refill(now)
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False

    def penalize(self, now: dt.datetime, retry_after: float) -> None:
        self.penalties += 1
        self.blocked_until = now + dt.timedelta(seconds=max(retry_after, 0.0))
        self.slow_until = now + dt.timedelta(seconds=self.penalty_s)
        self.tokens = 1.0  # one probe when Retry-After ends; no refill while blocked
        self.updated = self.blocked_until


@dataclass
class PriorityLimiter:
    bucket: TokenBucket
    _heap: list = field(default_factory=list)
    _seq: int = 0

    def push(self, priority: int, item: Any) -> None:
        heapq.heappush(self._heap, (priority, self._seq, item))
        self._seq += 1

    def requeue_front(self, priority: int, item: Any) -> None:
        """Put an item back ahead of everything else at its priority (it was first in line when it failed)."""
        heapq.heappush(self._heap, (priority, -self._seq - 1_000_000_000, item))
        self._seq += 1

    def pop_next(self, now: dt.datetime) -> tuple[int, Any] | None:
        """The next item if a token is available, else None. One at a time, so a failure can stop the drain
        without losing the items behind it."""
        if self._heap and self.bucket.try_take(now):
            p, _, item = heapq.heappop(self._heap)
            return p, item
        return None

    def __len__(self) -> int:
        return len(self._heap)

    def items(self) -> list[Any]:
        return [it for _, _, it in sorted(self._heap)]
