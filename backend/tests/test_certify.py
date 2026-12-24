import math
from itertools import pairwise

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scipy.special import betainc, betaln
from scipy.stats import beta as beta_dist
from scipy.stats import binom

from undebit.autonomy.certify import (
    DRIFT_MULTIPLIERS,
    anytime_upper_bound,
    certified,
    decisions_needed,
    esr_factors,
    esr_statistic,
    esr_update,
    log_e_value,
    should_revoke,
)

UNIFORM = (1.0, 1.0)
TUNED = (1.0, 300.0)  # Beta(1, 3/eps) truncated to (0, eps), at eps = 1%


def test_known_sample_sizes_match_the_research_table():
    # epsilon 1%, alpha 5%: 449 clean decisions (fixed-n Clopper-Pearson would claim 299)
    assert decisions_needed(0, 0.01, 0.05) == 449
    assert not certified(0, 448, 0.01, 0.05)
    assert certified(0, 449, 0.01, 0.05)
    assert decisions_needed(1, 0.01, 0.05) == 683
    assert decisions_needed(0, 0.02, 0.05) == 224


def test_labels_needed_for_the_uniform_and_the_tuned_prior():
    assert [decisions_needed(k, 0.01, 0.05) for k in range(6)] == [449, 683, 882, 1065, 1238, 1404]
    assert [decisions_needed(k, 0.01, 0.05, *UNIFORM) for k in range(6)] == [449, 683, 882, 1065, 1238, 1404]
    assert [decisions_needed(k, 0.01, 0.05, *TUNED) for k in range(6)] == [374, 629, 845, 1042, 1228, 1405]
    assert not certified(0, 373, 0.01, 0.05, *TUNED)
    assert certified(0, 374, 0.01, 0.05, *TUNED)
    # sensitivity to b: clean labels needed for Beta(1, b), b = 100, 200, 300, 500
    assert [decisions_needed(0, 0.01, 0.05, 1.0, b) for b in (100.0, 200.0, 300.0, 500.0)] == [
        417,
        392,
        374,
        351,
    ]
    # the tuned prior also decides whether a certificate is within n_max at all
    assert decisions_needed(0, 0.01, 0.05, *TUNED, n_max=400) == 374
    assert decisions_needed(0, 0.01, 0.05, n_max=400) is None


@pytest.mark.parametrize("prior", [UNIFORM, TUNED], ids=["uniform", "tuned"])
def test_closed_form_matches_numerical_integral(prior):
    from scipy import integrate

    a, b = prior
    for k, n, eps in [(0, 300, 0.01), (2, 900, 0.01), (3, 100, 0.05)]:
        norm = math.exp(betaln(a, b)) * betainc(a, b, eps)  # prior mass of (0, eps)

        def integrand(q, k=k, n=n, eps=eps, norm=norm):
            density = q ** (a - 1) * (1 - q) ** (b - 1) / norm
            return (q / eps) ** k * ((1 - q) / (1 - eps)) ** (n - k) * density

        value, _ = integrate.quad(integrand, 0, eps, limit=200)
        assert math.isclose(math.log(value), log_e_value(k, n, eps, a, b), rel_tol=1e-6)


@pytest.mark.parametrize("prior", [UNIFORM, TUNED], ids=["uniform", "tuned"])
def test_upper_bound_is_consistent_with_the_test(prior):
    for k, n in [(0, 300), (0, 1000), (1, 1000), (3, 1000), (5, 200)]:
        ub = anytime_upper_bound(k, n, 0.05, *prior)
        assert certified(k, n, ub + 1e-6, 0.05, *prior)
        assert not certified(k, n, ub - 1e-4, 0.05, *prior)
        # the anytime bound is wider than the one-look Clopper-Pearson bound
        assert ub > beta_dist.ppf(0.95, k + 1, n - k)


def test_the_tuned_prior_moves_the_displayed_bound_both_ways():
    """Tighter with no or few errors for the number of labels, looser beyond that."""
    assert anytime_upper_bound(0, 449, 0.05, *TUNED) < anytime_upper_bound(0, 449, 0.05) <= 0.01
    # few: the most errors among n labels for which the tuned bound is the tighter one
    for n, few in ((200, 1), (1000, 4), (5000, 7)):
        tighter = [
            anytime_upper_bound(k, n, 0.05, *TUNED) < anytime_upper_bound(k, n, 0.05) for k in range(20)
        ]
        assert tighter == [k <= few for k in range(20)]
    # a young stratum with many errors: 10 wrong of 50
    assert anytime_upper_bound(10, 50, 0.05) == pytest.approx(0.386, abs=1e-3)
    assert anytime_upper_bound(10, 50, 0.05, *TUNED) == pytest.approx(0.652, abs=1e-3)


