"""Drift bench: Monte Carlo evidence for the drift alarm and for the certificate's mixing prior.

    python -m undebit.evals.drift_bench [--streams 2000] [--seed 20261221] [--out reports/drift-bench.md] [--quick]

A stream is one stratum's labels in decision order, each wrong with probability p, independently. At the
10% audit rate one label stands for about 10 autonomous decisions.

1. Delay. A certified stratum has n0 correct labels since its last reset, then its error rate jumps to
   p1. Labels from the jump until autonomy stops, under
   - today's rules: certified() turns false or should_revoke() fires, on the counts since the reset;
   - the drift alarm alone: esr_statistic reaches c. The detector starts when the stratum is certified,
     so at the jump it has seen n0 - decisions_needed(0) correct labels;
   - both together: whichever stops autonomy first.
2. False alarms. No change: labels until the drift alarm first fires, at error rates within the budget.
3. Average run length at p = eps, the worst case within the budget: it must be at least c.
4. The certificate's mixing prior, uniform against Beta(1, 3/eps) truncated to (0, eps): labels needed
   (decisions_needed), labels to the first certification and false certification at exactly eps under
   continuous monitoring, and the displayed upper bound.

Today's rules come from k-curves computed once with certify's closed forms, vectorised over n, and are
checked against certified() and should_revoke() at sampled (k, n) before any simulation. The simulated
detector uses certify.esr_factors and the arithmetic of certify.esr_update, and is checked against it.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from scipy.special import betainc, betaln
from scipy.stats import binomtest

from undebit.autonomy.certify import (
    DRIFT_MULTIPLIERS,
    anytime_upper_bound,
    certified,
    decisions_needed,
    esr_factors,
    esr_statistic,
    esr_update,
    should_revoke,
)

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_OUT = ROOT / "reports" / "drift-bench.md"
DEFAULT_SEED = 20261221

EPS, ALPHA, AUDIT_RATE = 0.01, 0.05, 0.10  # the defaults in config.py
UNIFORM = (1.0, 1.0)
TUNED = (1.0, float(round(3 / EPS)))  # Beta(1, 3/eps) on (0, eps): strata meant to run at about eps/3
PRIORS = {"uniform": UNIFORM, "tuned": TUNED}
THRESHOLDS = (1000.0, 2000.0, 5000.0)  # c, in labels (ascending)
PROPOSED_C = 2000.0
JUMP_RATES = (0.02, 0.03, 0.05)
HISTORIES = (500, 2000, 5000, 20000)
QUIET_RATES = (0.003, 0.005, 0.007, 0.010)
CERT_RATES = (0.0, 0.001, 0.002, 0.003, 0.005, 0.007)
PRIOR_B = (100.0, 200.0, 300.0, 500.0)
BOUND_POINTS = ((0, 374), (0, 449), (0, 1000), (1, 1000), (3, 1000), (5, 200), (0, 5000), (10, 5000))
SETTLED_AFTER = 10_000  # correct labels after which the detector state no longer changes
YOUNG = 1_000  # fewer correct labels than this since certification: the detector has not settled
CHUNK = 500  # streams per batch in the certification Monte Carlo (memory)


@dataclass(frozen=True)
class Sizes:
    streams: int  # delay table and average run length
    post: int  # labels simulated after the jump
    quiet_streams: int  # false-alarm table
    quiet_horizon: int
    arl_horizon: int
    cert_streams: int  # certification Monte Carlo
    cert_horizon: int

    @classmethod
    def make(cls, streams: int | None, quick: bool) -> Sizes:
        if quick:
            s = streams or 200
            return cls(s, 1_500, s, 5_000, 20_000, 10 * s, 3_000)
        s = streams or 2_000
        return cls(s, 8_000, s, 100_000, 100_000, 10 * s, 20_000)


# Today's rules: k-curves from certify's closed forms


def log_e_below(k: np.ndarray, n: np.ndarray, eps: float, a: float = 1.0, b: float = 1.0) -> np.ndarray:
    """certify.log_e_value over arrays: the same closed form in the same order of operations."""
    with np.errstate(divide="ignore"):
        post_mass = np.log(betainc(a + k, b + n - k, eps))
        prior_mass = math.log(float(betainc(a, b, eps)))
    return (
        betaln(a + k, b + n - k)
        - betaln(a, b)
        + post_mass
        - prior_mass
        - k * math.log(eps)
        - (n - k) * math.log1p(-eps)
    )


def log_e_above(k: np.ndarray, n: np.ndarray, eps: float) -> np.ndarray:
    """certify.log_e_value_above over arrays."""
    with np.errstate(divide="ignore"):
        upper_mass = np.log1p(-betainc(k + 1, n - k + 1, eps))
    return (
        betaln(k + 1, n - k + 1)
        + upper_mass
        - math.log1p(-eps)
        - k * math.log(eps)
        - (n - k) * math.log1p(-eps)
    )


def _bisect_k(
    n_max: int, accepts: Callable[[np.ndarray, np.ndarray], np.ndarray], *, accepts_small: bool
) -> np.ndarray:
    """For n = 0..n_max, the edge in k = 0..n of a test that is monotone in k at fixed n, found by one
    bisection over k run for every n at once. accepts_small: the largest accepted k (-1: none);
    otherwise the smallest accepted k (n + 1: none)."""
    n = np.arange(n_max + 1, dtype=float)
    small, large = np.full(n_max + 1, -1.0), n + 1.0  # brackets: small is on the low side, large on the high
    while (unsettled := large - small > 1).any():
        i = np.flatnonzero(unsettled)
        mid = np.floor((small[i] + large[i]) / 2)
        low_side = accepts(mid, n[i]) == accepts_small
        small[i] = np.where(low_side, mid, small[i])
        large[i] = np.where(low_side, large[i], mid)
    return (small if accepts_small else large).astype(np.int64)


def certify_kmax(n_max: int, eps: float, alpha: float, a: float = 1.0, b: float = 1.0) -> np.ndarray:
    """The largest k that certified(k, n, eps, alpha, a, b) accepts, for n = 0..n_max (-1: none).

    At fixed n the e-value falls as k rises (a wrong label instead of a correct one multiplies the
    integrand by q (1 - eps) / (eps (1 - q)) < 1), so the edge is found by bisection."""
    target = math.log(1.0 / alpha)
    return _bisect_k(n_max, lambda k, n: log_e_below(k, n, eps, a, b) >= target, accepts_small=True)


def revoke_kmin(n_max: int, eps: float, alpha: float) -> np.ndarray:
    """The smallest k at which should_revoke(k, n, eps, alpha) fires, for n = 0..n_max (n + 1: never).

    The mirror e-value rises with k at fixed n, so the same bisection applies."""
    target = math.log(1.0 / alpha)
    return _bisect_k(n_max, lambda k, n: log_e_above(k, n, eps) >= target, accepts_small=False)


def _sample_n(rng: np.random.Generator, n_max: int, samples: int) -> list[int]:
    fixed = [n for n in (0, 1, 373, 374, 448, 449, 682, 683, n_max) if n <= n_max]
    return sorted({*fixed, *(int(n) for n in rng.integers(0, n_max + 1, samples))})


def _k_near(rng: np.random.Generator, n: int, *edges: int) -> list[int]:
    ks = {e + d for e in edges for d in (-1, 0, 1)} | {int(rng.integers(0, n + 1))}
    return sorted(k for k in ks if 0 <= k <= n)


def check_today_curves(
    kmax: np.ndarray, kmin: np.ndarray, eps: float, alpha: float, rng: np.random.Generator, samples: int = 300
) -> int:
    """Raise unless the k-curves agree with certified() and should_revoke() at sampled (k, n), including
    both sides of each edge. Returns the number of (k, n) checked."""
    checked = 0
    for n in _sample_n(rng, len(kmax) - 1, samples):
        for k in _k_near(rng, n, int(kmax[n]), int(kmin[n])):
            if certified(k, n, eps, alpha) != (k <= kmax[n]):
                raise AssertionError(f"certification curve disagrees with certified() at k={k}, n={n}")
            if should_revoke(k, n, eps, alpha) != (k >= kmin[n]):
                raise AssertionError(f"revocation curve disagrees with should_revoke() at k={k}, n={n}")
            checked += 1
    return checked


def check_certify_curve(
    kmax: np.ndarray,
    eps: float,
    alpha: float,
    prior: tuple[float, float],
    rng: np.random.Generator,
    samples: int = 300,
) -> int:
    """Raise unless a certification curve agrees with certified(k, n, eps, alpha, a, b) at sampled (k, n)."""
    checked = 0
    for n in _sample_n(rng, len(kmax) - 1, samples):
        for k in _k_near(rng, n, int(kmax[n])):
            if certified(k, n, eps, alpha, *prior) != (k <= kmax[n]):
                raise AssertionError(f"curve for prior {prior} disagrees with certified() at k={k}, n={n}")
            checked += 1
    return checked


# The drift alarm, for many streams at once


def esr_step(state: np.ndarray, wrong: np.ndarray, up: np.ndarray, dn: np.ndarray) -> np.ndarray:
    """certify.esr_update for many streams: state is (streams, alternatives), wrong is (streams,)."""
    return np.where(wrong[:, None], up, dn) * (state + 1.0)


def esr_stat(state: np.ndarray) -> np.ndarray:
    """certify.esr_statistic for many streams."""
    return state.mean(axis=1)


def detector_after_correct_labels(count: int, eps: float) -> list[float]:
    """The detector's state after `count` correct labels from a fresh start (computed with esr_update)."""
    state = [0.0] * len(DRIFT_MULTIPLIERS)
    for _ in range(count):
        state = esr_update(state, False, eps)
    return state


