"""Drift bench: Monte Carlo evidence for the drift alarm and for the certificate's mixing prior.

    python -m undebit.evals.drift_bench [--streams 2000] [--seed 20261221] [--out reports/drift-bench.md] [--quick]

--quick runs small sizes (rough numbers, seconds) and prints the report unless --out is given.

A stream is one stratum's labels in decision order, each wrong with probability p, independently. At the
10% audit rate one label stands for about 10 autonomous decisions.

1. Delay. A certified stratum has n0 correct labels since its last reset, then its error rate jumps to
   p1. Labels from the jump until autonomy stops, under
   - today's rules: certified() turns false or should_revoke() fires, on the counts since the reset. The
     app's third rule, zero tolerance, is left out: one audited wrong payout stops autonomy at once, so
     these numbers are for strata whose decisions move no money;
   - the drift alarm alone: esr_statistic reaches c. The detector starts when the stratum is certified,
     so at the jump it has seen n0 - decisions_needed(0) correct labels;
   - both together: whichever stops autonomy first.
   A history without errors is the slowest case for today's rules, so the jump is also run after histories
   with errors at HISTORY_RATE, for the streams that hold the certificate when it comes.
2. False alarms. No change: labels until the drift alarm first fires, at error rates within the budget.
3. Average run length for independent labels at p = eps, the worst case within the budget: it must be at
   least c.
4. The certificate's mixing prior, uniform against Beta(1, 3/eps) truncated to (0, eps): labels needed
   (decisions_needed), labels to the first certification and false certification at exactly eps under
   continuous monitoring, the displayed upper bound, and what false certification would be if labels were
   counted as they arrive when wrong ones arrive late.

Today's rules come from k-curves computed once with certify's closed forms, vectorised over n, and are
checked against certified() and should_revoke() at sampled (k, n) before any simulation. The simulated
detector uses certify.esr_factors and the arithmetic of certify.esr_update, and is checked against it.
"""

from __future__ import annotations

import argparse
import math
import sys
import textwrap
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
HISTORY_RATE = 0.003  # errors in a history: about eps/3, the rate the tuned prior is meant for
ERROR_HISTORIES = (2000, 5000, 20000)  # after 500 labels a certificate allows no error yet
HEALTHY_WITHIN = (200, 1000)  # labels, for the chance that today's rules stop a healthy stratum
EXAMPLE = (0.03, 5000)  # the jump and history that the report spells out in decisions
QUIET_RATES = (0.003, 0.005, 0.007, 0.010)
CERT_RATES = (0.0, 0.001, 0.002, 0.003, 0.005, 0.007)
PRIOR_B = (100.0, 200.0, 300.0, 500.0)
BOUND_KS = {50: (10,), 200: (5,), 374: (0,), 449: (0,), 1000: (0, 1, 3, 5), 5000: (0, 10, 15)}  # n: k
BREAK_EVEN_N = (200, 1000, 5000)
LATE_BY = (0, 50, 100, 200)  # decisions: how much later a wrong label arrives than a correct one
SETTLED_AFTER = 10_000  # correct labels after which the detector state no longer changes
YOUNG = 1_000  # fewer correct labels than this since certification: the detector has not settled
CHUNK = 500  # streams per batch in the certification Monte Carlo (memory)
HISTORY_CHUNK = 2_000  # the same for the histories with errors


@dataclass(frozen=True)
class Sizes:
    streams: int  # delay table and average run length
    post: int  # labels simulated after the jump
    quiet_streams: int  # false-alarm table
    quiet_horizon: int
    arl_horizon: int
    cert_streams: int  # certification Monte Carlo
    cert_horizon: int
    histories: int  # histories with errors for each n0, before those without a certificate are dropped

    @classmethod
    def make(cls, streams: int | None, quick: bool) -> Sizes:
        if quick:
            s = streams or 200
            return cls(s, 1_500, s, 5_000, 20_000, 10 * s, 3_000, s)
        s = streams or 2_000
        return cls(s, 8_000, s, 100_000, 100_000, 10 * s, 20_000, 5 * s)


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


