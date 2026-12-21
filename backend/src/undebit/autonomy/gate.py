"""The autonomy gate: may this proposal be executed without a person?

Every reason to involve a person is collected (not just the first), so the approver sees all of them.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from undebit.autonomy.certify import decisions_needed
from undebit.domain import IN_SCOPE_ROUTES, Decision, amount_band, rupees


@dataclass(frozen=True)
class StratumState:
    key: str
    n: int = 0
    k: int = 0
    certified: bool = False
    revoked: bool = False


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
    rule_id: str | None, action_types: list[str] | tuple[str, ...], money_total_paise: int
) -> str:
    actions = "+".join(sorted(set(action_types))) or "NONE"
    return f"{rule_id or 'none'}|{actions}|{amount_band(money_total_paise)}"


def decide(
    inp: GateInput,
    *,
    max_amount_paise: int,
    risk_threshold: float,
    eps: float,
    alpha: float,
    audit_rate: float,
    rng: random.Random | None = None,
) -> GateResult:
    if not inp.guardrail_ok:
        return GateResult(Decision.BLOCK, ("the proposal failed the guardrails",))
    reasons: list[str] = []
    if inp.escalate_only:
        reasons.append("the agent asked for a person")
    if inp.kill_switch:
        reasons.append("the global kill switch is on")
    if inp.route not in IN_SCOPE_ROUTES:
        reasons.append(f"messages routed as '{inp.route}' always go to a person")
    if inp.injection_flagged:
        reasons.append("the message looks like an attempt to instruct the agent")
    if inp.money_total_paise > max_amount_paise:
        reasons.append(
            f"{rupees(inp.money_total_paise)} is above the autonomy limit of {rupees(max_amount_paise)}"
        )
    if inp.risk_score is None and inp.risk_required and not inp.escalate_only:
        reasons.append("no risk model is loaded, so nothing runs without a person")
    if inp.risk_score is not None and inp.risk_score > risk_threshold:
        reasons.append(f"the risk model rates this {inp.risk_score:.2f} (limit {risk_threshold:.2f})")
    if not inp.escalate_only:
        s = inp.stratum
        if s.revoked and not s.certified:
            reasons.append(
                f"autonomy for '{s.key}' was revoked and is being re-earned ({s.n} labelled, {s.k} wrong)"
            )
        elif not s.certified:
            need = decisions_needed(s.k, eps, alpha)
            more = f"about {max(0, need - s.n)} more correct decisions" if need else "a lower error rate"
            reasons.append(f"'{s.key}' is not certified yet: {s.n} labelled, {s.k} wrong; needs {more}")
    if reasons:
        return GateResult(Decision.HUMAN, tuple(reasons))
    rng = rng or random.Random()
    return GateResult(
        Decision.AUTO, ("all checks passed and the stratum is certified",), audit=rng.random() < audit_rate
    )
