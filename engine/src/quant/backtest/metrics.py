"""Performance metrics. Outputs are rounded to 8 decimals so tiny libm differences in the one place we
need pow() (CAGR) cannot leak into the byte-identical result fingerprint.
"""

from __future__ import annotations

import math
from decimal import Decimal

TRADING_DAYS = 252
SQRT_252 = math.sqrt(TRADING_DAYS)

# Named stress windows (approximate peak-to-trough or calendar), per market calendar; reported when covered.
US_WINDOWS = {
    "gfc_2007_10_to_2009_03": ("2007-10-09", "2009-03-09"),
    "euro_debt_2011_07_to_2011_10": ("2011-07-22", "2011-10-03"),
    "q4_2018_selloff": ("2018-09-20", "2018-12-24"),
    "covid_crash_2020": ("2020-02-19", "2020-03-23"),
    "inflation_2022": ("2022-01-03", "2022-12-30"),
}
NSE_WINDOWS = {
    "gfc_2008_01_to_2008_10": ("2008-01-08", "2008-10-27"),
    "taper_tantrum_2013": ("2013-05-20", "2013-08-28"),
    "nifty_2015_16_drawdown": ("2015-03-04", "2016-02-29"),
    "covid_crash_2020": ("2020-01-14", "2020-03-23"),
    "correction_2024_09_to_2025_03": ("2024-09-27", "2025-03-03"),
}
CRYPTO_WINDOWS = {
    "bear_2018": ("2017-12-17", "2018-12-15"),
    "covid_crash_2020": ("2020-02-13", "2020-03-12"),
    "luna_collapse_2022": ("2022-05-05", "2022-06-18"),
    "bear_2021_11_to_2022_11": ("2021-11-10", "2022-11-21"),
}
CRISIS_WINDOWS = {"XNYS": US_WINDOWS, "XNSE": NSE_WINDOWS, "24x7": CRYPTO_WINDOWS}


def _r(x: float | None, nd: int = 8) -> float | None:
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return None
    return round(x, nd)


def _mean(xs: list[float]) -> float:
    t = 0.0
    for x in xs:
        t += x
    return t / len(xs)


