"""Gaussian hidden Markov model with diagonal covariances (Hamilton 1989), standard library only.

Only forward-filtered probabilities p(s_t | y_1..t) are exposed: smoothed probabilities or Viterbi
paths would use data after t. Fitting is Baum-Welch with per-step scaling and a fixed iteration
count (no convergence test, so the result never depends on a tolerance comparison). States are
ordered by the variance of feature 0 after every fit, which resolves label switching: the last
state is the high-variance ("stress") state.

All arithmetic is + - * / sqrt plus `quant.core.detmath` exp/log, so fits are bit-identical on any
IEEE-754 machine.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.detmath import exp, norm_logpdf_diag

VAR_FLOOR_FRAC = 1e-2  # a state's variance is floored at 1% of the sample variance (stops a state collapsing onto a point)


@dataclass(frozen=True)
class HMMParams:
    pi: tuple[float, ...]
    trans: tuple[tuple[float, ...], ...]
    means: tuple[tuple[float, ...], ...]
    vars: tuple[tuple[float, ...], ...]

    @property
    def k(self) -> int:
        return len(self.pi)


def _emissions(obs: list[list[float]], p: HMMParams) -> list[list[float]]:
    """Emission densities per step, each row rescaled by its max (the scale cancels in the normalised filter)."""
    out = []
    k = p.k
    for y in obs:
        lp = [norm_logpdf_diag(y, list(p.means[j]), list(p.vars[j])) for j in range(k)]
        m = max(lp)
        out.append([exp(v - m) for v in lp])
    return out


def forward_filter(obs: list[list[float]], p: HMMParams, start: list[float] | None = None) -> list[list[float]]:
    """p(s_t | y_1..t) for every t, starting from `start` (the filtered state before obs[0]) or π."""
    k = p.k
    b = _emissions(obs, p)
    out = []
    prev = start
    for t in range(len(obs)):
        if prev is None:
            pred = list(p.pi)
        else:
            pred = [0.0] * k
            for i in range(k):
                pi_ = prev[i]
                row = p.trans[i]
                for j in range(k):
                    pred[j] += pi_ * row[j]
        a = [pred[j] * b[t][j] for j in range(k)]
        s = 0.0
        for v in a:
            s += v
        if s <= 0.0:  # every state assigns ~0 density: fall back to the prediction
            a, s = pred, 1.0
        a = [v / s for v in a]
        out.append(a)
        prev = a
    return out


def filter_step(prev: list[float], y: list[float], p: HMMParams) -> list[float]:
    return forward_filter([y], p, start=prev)[0]


def _initial_params(obs: list[list[float]], k: int) -> HMMParams:
    """Deterministic start: split observations into k groups by feature-0 magnitude rank."""
    n = len(obs)
    d = len(obs[0])
    order = sorted(range(n), key=lambda t: (abs(obs[t][0]), t))
    groups = [order[(g * n) // k:((g + 1) * n) // k] for g in range(k)]
    means, vars_ = [], []
    for g in groups:
        m = [0.0] * d
        for t in g:
            for j in range(d):
                m[j] += obs[t][j]
        m = [x / len(g) for x in m]
        v = [0.0] * d
        for t in g:
            for j in range(d):
                dd = obs[t][j] - m[j]
                v[j] += dd * dd
        v = [max(x / len(g), 1e-12) for x in v]
        means.append(tuple(m))
        vars_.append(tuple(v))
    stay = 0.95
    trans = tuple(tuple(stay if i == j else (1.0 - stay) / (k - 1) for j in range(k)) for i in range(k))
    return HMMParams(tuple([1.0 / k] * k), trans, tuple(means), tuple(vars_))


def _order_by_variance(p: HMMParams) -> HMMParams:
    idx = sorted(range(p.k), key=lambda j: (p.vars[j][0], j))
    return HMMParams(tuple(p.pi[i] for i in idx), tuple(tuple(p.trans[i][j] for j in idx) for i in idx),
                     tuple(p.means[i] for i in idx), tuple(p.vars[i] for i in idx))


def fit(obs: list[list[float]], k: int = 2, iters: int = 50, init: HMMParams | None = None) -> HMMParams:
    """Baum-Welch with scaling. `init` warm-starts a walk-forward re-fit from the previous parameters."""
    n = len(obs)
    d = len(obs[0])
    if n < 10 * k:
        raise ValueError("too few observations to fit the HMM")
    floor = []
    for j in range(d):
        m = 0.0
        for y in obs:
            m += y[j]
        m /= n
        v = 0.0
        for y in obs:
            v += (y[j] - m) * (y[j] - m)
        floor.append(max(v / n * VAR_FLOOR_FRAC, 1e-12))
    p = init if init is not None and init.k == k else _initial_params(obs, k)
    for _ in range(iters):
        b = _emissions(obs, p)
        # forward (scaled)
        alpha = []
        scale = []
        prev = None
        for t in range(n):
            if prev is None:
                a = [p.pi[j] * b[t][j] for j in range(k)]
            else:
                a = [0.0] * k
                for i in range(k):
                    pi_ = prev[i]
                    row = p.trans[i]
                    for j in range(k):
                        a[j] += pi_ * row[j]
                a = [a[j] * b[t][j] for j in range(k)]
            s = 0.0
            for v in a:
                s += v
            if s <= 0.0:
                s = 1e-300
            a = [v / s for v in a]
            alpha.append(a)
            scale.append(s)
            prev = a
        # backward (same scaling)
        beta = [[1.0] * k for _ in range(n)]
        for t in range(n - 2, -1, -1):
            nb = [0.0] * k
            for i in range(k):
                row = p.trans[i]
                acc = 0.0
                for j in range(k):
                    acc += row[j] * b[t + 1][j] * beta[t + 1][j]
                nb[i] = acc / scale[t + 1]
            beta[t] = nb
        # E-step: state posteriors and expected transitions
        gamma = []
        for t in range(n):
            g = [alpha[t][j] * beta[t][j] for j in range(k)]
            s = 0.0
            for v in g:
                s += v
            gamma.append([v / s for v in g] if s > 0 else [1.0 / k] * k)
        xi = [[0.0] * k for _ in range(k)]
        for t in range(n - 1):
            for i in range(k):
                ai = alpha[t][i]
                row = p.trans[i]
                for j in range(k):
                    xi[i][j] += ai * row[j] * b[t + 1][j] * beta[t + 1][j] / scale[t + 1]
        # M-step
        pi_new = tuple(gamma[0])
        trans_new = []
        for i in range(k):
            s = 0.0
            for j in range(k):
                s += xi[i][j]
            trans_new.append(tuple(xi[i][j] / s if s > 0 else p.trans[i][j] for j in range(k)))
        means_new, vars_new = [], []
        for j in range(k):
            w = 0.0
            m = [0.0] * d
            for t in range(n):
                g = gamma[t][j]
                w += g
                for f in range(d):
                    m[f] += g * obs[t][f]
            if w <= 0.0:
                means_new.append(p.means[j])
                vars_new.append(p.vars[j])
                continue
            m = [x / w for x in m]
            v = [0.0] * d
            for t in range(n):
                g = gamma[t][j]
                for f in range(d):
                    dd = obs[t][f] - m[f]
                    v[f] += g * dd * dd
            means_new.append(tuple(m))
            vars_new.append(tuple(max(v[f] / w, floor[f]) for f in range(d)))
        p = HMMParams(pi_new, tuple(trans_new), tuple(means_new), tuple(vars_new))
    return _order_by_variance(p)
