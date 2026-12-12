"""Bars, corporate actions and the in-memory market-data container.

Two price series per instrument, as the blueprint requires:
  * raw OHLC (as traded) - used for fills, sizing and mark-to-market;
  * a total-return index `tr` built forward from raw closes, dividends and splits - used for signals.
`tr` and `ret` for bar t depend only on bars t-1 and t and actions dated t, so they are causal:
changing anything after t cannot change them.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from ..core.money import ONE, ZERO


@dataclass(frozen=True)
class CorporateAction:
    symbol: str
    ex_date: dt.date
    action: str  # "dividend" | "split"
    value: Decimal  # dividend cash per share, or split ratio (new shares per old share)


@dataclass(frozen=True)
class Bar:
    symbol: str
    session: dt.date
    ts: dt.datetime  # close time, UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    dividend: Decimal = ZERO  # cash per (pre-split) share going ex on this session
    split: Decimal = ONE  # split ratio taking effect on this session
    ret: float | None = None  # total return vs the previous bar (None for the first bar)
    tr: float = 1.0  # total-return index level


@dataclass
class MarketData:
    calendar_name: str
    bars: dict[str, list[Bar]]
    actions: dict[str, list[CorporateAction]] = field(default_factory=dict)
    ts_index: dict[str, list[dt.datetime]] = field(default_factory=dict)
    by_session: dict[str, dict[dt.date, Bar]] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.reindex()

    def reindex(self) -> None:
        self.ts_index = {s: [b.ts for b in bs] for s, bs in self.bars.items()}
        self.by_session = {s: {b.session: b for b in bs} for s, bs in self.bars.items()}

    @property
    def symbols(self) -> list[str]:
        return sorted(self.bars)

    def sessions(self) -> list[dt.date]:
        return sorted({b.session for bs in self.bars.values() for b in bs})


def with_returns(raw: list[Bar], actions: list[CorporateAction]) -> list[Bar]:
    """Attach dividends/splits to their ex-date bars and build `ret` / `tr` forward in time."""
    divs: dict[dt.date, Decimal] = {}
    splits: dict[dt.date, Decimal] = {}
    for a in actions:
        if a.action == "dividend":
            divs[a.ex_date] = divs.get(a.ex_date, ZERO) + a.value
        elif a.action == "split":
            splits[a.ex_date] = splits.get(a.ex_date, ONE) * a.value
        else:
            raise ValueError(f"unknown corporate action {a.action!r}")

    out: list[Bar] = []
    prev: Bar | None = None
    level = 1.0
    for b in raw:
        div = divs.get(b.session, ZERO)
        split = splits.get(b.session, ONE)
        ret = None
        if prev is not None:
            # r_t = (close_t + div_t) / (close_{t-1} / split_t) - 1 ; the dividend is per pre-split share
            prev_adj = float(prev.close) / float(split)
            ret = (float(b.close) + float(div) / float(split)) / prev_adj - 1.0
            level = level * (1.0 + ret)
        bar = Bar(b.symbol, b.session, b.ts, b.open, b.high, b.low, b.close, b.volume, div, split, ret, level)
        out.append(bar)
        prev = bar
    return out
