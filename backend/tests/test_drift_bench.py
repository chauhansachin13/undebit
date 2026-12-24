"""The drift bench's machinery must equal certify's functions: its vectorised detector, its k-curves for
today's rules and the certificate priors, its first-alarm search, its delays and its histories with errors.
And its report must turn the results into the right sentences."""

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


def _today_stops(labels, n0: int, k: int = 0) -> int:
    """Today's rules label by label: the label (1-based) at which autonomy stops, or one past the last."""
    for t, wrong in enumerate(labels, start=1):
        k += int(wrong)
        if not certified(k, n0 + t, 0.01, 0.05) or should_revoke(k, n0 + t, 0.01, 0.05):
            return t
    return len(labels) + 1


def _alarms(labels, state, c: float) -> int:
    for t, wrong in enumerate(labels, start=1):
        state = esr_update(state, bool(wrong), 0.01)
        if esr_statistic(state) >= c:
            return t
    return len(labels) + 1


def _sizes(streams: int, post: int, histories: int = 0) -> bench.Sizes:
    return bench.Sizes(
        streams,
        post,
        quiet_streams=0,
        quiet_horizon=0,
        arl_horizon=0,
        cert_streams=0,
        cert_horizon=0,
        histories=histories,
    )


def test_todays_rules_at_the_edge_of_the_certificate():
    kmax, kmin = bench.certify_kmax(700, 0.01, 0.05), bench.revoke_kmin(700, 0.01, 0.05)
    wrong = np.array([[True, True], [False, True], [False, False]])  # two streams: 1 and 2 wrong labels
    # from label 683 on the certificate allows one wrong label
    assert bench.today_stops(wrong, 682, 0, kmax, kmin).tolist() == [4, 2]
    assert bench.today_stops(wrong, 681, 0, kmax, kmin).tolist() == [1, 1]


def test_delay_table_equals_a_label_by_label_run(monkeypatch):
    monkeypatch.setattr(bench, "JUMP_RATES", (0.05,))
    monkeypatch.setattr(bench, "HISTORIES", (500, 2000))
    sizes = _sizes(streams=6, post=400)
    kmax, kmin = bench.certify_kmax(2400, 0.01, 0.05), bench.revoke_kmin(2400, 0.01, 0.05)
    rows = bench.run_delay(np.random.default_rng(9), sizes, kmax, kmin, 0.01, 0.05)
    rng = np.random.default_rng(9)  # the same draws again
    for row in rows:
        labels = (rng.random((sizes.post, sizes.streams)) < row.p1).T
        state = None
        for _ in range(row.n0 - 449):  # the detector starts at the certificate, not at the reset
            state = esr_update(state, False, 0.01)
        assert row.detector_at_jump == esr_statistic(state)
        assert row.today.tolist() == [_today_stops(x, row.n0) for x in labels]
        for c in bench.THRESHOLDS:
            assert row.esr[c].tolist() == [_alarms(x, state, c) for x in labels]
    assert rows[0].detector_at_jump == pytest.approx(25.44, abs=0.005)  # after 51 correct labels
    assert min(rows[0].today) < max(rows[0].today) <= sizes.post