@st.composite
def error_counts(draw):
    n = draw(st.integers(min_value=1, max_value=20_000))
    # half the cases near the budget's scale (few errors), half anywhere in 0..n
    k = draw(st.one_of(st.integers(min_value=0, max_value=min(n, 60)), st.integers(min_value=0, max_value=n)))
    return k, n


@pytest.mark.parametrize("prior", [UNIFORM, TUNED], ids=["uniform", "tuned"])
@settings(max_examples=150, deadline=None)
@given(kn=error_counts())
def test_upper_bound_is_the_smallest_certified_eps(prior, kn):
    k, n = kn
    ub = anytime_upper_bound(k, n, 0.05, *prior)
    if ub + 1e-6 < 1:
        assert certified(k, n, ub + 1e-6, 0.05, *prior)
    if ub - 1e-4 > 0:
        assert not certified(k, n, ub - 1e-4, 0.05, *prior)
    # one crossing: nothing below the bound is certified and everything above it is
    grid = [float(eps) for eps in np.geomspace(1e-7, 1 - 1e-9, 60)]
    for eps in grid:
        if eps < ub - 1e-9:
            assert not certified(k, n, eps, 0.05, *prior), (k, n, eps, ub)
        elif eps > ub + 1e-9:
            assert certified(k, n, eps, 0.05, *prior), (k, n, eps, ub)
    # the reason: the e-value stays below e up to (k + 1) / (n + 1) and rises with eps from there on
    start = (k + 1) / (n + 1)
    assert all(log_e_value(k, n, eps, *prior) < 1 for eps in grid if eps <= start)
    above = [log_e_value(k, n, eps, *prior) for eps in grid if eps >= start]
    assert all(y >= x - 1e-9 * max(1.0, abs(x)) for x, y in pairwise(above)), (k, n)


def test_revocation_fires_on_a_bad_stratum_and_not_on_a_good_one():
    assert should_revoke(10, 200, 0.01, 0.05)
    assert not should_revoke(0, 200, 0.01, 0.05)
    assert not should_revoke(2, 1000, 0.01, 0.05)


def _kmax(eps: float, alpha: float, n_max: int, rule: str, a: float = 1.0, b: float = 1.0) -> np.ndarray:
    """Largest number of errors at which the rule still certifies, for n = 0..n_max (-1 = never)."""
    n = np.arange(n_max + 1, dtype=float)
    out = np.full(n_max + 1, -1)
    target = math.log(1 / alpha)
    prior_mass = betaln(a, b) + math.log(betainc(a, b, eps))
    for k in range(0, 200):
        if rule == "naive":
            ok = binom.cdf(k, n.astype(int), eps) <= alpha
        else:
            kk = np.minimum(k, n)
            with np.errstate(divide="ignore", invalid="ignore"):
                le = (
                    betaln(a + kk, b + n - kk)
                    + np.log(betainc(a + kk, b + n - kk, eps))
                    - prior_mass
                    - kk * math.log(eps)
                    - (n - kk) * math.log1p(-eps)
                )
            ok = (le >= target) & (k <= n)
        out = np.where(ok, k, out)
    return out


@pytest.mark.slow
@pytest.mark.parametrize("tuned", [False, True], ids=["uniform", "tuned"])
def test_optional_stopping_simulation(tuned):
    """True error rate exactly at the budget: every certification is a false one."""
    eps, alpha, horizon, streams = 0.02, 0.05, 3000, 2000
    a, b = (1.0, 3 / eps) if tuned else (1.0, 1.0)
    kmax = _kmax(eps, alpha, horizon, "mixture", a, b)
    for n in (100, 500, 1000, 3000):  # the vectorised curve is the library's test
        if kmax[n] >= 0:
            assert certified(int(kmax[n]), n, eps, alpha, a, b)
        assert not certified(int(kmax[n]) + 1, n, eps, alpha, a, b)
    rng = np.random.default_rng(11)
    errors = np.cumsum(rng.random((streams, horizon)) < eps, axis=1, dtype=np.int32)
    n_index = np.arange(1, horizon + 1)
    rates = {}
    rates["naive"] = float(np.mean(np.any(errors <= _kmax(eps, alpha, horizon, "naive")[n_index], axis=1)))
    rates["mixture"] = float(np.mean(np.any(errors <= kmax[n_index], axis=1)))
    assert rates["naive"] > 0.10, rates  # re-checking a fixed-n bound is badly over-confident
    assert rates["mixture"] <= alpha, rates  # the e-process keeps its promise


# Drift alarm: the mixture e-SR e-detector


