import math

import numpy as np
import pytest
from scipy.special import betainc, betaln
from scipy.stats import beta as beta_dist
from scipy.stats import binom

from undebit.autonomy.certify import (
    anytime_upper_bound,
    certified,
    decisions_needed,
    log_e_value,
    should_revoke,
)


def test_known_sample_sizes_match_the_research_table():
    # epsilon 1%, alpha 5%: 449 clean decisions (fixed-n Clopper-Pearson would claim 299)
    assert decisions_needed(0, 0.01, 0.05) == 449
    assert not certified(0, 448, 0.01, 0.05)
    assert certified(0, 449, 0.01, 0.05)
    assert decisions_needed(1, 0.01, 0.05) == 683
    assert decisions_needed(0, 0.02, 0.05) == 224


def test_closed_form_matches_numerical_integral():
    from scipy import integrate

    for k, n, eps in [(0, 300, 0.01), (2, 900, 0.01), (3, 100, 0.05)]:
        integrand = lambda q, k=k, n=n, eps=eps: (q / eps) ** k * ((1 - q) / (1 - eps)) ** (n - k) / eps  # noqa: E731
        value, _ = integrate.quad(integrand, 0, eps, limit=200)
        assert math.isclose(math.log(value), log_e_value(k, n, eps), rel_tol=1e-6)


def test_upper_bound_is_consistent_with_the_test():
    for k, n in [(0, 300), (0, 1000), (1, 1000), (3, 1000), (5, 200)]:
        ub = anytime_upper_bound(k, n, 0.05)
        assert certified(k, n, ub + 1e-6, 0.05)
        assert not certified(k, n, ub - 1e-4, 0.05)
        # the anytime bound is wider than the one-look Clopper-Pearson bound
        assert ub > beta_dist.ppf(0.95, k + 1, n - k)


def test_revocation_fires_on_a_bad_stratum_and_not_on_a_good_one():
    assert should_revoke(10, 200, 0.01, 0.05)
    assert not should_revoke(0, 200, 0.01, 0.05)
    assert not should_revoke(2, 1000, 0.01, 0.05)


def _kmax(eps: float, alpha: float, n_max: int, rule: str) -> np.ndarray:
    """Largest number of errors at which the rule still certifies, for n = 0..n_max (-1 = never)."""
    n = np.arange(n_max + 1, dtype=float)
    out = np.full(n_max + 1, -1)
    target = math.log(1 / alpha)
    for k in range(0, 200):
        if rule == "naive":
            ok = binom.cdf(k, n.astype(int), eps) <= alpha
        else:
            kk = np.minimum(k, n)
            with np.errstate(divide="ignore", invalid="ignore"):
                le = (
                    betaln(1 + kk, 1 + n - kk)
                    + np.log(betainc(1 + kk, 1 + n - kk, eps))
                    - math.log(eps)
                    - kk * math.log(eps)
                    - (n - kk) * math.log1p(-eps)
                )
            ok = (le >= target) & (k <= n)
        out = np.where(ok, k, out)
    return out


@pytest.mark.slow
def test_optional_stopping_simulation():
    """True error rate exactly at the budget: every certification is a false one."""
    eps, alpha, horizon, streams = 0.02, 0.05, 3000, 2000
    rng = np.random.default_rng(11)
    errors = np.cumsum(rng.random((streams, horizon)) < eps, axis=1, dtype=np.int32)
    n_index = np.arange(1, horizon + 1)
    rates = {}
    for rule in ("naive", "mixture"):
        kmax = _kmax(eps, alpha, horizon, rule)[n_index]
        rates[rule] = float(np.mean(np.any(errors <= kmax, axis=1)))
    assert rates["naive"] > 0.10, rates  # re-checking a fixed-n bound is badly over-confident
    assert rates["mixture"] <= alpha, rates  # the e-process keeps its promise
