"""The drift bench's machinery must equal certify's functions: its vectorised detector, its k-curves for
today's rules and the certificate priors, and its first-alarm search."""

import numpy as np
import pytest

from undebit.autonomy.certify import (
    certified,
    esr_factors,
    esr_statistic,
    esr_update,
    should_revoke,
)
from undebit.evals import drift_bench as bench


@pytest.mark.parametrize("eps", [0.01, 0.02])
def test_kernel_equals_esr_update_on_random_label_sequences(eps):
    rng = np.random.default_rng(3)
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    streams, labels = 16, 500
    wrong = rng.random((labels, streams)) < rng.uniform(0.0, 0.2, streams)
    state = np.zeros((streams, len(up)))
    reference = [None] * streams
    for row in wrong:
        state = bench.esr_step(state, row, up, dn)
        reference = [esr_update(s, bool(w), eps) for s, w in zip(reference, row, strict=True)]
        np.testing.assert_array_equal(state, np.array(reference))
        np.testing.assert_allclose(
            bench.esr_stat(state), [esr_statistic(s) for s in reference], rtol=1e-14, atol=0
        )
    assert bench.check_kernel(eps, np.random.default_rng(4)) == 24 * 600


def test_first_alarms_equal_a_label_by_label_detector():
    eps, streams, horizon, thresholds = 0.01, 12, 3000, (100.0, 1000.0)
    rng = np.random.default_rng(5)
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    wrong = rng.random((horizon, streams)) < rng.uniform(0.005, 0.05, streams)
    first = bench.first_alarms(np.zeros((streams, len(up))), [wrong], up, dn, thresholds, horizon + 1)
    for s in range(streams):
        state, expected = None, [horizon + 1] * len(thresholds)
        for t in range(horizon):
            state = esr_update(state, bool(wrong[t, s]), eps)
            for i, c in enumerate(thresholds):
                if expected[i] > horizon and esr_statistic(state) >= c:
                    expected[i] = t + 1
        assert first[:, s].tolist() == expected
    with pytest.raises(ValueError):
        bench.first_alarms(np.zeros((1, len(up))), [wrong[:, :1]], up, dn, (2.0, 1.0), horizon + 1)


def test_today_rule_curves_match_certified_and_should_revoke():
    eps, alpha, n_max = 0.01, 0.05, 6000
    kmax, kmin = bench.certify_kmax(n_max, eps, alpha), bench.revoke_kmin(n_max, eps, alpha)
    assert (kmax[448], kmax[449], kmax[682], kmax[683]) == (-1, 0, 0, 1)
    for n in range(0, n_max + 1, 13):
        if kmax[n] >= 0:
            assert certified(int(kmax[n]), n, eps, alpha)
        if kmax[n] + 1 <= n:
            assert not certified(int(kmax[n]) + 1, n, eps, alpha)
        if kmin[n] <= n:
            assert should_revoke(int(kmin[n]), n, eps, alpha)
        if kmin[n] >= 1:
            assert not should_revoke(int(kmin[n]) - 1, n, eps, alpha)
    assert bench.check_today_curves(kmax, kmin, eps, alpha, np.random.default_rng(6)) > 0


def test_tuned_prior_curve_matches_certified():
    eps, alpha, n_max = 0.01, 0.05, 6000
    tuned = bench.certify_kmax(n_max, eps, alpha, *bench.TUNED)
    assert bench.TUNED == (1.0, 300.0)
    assert (tuned[373], tuned[374], tuned[628], tuned[629]) == (-1, 0, 0, 1)
    assert not certified(1, 628, eps, alpha, *bench.TUNED)
    assert certified(1, 629, eps, alpha, *bench.TUNED)
    assert bench.check_certify_curve(tuned, eps, alpha, bench.TUNED, np.random.default_rng(7)) > 0


def test_the_curve_checks_catch_a_wrong_curve():
    eps, alpha, n_max = 0.01, 0.05, 2000
    kmax, kmin = bench.certify_kmax(n_max, eps, alpha), bench.revoke_kmin(n_max, eps, alpha)
    too_lenient = kmax.copy()
    too_lenient[449:] += 1
    with pytest.raises(AssertionError):
        bench.check_today_curves(too_lenient, kmin, eps, alpha, np.random.default_rng(8))
    too_late = kmin.copy()
    too_late[100:] += 1
    with pytest.raises(AssertionError):
        bench.check_today_curves(kmax, too_late, eps, alpha, np.random.default_rng(8))
    with pytest.raises(AssertionError):
        bench.check_certify_curve(kmax, eps, alpha, bench.TUNED, np.random.default_rng(8))


def test_default_sizes_and_report_path():
    s = bench.Sizes.make(None, quick=False)
    assert (s.streams, s.post, s.quiet_streams, s.quiet_horizon) == (2000, 8000, 2000, 100_000)
    assert (s.arl_horizon, s.cert_streams, s.cert_horizon) == (100_000, 20_000, 20_000)
    assert bench.DEFAULT_OUT.parent.name == "reports"
    assert (bench.DEFAULT_OUT.parent.parent / "backend" / "pyproject.toml").is_file()


@pytest.mark.slow
def test_quick_run_results():
    res = bench.run(bench.Sizes.make(None, quick=True), seed=1, quick=True, log=lambda _: None)
    by = {(r.p1, r.n0): r for r in res.delay}
    # a long clean history hides a jump from today's rules but not from the drift alarm
    long = by[(0.03, 5000)]
    assert np.median(long.esr[2000.0]) < 0.25 * np.median(long.today)
    # a young detector (51 labels since certification) starts below the settled value
    assert by[(0.03, 500)].settled and by[(0.03, 500)].detector_at_jump < by[(0.03, 2000)].detector_at_jump
    assert by[(0.03, 2000)].detector_at_jump == pytest.approx(45.0625, rel=1e-6)
    # the average run length at p = eps is at least c (cut runs count as the horizon)
    for c, first in res.arl.items():
        assert np.minimum(first, res.sizes.arl_horizon).mean() >= c
    # clean streams certify exactly when decisions_needed says
    clean = res.cert[0.0]
    assert set(clean["uniform"].tolist()) == {449} and set(clean["tuned"].tolist()) == {374}
    assert res.needed["uniform"] == [449, 683, 882, 1065, 1238, 1404]
    assert res.needed["Beta(1, 300)"] == [374, 629, 845, 1042, 1228, 1405]
    assert [res.needed[f"Beta(1, {b:g})"][0] for b in bench.PRIOR_B] == [417, 392, 374, 351]


@pytest.mark.slow
def test_quick_run_writes_the_report(tmp_path):
    out = tmp_path / "drift-bench.md"
    assert bench.main(["--quick", "--seed", "2", "--out", str(out)]) == 0
    text = out.read_text()
    for heading in (
        "## 1. The error rate jumps",
        "## 2. No change",
        "## 3. Average run length at p = eps",
        "## 4. The certificate's mixing prior",
        "## Checks",
    ):
        assert heading in text
    assert "Quick run" in text
    assert "| uniform | 449 | 683 | 882 | 1,065 | 1,238 | 1,404 |" in text
    assert "| Beta(1, 300) (tuned) | 374 | 629 | 845 | 1,042 | 1,228 | 1,405 |" in text
    assert "settle the statistic at 45.0625 (98.00, 48.50, 23.75, 10.00)" in text
