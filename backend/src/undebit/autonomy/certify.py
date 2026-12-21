"""Anytime-valid certificates for "this kind of decision is wrong less than epsilon of the time".

Counters per stratum: n labelled decisions, k of them wrong. We want to act without a person only when
the data reject H0: error rate >= epsilon. The counters are re-checked after every new label, so a
fixed-n test such as a Clopper-Pearson bound would be invalid (optional stopping: re-checking it after
each label certifies a stratum whose true error rate equals the budget in about 23% of runs; see
tests/test_certify.py). Instead we use a one-sided beta-binomial mixture e-process:

    E_n = integral over q in (0, eps) of (q/eps)^k ((1-q)/(1-eps))^(n-k) dPi(q),   Pi = Beta(a, b) on (0, eps)
        = B(a+k, b+n-k) I_eps(a+k, b+n-k) / ( B(a, b) I_eps(a, b) eps^k (1-eps)^(n-k) )

Under H0 it is a non-negative supermartingale starting at 1, so by Ville's inequality
P(E_n ever reaches 1/alpha) <= alpha, no matter how often we look.

The mirror process (q over (eps, 1)) tests H0': error rate <= eps and is used to revoke autonomy.
"""

from __future__ import annotations

import math

import numpy as np
from scipy.special import betainc, betaln


def log_e_value(k: float, n: float, eps: float, a: float = 1.0, b: float = 1.0) -> float:
    """log E_n for H0: error rate >= eps (large values = evidence the rate is below eps)."""
    if not 0 < eps < 1:
        raise ValueError("eps must be in (0, 1)")
    if k < 0 or n < 0 or k > n:
        raise ValueError("need 0 <= k <= n")
    with np.errstate(divide="ignore"):
        post_mass = float(np.log(betainc(a + k, b + n - k, eps)))
        prior_mass = math.log(float(betainc(a, b, eps)))
    return float(
        betaln(a + k, b + n - k)
        - betaln(a, b)
        + post_mass
        - prior_mass
        - k * math.log(eps)
        - (n - k) * math.log1p(-eps)
    )


def log_e_value_above(k: float, n: float, eps: float) -> float:
    """log E_n for H0': error rate <= eps (large values = evidence the rate is above eps).

    Uniform prior on (eps, 1):  E_n = B(k+1, n-k+1) (1 - I_eps(k+1, n-k+1)) / ((1-eps) eps^k (1-eps)^(n-k)).
    """
    if not 0 < eps < 1:
        raise ValueError("eps must be in (0, 1)")
    if k < 0 or n < 0 or k > n:
        raise ValueError("need 0 <= k <= n")
    with np.errstate(divide="ignore"):
        upper_mass = float(np.log1p(-betainc(k + 1, n - k + 1, eps)))
    return float(
        betaln(k + 1, n - k + 1)
        + upper_mass
        - math.log1p(-eps)
        - k * math.log(eps)
        - (n - k) * math.log1p(-eps)
    )


def certified(k: int, n: int, eps: float, alpha: float) -> bool:
    """True when the evidence says the error rate is below eps (valid under continuous monitoring)."""
    return log_e_value(k, n, eps) >= math.log(1.0 / alpha)


def should_revoke(k: int, n: int, eps: float, alpha: float) -> bool:
    """True when the evidence says the error rate is above eps (valid under continuous monitoring)."""
    return n > 0 and log_e_value_above(k, n, eps) >= math.log(1.0 / alpha)


def anytime_upper_bound(k: int, n: int, alpha: float, tol: float = 1e-9) -> float:
    """Time-uniform (1 - alpha) upper confidence bound on the error rate: the smallest eps that would be
    certified. certified(k, n, eps, alpha) <=> anytime_upper_bound(k, n, alpha) <= eps."""
    if n == 0 or k >= n:
        return 1.0
    target = math.log(1.0 / alpha)
    lo, hi = (k + 1.0) / (n + 1.0), 1.0 - 1e-12
    if log_e_value(k, n, hi) < target:
        return 1.0
    while hi - lo > tol:
        mid = 0.5 * (lo + hi)
        if log_e_value(k, n, mid) >= target:
            hi = mid
        else:
            lo = mid
    return hi


def decisions_needed(k: int, eps: float, alpha: float, n_max: int = 200_000) -> int | None:
    """Smallest n at which a stratum with k errors would be certified (None if not within n_max)."""
    lo, hi = max(k, 1), n_max
    if not certified(k, hi, eps, alpha):
        return None
    while lo < hi:  # E_n grows with n for fixed k once n is large enough; binary search the first n
        mid = (lo + hi) // 2
        if certified(k, mid, eps, alpha):
            hi = mid
        else:
            lo = mid + 1
    # guard against non-monotone small-n behaviour: step back while still certified
    while lo > max(k, 1) and certified(k, lo - 1, eps, alpha):
        lo -= 1
    return lo