def check_kernel(eps: float, rng: np.random.Generator, streams: int = 24, labels: int = 600) -> int:
    """Raise unless esr_step / esr_stat equal esr_update / esr_statistic on random label sequences."""
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    wrong = rng.random((labels, streams)) < rng.uniform(0.0, 0.15, streams)
    state = np.zeros((streams, len(up)))
    reference: list[list[float] | None] = [None] * streams
    for row in wrong:
        state = esr_step(state, row, up, dn)
        reference = [esr_update(s, bool(w), eps) for s, w in zip(reference, row, strict=True)]
        stats = [esr_statistic(s) for s in reference if s is not None]
        if not np.array_equal(state, np.array(reference)) or not np.allclose(
            esr_stat(state), stats, rtol=1e-14, atol=0.0
        ):
            raise AssertionError("the vectorised detector disagrees with certify.esr_update")
    return streams * labels


def first_true(mask: np.ndarray, never: int) -> np.ndarray:
    """The 1-based index of the first True along axis 0 (time) for each stream; `never` where none."""
    return np.where(mask.any(axis=0), mask.argmax(axis=0) + 1, never)


def label_blocks(
    rng: np.random.Generator, p: float, streams: int, horizon: int, block: int = 2_000
) -> Iterator[np.ndarray]:
    """Wrong-label indicators with probability p, as time-major (labels, streams) blocks, horizon labels."""
    done = 0
    while done < horizon:
        size = min(block, horizon - done)
        yield rng.random((size, streams)) < p
        done += size


