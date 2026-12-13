"""Daily bars for the runtime, read from the same CSV directory the engine uses (reloaded when a file changes).

The simulated venue settles market-on-open / market-on-close orders from it, and the gateway prices
positions it holds no quote for.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path
from typing import Callable

from ..data.calendars import get_calendar
from ..data.loader import read_bars_csv
from ..data.universe import Universe


class BarFeed:
    def __init__(self, data_dir: Path, universe: Universe, now: Callable[[], dt.datetime] | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.calendar = get_calendar(universe.calendar, universe.holidays or None)
        self._cache: dict[str, tuple[float, list]] = {}

    def _bars(self, symbol: str) -> list:
        p = self.data_dir / f"{symbol}.csv"
        if not p.exists():
            return []
        mtime = p.stat().st_mtime
        hit = self._cache.get(symbol)
        if hit is None or hit[0] != mtime:
            hit = (mtime, read_bars_csv(p, symbol, self.calendar, []))
            self._cache[symbol] = hit
        return hit[1]

    def next_bar(self, symbol: str, session: dt.date) -> tuple[dt.date, Decimal, Decimal, Decimal] | None:
        """The first complete session after `session` (its close has passed: a vendor's intraday bar is not final)."""
        now = self.now()
        for bar in self._bars(symbol):
            if bar.session > session:
                if self.calendar.close_utc(bar.session) > now:
                    return None
                return bar.session, bar.open, bar.close, bar.volume
        return None

    def last_close(self, symbol: str) -> Decimal | None:
        bars = self._bars(symbol)
        return bars[-1].close if bars else None