def clean_labels_needed(eps: float, alpha: float) -> int:
    """decisions_needed(0), today's (uniform) certificate."""
    needed = decisions_needed(0, eps, alpha)
    if needed is None:
        raise ValueError(f"no certificate is within reach at eps = {eps}, alpha = {alpha}")
    return needed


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


def today_stops(
    wrong: np.ndarray, n0: int, k0: int | np.ndarray, kmax: np.ndarray, kmin: np.ndarray
) -> np.ndarray:
    """Labels until today's rules stop autonomy: certified() turns false or should_revoke() fires. wrong
    holds the time-major labels after the jump; k0 is the number of wrong ones among the n0 before it."""
    k = k0 + np.cumsum(wrong, axis=0, dtype=np.int32)
    n = n0 + np.arange(1, len(wrong) + 1)
    return first_true((k > kmax[n][:, None]) | (k >= kmin[n][:, None]), len(wrong) + 1)


def run_delay(
    rng: np.random.Generator, sizes: Sizes, kmax: np.ndarray, kmin: np.ndarray, eps: float, alpha: float
) -> list[DelayRow]:
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    n_cert = clean_labels_needed(eps, alpha)
    if min(HISTORIES) <= n_cert:
        raise ValueError("every history must hold a certificate before the jump")
    settled = np.asarray(detector_after_correct_labels(SETTLED_AFTER, eps))
    never = sizes.post + 1
    rows = []
    for p1 in JUMP_RATES:
        for n0 in HISTORIES:
            wrong = rng.random((sizes.post, sizes.streams)) < p1
            start = detector_after_correct_labels(n0 - n_cert, eps)
            alarms = first_alarms(np.tile(start, (sizes.streams, 1)), [wrong], up, dn, THRESHOLDS, never)
            row = DelayRow(
                p1,
                n0,
                esr_statistic(start),
                today_stops(wrong, n0, 0, kmax, kmin),
                dict(zip(THRESHOLDS, alarms, strict=True)),
            )
            if n0 - n_cert < YOUNG:  # also run a settled detector on the same labels
                again = first_alarms(np.tile(settled, (sizes.streams, 1)), [wrong], up, dn, THRESHOLDS, never)
                row.settled = dict(zip(THRESHOLDS, again, strict=True))
            rows.append(row)
    return rows


@dataclass
class ErrorHistoryRow:
    p1: float
    n0: int
    today: np.ndarray
    esr: np.ndarray  # the drift alarm at PROPOSED_C


def certified_histories(
    rng: np.random.Generator, p: float, streams: int, n0: int, kmax: np.ndarray, eps: float
) -> tuple[np.ndarray, np.ndarray]:
    """The n0 labels since a reset, wrong with probability p, for many streams. A lost certificate keeps the
    counts, so it can be earned back; the detector starts from zeros each time it is earned and sees the
    labels after that one. Returns the number of wrong labels and the detector's state, for the streams that
    hold the certificate after label n0 and raised no drift alarm (PROPOSED_C) on the way."""
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    k = np.zeros(streams, dtype=np.int32)
    held, quiet = np.zeros(streams, dtype=bool), np.ones(streams, dtype=bool)
    state = np.zeros((streams, len(up)))
    n = 0
    for block in label_blocks(rng, p, streams, n0):
        for wrong in block:
            n += 1
            k += wrong
            holds = k <= kmax[n]
            state = np.where((held & holds)[:, None], esr_step(state, wrong, up, dn), 0.0)
            held = holds
            quiet &= esr_stat(state) < PROPOSED_C
    keep = held & quiet
    return k[keep], state[keep]


