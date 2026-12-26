"""The autonomy gate: may this proposal be executed without a person?

Every reason to involve a person is collected (not just the first), so the approver sees all of them.
"""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from undebit.autonomy.certify import decisions_needed
from undebit.domain import BAND_FLOOR, IN_SCOPE_ROUTES, ActionType, Decision, amount_band, rupees

KILL_SWITCH = "the global kill switch is on"
NO_RISK_MODEL = "no risk model is loaded, so nothing runs without a person"


@dataclass(frozen=True)
class StratumState:
    key: str
    n: int = 0
    k: int = 0
    certified: bool = False
    revoked: bool = False
    pending_audits: int = 0  # audits of this stratum still waiting for an answer
    oldest_pending_at: datetime | None = (
        None  # the longest-waiting request (audit or approval) of this stratum
    )
    # The certificate settings its answers are tested with (Stratum.rules). None: those of the running version.
    rules: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class GateInput:
    guardrail_ok: bool
    escalate_only: bool
    route: str
    injection_flagged: bool
    money_total_paise: int
    stratum: StratumState
    risk_score: float | None = None
    kill_switch: bool = False
    risk_required: bool = False


@dataclass(frozen=True)
class GateResult:
    decision: Decision
    reasons: tuple[str, ...]
    audit: bool = False


def stratum_key(
    rule_id: str | None,
    action_types: list[str] | tuple[str, ...],
    money_total_paise: int,
    version: str | None = None,
) -> str:
    """rule|actions|amount band, and |v=<agent version> so that a certificate belongs to the agent that earned it."""
    actions = "+".join(sorted(set(action_types))) or "NONE"
    key = f"{rule_id or 'none'}|{actions}|{amount_band(money_total_paise)}"
    return f"{key}|v={version}" if version else key


def split_version(key: str) -> tuple[str, str | None]:
    """(key without its agent version, the version or None)."""
    base, sep, version = key.rpartition("|v=")
    return (base, version) if sep else (key, None)


def least_amount(key: str, compensation_per_day_paise: int = 0) -> int:
    """The least that a case of this kind pays, in paise: above the floor of its amount band, and more than nothing if
    its actions pay at all (a refund is never ₹0, and compensation is at least one day's)."""
    _rule, _, rest = split_version(key)[0].partition("|")
    actions, _, band = rest.rpartition("|")
    names = set(actions.split("+"))
    least = BAND_FLOOR.get(band, -1) + 1
    refund = ActionType.REVERSE_DEBIT.value in names
    if ActionType.PAY_COMPENSATION.value not in names:
        return max(least, 1) if refund else least
    day = compensation_per_day_paise
    if refund or day <= 0:
        return max(least, day + int(refund), 1)
    return max(-(-least // day) * day, day)  # compensation alone is a whole number of days


def overdue_answers(
    state: StratumState, now: datetime | None, *, max_pending_audits: int, max_answer_age_hours: float
) -> str | None:
    """Why this stratum has to wait for people's answers, or None. The drift alarm reads audits in decision order, so it
    cannot see past one nobody has answered: while answers are overdue the agent does not act on its own (fail
    closed)."""
    age_h = (now - state.oldest_pending_at).total_seconds() / 3600 if now and state.oldest_pending_at else 0.0
    if (max_pending_audits and state.pending_audits > max_pending_audits) or (
        max_answer_age_hours and age_h > max_answer_age_hours
    ):
        return f"{state.pending_audits} audits open, the oldest request {age_h:.0f} h old"
    return None


def held_back(
    state: StratumState,
    now: datetime | None,
    *,
    kill_switch: bool,
    risk_model_missing: bool,
    max_amount_paise: int,
    max_pending_audits: int,
    max_answer_age_hours: float,
    compensation_per_day_paise: int = 0,
) -> str | None:
    """Why the gate sends every case of a certified stratum to a person at the moment, or None if some run alone."""
    if kill_switch:
        return KILL_SWITCH
    if risk_model_missing:
        return NO_RISK_MODEL
    if least_amount(state.key, compensation_per_day_paise) > max_amount_paise:
        return f"every amount of this kind is above the autonomy limit of {rupees(max_amount_paise)}"
    overdue = overdue_answers(
        state, now, max_pending_audits=max_pending_audits, max_answer_age_hours=max_answer_age_hours
    )
    return f"answers are overdue: {overdue}" if overdue else None


def answers_still_needed(s: StratumState, eps: float, alpha: float, prior: tuple[float, float]) -> int | None:
    """Correct answers an uncertified stratum still needs, or None if its error rate is too high for any number. At
    least one: the test runs when an answer comes in. eps, alpha and the prior are the running version's settings,
    for a stratum that has none of its own yet."""
    rules = s.rules or {"eps": eps, "alpha": alpha, "prior": prior}
    need = decisions_needed(s.k, rules["eps"], rules["alpha"], *rules["prior"])
    return None if need is None else max(1, need - s.n)


def decide(
    inp: GateInput,
    *,
    max_amount_paise: int,
    risk_threshold: float,
    eps: float,
    alpha: float,
    audit_rate: float,
    rng: random.Random | None = None,
    prior: tuple[float, float] = (1.0, 1.0),
    now: datetime | None = None,
    max_pending_audits: int = 0,
    max_answer_age_hours: float = 0.0,
) -> GateResult:
    if not inp.guardrail_ok:
        return GateResult(Decision.BLOCK, ("the proposal failed the guardrails",))
    reasons: list[str] = []
    if inp.escalate_only:
        reasons.append("the agent asked for a person")
    if inp.kill_switch:
        reasons.append(KILL_SWITCH)
    if inp.route not in IN_SCOPE_ROUTES:
        reasons.append(f"messages routed as '{inp.route}' always go to a person")
    if inp.injection_flagged:
        reasons.append("the message looks like an attempt to instruct the agent")
    if inp.money_total_paise > max_amount_paise:
        reasons.append(
            f"{rupees(inp.money_total_paise)} is above the autonomy limit of {rupees(max_amount_paise)}"
        )
    if inp.risk_score is None and inp.risk_required and not inp.escalate_only:
        reasons.append(NO_RISK_MODEL)
    if inp.risk_score is not None and inp.risk_score > risk_threshold:
        reasons.append(f"the risk model rates this {inp.risk_score:.2f} (limit {risk_threshold:.2f})")
    if not inp.escalate_only:
        s = inp.stratum
        name = split_version(s.key)[0]  # people read the kind of case, not the agent version
        if s.revoked and not s.certified:
            reasons.append(
                f"autonomy for '{name}' was revoked and is being re-earned ({s.n} labelled, {s.k} wrong)"
            )
        elif not s.certified:
            need = answers_still_needed(s, eps, alpha, prior)
            more = f"about {need} more correct decisions" if need else "a lower error rate"
            reasons.append(f"'{name}' is not certified yet: {s.n} labelled, {s.k} wrong; needs {more}")
        overdue = overdue_answers(
            s, now, max_pending_audits=max_pending_audits, max_answer_age_hours=max_answer_age_hours
        )
        if s.certified and overdue:
            reasons.append(
                f"answers for '{name}' are overdue ({overdue}): autonomy waits until they are answered"
            )
    if reasons:
        return GateResult(Decision.HUMAN, tuple(reasons))
    rng = rng or random.Random()
    return GateResult(
        Decision.AUTO, ("all checks passed and the stratum is certified",), audit=rng.random() < audit_rate
    )
