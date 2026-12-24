"""Anytime-valid certificates for "this kind of decision is wrong less than epsilon of the time".

Counters per stratum: n labelled decisions, k of them wrong. We want to act without a person only when
the data reject H0: error rate >= epsilon. The counters are re-checked after every new label, so a
fixed-n test such as a Clopper-Pearson bound would be invalid (optional stopping: re-checking it after
each label certifies a stratum whose true error rate equals the budget in about 23% of runs; see
tests/test_certify.py). Instead we use a one-sided beta-binomial mixture e-process:

    E_n = integral over q in (0, eps) of (q/eps)^k ((1-q)/(1-eps))^(n-k) dPi(q),   Pi = Beta(a, b) on (0, eps)
        = B(a+k, b+n-k) I_eps(a+k, b+n-k) / ( B(a, b) I_eps(a, b) eps^k (1-eps)^(n-k) )

Under H0 it is a non-negative supermartingale starting at 1, so by Ville's inequality
P(E_n ever reaches 1/alpha) <= alpha, no matter how often we look. That holds for any mixing prior fixed
before the first counted label (Howard, Ramdas, McAuliffe and Sekhon 2021, arXiv:1810.08240, Lemma 2);
(a, b) only decides where the test is quickest (their Section 3.5). The default a = b = 1 is uniform on
(0, eps). Beta(1, 3/eps), tuned to strata that run at about eps/3, needs 374 clean labels instead of 449
at eps = 1%, alpha = 5%, and is slower when the true rate is close to eps.

A certificate that no longer holds is taken away. The mirror process (q over (eps, 1)), which tests H0': error
rate <= eps, needs far more wrong labels before it speaks (25 in 1,000, where the certificate is gone at 3), so
it decides nothing; drift_bench computes it as part of the rules before the drift alarm.

Both speak about the average error rate over the labels since the last reset, so a long clean history
hides a new, higher rate. The drift alarm (esr_update, esr_statistic) is a mixture Shiryaev-Roberts
e-detector fed by audit labels: it restarts its evidence at every label, so it reacts to a recent rise
whatever the history. While each label's chance of being wrong, given the labels before it, is at most
eps, false alarms come after at least c labels on average. Labels may depend on each other, but a run of
wrong labels counts as a rise even if the overall rate is within the budget.

What the callers must ensure for these promises to hold:
- Whether a decision gets a label, and when that label is counted, must not depend on whether the decision
  was right. So labels count in decision order up to the first unanswered one, and a case that a person
  takes over needs a label too. If wrong decisions are answered later than correct ones, or lose their
  label more often, certificates come too easily.
- alpha is per attempt. Every reset (n = k = 0) starts a new attempt: eps, alpha, a and b are fixed before
  its first label, and labels of decisions made before the reset stay out.
- The drift alarm is fed only audits of autonomous decisions that were drawn at random, never labels of
  cases picked for their risk or after a complaint.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
from scipy.special import betainc, betaln

# Alternatives of the drift alarm: error rates q = m * eps, weighted equally.
DRIFT_MULTIPLIERS: tuple[float, ...] = (2.0, 3.0, 5.0, 10.0)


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


def certified(k: int, n: int, eps: float, alpha: float, a: float = 1.0, b: float = 1.0) -> bool:
    """True when the evidence says the error rate is below eps (valid under continuous monitoring).

    (a, b) is the mixing prior, Beta(a, b) truncated to (0, eps); the default is uniform. It must be fixed
    before the first counted label: trying several priors on the same counts breaks the alpha promise."""
    return log_e_value(k, n, eps, a, b) >= math.log(1.0 / alpha)


def should_revoke(k: int, n: int, eps: float, alpha: float) -> bool:
    """True when the evidence says the error rate is above eps (valid under continuous monitoring)."""
    return n > 0 and log_e_value_above(k, n, eps) >= math.log(1.0 / alpha)


def anytime_upper_bound(
    k: int, n: int, alpha: float, a: float = 1.0, b: float = 1.0, tol: float = 1e-9
) -> float:
    """Time-uniform (1 - alpha) upper confidence bound on the error rate: the smallest eps that would be
    certified. certified(k, n, eps, alpha, a, b) <=> anytime_upper_bound(k, n, alpha, a, b) <= eps.

    (a, b) stay fixed while eps moves (the prior is truncated to (0, eps) for each eps). Up to
    eps = (k + 1) / (n + 1) the e-value E stays below e (so below 1/alpha for alpha < 1/e), so the bisection
    starts there. Above it E rises with eps for every prior with a <= 1 <= b (log E has slope at least
    1 / (eps max(E, 1))), so it crosses 1/alpha once. tests/test_certify.py checks both on random (k, n)
    for the uniform and the tuned prior."""
    if n == 0 or k >= n:
        return 1.0
    target = math.log(1.0 / alpha)
    lo, hi = (k + 1.0) / (n + 1.0), 1.0 - 1e-12
    if log_e_value(k, n, hi, a, b) < target:
        return 1.0
    while hi - lo > tol:
        mid = 0.5 * (lo + hi)
        if log_e_value(k, n, mid, a, b) >= target:
            hi = mid
        else:
            lo = mid
    return hi


def decisions_needed(
    k: int, eps: float, alpha: float, a: float = 1.0, b: float = 1.0, n_max: int = 200_000
) -> int | None:
    """Smallest n at which a stratum with k errors would be certified (None if not within n_max)."""
    lo, hi = max(k, 1), n_max
    if not certified(k, hi, eps, alpha, a, b):
        return None
    while lo < hi:  # E_n grows with n for fixed k once n is large enough; binary search the first n
        mid = (lo + hi) // 2
        if certified(k, mid, eps, alpha, a, b):
            hi = mid
        else:
            lo = mid + 1
    # guard against non-monotone small-n behaviour: step back while still certified
    while lo > max(k, 1) and certified(k, lo - 1, eps, alpha, a, b):
        lo -= 1
    return lo


def esr_factors(
    eps: float, multipliers: Sequence[float] = DRIFT_MULTIPLIERS
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """Likelihood ratios of one label for each alternative q = min(m * eps, 0.999) against eps.

    Returns (up, dn): up = q / eps for a wrong label, dn = (1 - q) / (1 - eps) for a correct one."""
    if not 0 < eps < 1:
        raise ValueError("eps must be in (0, 1)")
    if not multipliers:
        raise ValueError("need at least one alternative")
    qs = [min(m * eps, 0.999) for m in multipliers]
    if any(q <= eps for q in qs):
        raise ValueError("every alternative error rate min(m * eps, 0.999) must be above eps")
    return tuple(q / eps for q in qs), tuple((1.0 - q) / (1.0 - eps) for q in qs)


def esr_update(
    state: Sequence[float] | None,
    wrong: bool,
    eps: float,
    multipliers: Sequence[float] = DRIFT_MULTIPLIERS,
) -> list[float]:
    """Feed one label (in decision order) to the drift alarm; returns the new state, one value per
    alternative. None is a fresh detector (all zeros).

    Each alternative q runs the Shiryaev-Roberts recursion M <- L * (M + 1), where L is the label's
    likelihood ratio under q against eps (esr_factors). esr_statistic averages them; autonomy stops
    when the average reaches the threshold c, a number of labels.

    Why that is valid (Shin, Ramdas and Rinaldo 2023, "E-detectors: a nonparametric framework for
    sequential change detection", numbering of arXiv:2203.03532v4):
    - Let p be the chance that this label is wrong given all earlier labels (as in their Section 5.1).
      While p <= eps, E[L | earlier labels] = p q/eps + (1 - p)(1 - q)/(1 - eps) <= 1, with equality at
      p = eps. So p may change from label to label and labels may depend on each other, as long as p stays
      at or below eps. A low overall rate is not enough: wrong labels that come in runs have p above eps.
    - So each recursion is an SR e-detector (Definition 2.11, equation 13): E[M_T] <= E[T] for every
      stopping time T. The equal-weight mixture of e-detectors is again one (Proposition 2.3), and
      stopping the first time it reaches c gives an average run length to a false alarm of at least c
      labels (Theorem 2.4 with 1/alpha = c; the mixtures are Section 3).
    - Independent labels at p = eps are the worst case: a wrong label in place of a correct one never
      lowers the statistic.
    - With all-correct labels each value settles at dn / (1 - dn): at eps = 1% the statistic settles at
      45.06 (98.0, 48.5, 23.75 and 10.0). From there 2 wrong labels in a row give 645 (no alarm at
      c = 2,000) and 3 give 4,095 (alarm). The settled value grows like 0.465/eps, so c has to grow as
      eps shrinks: c = 20/eps is 2,000 at eps = 1%.
    """
    up, dn = esr_factors(eps, multipliers)
    factors = up if wrong else dn
    previous = [0.0] * len(factors) if state is None else state
    return [f * (m + 1.0) for f, m in zip(factors, previous, strict=True)]


def esr_statistic(state: Sequence[float]) -> float:
    """The drift alarm's value: the mean of the per-alternative e-SR values (see esr_update). Not their
    maximum, which is not an e-detector in general (Remark 3.1 of the paper)."""
    if not state:
        raise ValueError("empty detector state")
    return sum(state) / len(state)


def esr_clean_level(eps: float, multipliers: Sequence[float] = DRIFT_MULTIPLIERS) -> float:
    """The value the statistic settles at while every label is correct (45.06 at eps = 1%). A threshold at or below it
    would stop an agent that makes no mistakes."""
    _, dn = esr_factors(eps, multipliers)
    return sum(d / (1.0 - d) for d in dn) / len(dn)