def run_delay_with_errors(
    rng: np.random.Generator, sizes: Sizes, kmax: np.ndarray, kmin: np.ndarray, eps: float
) -> list[ErrorHistoryRow]:
    """The jump again, after histories with errors at HISTORY_RATE (the same histories for every p1)."""
    up, dn = (np.asarray(x) for x in esr_factors(eps))
    parts: dict[tuple[float, int], list[tuple[np.ndarray, np.ndarray]]] = {
        (p1, n0): [] for p1 in JUMP_RATES for n0 in ERROR_HISTORIES
    }
    for n0 in ERROR_HISTORIES:
        for start in range(0, sizes.histories, HISTORY_CHUNK):
            count = min(HISTORY_CHUNK, sizes.histories - start)
            k0, state = certified_histories(rng, HISTORY_RATE, count, n0, kmax, eps)
            for p1 in JUMP_RATES:
                wrong = rng.random((sizes.post, len(k0))) < p1
                alarm = first_alarms(state, [wrong], up, dn, (PROPOSED_C,), sizes.post + 1)[0]
                parts[p1, n0].append((today_stops(wrong, n0, k0, kmax, kmin), alarm))
    return [
        ErrorHistoryRow(p1, n0, *(np.concatenate(column) for column in zip(*rows, strict=True)))
        for (p1, n0), rows in parts.items()
    ]


def today_stop_chance(p: float, n0: int, horizon: int, kmax: np.ndarray, kmin: np.ndarray) -> np.ndarray:
    """The exact chance that today's rules have stopped autonomy within 1, 2, ..., horizon labels after n0
    correct ones, at a constant error rate p (dynamic programming over the number of wrong labels)."""
    limit = np.minimum(kmax, kmin - 1)[n0 + 1 : n0 + horizon + 1]  # autonomy goes on while k <= limit
    going = np.zeros(int(limit.max()) + 2)  # going[k]: the chance of k wrong labels with autonomy still on
    going[0] = 1.0
    stopped = np.empty(horizon)
    for i, most in enumerate(limit):
        going[1:] = (1 - p) * going[1:] + p * going[:-1]
        going[0] *= 1 - p
        going[most + 1 :] = 0.0
        stopped[i] = 1.0 - going.sum()
    return stopped


def tuned_is_tighter_up_to(n: int) -> int:
    """The largest number of wrong labels among n for which the tuned prior's displayed bound is the lower."""
    k = 0
    while anytime_upper_bound(k + 1, n, ALPHA, *TUNED) < anytime_upper_bound(k + 1, n, ALPHA):
        k += 1
    return k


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


def run_late_labels(
    rng: np.random.Generator, sizes: Sizes, curves: dict[str, np.ndarray], eps: float
) -> dict[int, dict[str, int]]:
    """Strata at exactly eps, with labels counted as they arrive: a correct one at once, a wrong one after
    LATE_BY more decisions. Returns, for each delay and prior, how many of the streams are ever certified
    (each time is a false certificate). A delay of 0 is the count in decision order."""
    decided = np.arange(1, sizes.cert_horizon + 1)[:, None]
    out = {late: dict.fromkeys(curves, 0) for late in LATE_BY}
    for start in range(0, sizes.cert_streams, CHUNK):
        count = min(CHUNK, sizes.cert_streams - start)
        wrong = np.cumsum(rng.random((sizes.cert_horizon, count)) < eps, axis=0, dtype=np.int32)
        for late in LATE_BY:
            arrived = np.zeros_like(wrong)  # the wrong labels that have arrived by now
            arrived[late:] = wrong[: len(wrong) - late]
            labels = decided - wrong + arrived
            for name, kmax in curves.items():
                out[late][name] += int(np.sum((arrived <= kmax[labels]).any(axis=0)))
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
    delay_with_errors: list[ErrorHistoryRow] = field(default_factory=list)
    healthy_stops: dict[int, float] = field(default_factory=dict)  # labels -> chance, at HISTORY_RATE
    quiet: dict[float, dict[float, np.ndarray]] = field(default_factory=dict)
    arl: dict[float, np.ndarray] = field(default_factory=dict)
    cert: dict[float, dict[str, np.ndarray]] = field(default_factory=dict)
    needed: dict[str, list[int | None]] = field(default_factory=dict)
    bounds: list[tuple[int, int, float, float]] = field(default_factory=list)
    break_even: dict[int, int] = field(default_factory=dict)  # n -> tuned_is_tighter_up_to(n)
    late: dict[int, dict[str, int]] = field(default_factory=dict)  # delay -> prior -> streams certified


