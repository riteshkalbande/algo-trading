"""Named Strategy A presets: the baseline and the two crypto variants that passed their pre-registered test
(research/hypotheses/A_trend_crypto_variants.md, 2026-12-13).

A preset only sets which rules are in the blend. Forecast scalars and FDM still come from calibration on a training
window, so a preset needs its own calibration file (or `quant compare`, which calibrates each preset itself).

  baseline     EWMAC 8/32, 16/64, 32/128, 64/256 + 12-month TSMOM
  v2_fast      EWMAC 4/16, 8/32, 16/64, 32/128 + TSMOM        (64/256 dropped, 4/16 added)
  v3_breakout  baseline + continuous breakouts over 20 and 40 sessions

Evidence: crypto only (BTC and the 8-coin set, 2016-2025). V2/V3 beat the baseline by about +0.15 Sharpe, more so the
more volatile the market; not significant on their own. Untested on US and NSE ETFs.
"""

from __future__ import annotations

from .strategy import DEFAULT_EWMAC_SCALARS

PRESETS: dict[str, dict] = {
    "baseline": {},
    "v2_fast": {"speeds": [[4, 16], [8, 32], [16, 64], [32, 128]]},
    "v3_breakout": {"breakouts": [20, 40]},
}
LABELS = {
    "baseline": "Baseline (V0)",
    "v2_fast": "V2 fast speeds",
    "v3_breakout": "V3 + breakout",
}
# Carver (2015) scalar for EWMAC 4/16, used only until a calibration replaces it.
EXTRA_EWMAC_SCALARS = {"4_16": 7.5}


def apply_preset(trend_d: dict, name: str) -> dict:
    """Return the [strategy.trend] table with the preset applied. Keys set in the config win over the preset."""
    if name not in PRESETS:
        raise ValueError(f"unknown trend preset {name!r}; choose from {sorted(PRESETS)}")
    out = {**PRESETS[name], **trend_d}
    speeds = {f"{int(f)}_{int(s)}" for f, s in out.get("speeds", [])}
    if speeds - set(DEFAULT_EWMAC_SCALARS) and "ewmac_scalars" not in trend_d:
        out["ewmac_scalars"] = {**DEFAULT_EWMAC_SCALARS, **EXTRA_EWMAC_SCALARS}
    return out
