"""Event study: volatility and volume around BTC trend reversals (training years only, 2015-12-12 .. 2025-12-11).

Events are picked by a fixed rule, not by eye:
  bottom   t0 = the lowest close within ±30 sessions, at least 20 % below the prior 90-session high close,
           and the close 30 sessions later is at least 20 % above the t0 close (a real reversal);
  failed   same shape (lowest close within ±30, ≥ 20 % below the 90-session high) but the next 30 sessions
           gain < 10 % (a bottom that did not become an uptrend) - the control group.
The 10 most recent bottoms form the sample. Measures, all causal (known at the close of the day measured):
  rv10_ratio   10-day realised vol / median 10-day realised vol of the previous 180 sessions
  vol_ratio    volume / median volume of the previous 30 sessions
  ret          close-to-close return
Usage (from engine/):  python ../research/scripts/btc_reversal_events.py ../data/crypto_btc_10y/BTC.csv
"""

from __future__ import annotations

import csv
import math
import sys
from statistics import median

TRAIN_END = "2025-12-11"


def load(path: str):
    rows = [r for r in csv.DictReader(open(path, encoding="utf-8")) if r["date"] <= TRAIN_END]
    d = [r["date"] for r in rows]
    c = [float(r["close"]) for r in rows]
    v = [float(r["volume"]) for r in rows]
    return d, c, v


def features(c, v):
    n = len(c)
    ret = [None] + [c[i] / c[i - 1] - 1.0 for i in range(1, n)]
    rv10 = [None] * n
    for i in range(10, n):
        rv10[i] = math.sqrt(sum(ret[j] ** 2 for j in range(i - 9, i + 1)) / 10)
    rvr = [None] * n
    for i in range(190, n):
        base = median(x for x in rv10[i - 180:i] if x is not None)
        rvr[i] = rv10[i] / base if base > 0 else None
    vr = [None] * n
    for i in range(30, n):
        base = median(v[i - 30:i])
        vr[i] = v[i] / base if base > 0 else None
    return ret, rvr, vr


def events(c):
    n = len(c)
    bottoms, failed = [], []
    for i in range(190, n - 30):
        lo = min(c[max(0, i - 30):i + 31])
        if c[i] != lo:
            continue
        hi90 = max(c[i - 90:i])
        if c[i] > 0.8 * hi90:
            continue
        fwd = c[i + 30] / c[i] - 1.0
        if fwd >= 0.20:
            bottoms.append(i)
        elif fwd < 0.10:
            failed.append(i)
    return bottoms, failed


def main(path: str) -> None:
    d, c, v = load(path)
    ret, rvr, vr = features(c, v)
    bottoms, failed = events(c)
    sample = bottoms[-10:]
    print(f"bottoms found: {len(bottoms)}, failed bottoms (control): {len(failed)}; sample = 10 most recent bottoms\n")
    print("event      | drop from 90d high | +30d | rv10/base at t0 | max vol/base t-5..t0 | rv10/base t+5..t+10 | vol/base t+1..t+10 avg")
    for i in sample + ["--"] + failed:
        if i == "--":
            print("control (failed bottoms):")
            continue
        drop = c[i] / max(c[i - 90:i]) - 1
        fwd = c[i + 30] / c[i] - 1
        mx_v = max(vr[j] for j in range(i - 5, i + 1))
        rv_after = sum(rvr[j] for j in range(i + 5, i + 11)) / 6
        v_after = sum(vr[j] for j in range(i + 1, i + 11)) / 10
        print(f"{d[i]} | {drop*100:6.1f}% | {fwd*100:+6.1f}% | {rvr[i]:5.2f} | {mx_v:5.2f} | {rv_after:5.2f} | {v_after:5.2f}")
    # average profile by day relative to t0
    print("\nprofile (mean over the 10 bottoms vs the control group): day, rv10/base, vol/base, cum return from t0")
    for k in (-20, -10, -5, -3, -1, 0, 1, 2, 3, 5, 7, 10, 15, 20):
        def avg(idx, arr):
            xs = [arr[i + k] for i in idx if arr[i + k] is not None]
            return sum(xs) / len(xs)
        cr_b = sum(c[i + k] / c[i] - 1 for i in sample) / len(sample)
        cr_f = sum(c[i + k] / c[i] - 1 for i in failed) / len(failed)
        print(f"t{k:+3d} | bottoms rv {avg(sample, rvr):4.2f} vol {avg(sample, vr):4.2f} ret {cr_b*100:+6.1f}% | "
              f"failed rv {avg(failed, rvr):4.2f} vol {avg(failed, vr):4.2f} ret {cr_f*100:+6.1f}%")


if __name__ == "__main__":
    main(sys.argv[1])
