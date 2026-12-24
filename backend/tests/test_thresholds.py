"""Decision thresholds with finite-sample guarantees: exact values, and Monte Carlo checks of both guarantees."""

import numpy as np
import pytest
from scipy.stats import beta, binom

from undebit.ml.thresholds import clopper_pearson, ltt_selective_threshold, np_threshold, rows_needed


def test_rows_needed_for_a_certified_miss_rate():
    assert rows_needed(0.05, 0.05) == 59
    assert rows_needed(0.02, 0.05) == 149


def test_np_threshold_needs_59_rows_and_then_uses_the_lowest_score():
    scores = list(np.random.default_rng(0).random(58))
    short = np_threshold(scores, 0.05, 0.05)
    assert not short.certified and short.threshold is None and short.rows_needed == 59
    scores.append(0.5)
    enough = np_threshold(scores, 0.05, 0.05)
    assert enough.certified and enough.j == 1 and enough.threshold == min(scores)


def test_np_threshold_uses_a_higher_order_statistic_with_more_rows():
    scores = np.linspace(0.0, 1.0, 200)
    r = np_threshold(scores, 0.05, 0.05)
    # The largest j with P(Binomial(200, 0.05) <= j - 1) <= 0.05 is 5, so the 5th smallest score is the cut-off.
    assert r.certified and r.j == 5 and r.threshold == pytest.approx(scores[4])


@pytest.mark.slow
def test_np_threshold_keeps_the_miss_rate_within_target_as_often_as_promised():
    rng = np.random.default_rng(1)
    a, b, n, runs = 4.0, 2.0, 120, 2000
    broken = 0
    for _ in range(runs):
        r = np_threshold(rng.beta(a, b, n), 0.05, 0.05)
        broken += float(beta.cdf(r.threshold, a, b)) > 0.05  # the true miss rate at this cut-off
    share = broken / runs
    # Exactly P(Binomial(120, 0.05) <= j - 1) = 0.0155 for j = 2: within the promised 5%, and as the theory says.
    exact = float(binom.cdf(np_threshold(np.arange(n), 0.05, 0.05).j - 1, n, 0.05))
    assert exact <= 0.05
    assert abs(share - exact) <= 4 * (exact * (1 - exact) / runs) ** 0.5


def test_ltt_returns_the_loosest_certified_threshold():
    # 1,000 rows: correct at confidence 0.9 and above, every tenth one wrong below. At a 5% target the test certifies
    # down to 0.9 (no errors in 900 rows) and stops at 0.8, where 10 errors in 1,000 rows would still be fine, but
    # the grid goes on to 0.7 where half the new rows are wrong.
    conf = np.concatenate([np.full(900, 0.95), np.full(100, 0.85), np.full(100, 0.75)])
    correct = np.concatenate(
        [np.ones(900, bool), np.tile([False] + [True] * 9, 10), np.tile([False, True], 50)]
    )
    r = ltt_selective_threshold(conf, correct, 0.05, 0.05, grid=[0.9, 0.8, 0.7])
    assert r.certified and r.threshold == 0.8 and r.answered == 1000 and r.errors == 10
    assert r.coverage == pytest.approx(1000 / 1100, abs=1e-4)


def test_ltt_answers_nothing_when_the_strictest_threshold_fails():
    conf = np.full(100, 0.99)
    r = ltt_selective_threshold(conf, np.zeros(100, bool), 0.05, 0.05)
    assert not r.certified and r.threshold is None
    with pytest.raises(ValueError, match="strict"):
        ltt_selective_threshold(conf, np.ones(100, bool), 0.05, 0.05, grid=[0.5, 0.9])


@pytest.mark.slow
def test_ltt_rarely_returns_a_threshold_with_too_many_errors():
    # Calibrated confidences, uniform on (0, 1): the answered error rate at threshold t is (1 - t) / 2, so with a 5%
    # target every threshold below 0.9 is wrong. The share of runs returning one must be at most delta.
    rng = np.random.default_rng(2)
    runs, bad = 400, 0
    for _ in range(runs):
        conf = rng.random(20_000)
        correct = rng.random(20_000) < conf
        r = ltt_selective_threshold(conf, correct, 0.05, 0.05)
        bad += r.threshold is not None and r.threshold < 0.9 - 1e-9
    assert bad / runs <= 0.05 + 3 * (0.05 * 0.95 / runs) ** 0.5


def test_clopper_pearson_known_value():
    lo, hi = clopper_pearson(16, 20)
    assert lo == pytest.approx(0.563, abs=1e-3) and hi == pytest.approx(0.943, abs=1e-3)
    assert clopper_pearson(0, 10)[0] == 0.0 and clopper_pearson(10, 10)[1] == 1.0
