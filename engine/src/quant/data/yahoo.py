"""Optional free daily history from Yahoo Finance's public chart endpoint. Research-grade only.

Runs only when you invoke `python -m quant fetch-yahoo`. Caveats, all recorded in the fetch log:
  * Yahoo OHLC is split-adjusted (not dividend-adjusted). We store it as the 'raw' series and record
    splits for information only, so splits are not applied twice. Dividends are written as actions.
  * Not survivorship-free and not point-in-time: fine for an ETF trend study, not for production.
  * Prices arrive as floats; they are rounded to 4 dp at ingestion, before anything else sees them.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import time
import urllib.parse
import urllib.request
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

from .repair import repair_reversal_spikes, repair_split_glitches, repair_zero_prices

URL = "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?{query}"
UA = "Mozilla/5.0 (compatible; research-backtest/1.0)"
P4 = Decimal("0.0001")


def _d(x: float) -> Decimal:
    return Decimal(repr(x)).quantize(P4, rounding=ROUND_HALF_EVEN)


def fetch_symbol(symbol: str, start: dt.date, end: dt.date, timeout: float = 30.0) -> dict:
    query = urllib.parse.urlencode({
        "period1": int(dt.datetime(start.year, start.month, start.day, tzinfo=dt.timezone.utc).timestamp()),
        "period2": int(dt.datetime(end.year, end.month, end.day, tzinfo=dt.timezone.utc).timestamp()) + 86400,
        "interval": "1d",
        "events": "div|split",
        "includeAdjustedClose": "true",
    })
    req = urllib.request.Request(URL.format(symbol=urllib.parse.quote(symbol), query=query), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.load(resp)
    err = payload.get("chart", {}).get("error")
    if err:
        raise RuntimeError(f"{symbol}: {err}")
    return payload["chart"]["result"][0]


def write_symbol(result: dict, symbol: str, out_dir: Path, end: dt.date | None = None) -> dict:
    """end: drop bars dated after it (the vendor window runs a day past end, which would include a partial bar)."""
    ts = result.get("timestamp") or []
    q = result["indicators"]["quote"][0]
    rows, fixed, skipped = [], 0, 0
    seen: set[str] = set()
    for i, t in enumerate(ts):
        vals = [q[k][i] for k in ("open", "high", "low", "close")]
        vol = q["volume"][i]
        if any(v is None for v in vals) or vol is None:
            skipped += 1
            continue
        day = dt.datetime.fromtimestamp(t, dt.timezone.utc).date().isoformat()
        if end is not None and day > end.isoformat():
            continue
        if day in seen:
            continue
        seen.add(day)
        o, h, l, c = (_d(v) for v in vals)
        rows.append([day, o, h, l, c, int(vol)])

    events = result.get("events", {}) or {}
    divs = sorted(events.get("dividends", {}).values(), key=lambda e: e["date"])
    splits = sorted(events.get("splits", {}).values(), key=lambda e: e["date"])
    split_info = [{"date": dt.datetime.fromtimestamp(e["date"], dt.timezone.utc).date().isoformat(), "ratio": e.get("splitRatio")}
                  for e in splits]
    repairs = repair_split_glitches(rows, split_info) + repair_zero_prices(rows) + repair_reversal_spikes(rows)
    for r in rows:
        if r[2] < max(r[1], r[4]) or r[3] > min(r[1], r[4]):
            fixed += 1
            r[2], r[3] = max(r[2], r[1], r[4]), min(r[3], r[1], r[4])
    rows = [(r[0], str(r[1]), str(r[2]), str(r[3]), str(r[4]), str(r[5])) for r in rows]

    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / f"{symbol}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["date", "open", "high", "low", "close", "volume"])
        w.writerows(rows)

    with open(out_dir / f"{symbol}.actions.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["date", "action", "value"])
        for e in divs:
            day = dt.datetime.fromtimestamp(e["date"], dt.timezone.utc).date().isoformat()
            if end is None or day <= end.isoformat():
                w.writerow([day, "dividend", str(_d(e["amount"]))])
    return {
        "symbol": symbol, "rows": len(rows), "first": rows[0][0] if rows else None, "last": rows[-1][0] if rows else None,
        "ohlc_fixed": fixed, "null_rows_skipped": skipped, "dividends": len(divs),
        "splits_already_in_prices": split_info, "repairs": repairs,
    }


def fetch_universe(symbols: list[tuple[str, str]], out_dir: Path, start: dt.date, end: dt.date, pause: float = 1.0) -> list[dict]:
    """symbols: (universe symbol, vendor ticker). Files are named by the universe symbol."""
    log = []
    for n, (sym, ticker) in enumerate(symbols):
        if n:
            time.sleep(pause)
        try:
            entry = write_symbol(fetch_symbol(ticker, start, end), sym, out_dir, end)
            entry["ticker"] = ticker
            log.append(entry)
        except Exception as exc:  # keep going; the log says what failed
            log.append({"symbol": sym, "error": f"{type(exc).__name__}: {exc}"})
    with open(out_dir / "_fetch_log.json", "w", encoding="utf-8") as f:
        json.dump({"source": "yahoo chart v8", "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(), "start": start.isoformat(),
                   "end": end.isoformat(), "symbols": log}, f, indent=2)
    return log
