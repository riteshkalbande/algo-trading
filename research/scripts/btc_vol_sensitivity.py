"""Volatility sensitivity of the best crypto trend variants (research/hypotheses/A_trend_crypto_variants.md).

  target   vol-target sweep on real BTC (logged trials)
  sim      synthetic BTC histories with the noise scaled by k (not logged: synthetic data is not a trial on real data)

Usage (from engine/, PYTHONPATH=src):  python ../research/scripts/btc_vol_sensitivity.py target|sim <out.json>
"""

from __future__ import annotations

import datetime as dt
import json
import math
import random
import sys
from dataclasses import replace
from decimal import ROUND_HALF_EVEN, Decimal
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from crypto_variants import CONFIGS, FAST, stats  # noqa: E402

from quant.backtest.calibrate import calibrate  # noqa: E402
from quant.backtest.config import load_config  # noqa: E402
from quant.backtest.runner import run_backtest  # noqa: E402
from quant.core import detmath  # noqa: E402
from quant.data.bars import Bar, MarketData, with_returns  # noqa: E402
from quant.data.loader import load_market_data  # noqa: E402

ENGINE = Path(__file__).resolve().parents[2] / "engine"
D = dt.date.fromisoformat
VARIANTS = {"V0 baseline": {}, "V2 fast speeds": {"speeds": FAST}, "V3 + breakout": {"breakouts": (20, 40)}}
TARGETS = (0.10, 0.15, 0.20, 0.25, 0.30, 0.40)
KS = (0.5, 0.75, 1.0, 1.5, 2.0)
N_BOOT = 20
CENT = Decimal("0.01")
WINDOWS = {"2016-25": (D("2016-12-12"), D("2025-12-11")), "seen": (D("2025-12-12"), D("2026-12-11"))}

_BASE = None
_CAL: dict = {}


def base_cfg():
    global _BASE
    if _BASE is None:
        _BASE = load_config(CONFIGS["btc"])
    return _BASE


def variant_cfg(vname: str):
    """Variant config with its real-data calibration (train_end 2025-12-11), cached per process."""
    base = base_cfg()
    if vname not in _CAL:
        ov = VARIANTS[vname]
        trend = replace(base.trend, **ov)
        if "speeds" in ov:
            trend = replace(trend, ewmac_scalars={**trend.ewmac_scalars, "4_16": 7.5})
        cal = calibrate(replace(base, trend=trend), D("2025-12-11"))
        trend = replace(trend, ewmac_scalars=cal["ewmac_scalars"], tsmom_scalar=cal["tsmom_scalar"], fdm=cal["fdm"],
                        breakout_scalars=cal.get("breakout_scalars", {}))
        _CAL[vname] = replace(base, trend=trend, calibration=cal, sizing=replace(base.sizing, idm=cal["idm"]),
                              run=replace(base.run, train_end=D("2025-12-11")))
    return _CAL[vname]


def risk_summary(ro) -> dict:
    r = ro.result.risk or {}
    br = r.get("breakers", {})
    return {"breakers": br if isinstance(br, dict) else {}, "binds": r.get("constraint_binds", {})}


# ---------------------------------------------------------------- 1. vol-target sweep on real data
def target_job(args):
    vname, target, scaled, wname = args
    cfg = variant_cfg(vname)
    risk = cfg.risk
    if scaled:
        risk = replace(risk, max_position_risk=min(0.03, 0.01 * target / 0.15))
    start, end = WINDOWS[wname]
    cfg = replace(cfg, risk=risk, sizing=replace(cfg.sizing, vol_target=target),
                  run=replace(cfg.run, name="A_crypto_voltarget", start=start, end=end))
    ro = run_backtest(cfg, out_root=ENGINE / "results")
    s = stats(ro.result.equity)
    s.update(risk_summary(ro))
    return (vname, f"{target:.2f}", "scaled" if scaled else "owner", wname, s)