def test_histories_with_errors_equal_a_label_by_label_run(monkeypatch):
    """Only streams that hold the certificate at the end and raised no alarm on the way count, and the detector
    starts again each time the certificate is earned."""
    n0, rng = 2000, np.random.default_rng(10)
    wrong = rng.random((n0, 14)) < 0.003
    wrong[:, :6] = False
    wrong[499, 1] = True  # loses the certificate at 500 and earns it again at 683
    wrong[1799, 2] = True  # stays certified; the detector sees the wrong label
    wrong[[0, 1], 3] = True  # wrong labels before the certificate count, but the detector never sees them
    wrong[1499:1502, 4] = True  # stays certified, but three in a row raise the drift alarm
    wrong[199:1800:200, 5] = True  # 9 wrong labels, far apart: no alarm, but one too many for a certificate
    monkeypatch.setattr(bench, "label_blocks", lambda *_: iter([wrong[:1200], wrong[1200:]]))
    k, states = bench.certified_histories(rng, 0.003, 14, n0, bench.certify_kmax(n0, 0.01, 0.05), 0.01)

    expected, kept = [], []
    for s in range(wrong.shape[1]):
        errors, holds, alarm, state = 0, False, False, [0.0] * 4
        for n in range(1, n0 + 1):
            label = bool(wrong[n - 1, s])
            errors += label
            held, holds = holds, certified(errors, n, 0.01, 0.05)
            state = esr_update(state, label, 0.01) if held and holds else [0.0] * 4
            alarm |= esr_statistic(state) >= bench.PROPOSED_C
        if holds and not alarm:
            kept.append(s)
            expected.append((errors, state))
    assert set(kept) & set(range(6)) == {0, 1, 2, 3}
    assert k.tolist() == [errors for errors, _ in expected]
    np.testing.assert_array_equal(states, np.array([state for _, state in expected]))


def test_delay_after_a_history_with_errors_equals_a_label_by_label_run(monkeypatch):
    monkeypatch.setattr(bench, "JUMP_RATES", (0.05, 0.03))
    monkeypatch.setattr(bench, "ERROR_HISTORIES", (900,))
    monkeypatch.setattr(bench, "HISTORY_CHUNK", 20)
    sizes = _sizes(streams=0, post=300, histories=50)  # batches of 20, 20 and 10
    kmax, kmin = bench.certify_kmax(1200, 0.01, 0.05), bench.revoke_kmin(1200, 0.01, 0.05)
    rows = bench.run_delay_with_errors(np.random.default_rng(11), sizes, kmax, kmin, 0.01)

    rng = np.random.default_rng(11)  # the same draws again
    expected: dict[float, list[tuple[int, int]]] = {0.05: [], 0.03: []}
    before = []
    for count in (20, 20, 10):
        k, states = bench.certified_histories(rng, bench.HISTORY_RATE, count, 900, kmax, 0.01)
        before += k.tolist()
        for p1, delays in expected.items():
            labels = (rng.random((sizes.post, len(k))) < p1).T
            for x, errors, state in zip(labels, k.tolist(), states, strict=True):
                delays.append((_today_stops(x, 900, errors), _alarms(x, state, 2000.0)))
    for row in rows:
        assert list(zip(row.today.tolist(), row.esr.tolist(), strict=True)) == expected[row.p1]
    assert [(r.p1, r.n0) for r in rows] == [(0.05, 900), (0.03, 900)]
    assert len(before) < 50 and set(before) == {
        0,
        1,
        2,
    }  # some lost the certificate; the others may have errors


def test_chance_that_todays_rules_stop_a_healthy_stratum():
    kmax, kmin = bench.certify_kmax(1449, 0.01, 0.05), bench.revoke_kmin(1449, 0.01, 0.05)
    chance = bench.today_stop_chance(0.003, 449, 1000, kmax, kmin)
    # up to label 682 a single wrong label ends the certificate
    alone = np.arange(1, 683 - 449)
    np.testing.assert_allclose(chance[: len(alone)], 1 - 0.997**alone, rtol=1e-12)
    wrong = np.random.default_rng(12).random((1000, 20_000)) < 0.003
    simulated = np.mean(bench.today_stops(wrong, 449, 0, kmax, kmin) <= 1000)
    assert chance[999] == pytest.approx(0.6016, abs=5e-5)
    assert abs(simulated - chance[999]) < 4 * np.sqrt(0.24 / 20_000)


