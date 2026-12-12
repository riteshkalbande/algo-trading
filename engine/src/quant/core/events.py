"""Events and the deterministic event queue.

Events are processed in strict (timestamp, priority, sequence) order. Sequence numbers are assigned
at push time, so two runs that push the same events in the same order process them identically.
"""

from __future__ import annotations

import datetime as dt
import heapq
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any


class Priority(IntEnum):
    SESSION_OPEN = 0  # corporate actions, then fills at the open
    BAR = 1  # bar close data becomes visible
    SESSION_CLOSE = 2  # mark-to-market, accruals, decisions


@dataclass(frozen=True)
class Event:
    ts: dt.datetime
    priority: Priority
    kind: str
    session: dt.date
    payload: Any = None


@dataclass(order=True)
class _Item:
    key: tuple
    event: Event = field(compare=False)


class EventQueue:
    def __init__(self) -> None:
        self._heap: list[_Item] = []
        self._seq = 0

    def push(self, event: Event) -> None:
        heapq.heappush(self._heap, _Item((event.ts, int(event.priority), self._seq), event))
        self._seq += 1

    def pop(self) -> Event:
        return heapq.heappop(self._heap).event

    def __len__(self) -> int:
        return len(self._heap)
