"""Scan a 'volume-confirmed thrust' reversal signal over every training day (2016-2025), not just the event sample.

Signal on day t (all inputs known at t's close):
  in drawdown   min close of the last 20 sessions <= 80% of the high close of the 90 sessions before t
  thrust        r_t >= k * sigma_{t-1}, sigma = EWMA(32) daily vol of returns up to t-1
  volume        volume_t >= m * median(volume of the previous 30 sessions)
  off the low   close_t >= 1.05 * min close of the last 20 sessions
Outcome: return from t's close to the close 10 / 30 sessions later. Baseline: the same forward returns over all
drawdown days. A small (k, m) grid is printed to check the result is a plateau, not a peak.
"""

from __future__ import annotations

import csv
import math
import sys
from statistics import median

TRAIN_END = "2025-12-11"


def scan(path: str, start: str = "2016-06-01", end: str = TRAIN_END, verbose: bool = True, grid=None):
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    d = [r["date"] for r in rows]
    c = [float(r["close"]) for r in rows]
    v = [float(r["volume"]) for r in rows]
    n = len(c)
    ret = [0.0] + [c[i] / c[i - 1] - 1 for i in range(1, n)]
    var = [None] * n
    a = 2 / 33
    s2 = ret[1] ** 2
    for i in range(1, n):
        var[i] = s2  # variance known before day i's return
        s2 = a * ret[i] ** 2 + (1 - a) * s2
    out = {}
    for k, m in grid or [(2.0, 1.2)]:
        sig, base = [], []
        for i in range(120, n - 30):
            if not (start <= d[i] <= end):
                continue
            lo20 = min(c[i - 19:i + 1])
            hi90 = max(c[i - 90:i])  # before t: today's jump must not define the drawdown
            if lo20 > 0.8 * hi90:
                continue
            f10, f30 = c[i + 10] / c[i] - 1, c[i + 30] / c[i] - 1
            base.append((f10, f30))
            if ret[i] >= k * math.sqrt(var[i]) and v[i] >= m * median(v[i - 30:i]) and c[i] >= 1.05 * lo20:
                sig.append((d[i], ret[i], v[i] / median(v[i - 30:i]), f10, f30))
        # de-duplicate: a signal within 10 sessions of the previous one belongs to the same episode
        eps, last = [], None
        for s in sig:
            if last is None or d.index(s[0]) - d.index(last) > 10:
                eps.append(s)
            last = s[0]
        def stats(xs, j):
            ys = [x[j] for x in xs]
            return (sum(ys) / len(ys), sum(1 for y in ys if y > 0) / len(ys)) if ys else (float("nan"), float("nan"))
        out[(k, m)] = (len(eps), stats(eps, 3), stats(eps, 4), stats(base, 0), stats(base, 1), eps)
        if verbose:
            (n10, h10), (n30, h30) = stats(eps, 3), stats(eps, 4)
            (b10, bh10), (b30, bh30) = stats(base, 0), stats(base, 1)
            print(f"k={k} m={m}: {len(eps)} episodes | +10d avg {n10*100:+.1f}% up {h10*100:.0f}% | +30d avg {n30*100:+.1f}% "
                  f"up {h30*100:.0f}%   (all drawdown days: +10d {b10*100:+.1f}% / {bh10*100:.0f}%, +30d {b30*100:+.1f}% / {bh30*100:.0f}%)")
    return out


if __name__ == "__main__":
    path = sys.argv[1]
    start = sys.argv[2] if len(sys.argv) > 2 else "2016-06-01"
    end = sys.argv[3] if len(sys.argv) > 3 else TRAIN_END
    grid = [(k, m) for k in (1.5, 2.0, 2.5) for m in (1.0, 1.2, 1.5)]
    res = scan(path, start, end, grid=grid)
    print("\nepisodes at k=2.0, m=1.2 (date, day return, volume/median, +10d, +30d):")
    for e in res[(2.0, 1.2)][5]:
        print(f"  {e[0]}  {e[1]*100:+5.1f}%  vol {e[2]:.2f}x  +10d {e[3]*100:+6.1f}%  +30d {e[4]*100:+6.1f}%")
