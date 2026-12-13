"""Fit Strategy H's rule scalars and per-horizon betas on data up to train_end only.

scalar_k = 10 / E|raw_k|   (pooled over instruments, like Strategy A)
beta_h   = Σ x·y / Σ x²   with x = x_h / 10 and y = R(t→t+h) / (σ_d √h), pooled OLS through the origin,
           using only pairs whose end t+h is on or before train_end.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import replace

from ...data.bars import MarketData
from .strategy import HORIZONS, HorizonConfig, HorizonStrategy

TARGET_ABS = 10.0


def calibrate_horizon(cfg: HorizonConfig, data: MarketData, train_end: dt.date, periods_per_year: int) -> dict:
    bars = {s: [b for b in data.bars[s] if b.session <= train_end] for s in data.symbols}
    probe = HorizonStrategy(cfg, periods_per_year)
    raws: dict[str, list[tuple[int, dict[str, float], float]]] = {}
    for sym, bs in bars.items():
        rows = []
        for i, b in enumerate(bs):
            probe.on_bar(b)
            raw = probe.raw_rules(sym)
            if raw is not None:
                rows.append((i, raw, probe._st[sym].vol.sigma_daily))
        if rows:
            raws[sym] = rows
    if not raws:
        raise ValueError("no instrument has enough history before train_end to calibrate Strategy H")

    names = cfg.rule_names
    scalars = {}
    for n in names:
        tot = cnt = 0
        for rows in raws.values():
            for _, raw, _ in rows:
                tot += abs(raw[n])
                cnt += 1
        scalars[n] = round(TARGET_ABS / (tot / cnt), 6) if tot > 0 else 1.0

    fitted = HorizonStrategy(replace(cfg, scalars=scalars), periods_per_year)
    betas, n_obs = {}, {}
    for h in HORIZONS:
        n = cfg.horizons[h]
        sxy = sxx = 0.0
        cnt = 0
        for sym, rows in raws.items():
            tr = [b.tr for b in bars[sym]]
            for i, raw, sd in rows:
                if i + n >= len(tr) or sd <= 0:
                    continue
                x = fitted.horizon_signals(raw)[h] / 10.0
                y = (tr[i + n] / tr[i] - 1.0) / (sd * math.sqrt(n))
                sxy += x * y
                sxx += x * x
                cnt += 1
        betas[h] = round(sxy / sxx, 6) if sxx > 0 else 0.0
        n_obs[h] = cnt
    return {"train_end": train_end.isoformat(), "scalars": scalars, "betas": betas, "n_obs": n_obs,
            "instruments": sorted(raws)}
