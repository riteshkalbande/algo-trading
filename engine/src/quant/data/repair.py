"""Vendor-artifact repairs applied at ingestion, each one logged. Never applied silently at load time.

Known Yahoo NSE artifacts (seen 2026-12):
  * split glitch: history is split-adjusted, but the first bars on/after a split's ex-date are divided by the
    ratio a second time (e.g. NIFTYBEES 2019-12-19/20 at 13.02 between 129.25 and 129.93). Detected only where
    the jump matches the recorded split ratio, then multiplied back (volume divided).
  * one-bar reversal spikes: an illiquid ETF's close jumps > 15 % and the next close returns to within 3 % of
    the pre-spike close (e.g. NIFTYBEES 2010-10-06, LTGILTBEES 2020-03-16). The bar is flattened to the
    previous close. Genuine moves (circuit days, crashes) do not reverse that precisely and are kept.
  * zero open/low: 2009-10 rows carry open = 0 and low = 0. Open is replaced by the previous close and low by
    min(open, close), so a fill there happens at a conservative proxy rather than at zero.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal

P4 = Decimal("0.0001")
Row = list  # [date, open, high, low, close, volume] as Decimal (volume int)


def _ratio(split_ratio: str) -> Decimal | None:
    try:
        num, den = split_ratio.split(":")
        return Decimal(num) / Decimal(den)
    except (ValueError, ArithmeticError):
        return None


def repair_split_glitches(rows: list[Row], splits: list[dict], max_bars: int = 5, tol: Decimal = Decimal("0.3")) -> list[str]:
    log = []
    index = {r[0]: i for i, r in enumerate(rows)}
    for s in splits:
        ratio = _ratio(s.get("ratio") or "")
        i = index.get(s["date"])
        if ratio is None or ratio == 1 or i is None or i == 0:
            continue
        prev_close = rows[i - 1][4]
        fixed = []
        j = i
        while j < len(rows) and j < i + max_bars:
            c = rows[j][4]
            looks_double = abs(c * ratio / prev_close - 1) < tol and abs(c / prev_close - 1) > Decimal("0.5")
            if not looks_double:
                break
            for k in (1, 2, 3, 4):
                rows[j][k] = (rows[j][k] * ratio).quantize(P4, rounding=ROUND_HALF_EVEN)
            rows[j][5] = int(Decimal(rows[j][5]) / ratio)
            fixed.append(rows[j][0])
            j += 1
        if fixed:
            log.append(f"split glitch {s['date']} ratio {s['ratio']}: rescaled {', '.join(fixed)}")
    return log


def repair_zero_prices(rows: list[Row]) -> list[str]:
    n_open = n_low = 0
    for i, r in enumerate(rows):
        if r[1] <= 0:
            r[1] = rows[i - 1][4] if i > 0 else r[4]
            n_open += 1
        if r[3] <= 0:
            r[3] = min(r[1], r[4])
            n_low += 1
        r[2] = max(r[2], r[1], r[4])
        r[3] = min(r[3], r[1], r[4])
    log = []
    if n_open:
        log.append(f"zero open replaced by previous close on {n_open} bars")
    if n_low:
        log.append(f"zero low replaced by min(open, close) on {n_low} bars")
    return log


def repair_reversal_spikes(rows: list[Row], jump: Decimal = Decimal("0.15"), back: Decimal = Decimal("0.03")) -> list[str]:
    fixed = []
    for i in range(1, len(rows) - 1):
        prev, cur, nxt = rows[i - 1][4], rows[i][4], rows[i + 1][4]
        if abs(cur / prev - 1) > jump and abs(nxt / prev - 1) < back:
            rows[i][1] = rows[i][2] = rows[i][3] = rows[i][4] = prev
            fixed.append(rows[i][0])
    return [f"one-bar reversal spike flattened on {', '.join(fixed)}"] if fixed else []
