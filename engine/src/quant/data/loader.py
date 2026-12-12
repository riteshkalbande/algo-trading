"""CSV loader.

Layout (one pair of files per symbol in a directory):
  {SYMBOL}.csv          date,open,high,low,close,volume        (raw, as-traded prices; exchange-local dates)
  {SYMBOL}.actions.csv  date,action,value                      (optional; action = dividend | split)

Numbers are parsed straight into Decimal from their text, so no float ever touches a stored price.
Bars on non-session days are dropped and reported; bars failing OHLC sanity checks raise.
"""

from __future__ import annotations

import csv
import datetime as dt
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .bars import Bar, CorporateAction, MarketData, with_returns
from .calendars import Calendar, get_calendar
from .universe import Universe


class DataError(ValueError):
    pass


def _dec(text: str, where: str) -> Decimal:
    try:
        v = Decimal(text.strip())
    except InvalidOperation:
        raise DataError(f"{where}: not a number: {text!r}") from None
    if not v.is_finite():
        raise DataError(f"{where}: non-finite value {text!r}")
    return v


def read_bars_csv(path: Path, symbol: str, calendar: Calendar, issues: list[str]) -> list[Bar]:
    bars: list[Bar] = []
    seen: set[dt.date] = set()
    with open(path, newline="", encoding="utf-8") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            where = f"{path.name}:{n}"
            try:
                session = dt.date.fromisoformat(row["date"].strip())
            except (KeyError, ValueError):
                raise DataError(f"{where}: bad or missing date") from None
            if not calendar.is_session(session):
                issues.append(f"{symbol}: {session} is not a {calendar.name} session; dropped")
                continue
            if session in seen:
                raise DataError(f"{where}: duplicate session {session}")
            seen.add(session)
            o, h, l, c = (_dec(row[k], where) for k in ("open", "high", "low", "close"))
            v = _dec(row.get("volume") or "0", where)
            if min(o, h, l, c) <= 0:
                raise DataError(f"{where}: non-positive price")
            if not (h >= max(o, c) and l <= min(o, c)):
                raise DataError(f"{where}: OHLC inconsistent (o={o} h={h} l={l} c={c})")
            if v < 0:
                raise DataError(f"{where}: negative volume")
            bars.append(Bar(symbol, session, calendar.close_utc(session), o, h, l, c, v))
    bars.sort(key=lambda b: b.session)
    return bars


def read_actions_csv(path: Path, symbol: str) -> list[CorporateAction]:
    if not path.exists():
        return []
    out: list[CorporateAction] = []
    with open(path, newline="", encoding="utf-8") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            where = f"{path.name}:{n}"
            action = row["action"].strip().lower()
            value = _dec(row["value"], where)
            if action not in ("dividend", "split"):
                raise DataError(f"{where}: unknown action {action!r}")
            if value <= 0:
                raise DataError(f"{where}: action value must be positive")
            out.append(CorporateAction(symbol, dt.date.fromisoformat(row["date"].strip()), action, value))
    out.sort(key=lambda a: (a.ex_date, a.action))
    return out


def load_market_data(data_dir: Path, universe: Universe, end: dt.date | None = None) -> MarketData:
    calendar = get_calendar(universe.calendar, universe.holidays or None)
    issues: list[str] = []
    bars: dict[str, list[Bar]] = {}
    actions: dict[str, list[CorporateAction]] = {}
    for sym in universe.symbols:
        path = data_dir / f"{sym}.csv"
        if not path.exists():
            issues.append(f"{sym}: no data file {path.name}; instrument skipped")
            continue
        raw = read_bars_csv(path, sym, calendar, issues)
        if end is not None:
            raw = [b for b in raw if b.session <= end]
        if not raw:
            issues.append(f"{sym}: no bars; instrument skipped")
            continue
        acts = [a for a in read_actions_csv(data_dir / f"{sym}.actions.csv", sym) if end is None or a.ex_date <= end]
        bars[sym] = with_returns(raw, acts)
        actions[sym] = acts
    if not bars:
        raise DataError(f"no usable data in {data_dir}")
    # Gaps inside each instrument's own date range: judged against the calendar when its holiday rules are
    # complete, otherwise against the sessions any other instrument traded (holidays unknown, e.g. XNSE).
    union = sorted({b.session for bs in bars.values() for b in bs})
    for sym, bs in bars.items():
        first, last = bs[0].session, bs[-1].session
        if calendar.rules_complete:
            expected = calendar.sessions(first, last)
        else:
            expected = [d for d in union if first <= d <= last]
        have = {b.session for b in bs}
        missing = [d for d in expected if d not in have]
        if missing:
            issues.append(f"{sym}: {len(missing)} missing sessions (first {missing[0]})")
    return MarketData(calendar.name, bars, actions, issues=issues)
