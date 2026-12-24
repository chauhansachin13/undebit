"""Decision thresholds with finite-sample guarantees (numpy and scipy only).

Two thresholds in Undebit used to be hand-picked: the fraud stop (flag when P(fraud) >= 0.25) and the confidence
below which the intent model abstains (0.55). These functions choose such cut-offs from held-out rows and say what
the choice guarantees:

- np_threshold: the Neyman-Pearson order-statistic rule (Tong, Feng and Li 2018, Science Advances 4(2): eaao1659,
  Proposition 1). With probability at least 1 - delta over the calibration rows, the true miss rate of the class
  that must be caught is at most miss_target.
- ltt_selective_threshold: Learn then Test (Angelopoulos, Bates, Candes, Jordan and Lei 2025, Annals of Applied
  Statistics 19(2): 1641-1662) with fixed-sequence testing. With probability at least 1 - delta, the error rate
  among the messages answered at the returned confidence threshold is at most error_target (the selective risk of
  Geifman and El-Yaniv 2017).

Both assume the calibration rows were not used in training and are drawn like the messages the threshold will see;
the guarantee is only as good as that match.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from scipy.stats import beta, binom


@dataclass(frozen=True)
class NPResult:
    threshold: float | None  # flag when score >= threshold; None when no threshold can be certified
    j: int | None  # the order statistic used (the j-th smallest must-catch score)
    n: int  # must-catch rows in the calibration sample
    certified: bool
    rows_needed: int  # the smallest n that can certify anything at this target and delta


@dataclass(frozen=True)
class LTTResult:
    threshold: float | None  # answer when confidence >= threshold; None when nothing could be certified
    coverage: float | None  # share of calibration rows answered at that threshold
    answered: int
    errors: int
    certified: bool


def rows_needed(miss_target: float, delta: float) -> int:
    """Fewest must-catch rows with which any threshold can be certified: even the lowest score must qualify,
    i.e. (1 - miss_target)^n <= delta (59 rows for 5% at 95% confidence)."""
    return math.ceil(math.log(delta) / math.log1p(-miss_target))


def np_threshold(scores: Sequence[float], miss_target: float, delta: float) -> NPResult:
    """The highest cut-off that keeps the miss rate of a must-catch class within miss_target.

    `scores` are the scores of held-out rows of that class; a row is caught when its score >= the threshold. With
    the j-th smallest score as the threshold, the true miss rate is F(s_(j)), distributed as Beta(j, n + 1 - j) for
    continuous scores, and P(F(s_(j)) > miss_target) = P(Binomial(n, miss_target) <= j - 1). The largest j for which
    that is at most delta gives the highest certified cut-off. Ties only lower the miss rate (rows at the threshold
    are caught), so they need no special case.
    """
    if not 0 < miss_target < 1 or not 0 < delta < 1:
        raise ValueError("miss_target and delta must be in (0, 1)")
    s = np.sort(np.asarray(scores, dtype=float))
    n = len(s)
    need = rows_needed(miss_target, delta)
    if n < need:
        return NPResult(None, None, n, False, need)
    js = np.arange(1, n + 1)
    ok = binom.cdf(js - 1, n, miss_target) <= delta  # true for j = 1 here, then false from some j on
    j = int(js[ok].max())
    return NPResult(float(s[j - 1]), j, n, True, need)


def ltt_selective_threshold(
    confidence: Sequence[float],
    correct: Sequence[bool],
    error_target: float,
    delta: float,
    grid: Sequence[float] | None = None,
) -> LTTResult:
    """The loosest confidence threshold whose error rate among answered rows is certified to be <= error_target.

    Thresholds are tested in a fixed order from strict to loose. At each one, H0 "the answered error rate is at least
    error_target" gets the exact binomial p-value P(Binomial(answered, error_target) <= errors); testing stops at the
    first p-value above delta (or when nothing is answered). Because the order is fixed before looking, the chance
    that any returned threshold is wrong is at most delta (fixed-sequence testing, LTT Proposition 3).
    """
    if not 0 < error_target < 1 or not 0 < delta < 1:
        raise ValueError("error_target and delta must be in (0, 1)")
    conf = np.asarray(confidence, dtype=float)
    ok = np.asarray(correct, dtype=bool)
    if conf.shape != ok.shape:
        raise ValueError("confidence and correct must have the same length")
    lambdas = [round(0.99 - 0.01 * i, 2) for i in range(90)] if grid is None else list(grid)
    if any(b > a for a, b in itertools.pairwise(lambdas)):
        raise ValueError("the grid must go from strict (high) to loose (low)")
    best: LTTResult | None = None
    for lam in lambdas:
        keep = conf >= lam
        answered = int(keep.sum())
        if answered == 0:
            break
        errors = int((keep & ~ok).sum())
        if binom.cdf(errors, answered, error_target) > delta:
            break
        best = LTTResult(float(lam), round(answered / len(conf), 4), answered, errors, True)
    return best or LTTResult(None, None, 0, 0, False)


def clopper_pearson(k: int, n: int, conf: float = 0.95) -> tuple[float, float]:
    """Exact confidence interval for a proportion (k successes in n)."""
    if n <= 0 or not 0 <= k <= n:
        raise ValueError("need 0 <= k <= n and n > 0")
    a = (1 - conf) / 2
    lo = 0.0 if k == 0 else float(beta.ppf(a, k, n - k + 1))
    hi = 1.0 if k == n else float(beta.ppf(1 - a, k + 1, n - k))
    return lo, hi