def test_late_wrong_labels_equal_a_label_by_label_run(monkeypatch):
    eps, delays = 0.01, (0, 40, 150)
    sizes = bench.Sizes(20, 0, 20, 0, 0, cert_streams=60, cert_horizon=1200, histories=0)
    monkeypatch.setattr(bench, "LATE_BY", delays)
    curves = {
        name: bench.certify_kmax(sizes.cert_horizon, eps, 0.05, *prior)
        for name, prior in bench.PRIORS.items()
    }
    found = bench.run_late_labels(np.random.default_rng(13), sizes, curves, eps)

    wrong = np.random.default_rng(13).random((1200, 60)) < eps
    expected = {late: dict.fromkeys(bench.PRIORS, 0) for late in delays}
    for late in delays:
        for name, prior in bench.PRIORS.items():
            for s in range(60):
                k = n = 0
                for t in range(1200):
                    n += not wrong[t, s]
                    if t >= late and wrong[t - late, s]:
                        n, k = n + 1, k + 1
                    if certified(k, n, eps, 0.05, *prior):
                        expected[late][name] += 1
                        break
    assert found == expected
    assert expected[0]["tuned"] < expected[150]["tuned"]  # the correct labels run ahead of the wrong ones


def test_the_report_turns_results_into_the_right_sentences():
    """The report's arithmetic on made-up results with known medians."""

    def flat(x: float) -> np.ndarray:
        return np.full(11, x)

    today = np.array([10, 20, 30, 40, 50, 1390, 1400, 1500, 1600, 1805, 1900])
    alarm = np.array([200, 200, 200, 200, 200, 174, 100, 100, 100, 100, 100])
    res = bench.Results(
        bench.Sizes.make(20, quick=False),
        seed=1,
        quick=False,
        checks={"today": 1, "priors": 2, "kernel": 3},
        settled_state=bench.detector_after_correct_labels(5000, 0.01),
        delay=[bench.DelayRow(0.03, 5000, 45.06, today, {1000.0: flat(7), 2000.0: alarm, 5000.0: flat(9)})],
        delay_with_errors=[bench.ErrorHistoryRow(0.03, 5000, np.where(today == 1390, 718, today), flat(167))],
        healthy_stops={200: 0.4517, 1000: 0.6016},
        quiet={p: {c: flat(5) for c in bench.THRESHOLDS} for p in bench.QUIET_RATES},
        arl={1000.0: np.arange(980, 991), 2000.0: flat(2000), 5000.0: flat(100_001)},
        cert={
            0.0: {"uniform": flat(449), "tuned": flat(374)},
            0.01: {"uniform": np.array([600] + [20_001] * 9), "tuned": np.array([500, 700] + [20_001] * 8)},
        },
        needed={
            "uniform": [449, 683, 882, 1065, 1238, 1404],
            **{f"Beta(1, {b:g})": [417] * 6 for b in bench.PRIOR_B},
        },
        bounds=[(10, 50, 0.4, 0.6), (0, 449, 0.01, 0.0085)],
        break_even={200: 1, 1000: 4, 5000: 7},
        late={0: {"uniform": 20, "tuned": 20}, 200: {"uniform": 40, "tuned": 200}},
    )
    text = bench.render(res)
    assert "| 3% | 5,000 | 1,390 / 1,805 | 7 / 7 | 174 / 200 | 9 / 9 | 7 / 7 | 100 / 100 | 9 / 9 |" in text
    assert "| 3% | 5,000 | 11 | 718 [" in text
    assert "| 1,000 | 985 [983–987] | 985 | 0 | NO |" in text
    assert "| 2,000 | 2,000 [2,000–2,000] | 2,000 | 0 | yes |" in text
    assert "| 5,000 | 100,000 [100,000–100,000] | >100,000 | 11 | yes |" in text
    assert "| 0% | 449 [449–449] | 374 [374–374] | 1.000 [" in text
    assert "] | 0.100 [0.003–0.445] | 0.200 [0.025–0.556] |" in text
    assert "| 10 | 50 | 0.40000 | 0.60000 | +50.0% |" in text
    assert "| 0 | 449 | 0.01000 | 0.00850 | -15.0% |" in text
    assert "| no delay (decision order) | 0.100 [" in text
    assert "| 200 more decisions | 0.200 [" in text and "] | 1.000 [" in text

    flowing = " ".join(text.split())
    for sentence in (
        "one audited wrong payout stops autonomy at once, whatever the history (after a median of 35, 23 and 14 "
        "labels at 2%, 3% and 5%)",
        "After 5,000 correct labels: today's rules stop autonomy after 1,390 labels, about 13,900 decisions of "
        "which about 417 are wrong. With the drift alarm at c = 2,000 as well: 100 labels, about 1,000 decisions "
        "of which about 30 are wrong.",
        "After 5,000 labels with 0.3% errors: today's rules stop autonomy after 718 labels, about 7,180 decisions "
        "of which about 215 are wrong. With the drift alarm at c = 2,000 as well: 167 labels, about 1,670 "
        "decisions of which about 50 are wrong.",
        "loses its certificate within 200 labels with chance 45% and within 1,000 labels with chance 60% (exact)",
        "tighter for strata with no or few errors (up to 1 in 200, 4 in 1,000 and 7 in 5,000 labels) and looser",
    ):
        assert sentence in flowing