def _std(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    t = 0.0
    for x in xs:
        t += (x - m) * (x - m)
    return math.sqrt(t / (len(xs) - 1))


def skew(xs: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    m = _mean(xs)
    m2 = m3 = 0.0
    for x in xs:
        d = x - m
        m2 += d * d
        m3 += d * d * d
    m2 /= n
    m3 /= n
    if m2 == 0:
        return None
    return m3 / (m2 * math.sqrt(m2))


def sharpe(rets: list[float], periods_per_year: int = TRADING_DAYS) -> float | None:
    sd = _std(rets)
    return None if sd == 0 else _mean(rets) / sd * math.sqrt(periods_per_year)


def sortino(rets: list[float], periods_per_year: int = TRADING_DAYS) -> float | None:
    down = 0.0
    for r in rets:
        if r < 0:
            down += r * r
    dd = math.sqrt(down / len(rets)) if rets else 0.0
    return None if dd == 0 else _mean(rets) / dd * math.sqrt(periods_per_year)


def max_drawdown(levels: list[float]) -> tuple[float, int, int]:
    """(max drawdown as a negative fraction, peak index, trough index)."""
    peak, peak_i, worst, w_peak, w_trough = levels[0], 0, 0.0, 0, 0
    for i, v in enumerate(levels):
        if v > peak:
            peak, peak_i = v, i
        dd = v / peak - 1.0
        if dd < worst:
            worst, w_peak, w_trough = dd, peak_i, i
    return worst, w_peak, w_trough


def monthly_returns(sessions: list[str], levels: list[float]) -> list[tuple[str, float]]:
    out, prev_level, cur_month, cur_level = [], levels[0], sessions[0][:7], levels[0]
    for s, v in zip(sessions, levels):
        m = s[:7]
        if m != cur_month:
            out.append((cur_month, cur_level / prev_level - 1.0))
            prev_level, cur_month = cur_level, m
        cur_level = v
    out.append((cur_month, cur_level / prev_level - 1.0))
    return out


def _window_return(sessions: list[str], levels: list[float], start: str, end: str) -> float | None:
    idx = [i for i, s in enumerate(sessions) if start <= s <= end]
    if len(idx) < 2 or sessions[0] > start or sessions[-1] < end:
        return None
    i0 = idx[0] - 1 if idx[0] > 0 else idx[0]
    return levels[idx[-1]] / levels[i0] - 1.0


def summarize(equity: list[dict], cost_totals: dict[str, Decimal] | None = None, after: str | None = None,
              until: str | None = None, periods_per_year: int = TRADING_DAYS, calendar: str = "XNYS") -> dict:
    """Metrics over sessions in (after, until]. The first kept row is the base level, so a sub-period
    starting `after` measures returns from that day's close."""
    rows = [e for e in equity if (after is None or e["session"] >= after) and (until is None or e["session"] <= until)]
    if len(rows) < 3:
        return {"days": len(rows), "note": "too few sessions"}
    sessions = [e["session"] for e in rows]
    nav = [float(e["nav"]) for e in rows]
    rets = [nav[i] / nav[i - 1] - 1.0 for i in range(1, len(nav))]
    ppy = periods_per_year
    sqrt_ppy = math.sqrt(ppy)
    years = len(rets) / ppy
    mdd, pk, tr = max_drawdown(nav)
    months = monthly_returns(sessions, nav)
    mrets = [m[1] for m in months]
    avg_nav = _mean(nav)
    traded = 0.0
    tcost = 0.0
    hcost = 0.0
    for e in rows:
        traded += float(e["traded"])
        tcost += float(e["trade_costs"])
        hcost += float(e["holding_costs"])
    gross = [float(e["gross"]) / float(e["nav"]) for e in rows]

    out = {
        "start": sessions[0], "end": sessions[-1], "days": len(rets), "years": _r(years, 4),
        "total_return": _r(nav[-1] / nav[0] - 1.0),
        "cagr": _r((nav[-1] / nav[0]) ** (1.0 / years) - 1.0) if years > 0 and nav[-1] > 0 else None,
        "ann_vol": _r(_std(rets) * sqrt_ppy),
        "sharpe": _r(sharpe(rets, ppy)),
        "sortino": _r(sortino(rets, ppy)),
        "max_drawdown": _r(mdd), "max_dd_peak": sessions[pk], "max_dd_trough": sessions[tr],
        "skew_daily": _r(skew(rets)), "skew_monthly": _r(skew(mrets)),
        "hit_rate_daily": _r(sum(1 for r in rets if r > 0) / len(rets)),
        "hit_rate_monthly": _r(sum(1 for r in mrets if r > 0) / len(mrets)),
        "worst_day": _r(min(rets)), "best_day": _r(max(rets)),
        "worst_month": _r(min(mrets)), "best_month": _r(max(mrets)),
        "turnover_ann": _r(traded / avg_nav / years) if years > 0 else None,  # traded notional / avg NAV per year
        "cost_drag_bps_ann": _r(tcost / avg_nav / years * 10000.0) if years > 0 else None,
        "holding_cost_bps_ann": _r(hcost / avg_nav / years * 10000.0) if years > 0 else None,
        "avg_gross_leverage": _r(_mean(gross)), "max_gross_leverage": _r(max(gross)),
        "crisis_windows": {},
    }
    bench = [e.get("bench_tr") for e in rows]
    if all(b is not None for b in bench):
        brets = [bench[i] / bench[i - 1] - 1.0 for i in range(1, len(bench))]
        out["benchmark"] = {
            "total_return": _r(bench[-1] / bench[0] - 1.0), "ann_vol": _r(_std(brets) * sqrt_ppy),
            "sharpe": _r(sharpe(brets, ppy)), "max_drawdown": _r(max_drawdown(bench)[0]),
            "skew_monthly": _r(skew([m[1] for m in monthly_returns(sessions, bench)])),
        }
        # correlation of daily returns with the benchmark
        ma, mb = _mean(rets), _mean(brets)
        cov = va = vb = 0.0
        for a, b in zip(rets, brets):
            cov += (a - ma) * (b - mb)
            va += (a - ma) * (a - ma)
            vb += (b - mb) * (b - mb)
        out["benchmark"]["correlation"] = _r(cov / math.sqrt(va * vb)) if va > 0 and vb > 0 else None
    for name, (a, b) in CRISIS_WINDOWS.get(calendar, {}).items():
        strat = _window_return(sessions, nav, a, b)
        if strat is None:
            continue
        entry = {"strategy": _r(strat)}
        if all(x is not None for x in bench):
            entry["benchmark"] = _r(_window_return(sessions, bench, a, b))
        out["crisis_windows"][name] = entry
    if cost_totals is not None:
        out["cost_totals"] = {k: str(v) for k, v in sorted(cost_totals.items())}
    return out