def first_alarms(
    state: np.ndarray,
    blocks: Iterable[np.ndarray],
    up: np.ndarray,
    dn: np.ndarray,
    thresholds: Sequence[float],
    never: int,
) -> np.ndarray:
    """Run the detector from `state` over time-major blocks of wrong-label indicators. Returns, for each
    threshold (ascending) and stream, the label (1-based) at which the statistic first reaches it, or
    `never`. Stops early once every stream has reached the largest threshold."""
    if list(thresholds) != sorted(thresholds):
        raise ValueError("thresholds must be ascending")
    c = np.asarray(thresholds, dtype=float)[:, None]
    first = np.full((len(thresholds), state.shape[0]), never, dtype=np.int64)
    t = 0
    for block in blocks:
        for wrong in block:
            t += 1
            state = esr_step(state, wrong, up, dn)
            hit = (esr_stat(state) >= c) & (first == never)
            if hit.any():
                first[hit] = t
                if (first[-1] != never).all():
                    return first
    return first


# The four experiments


@dataclass
class DelayRow:
    p1: float
    n0: int
    detector_at_jump: float
    today: np.ndarray
    esr: dict[float, np.ndarray]
    settled: dict[float, np.ndarray] = field(default_factory=dict)  # same streams, detector settled


def run_delay(
    rng: np.random.Generator, sizes: Sizes, kmax: np.ndarray, kmin: np.ndarray, eps: float, alpha: float
) -> list[DelayRow]:
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    n_cert = decisions_needed(0, eps, alpha)
    if n_cert is None or min(HISTORIES) <= n_cert:
        raise ValueError("every history must hold a certificate before the jump")
    settled = np.asarray(detector_after_correct_labels(SETTLED_AFTER, eps))
    never = sizes.post + 1
    rows = []
    for p1 in JUMP_RATES:
        for n0 in HISTORIES:
            wrong = rng.random((sizes.post, sizes.streams)) < p1
            k = np.cumsum(wrong, axis=0, dtype=np.int32)
            n = n0 + np.arange(1, sizes.post + 1)
            stopped = (k > kmax[n][:, None]) | (k >= kmin[n][:, None])
            start = detector_after_correct_labels(n0 - n_cert, eps)
            alarms = first_alarms(np.tile(start, (sizes.streams, 1)), [wrong], up, dn, THRESHOLDS, never)
            row = DelayRow(
                p1,
                n0,
                esr_statistic(start),
                first_true(stopped, never),
                dict(zip(THRESHOLDS, alarms, strict=True)),
            )
            if n0 - n_cert < YOUNG:  # also run a settled detector on the same labels
                again = first_alarms(np.tile(settled, (sizes.streams, 1)), [wrong], up, dn, THRESHOLDS, never)
                row.settled = dict(zip(THRESHOLDS, again, strict=True))
            rows.append(row)
    return rows


