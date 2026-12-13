"""Cross-validation over a matrix of trial returns (rows = sessions, columns = configurations).

Every configuration is a full event-driven backtest, so its daily returns are already out-of-sample in the
causal sense; what these procedures measure is the *selection* step: if we had picked the best configuration
on part of the history, how would it have done on the rest?

  * purged K-fold / CPCV (López de Prado 2018, ch. 7 & 12): training rows within `purge` sessions before a
    test block (overlapping label horizon) and `embargo` sessions after it are dropped. CPCV with N groups and
    k test groups gives C(N, k) splits assembled into k/N·C(N, k) full out-of-sample paths.
  * CSCV probability of backtest overfitting (Bailey, Borwein, López de Prado & Zhu 2017).
  * walk-forward: rolling train / test windows with re-selection at each step.
"""

from __future__ import annotations

from itertools import combinations

from ..core.detmath import log
from .stats import sharpe_from_sums

Matrix = list[list[float]]  # matrix[config][t]


def _sums(col: list[float], rows) -> tuple[float, float, int]:
    s1 = s2 = 0.0
    n = 0
    for t in rows:
        x = col[t]
        s1 += x
        s2 += x * x
        n += 1
    return s1, s2, n


def _sr(col: list[float], rows) -> float:
    v = sharpe_from_sums(*_sums(col, rows))
    return v if v is not None else float("-inf")


def _best(matrix: Matrix, rows: list[int]) -> tuple[int, float]:
    """Index of the configuration with the highest Sharpe on `rows` (ties -> lowest index)."""
    best, best_sr = 0, float("-inf")
    for j, col in enumerate(matrix):
        sr = _sr(col, rows)
        if sr > best_sr:
            best, best_sr = j, sr
    return best, best_sr


def groups(n: int, n_groups: int) -> list[tuple[int, int]]:
    """Contiguous [start, end) blocks covering 0..n."""
    return [(n * g // n_groups, n * (g + 1) // n_groups) for g in range(n_groups)]


def train_rows(n: int, test_blocks: list[tuple[int, int]], purge: int, embargo: int) -> list[int]:
    banned = [False] * n
    for a, b in test_blocks:
        for t in range(max(0, a - purge), min(n, b + embargo)):
            banned[t] = True
    return [t for t in range(n) if not banned[t]]


def purged_kfold(n: int, k: int, purge: int, embargo: int) -> list[tuple[list[int], list[int]]]:
    out = []
    for a, b in groups(n, k):
        out.append((train_rows(n, [(a, b)], purge, embargo), list(range(a, b))))
    return out


def cpcv(matrix: Matrix, n_groups: int = 10, k_test: int = 2, purge: int = 21, embargo: int = 0) -> dict:
    """Selection-based combinatorial purged CV. Returns per-path Sharpe ratios (per period) and the splits."""
    n = len(matrix[0])
    blocks = groups(n, n_groups)
    splits = list(combinations(range(n_groups), k_test))
    chosen: dict[tuple[int, ...], int] = {}
    for sp in splits:
        rows = train_rows(n, [blocks[g] for g in sp], purge, embargo)
        chosen[sp] = _best(matrix, rows)[0]
    n_paths = k_test * len(splits) // n_groups
    # path p takes, for each group g, the p-th split (in order) that tests g
    by_group = {g: [sp for sp in splits if g in sp] for g in range(n_groups)}
    paths = []
    for p in range(n_paths):
        series = []
        picks = []
        for g in range(n_groups):
            sp = by_group[g][p]
            j = chosen[sp]
            picks.append(j)
            a, b = blocks[g]
            series.extend(matrix[j][a:b])
        s1 = s2 = 0.0
        for x in series:
            s1 += x
            s2 += x * x
        paths.append({"sharpe": sharpe_from_sums(s1, s2, len(series)), "configs": picks})
    return {"n_groups": n_groups, "k_test": k_test, "purge": purge, "embargo": embargo, "n_splits": len(splits),
            "paths": paths, "selected_counts": _counts(chosen.values(), len(matrix))}


def _counts(xs, n: int) -> list[int]:
    c = [0] * n
    for x in xs:
        c[x] += 1
    return c


def pbo_cscv(matrix: Matrix, n_blocks: int = 16) -> dict:
    """Probability of backtest overfitting by combinatorially symmetric CV.

    For every way of choosing half the blocks as in-sample, the in-sample best configuration's out-of-sample
    relative rank ω ∈ (0, 1) is recorded as the logit λ = ln(ω / (1 − ω)); PBO = P(λ ≤ 0), i.e. how often the
    in-sample winner is at or below the out-of-sample median."""
    n_cfg = len(matrix)
    n = len(matrix[0])
    blocks = groups(n, n_blocks)
    # per block, per config: (Σx, Σx², n)
    bs = [[_sums(col, range(a, b)) for (a, b) in blocks] for col in matrix]
    lambdas = []
    below = 0
    degraded = []
    for is_blocks in combinations(range(n_blocks), n_blocks // 2):
        is_set = set(is_blocks)
        is_sr, oos_sr = [], []
        for j in range(n_cfg):
            a1 = a2 = b1 = b2 = 0.0
            an = bn = 0
            for g in range(n_blocks):
                s1, s2, c = bs[j][g]
                if g in is_set:
                    a1 += s1
                    a2 += s2
                    an += c
                else:
                    b1 += s1
                    b2 += s2
                    bn += c
            x = sharpe_from_sums(a1, a2, an)
            y = sharpe_from_sums(b1, b2, bn)
            is_sr.append(x if x is not None else float("-inf"))
            oos_sr.append(y if y is not None else float("-inf"))
        star = max(range(n_cfg), key=lambda j: (is_sr[j], -j))
        x = oos_sr[star]
        less = sum(1 for j in range(n_cfg) if j != star and oos_sr[j] < x)
        ties = sum(1 for j in range(n_cfg) if j != star and oos_sr[j] == x)
        rank = 1 + less + 0.5 * ties  # 1..N
        w = rank / (n_cfg + 1)
        lam = log(w / (1.0 - w))
        lambdas.append(lam)
        if lam <= 0:
            below += 1
        degraded.append((is_sr[star], x))
    return {"n_blocks": n_blocks, "n_combinations": len(lambdas), "n_configs": n_cfg,
            "pbo": below / len(lambdas), "lambda_median": sorted(lambdas)[len(lambdas) // 2],
            "is_oos_pairs_sample": degraded[:: max(1, len(degraded) // 50)]}


def walk_forward(matrix: Matrix, train: int, test: int, step: int | None = None) -> dict:
    """Rolling re-selection: best config on the trailing `train` sessions, held for the next `test` sessions."""
    step = step or test
    n = len(matrix[0])
    oos: list[float] = []
    is_srs: list[float] = []
    picks = []
    t = train
    while t < n:
        j, sr = _best(matrix, list(range(t - train, t)))
        end = min(n, t + test)
        oos.extend(matrix[j][t:end])
        is_srs.append(sr)
        picks.append(j)
        t += step
    s1 = s2 = 0.0
    for x in oos:
        s1 += x
        s2 += x * x
    is_mean = sum(is_srs) / len(is_srs) if is_srs else None
    return {"train": train, "test": test, "steps": len(picks), "oos_sharpe": sharpe_from_sums(s1, s2, len(oos)),
            "is_sharpe_mean": is_mean, "picks": _counts(picks, len(matrix)), "oos_returns": oos}