def run(sizes: Sizes, seed: int, quick: bool = False, log: Callable[[str], None] = print) -> Results:
    began = time.perf_counter()
    res = Results(sizes, seed, quick)
    checks, delay, quiet, arl, cert, errors, late = (
        np.random.default_rng(s) for s in np.random.SeedSequence(seed).spawn(7)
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
    log(f"the same after histories with {_pct(HISTORY_RATE)} errors ...")
    res.delay_with_errors = run_delay_with_errors(errors, sizes, kmax, kmin, EPS)
    stops = today_stop_chance(HISTORY_RATE, clean_labels_needed(EPS, ALPHA), max(HEALTHY_WITHIN), kmax, kmin)
    res.healthy_stops = {h: float(stops[h - 1]) for h in HEALTHY_WITHIN}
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
    log(f"the same at p = eps with wrong labels {_words(LATE_BY)} decisions late ...")
    res.late = run_late_labels(late, sizes, curves, EPS)
    res.needed = {"uniform": [decisions_needed(k, EPS, ALPHA) for k in range(6)]}
    for b in PRIOR_B:
        res.needed[f"Beta(1, {b:g})"] = [decisions_needed(k, EPS, ALPHA, 1.0, b) for k in range(6)]
    res.bounds = [
        (k, n, anytime_upper_bound(k, n, ALPHA), anytime_upper_bound(k, n, ALPHA, *TUNED))
        for n, ks in BOUND_KS.items()
        for k in ks
    ]
    res.break_even = {n: tuned_is_tighter_up_to(n) for n in BREAK_EVEN_N}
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


def _words(items: Sequence[object]) -> str:
    """'2%, 3% and 5%'"""
    return ", ".join(str(x) for x in items[:-1]) + f" and {items[-1]}"


def _wrap(text: str, bullet: bool = False) -> list[str]:
    """One paragraph (or list item) of the report as lines; 'c = 2,000' is never split."""
    first, rest = ("- ", "  ") if bullet else ("", "")
    lines = textwrap.wrap(
        text.replace(" = ", "\0=\0"),
        105,
        initial_indent=first,
        subsequent_indent=rest,
        break_long_words=False,
        break_on_hyphens=False,
    )
    return [line.replace("\0", " ") for line in lines]


def _in_decisions(labels: np.ndarray, p1: float, never: int) -> str:
    """The median delay in labels, and the autonomous decisions it stands for at the audit rate."""
    median = math.floor(np.median(labels))
    if median >= never:
        return f"more than {never - 1:,} labels"
    decisions = median / AUDIT_RATE
    return (
        f"{median:,} labels, about {decisions:,.0f} decisions of which about {decisions * p1:,.0f} are wrong"
    )


def render(res: Results) -> str:
    s = res.sizes
    c_cols = [f"{c:,.0f}" for c in THRESHOLDS]
    n_cert = clean_labels_needed(EPS, ALPHA)
    # the median number of audits up to and including the first wrong one
    zero_tolerance = [math.ceil(math.log(0.5) / math.log1p(-p)) for p in JUMP_RATES]
    alts = ", ".join(f"{m:g}" for m in DRIFT_MULTIPLIERS)
    args = f"--streams {s.streams} --seed {res.seed}" + (" --quick" if res.quick else "")
    out = [
        "# Drift bench",
        "",
        "Monte Carlo evidence for the drift alarm (a mixture e-SR e-detector fed by audit labels) and for the",
        f"certificate's mixing prior, at eps = {_pct(EPS)} and alpha = {_pct(ALPHA)}. The detector mixes alternative",
        f"error rates of {alts} times eps with equal weights.",
        f"Produced by `python -m undebit.evals.drift_bench {args}` in {res.seconds:.0f} s.",
        "",
        *_wrap(
            '"Today\'s rules" and "today\'s prior" are the ones from before these two changes, against which they '
            "were measured. The app now has both changes: the drift alarm runs beside the old rules, and the tuned "
            "prior replaced the uniform one."
        ),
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
        *_wrap(
            "Today's rules stop autonomy when certified() turns false or should_revoke() fires, on the counts "
            "since the reset. The app's third rule, zero tolerance, is left out: where a decision moves money, "
            "one audited wrong payout stops autonomy at once, whatever the history (after a median of "
            f"{_words(zero_tolerance)} labels at {_words([_pct(p) for p in JUMP_RATES])}), and the drift alarm "
            "adds nothing. So these numbers are for strata whose decisions move no money: waiting for an "
            "automatic reversal, or closing a case.",
            bullet=True,
        ),
        "- The drift alarm (e-SR) stops it when its statistic reaches c. It starts when the stratum is certified,",
        f"  so at the jump it has seen n0 - {n_cert} correct labels.",
        "- Today + e-SR: whichever fires first (the change keeps today's rules).",
        f"- c = {PROPOSED_C:,.0f} is the threshold the app uses; the others are shown for comparison.",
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

    out += [
        "",
        *_wrap(
            "A history with errors. A history without a single wrong label, as above, is the slowest case for "
            "today's rules, because every wrong label uses up part of the room that the certificate leaves. "
            f"Here the history has errors at {_pct(HISTORY_RATE)}, about eps/3. Of {s.histories:,} histories per "
            "n0, the table keeps those that hold the certificate at the jump and raised no drift alarm at "
            f"c = {PROPOSED_C:,.0f} on the way. Before label "
            f"{res.needed['uniform'][1]:,} the certificate allows no wrong label at all, so the table above "
            f"covers n0 = {min(HISTORIES):,}. Cell: median labels until autonomy stops [95% interval]."
        ),
        "",
        f"| p1 | n0 | histories kept | today's rules | e-SR c = {PROPOSED_C:,.0f} | today + e-SR c = {PROPOSED_C:,.0f} |",
        "|---|---|---|---|---|---|",
    ]
    for r in res.delay_with_errors:
        cells = [_median_with_interval(x, never) for x in (r.today, r.esr, np.minimum(r.today, r.esr))]
        out.append(f"| {_pct(r.p1)} | {r.n0:,} | {len(r.today):,} | " + " | ".join(cells) + " |")

    p1, n0 = EXAMPLE
    clean = next(r for r in res.delay if (r.p1, r.n0) == EXAMPLE)
    mixed = next(r for r in res.delay_with_errors if (r.p1, r.n0) == EXAMPLE)
    out += [
        "",
        f"In autonomous decisions, for a jump to {_pct(p1)} in a stratum whose decisions move no money (medians):",
    ]
    for history, today, alarm in (
        (f"{n0:,} correct labels", clean.today, clean.esr[PROPOSED_C]),
        (f"{n0:,} labels with {_pct(HISTORY_RATE)} errors", mixed.today, mixed.esr),
    ):
        out += _wrap(
            f"After {history}: today's rules stop autonomy after {_in_decisions(today, p1, never)}. With the "
            f"drift alarm at c = {PROPOSED_C:,.0f} as well: {_in_decisions(np.minimum(today, alarm), p1, never)}.",
            bullet=True,
        )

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
    chances = _words([f"within {h:,} labels with chance {c:.0%}" for h, c in res.healthy_stops.items()])
    out += [
        "",
        *_wrap(
            "The table counts the drift alarm only. Today's rules also stop healthy strata: one that is certified "
            f"after {n_cert} correct labels and then runs at {_pct(HISTORY_RATE)} loses its certificate {chances} "
            "(exact). It keeps its counts, so it can earn the certificate back."
        ),
    ]

    a_never = s.arl_horizon + 1
    out += [
        "",
        "## 3. Average run length at p = eps",
        "",
        *_wrap(
            "While each label's chance of being wrong, given the labels before it, is at most eps, the mean number "
            "of labels to a false alarm is at least c (Shin, Ramdas and Rinaldo 2023, Theorem 2.4). Independent "
            "labels at p = eps, simulated here, are the worst case. Labels may depend on each other, but wrong "
            "labels that come in runs break the condition even if the overall rate is within the budget: once the "
            f"detector has settled, three in a row raise the alarm at c = {PROPOSED_C:,.0f} (see the checks at the "
            "end)."
        ),
        "",
        f"{s.streams:,} streams, cut at {s.arl_horizon:,} labels (a cut run counts as the horizon, so the mean is a "
        "lower bound).",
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
        *_wrap(
            f"Today's uniform prior on (0, eps) against Beta({a_t:g}, {b_t:g}) = Beta(1, 3/eps) truncated to "
            f"(0, eps), tuned to strata that run at about eps/3. The {_pct(ALPHA)} guarantee holds for any prior "
            "fixed before the first counted label (Howard, Ramdas, McAuliffe and Sekhon 2021, arXiv:1810.08240, "
            "Lemma 2). So b = 3/eps comes from the design target, never from a stratum's own labels."
        ),
        "",
        "### Labels needed (decisions_needed)",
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
        *_wrap(
            f"anytime_upper_bound at alpha = {_pct(ALPHA)}. The tuned prior's bound is tighter for strata with no or "
            f"few errors (up to {_words([f'{k} in {n:,}' for n, k in res.break_even.items()])} labels) and looser "
            "beyond that, most of all for young strata with many errors."
        ),
        "",
        f"| k | n | uniform | Beta(1, {b_t:g}) | change |",
        "|---|---|---|---|---|",
    ]
    out += [f"| {k} | {n:,} | {u:.5f} | {t:.5f} | {t / u - 1:+.1%} |" for k, n, u, t in res.bounds]

    out += [
        "",
        "### Why labels are counted in decision order",
        "",
        *_wrap(
            "A wrong label can take longer than a correct one: whoever finds a mistake checks again or asks a "
            "colleague. If labels were counted as they arrive, the correct ones would run ahead, and the "
            f"certificate would look at a cleaner stream than the decisions were. {s.cert_streams:,} streams of "
            f"{s.cert_horizon:,} decisions at exactly eps, each correct label arriving at once and each wrong one "
            "after that many more decisions; every certification is a false one."
        ),
        "",
        "| wrong labels arrive after | uniform: certified | tuned: certified |",
        "|---|---|---|",
    ]
    for delay, by_prior in res.late.items():
        when = "no delay (decision order)" if delay == 0 else f"{delay} more decisions"
        shares = " | ".join(_share_with_interval(by_prior[name], s.cert_streams) for name in PRIORS)
        out.append(f"| {when} | {shares} |")
    out += [
        "",
        *_wrap(
            "The app counts labels in decision order, up to the first decision that has none yet. A late label "
            f"then only makes the certificate later, and the {_pct(ALPHA)} guarantee holds."
        ),
    ]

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
        "200 with --quick); the certification table uses ten times as many and, without --quick, the histories "
        "with errors five times as many",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f"default {DEFAULT_OUT}; with --quick the report is printed instead, unless --out is given",
    )
    parser.add_argument(
        "--quick", action="store_true", help="small sizes, for tests (seconds, rough numbers)"
    )
    args = parser.parse_args(argv)
    if args.streams is not None and args.streams < 20:
        parser.error("--streams must be at least 20")
    sizes = Sizes.make(args.streams, args.quick)
    res = run(sizes, args.seed, args.quick, log=lambda line: print(line, file=sys.stderr, flush=True))
    out = args.out or (None if args.quick else DEFAULT_OUT)
    if out is None:  # rough numbers must not replace the published report
        print(render(res))
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(res), encoding="utf-8")
    print(f"wrote {out} in {res.seconds:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