def run_quiet(
    rng: np.random.Generator, streams: int, horizon: int, rates: Sequence[float], eps: float
) -> dict[float, dict[float, np.ndarray]]:
    """Labels to the first alarm of a fresh detector at constant error rates (no change)."""
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    out = {}
    for p in rates:
        state = np.zeros((streams, len(up)))
        alarms = first_alarms(state, label_blocks(rng, p, streams, horizon), up, dn, THRESHOLDS, horizon + 1)
        out[p] = dict(zip(THRESHOLDS, alarms, strict=True))
    return out


def run_certification(
    rng: np.random.Generator, sizes: Sizes, curves: dict[str, np.ndarray], eps: float
) -> dict[float, dict[str, np.ndarray]]:
    """Labels to the first certification for each prior's k-curve (n = 0..cert_horizon), on the same
    streams; the certificate is checked after every label from n = 1 on."""
    never = sizes.cert_horizon + 1
    out = {}
    for p in (*CERT_RATES, eps):
        found: dict[str, list[np.ndarray]] = {name: [] for name in curves}
        for start in range(0, sizes.cert_streams, CHUNK):
            count = min(CHUNK, sizes.cert_streams - start)
            k = np.cumsum(rng.random((sizes.cert_horizon, count)) < p, axis=0, dtype=np.int32)
            for name, kmax in curves.items():
                found[name].append(first_true(k <= kmax[1:, None], never))
        out[p] = {name: np.concatenate(parts) for name, parts in found.items()}
    return out


@dataclass
class Results:
    sizes: Sizes
    seed: int
    quick: bool
    seconds: float = 0.0
    checks: dict[str, int] = field(default_factory=dict)
    settled_state: list[float] = field(default_factory=list)
    delay: list[DelayRow] = field(default_factory=list)
    quiet: dict[float, dict[float, np.ndarray]] = field(default_factory=dict)
    arl: dict[float, np.ndarray] = field(default_factory=dict)
    cert: dict[float, dict[str, np.ndarray]] = field(default_factory=dict)
    needed: dict[str, list[int | None]] = field(default_factory=dict)
    bounds: list[tuple[int, int, float, float]] = field(default_factory=list)


