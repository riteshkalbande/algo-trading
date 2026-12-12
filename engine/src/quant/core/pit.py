"""PointInTimeView: the only way strategy code can see market data.

A bar is visible once the clock reaches its close timestamp. Asking for anything later raises
LookAheadError instead of quietly returning it.
"""

from __future__ import annotations

import datetime as dt
from bisect import bisect_right
from typing import TYPE_CHECKING, Sequence

from .clock import Clock

if TYPE_CHECKING:
    from ..data.bars import Bar, MarketData


class LookAheadError(RuntimeError):
    pass


class PointInTimeView:
    def __init__(self, data: "MarketData", clock: Clock) -> None:
        self._data = data
        self._clock = clock

    @property
    def now(self) -> dt.datetime:
        return self._clock.now()

    @property
    def symbols(self) -> list[str]:
        return self._data.symbols

    def _visible_count(self, symbol: str) -> int:
        return bisect_right(self._data.ts_index[symbol], self._clock.now())

    def history(self, symbol: str, n: int | None = None) -> Sequence["Bar"]:
        """The last n visible bars (all of them when n is None), oldest first."""
        end = self._visible_count(symbol)
        bars = self._data.bars[symbol]
        start = 0 if n is None else max(0, end - n)
        return bars[start:end]

    def latest(self, symbol: str) -> "Bar | None":
        end = self._visible_count(symbol)
        return self._data.bars[symbol][end - 1] if end else None

    def bar_at(self, symbol: str, ts: dt.datetime) -> "Bar":
        if ts > self._clock.now():
            raise LookAheadError(f"{symbol} bar at {ts} requested at {self._clock.now()}")
        for bar in reversed(self.history(symbol)):
            if bar.ts == ts:
                return bar
            if bar.ts < ts:
                break
        raise KeyError(f"no {symbol} bar at {ts}")
