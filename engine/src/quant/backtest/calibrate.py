"""Calibration on a training window only: forecast scalars, FDM and IDM.

Data after `train_end` is never loaded. The output file is referenced from the backtest config, its
contents enter the config hash, and the report splits metrics into in-sample / out-of-sample at
train_end so the calibrated period is never mistaken for evidence.
"""

from __future__ import annotations

import datetime as dt
import math

from ..core.hashing import hash_obj
from ..data.bars import MarketData
from ..data.loader import load_market_data
from ..data.snapshot import snapshot_hash
from ..strategies.trend import TrendStrategy
from .config import BacktestConfig

TARGET_ABS_FORECAST = 10.0
MIN_OVERLAP = 126


def _corr(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxy = sxx = syy = 0.0
    for x, y in zip(xs, ys):
        sxy += (x - mx) * (y - my)
        sxx += (x - mx) * (x - mx)
        syy += (y - my) * (y - my)
    if sxx == 0 or syy == 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def diversification_multiplier(corr: list[list[float]], cap: float | None = None) -> float:
    """1/√(wᵀρw) with equal weights; negative correlations floored at 0 (they're rarely stable)."""
    n = len(corr)
    w = 1.0 / n
    total = 0.0
    for i in range(n):
        for j in range(n):
            total += w * w * max(corr[i][j], 0.0)
    dm = 1.0 / math.sqrt(total)
    return min(dm, cap) if cap is not None else dm


def _corr_matrix(series: dict[str, list[float]], names: list[str]) -> list[list[float]]:
    m = [[1.0] * len(names) for _ in names]
    for i, a in enumerate(names):
        for j in range(i + 1, len(names)):
            c = _corr(series[a], series[names[j]])
            m[i][j] = m[j][i] = 0.0 if c is None else c
    return m


def calibrate(cfg: BacktestConfig, train_end: dt.date, data: MarketData | None = None) -> dict:
    if data is None:
        data = load_market_data(cfg.data_dir, cfg.universe, end=train_end)
    if any(b.session > train_end for bs in data.bars.values() for b in bs):
        raise ValueError("calibration data extends past train_end")

    from ..data.calendars import get_calendar

    probe = TrendStrategy(cfg.trend, periods_per_year=get_calendar(data.calendar_name).periods_per_year)
    names = cfg.trend.rule_names
    raw_by_sym: dict[str, dict[str, list[float]]] = {}
    for sym in data.symbols:
        series = {n: [] for n in names}
        for bar in data.bars[sym]:
            probe.on_bar(bar)
            raw = probe.raw_forecasts(sym)
            if raw is not None:
                for n in names:
                    series[n].append(raw[n])
        if series[names[0]]:
            raw_by_sym[sym] = series

    if not raw_by_sym:
        raise ValueError("no instrument has enough history before train_end to calibrate")

    # 1. Forecast scalars, pooled across instruments: scalar = 10 / E|raw|.
    scalars = {}
    for n in names:
        tot, cnt = 0.0, 0
        for series in raw_by_sym.values():
            for x in series[n]:
                tot += abs(x)
                cnt += 1
        scalars[n] = TARGET_ABS_FORECAST / (tot / cnt)

    # 2. FDM from the average (length-weighted) per-instrument correlation of capped, scaled forecasts.
    cap = cfg.trend.forecast_cap
    acc = [[0.0] * len(names) for _ in names]
    weight_sum = 0.0
    for series in raw_by_sym.values():
        scaled = {n: [max(-cap, min(cap, x * scalars[n])) for x in series[n]] for n in names}
        m = _corr_matrix(scaled, names)
        w = float(len(series[names[0]]))
        weight_sum += w
        for i in range(len(names)):
            for j in range(len(names)):
                acc[i][j] += w * m[i][j]
    fcorr = [[acc[i][j] / weight_sum for j in range(len(names))] for i in range(len(names))]
    fdm = diversification_multiplier(fcorr)

    # 3. IDM from pairwise instrument return correlations over common sessions.
    syms = sorted(raw_by_sym)
    rets = {s: {b.session: b.ret for b in data.bars[s] if b.ret is not None} for s in syms}
    known: list[float] = []
    pair: dict[tuple[str, str], float | None] = {}
    for i, a in enumerate(syms):
        for b in syms[i + 1:]:
            common = sorted(set(rets[a]) & set(rets[b]))
            c = _corr([rets[a][d] for d in common], [rets[b][d] for d in common]) if len(common) >= MIN_OVERLAP else None
            pair[(a, b)] = c
            if c is not None:
                known.append(c)
    fallback = sum(known) / len(known) if known else 0.5
    icorr = [[1.0] * len(syms) for _ in syms]
    for i, a in enumerate(syms):
        for j in range(i + 1, len(syms)):
            c = pair[(a, syms[j])]
            icorr[i][j] = icorr[j][i] = fallback if c is None else c
    idm = diversification_multiplier(icorr, cap=2.5) if len(syms) > 1 else 1.0

    ewmac = {}
    for f, s in cfg.trend.speeds:
        ewmac[f"{f}_{s}"] = round(scalars[f"ewmac_{f}_{s}"], 6)
    tsmom_name = f"tsmom_{cfg.trend.tsmom_lookback}"
    return {
        "method": "pooled E|raw| scalars; length-weighted forecast correlation FDM; pairwise return-correlation IDM (cap 2.5)",
        "train_end": train_end.isoformat(),
        "data_snapshot_hash": snapshot_hash(data),
        "trend_config_hash": hash_obj(cfg.trend.to_dict()),
        "instruments": syms,
        "ewmac_scalars": ewmac,
        "tsmom_scalar": round(scalars[tsmom_name], 6) if tsmom_name in scalars else cfg.trend.tsmom_scalar,
        "fdm": round(fdm, 6),
        "idm": round(idm, 6),
        "forecast_correlation": [[round(x, 4) for x in row] for row in fcorr],
    }