def run(sizes: Sizes, seed: int, quick: bool = False, log: Callable[[str], None] = print) -> Results:
    began = time.perf_counter()
    res = Results(sizes, seed, quick)
    checks, delay, quiet, arl, cert = (
        np.random.default_rng(s) for s in np.random.SeedSequence(seed).spawn(5)
    )

    log("k-curves for today's rules and the certificate priors ...")
    n_max = max(HISTORIES) + sizes.post
    kmax, kmin = certify_kmax(n_max, EPS, ALPHA), revoke_kmin(n_max, EPS, ALPHA)
    res.checks["today"] = check_today_curves(kmax, kmin, EPS, ALPHA, checks)
    curves = {name: certify_kmax(sizes.cert_horizon, EPS, ALPHA, *prior) for name, prior in PRIORS.items()}
    res.checks["priors"] = sum(
        check_certify_curve(curves[name], EPS, ALPHA, prior, checks) for name, prior in PRIORS.items()
    )
    res.checks["kernel"] = check_kernel(EPS, checks)
    res.settled_state = detector_after_correct_labels(SETTLED_AFTER, EPS)

    log(f"delay after a jump: {len(JUMP_RATES) * len(HISTORIES)} settings x {sizes.streams} streams ...")
    res.delay = run_delay(delay, sizes, kmax, kmin, EPS, ALPHA)
    log(
        f"false alarms: {len(QUIET_RATES)} rates x {sizes.quiet_streams} streams x {sizes.quiet_horizon} labels ..."
    )
    res.quiet = run_quiet(quiet, sizes.quiet_streams, sizes.quiet_horizon, QUIET_RATES, EPS)
    log(f"average run length at p = eps: {sizes.streams} streams ...")
    res.arl = run_quiet(arl, sizes.streams, sizes.arl_horizon, (EPS,), EPS)[EPS]
    log(
        f"certification: {len(CERT_RATES) + 1} rates x {sizes.cert_streams} streams x {sizes.cert_horizon} labels ..."
    )
    res.cert = run_certification(cert, sizes, curves, EPS)
    res.needed = {"uniform": [decisions_needed(k, EPS, ALPHA) for k in range(6)]}
    for b in PRIOR_B:
        res.needed[f"Beta(1, {b:g})"] = [decisions_needed(k, EPS, ALPHA, 1.0, b) for k in range(6)]
    res.bounds = [
        (k, n, anytime_upper_bound(k, n, ALPHA), anytime_upper_bound(k, n, ALPHA, *TUNED))
        for k, n in BOUND_POINTS
    ]
    res.seconds = time.perf_counter() - began
    return res


# Report


def _count(x: float, never: int) -> str:
    return f">{never - 1:,}" if x >= never else f"{math.floor(x):,}"


def _median_p90(values: np.ndarray, never: int) -> str:
    return f"{_count(float(np.median(values)), never)} / {_count(float(np.percentile(values, 90)), never)}"


def _median_interval(values: np.ndarray, never: int) -> str:
    """Distribution-free 95% interval for the median: order statistics at n/2 -+ 0.98 sqrt(n)."""
    v = np.sort(values)
    half = 0.98 * math.sqrt(len(v))
    lo, hi = max(math.floor(len(v) / 2 - half), 1), min(math.ceil(len(v) / 2 + 1 + half), len(v))
    return f"{_count(float(v[lo - 1]), never)}–{_count(float(v[hi - 1]), never)}"


def _median_with_interval(values: np.ndarray, never: int) -> str:
    return f"{_count(float(np.median(values)), never)} [{_median_interval(values, never)}]"


def _share_with_interval(hits: int, total: int) -> str:
    ci = binomtest(hits, total).proportion_ci(confidence_level=0.95, method="exact")
    return f"{hits / total:.3f} [{ci.low:.3f}–{ci.high:.3f}]"


def _pct(p: float) -> str:
    return f"{100 * p:g}%"