def test_drift_alarm_likelihood_ratios_have_mean_one_at_the_budget():
    for eps in (0.001, 0.01, 0.02, 0.05, 0.2):
        up, dn = esr_factors(eps)
        assert len(up) == len(dn) == len(DRIFT_MULTIPLIERS)
        for u, d in zip(up, dn, strict=True):
            assert u > 1 > d
            # E[L] = p q/eps + (1 - p)(1 - q)/(1 - eps) is 1 at p = eps ...
            assert math.isclose(eps * u + (1 - eps) * d, 1.0, rel_tol=1e-12)
            # ... below 1 inside the budget and above 1 outside it
            for p in (0.0, eps / 2, eps * 0.99):
                assert p * u + (1 - p) * d < 1.0
            assert min(2 * eps, 0.999) * u + (1 - min(2 * eps, 0.999)) * d > 1.0
    assert esr_factors(0.2)[0][-1] == pytest.approx(0.999 / 0.2)  # 10 * eps would be above 1


def test_drift_alarm_alternatives_must_be_above_the_budget():
    with pytest.raises(ValueError):
        esr_factors(0.01, (1.0,))
    with pytest.raises(ValueError):
        esr_factors(0.01, (0.5, 2.0))
    with pytest.raises(ValueError):
        esr_factors(0.01, ())
    with pytest.raises(ValueError):
        esr_factors(0.9995)  # every alternative is capped at 0.999, below eps
    with pytest.raises(ValueError):
        esr_update([0.0, 0.0], False, 0.01)  # the state must have one value per alternative
    for eps in (0.0, 1.0):
        with pytest.raises(ValueError):
            esr_factors(eps)
    with pytest.raises(ValueError):
        esr_statistic([])


def test_drift_alarm_takes_other_alternatives():
    # q = 4 eps and 20 eps at eps = 1%: M <- (q / eps) (M + 1) or (1 - q) / (1 - eps) (M + 1)
    state = esr_update(None, True, 0.01, (4.0, 20.0))
    assert state == pytest.approx([4.0, 20.0])
    state = esr_update(state, False, 0.01, (4.0, 20.0))
    assert state == pytest.approx([5 * 0.96 / 0.99, 21 * 0.80 / 0.99])


def test_all_correct_labels_settle_the_drift_statistic_and_a_short_burst_alarms():
    up, dn = esr_factors(0.01)
    assert esr_update(None, False, 0.01) == list(dn)  # M_1 = L_1 (0 + 1)
    assert esr_update(None, True, 0.01) == list(up)
    state = None
    for _ in range(5000):
        state = esr_update(state, False, 0.01)
    assert state == pytest.approx([98.0, 48.5, 23.75, 10.0], rel=1e-9)
    assert esr_statistic(state) == pytest.approx(45.0625, rel=1e-9)
    two = esr_update(esr_update(state, True, 0.01), True, 0.01)
    assert esr_statistic(two) == pytest.approx(645.0625, rel=1e-9)  # no alarm at c = 2,000
    three = esr_update(two, True, 0.01)
    assert esr_statistic(three) == pytest.approx(4095.0625, rel=1e-9)  # alarm at c = 2,000
    # a correct label pulls it back towards the settled value, not below it
    assert 45.0625 < esr_statistic(esr_update(three, False, 0.01)) < esr_statistic(three)


@settings(max_examples=100, deadline=None)
@given(labels=st.lists(st.sampled_from([(False, False), (False, True), (True, True)]), max_size=60))
def test_a_wrong_label_in_place_of_a_correct_one_never_lowers_the_drift_statistic(labels):
    """So independent labels at p = eps are the worst case among all streams in which each label's chance of
    being wrong, given the labels before it, is at most eps: they can be drawn with a wrong label wherever
    such a stream has one."""
    fewer = more = None
    for few, many in labels:  # many is wrong wherever few is
        fewer, more = esr_update(fewer, few, 0.01), esr_update(more, many, 0.01)
        assert all(x <= y for x, y in zip(fewer, more, strict=True))


@pytest.mark.slow
def test_drift_alarm_average_run_length_at_the_budget_is_at_least_c():
    """At p = eps, the worst case inside the budget, the mean number of labels to the first alarm is >= c.

    Runs that have not alarmed by the horizon count as the horizon, so the estimate is a lower bound."""
    eps, c, streams, horizon = 0.01, 100.0, 2000, 5000
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    rng = np.random.default_rng(20261221)
    m = np.zeros((streams, len(up)))
    first = np.full(streams, horizon)
    waiting = np.ones(streams, dtype=bool)
    for t in range(1, horizon + 1):
        wrong = rng.random(streams) < eps
        m = np.where(wrong[:, None], up, dn) * (m + 1.0)
        alarm = waiting & (m.mean(axis=1) >= c)
        first[alarm] = t
        waiting &= ~alarm
        if not waiting.any():
            break
    standard_error = first.std(ddof=1) / math.sqrt(streams)
    assert first.mean() - 3 * standard_error >= c, (first.mean(), standard_error)