def test_a_quick_run_does_not_replace_the_published_report(monkeypatch, tmp_path, capsys):
    published = tmp_path / "reports" / "drift-bench.md"
    monkeypatch.setattr(bench, "DEFAULT_OUT", published)
    monkeypatch.setattr(bench, "run", lambda sizes, seed, quick, log: bench.Results(sizes, seed, quick))
    monkeypatch.setattr(bench, "render", lambda res: "quick" if res.quick else "full")
    assert bench.main(["--quick"]) == 0
    assert capsys.readouterr().out == "quick\n" and not published.exists()
    assert bench.main([]) == 0
    assert published.read_text() == "full"
    assert bench.main(["--quick", "--out", str(tmp_path / "other.md")]) == 0
    assert (tmp_path / "other.md").read_text() == "quick" and published.read_text() == "full"


def test_default_sizes_and_report_path():
    s = bench.Sizes.make(None, quick=False)
    assert (s.streams, s.post, s.quiet_streams, s.quiet_horizon) == (2000, 8000, 2000, 100_000)
    assert (s.arl_horizon, s.cert_streams, s.cert_horizon) == (100_000, 20_000, 20_000)
    assert s.histories == 10_000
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
    # errors in the history take up part of the certificate's room, so today's rules stop sooner; the alarm
    # is still faster
    mixed = {(r.p1, r.n0): r for r in res.delay_with_errors}
    assert set(mixed) == {(p1, n0) for p1 in bench.JUMP_RATES for n0 in (2000, 5000, 20000)}
    after_errors = mixed[(0.03, 5000)]
    assert np.median(after_errors.today) < 0.75 * np.median(long.today)
    assert np.median(after_errors.esr) < 0.5 * np.median(after_errors.today)
    assert res.healthy_stops == pytest.approx({200: 0.4517, 1000: 0.6016}, abs=5e-5)
    # the average run length at p = eps is at least c (cut runs count as the horizon)
    for c, first in res.arl.items():
        assert np.minimum(first, res.sizes.arl_horizon).mean() >= c
    # clean streams certify exactly when decisions_needed says
    clean = res.cert[0.0]
    assert set(clean["uniform"].tolist()) == {449} and set(clean["tuned"].tolist()) == {374}
    assert res.needed["uniform"] == [449, 683, 882, 1065, 1238, 1404]
    assert res.needed["Beta(1, 300)"] == [374, 629, 845, 1042, 1228, 1405]
    assert [res.needed[f"Beta(1, {b:g})"][0] for b in bench.PRIOR_B] == [417, 392, 374, 351]
    bounds = {(k, n): (uniform, tuned) for k, n, uniform, tuned in res.bounds}
    assert bounds[(0, 374)] == pytest.approx((0.01199, 0.00999), abs=5e-6)
    assert bounds[(10, 50)] == pytest.approx((0.38605, 0.65167), abs=5e-6)
    assert res.break_even == {200: 1, 1000: 4, 5000: 7}
    # counted as they arrive, late wrong labels let more strata at exactly eps be certified
    for prior in bench.PRIORS:
        counts = [res.late[late][prior] for late in bench.LATE_BY]
        assert counts == sorted(counts) and counts[-1] > 1.5 * counts[0]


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