def render(res: Results) -> str:
    s = res.sizes
    c_cols = [f"{c:,.0f}" for c in THRESHOLDS]
    n_cert = decisions_needed(0, EPS, ALPHA)
    alts = ", ".join(f"{m:g}" for m in DRIFT_MULTIPLIERS)
    args = f"--streams {s.streams} --seed {res.seed}" + (" --quick" if res.quick else "")
    out = [
        "# Drift bench",
        "",
        "Monte Carlo evidence for the drift alarm (a mixture e-SR e-detector fed by audit labels) and for the",
        f"certificate's mixing prior, at eps = {_pct(EPS)} and alpha = {_pct(ALPHA)}. The detector mixes alternative",
        f"error rates of {alts} times eps with equal weights.",
        f"Produced by `python -m undebit.evals.drift_bench {args}` in {res.seconds:.0f} s.",
    ]
    if res.quick:
        out += ["", "**Quick run (small sizes, for tests): the numbers are rough.**"]
    out += [
        "",
        "A stream is one stratum's labels in decision order; each label is wrong with probability p,",
        f"independently. At the {_pct(AUDIT_RATE)} audit rate one label stands for about {1 / AUDIT_RATE:.0f} "
        "autonomous decisions.",
        "Cells show the median and the 90th percentile (median / p90). `>N` means not within the N labels",
        "simulated. Intervals are 95%: for medians from order statistics (no distribution assumed), for shares",
        "exact binomial ones.",
        "",
        "## 1. The error rate jumps: labels until autonomy stops",
        "",
        "A certified stratum has n0 correct labels since its last reset; then its error rate jumps to p1",
        f"({s.streams:,} streams per row, the same streams in every column; {s.post:,} labels after the jump).",
        "- Today's rules stop autonomy when certified() turns false or should_revoke() fires, on the counts",
        "  since the reset.",
        "- The drift alarm (e-SR) stops it when its statistic reaches c. It starts when the stratum is certified,",
        f"  so at the jump it has seen n0 - {n_cert} correct labels.",
        "- Today + e-SR: whichever fires first (the proposal keeps today's rules).",
        f"- c = {PROPOSED_C:,.0f} is the proposed threshold; the others are shown for comparison.",
        "",
        "| p1 | n0 | today's rules | "
        + " | ".join(f"e-SR c = {c}" for c in c_cols)
        + " | "
        + " | ".join(f"today + e-SR c = {c}" for c in c_cols)
        + " |",
        "|---" * (3 + 2 * len(THRESHOLDS)) + "|",
    ]
    never = s.post + 1
    for row in res.delay:
        cells = [_median_p90(row.today, never)]
        cells += [_median_p90(row.esr[c], never) for c in THRESHOLDS]
        cells += [_median_p90(np.minimum(row.today, row.esr[c]), never) for c in THRESHOLDS]
        out.append(f"| {_pct(row.p1)} | {row.n0:,} | " + " | ".join(cells) + " |")
    out += [
        "",
        "95% intervals for the medians above:",
        "",
        "| p1 | n0 | today's rules | "
        + " | ".join(f"e-SR c = {c}" for c in c_cols)
        + " | "
        + " | ".join(f"today + e-SR c = {c}" for c in c_cols)
        + " |",
        "|---" * (3 + 2 * len(THRESHOLDS)) + "|",
    ]
    for row in res.delay:
        cells = [_median_interval(row.today, never)]
        cells += [_median_interval(row.esr[c], never) for c in THRESHOLDS]
        cells += [_median_interval(np.minimum(row.today, row.esr[c]), never) for c in THRESHOLDS]
        out.append(f"| {_pct(row.p1)} | {row.n0:,} | " + " | ".join(cells) + " |")

    young = [row for row in res.delay if row.settled]
    if young:
        settled_value = esr_statistic(res.settled_state)
        n0 = young[0].n0
        out += [
            "",
            f"A young detector. At n0 = {n0:,} the detector has seen only {n0 - n_cert} correct labels since",
            f"certification, so it starts at {young[0].detector_at_jump:.1f} instead of the settled "
            f"{settled_value:.2f}, and needs a few more labels.",
            "On the same streams, the e-SR medians (/ p90) with the detector as started and with a settled one:",
            "",
            "| p1 | " + " | ".join(f"c = {c}, as started | c = {c}, settled" for c in c_cols) + " |",
            "|---" * (1 + 2 * len(THRESHOLDS)) + "|",
        ]
        for row in young:
            cells = []
            for c in THRESHOLDS:
                cells += [_median_p90(row.esr[c], never), _median_p90(row.settled[c], never)]
            out.append(f"| {_pct(row.p1)} | " + " | ".join(cells) + " |")

    example = next((r for r in res.delay if r.p1 == 0.03 and r.n0 == 5000), None)
    if example is not None:
        today = float(np.median(example.today))
        both = float(np.median(np.minimum(example.today, example.esr[PROPOSED_C])))
        per = 1 / AUDIT_RATE
        if today < never and both < never:
            out += [
                "",
                "In decisions: at p1 = 3% after a 5,000-label history, today's rules stop autonomy after a median",
                f"of {today:,.0f} labels, about {today * per:,.0f} autonomous decisions of which about "
                f"{today * per * 0.03:,.0f} are wrong; with the drift alarm at c = {PROPOSED_C:,.0f}, after "
                f"{both:,.0f} labels, about {both * per:,.0f} decisions of which about {both * per * 0.03:,.0f} "
                "are wrong.",
            ]

    q_never = s.quiet_horizon + 1
    out += [
        "",
        "## 2. No change: labels until the first false alarm",
        "",
        "The error rate stays constant within the budget and the detector starts fresh, as it does at",
        f"certification ({s.quiet_streams:,} streams of {s.quiet_horizon:,} labels per rate, the same streams "
        "for every c). Cell: median labels to the first alarm [95% interval];",
        f"share of streams that alarmed within {s.quiet_horizon:,} labels.",
        "",
        "| c | " + " | ".join(f"p = {_pct(p)}" for p in QUIET_RATES) + " |",
        "|---" * (1 + len(QUIET_RATES)) + "|",
    ]
    for c in THRESHOLDS:
        cells = [
            f"{_median_with_interval(res.quiet[p][c], q_never)}; {np.mean(res.quiet[p][c] < q_never):.2f}"
            for p in QUIET_RATES
        ]
        out.append(f"| {c:,.0f} | " + " | ".join(cells) + " |")

    a_never = s.arl_horizon + 1
    out += [
        "",
        "## 3. Average run length at p = eps",
        "",
        "While the error rate stays within the budget, the mean number of labels to a false alarm is at least c",
        "(Shin, Ramdas and Rinaldo 2023, Theorem 2.4); p = eps is the worst case. "
        f"{s.streams:,} streams, cut at {s.arl_horizon:,} labels",
        "(a cut run counts as the horizon, so the mean is a lower bound).",
        "",
        "| c | mean labels to the first alarm [95% interval] | median | runs cut at the horizon | mean >= c |",
        "|---|---|---|---|---|",
    ]
    for c in THRESHOLDS:
        v = np.minimum(res.arl[c], s.arl_horizon).astype(float)
        mean, se = float(v.mean()), float(v.std(ddof=1) / math.sqrt(len(v)))
        out.append(
            f"| {c:,.0f} | {mean:,.0f} [{mean - 1.96 * se:,.0f}–{mean + 1.96 * se:,.0f}] | "
            f"{_count(float(np.median(res.arl[c])), a_never)} | {int(np.sum(res.arl[c] >= a_never))} | "
            f"{'yes' if mean >= c else 'NO'} |"
        )

    a_t, b_t = TUNED
    out += [
        "",
        "## 4. The certificate's mixing prior",
        "",
        f"Today's uniform prior on (0, eps) against Beta({a_t:g}, {b_t:g}) = Beta(1, 3/eps) truncated to (0, eps),",
        "tuned to strata that run at about eps/3.",
        "",
        "### Clean labels needed (decisions_needed)",
        "",
        "Labels needed to certify with k wrong among them.",
        "",
        "| prior | " + " | ".join(f"k = {k}" for k in range(6)) + " |",
        "|---" * 7 + "|",
    ]
    for name, row_needed in res.needed.items():
        label = f"{name} (tuned)" if name == f"Beta(1, {b_t:g})" else name
        out.append(f"| {label} | " + " | ".join(f"{x:,}" if x else "-" for x in row_needed) + " |")
    out += [
        "",
        "Sensitivity to b (clean labels needed, k = 0): "
        + ", ".join(f"b = {b:g}: {res.needed[f'Beta(1, {b:g})'][0]:,}" for b in PRIOR_B)
        + ".",
    ]

    c_never = s.cert_horizon + 1
    out += [
        "",
        "### Labels to the first certification under continuous monitoring",
        "",
        f"{s.cert_streams:,} streams of {s.cert_horizon:,} labels per rate, the same streams for both priors;",
        "the certificate is re-checked after every label. At p = eps every certification is a false one, and",
        f"the guarantee keeps that share at or below alpha = {_pct(ALPHA)}.",
        "",
        "| true error rate | uniform: median [95% interval] | tuned: median [95% interval] | "
        f"uniform: certified within {s.cert_horizon:,} | tuned: certified within {s.cert_horizon:,} |",
        "|---|---|---|---|---|",
    ]
    for p, by_prior in res.cert.items():
        uni, tun = by_prior["uniform"], by_prior["tuned"]
        rate = f"{_pct(p)} (= eps: false certification)" if p == EPS else _pct(p)
        out.append(
            f"| {rate} | {_median_with_interval(uni, c_never)} | {_median_with_interval(tun, c_never)} | "
            f"{_share_with_interval(int(np.sum(uni < c_never)), len(uni))} | "
            f"{_share_with_interval(int(np.sum(tun < c_never)), len(tun))} |"
        )
    out += [
        "",
        "### Displayed bound",
        "",
        f"anytime_upper_bound at alpha = {_pct(ALPHA)}: tighter for clean strata, looser for strata with errors.",
        "",
        f"| k | n | uniform | Beta(1, {b_t:g}) |",
        "|---|---|---|---|",
    ]
    out += [f"| {k} | {n:,} | {u:.5f} | {t:.5f} |" for k, n, u, t in res.bounds]

    settled = ", ".join(f"{x:.2f}" for x in res.settled_state)
    two = esr_update(esr_update(res.settled_state, True, EPS), True, EPS)
    three = esr_update(two, True, EPS)
    out += [
        "",
        "## Checks",
        "",
        f"- Today's rules: the k-curves agree with certified() and should_revoke() at {res.checks['today']:,} "
        f"sampled (k, n), n <= {max(HISTORIES) + s.post:,}, on both sides of each edge.",
        f"- The certification curves of both priors agree with certified(k, n, eps, alpha, a, b) at "
        f"{res.checks['priors']:,} sampled (k, n).",
        f"- The vectorised detector equals certify.esr_update and esr_statistic on {res.checks['kernel']:,} "
        "random labels.",
        f"- All-correct labels settle the statistic at {esr_statistic(res.settled_state):.4f} ({settled}); from "
        f"there 2 wrong labels give {esr_statistic(two):,.2f} and 3 give {esr_statistic(three):,.2f}.",
        "",
    ]
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m undebit.evals.drift_bench",
        description="Monte Carlo for the drift alarm and the certificate's mixing prior.",
    )
    parser.add_argument(
        "--streams",
        type=int,
        default=None,
        help="streams for the delay table, the false-alarm table and the average run length (default 2000, "
        "200 with --quick); the certification table uses ten times as many",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"default {DEFAULT_OUT}")
    parser.add_argument(
        "--quick", action="store_true", help="small sizes, for tests (seconds, rough numbers)"
    )
    args = parser.parse_args(argv)
    if args.streams is not None and args.streams < 20:
        parser.error("--streams must be at least 20")
    sizes = Sizes.make(args.streams, args.quick)
    res = run(sizes, args.seed, args.quick, log=lambda line: print(line, file=sys.stderr, flush=True))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render(res))
    print(f"wrote {args.out} in {res.seconds:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
