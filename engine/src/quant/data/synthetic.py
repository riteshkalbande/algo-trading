"""Seeded synthetic daily data in the loader's CSV format, for tests and smoke runs.

Only `random.Random.random()` (Mersenne Twister, identical on every platform) and + - * / are used,
so the same seed writes byte-identical files on every machine. Normal draws use the Irwin-Hall
approximation (sum of 12 uniforms - 6) instead of gauss(), which would call libm functions.

Returns follow a regime-switching drift (up-trend / down-trend / flat), so a trend follower has
something to find; `trend_strength=0` gives a driftless random walk.
"""

from __future__ import annotations

import csv
import datetime as dt
import random
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

from .calendars import XNYS

CENT = Decimal("0.01")


def _price(x: float) -> Decimal:
    return Decimal(x).quantize(CENT, rounding=ROUND_HALF_EVEN)


def _z(rng: random.Random) -> float:
    s = 0.0
    for _ in range(12):
        s += rng.random()
    return s - 6.0


def generate(
    out_dir: Path,
    symbols: list[str],
    start: dt.date = dt.date(2000, 1, 3),
    n_sessions: int = 1500,
    seed: int = 7,
    trend_strength: float = 1.0,
    daily_vol: float = 0.012,
    switch_prob: float = 0.006,
    dividend_symbols: tuple[str, ...] = (),
    split: tuple[str, dt.date, int] | None = None,
) -> list[dt.date]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cal = XNYS()
    sessions: list[dt.date] = []
    d = start
    while len(sessions) < n_sessions:
        if cal.is_session(d):
            sessions.append(d)
        d += dt.timedelta(days=1)

    rng = random.Random(seed)
    drift_levels = (0.0008 * trend_strength, -0.0008 * trend_strength, 0.0)
    for k, sym in enumerate(symbols):
        vol = daily_vol * (0.6 + 0.2 * k)  # spread of volatilities across instruments
        regime = int(rng.random() * 3) % 3
        close = 100.0 * (0.5 + rng.random())
        rows, acts = [], []
        for i, s in enumerate(sessions):
            if rng.random() < switch_prob:
                regime = int(rng.random() * 3) % 3
            r = drift_levels[regime] + vol * _z(rng)
            ratio = 1
            if split is not None and split[0] == sym and s == split[1]:
                ratio = split[2]
                acts.append((s, "split", str(ratio)))
            div = 0.0
            if sym in dividend_symbols and i > 0 and i % 63 == 0:
                div = round(close * 0.004, 2)
                acts.append((s, "dividend", f"{div:.2f}"))
            prev = close / ratio
            gap = vol * 0.3 * _z(rng)
            opn = prev * (1.0 + gap)
            close = max(prev * (1.0 + r) - div / ratio, 0.05)
            hi = max(opn, close) * (1.0 + 0.004 * rng.random())
            lo = min(opn, close) * (1.0 - 0.004 * rng.random())
            vol_shares = int(1_000_000 * (0.5 + rng.random()))
            o, h, l, c = _price(opn), _price(hi), _price(lo), _price(close)
            h, l = max(h, o, c), min(l, o, c)
            rows.append((s.isoformat(), str(o), str(h), str(l), str(c), str(vol_shares)))
            close = float(c)
        with open(out_dir / f"{sym}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["date", "open", "high", "low", "close", "volume"])
            w.writerows(rows)
        if acts:
            with open(out_dir / f"{sym}.actions.csv", "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f, lineterminator="\n")
                w.writerow(["date", "action", "value"])
                w.writerows((a[0].isoformat(), a[1], a[2]) for a in acts)
    return sessions