# ---------------------------------------------------------------- 2. synthetic volatility
def synth(real: list[Bar], k: float, seed: int | None) -> list[Bar]:
    """Scale each daily log-return's deviation from the period mean by k; optionally block-bootstrap the days."""
    n = len(real)
    lr = [detmath.log(float(real[i].close) / float(real[i - 1].close)) for i in range(1, n)]
    mu = sum(lr) / len(lr)
    # per-day shape: (log return, log open/prev close, log high/max(o,c), log low/min(o,c), volume)
    days = []
    for i in range(1, n):
        b, p = real[i], float(real[i - 1].close)
        o, c, h, l = float(b.open), float(b.close), float(b.high), float(b.low)
        days.append((lr[i - 1], detmath.log(o / p), detmath.log(h / max(o, c)), detmath.log(l / min(o, c)), b.volume))
    if seed is not None:  # stationary bootstrap (Politis-Romano), mean block 30
        rng = random.Random(seed)
        idx, j = [], rng.randrange(len(days))
        while len(idx) < len(days):
            idx.append(j)
            j = rng.randrange(len(days)) if rng.random() < 1.0 / 30 else (j + 1) % len(days)
        days = [days[j] for j in idx]
    out = [Bar(real[0].symbol, real[0].session, real[0].ts, real[0].open, real[0].high, real[0].low, real[0].close,
               real[0].volume)]
    prev = float(real[0].close)
    q = lambda x: Decimal(repr(x)).quantize(CENT, ROUND_HALF_EVEN)  # noqa: E731
    for i, (r, go, gh, gl, vol) in enumerate(days, start=1):
        c = prev * detmath.exp(mu + k * (r - mu))
        o = prev * detmath.exp(k * go)
        h = max(o, c) * detmath.exp(k * gh)
        lo = min(o, c) * detmath.exp(k * gl)
        b = real[i]
        out.append(Bar(b.symbol, b.session, b.ts, q(o), q(h), max(q(lo), CENT), q(c), vol))
        prev = float(q(c))
    return out


_REAL = None


def sim_job(args):
    global _REAL
    vname, k, seed = args
    cfg = variant_cfg(vname)
    if _REAL is None:
        _REAL = load_market_data(cfg.data_dir, cfg.universe, end=D("2025-12-11"))
    bars = synth(_REAL.bars["BTC"], k, seed)
    data = MarketData(_REAL.calendar_name, {"BTC": with_returns(bars, [])}, {})
    start, end = WINDOWS["2016-25"]
    run = replace(cfg.run, name="A_crypto_volsim", start=start, end=end)
    ro = run_backtest(replace(cfg, run=run), out_root=None, data=data)
    s = stats(ro.result.equity)
    # buy-and-hold over the same window, from the synthetic index
    tr = [b.tr for b in data.bars["BTC"] if start <= b.session <= end]
    lr = [tr[i] / tr[i - 1] - 1.0 for i in range(1, len(tr))]
    m = sum(lr) / len(lr)
    sd = math.sqrt(sum((x - m) ** 2 for x in lr) / (len(lr) - 1))
    s["bh_sharpe"] = round(m / sd * math.sqrt(365), 3)
    s["bh_vol"] = round(sd * math.sqrt(365), 3)
    s.update(risk_summary(ro))
    return (vname, f"{k:.2f}", "real" if seed is None else f"boot{seed}", s)


def main(mode: str, out_path: str) -> None:
    if mode == "target":
        jobs = [(v, t, sc, w) for v in VARIANTS for t in TARGETS for sc in (False, True) for w in WINDOWS
                if not (sc and t <= 0.15)]  # scaled == owner at or below 15 %
    else:
        jobs = [(v, k, s) for v in VARIANTS for k in KS for s in [None] + list(range(1, N_BOOT + 1))]
    out = []
    if mode == "target":  # one process: every run appends to the shared trial log
        for i, j in enumerate(jobs, 1):
            out.append(target_job(j))
            print(f"{i}/{len(jobs)}", flush=True)
    else:
        with Pool(16) as pool:
            for i, res in enumerate(pool.imap_unordered(sim_job, jobs, chunksize=2), 1):
                out.append(res)
                if i % 20 == 0 or i == len(jobs):
                    print(f"{i}/{len(jobs)}", flush=True)
    out.sort(key=lambda r: tuple(str(x) for x in r[:-1]))
    Path(out_path).write_text(json.dumps(out, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
