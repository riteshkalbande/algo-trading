"""Clocks. Strategies never read wall-clock time: they get `ctx.now` from whichever clock the mode injects."""

from __future__ import annotations

import datetime as dt


class Clock:
    def now(self) -> dt.datetime:  # pragma: no cover - interface
        raise NotImplementedError


class SimClock(Clock):
    """Advanced only by the event loop. Refuses to go backwards."""

    def __init__(self, start: dt.datetime) -> None:
        if start.tzinfo is None:
            raise ValueError("SimClock needs a timezone-aware UTC datetime")
        self._now = start

    def now(self) -> dt.datetime:
        return self._now

    def advance_to(self, ts: dt.datetime) -> None:
        if ts < self._now:
            raise RuntimeError(f"clock cannot go backwards: {ts} < {self._now}")
        self._now = ts
