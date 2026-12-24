"""What people answer: decisions on approval requests, and post-hoc audits of autonomous decisions.

A random share of AUTO decisions (settings.audit_rate) gets an audit request, drawn when the decision is made and
independently of what is in it. Audit answers are the only unbiased evidence about autonomous behaviour, so they feed
the stratum counters and, in decision order, the drift alarm (autonomy/strata.py); one audited wrong payout revokes
the stratum at once.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from undebit.autonomy import strata
from undebit.cases import add_event
from undebit.db.models import Approval, Execution, Proposal
from undebit.deps import Deps
from undebit.domain import MONEY_ACTIONS

VERDICT_STATUS = {"approve": "APPROVED", "reject": "REJECTED", "take_over": "TAKEN_OVER"}


async def apply_verdict(
    s: AsyncSession, deps: Deps, approval: Approval, now: datetime, *, by_person: bool = True
) -> None:
    """Record a claimed decision: the request's final status, the timeline, and the label for its kind of case. Not
    `by_person`: the system closed the request, because nobody can answer it any more."""
    verdict = approval.verdict
    actor = f"human:{approval.decided_by or 'unknown'}" if by_person else "system"
    approval.status = VERDICT_STATUS[verdict]
    await s.flush()
    if by_person:
        await add_event(
            s,
            approval.case_id,
            "human_decision",
            actor,
            now,
            text=approval.decision_note,
            data={"verdict": verdict, "approval_id": approval.id},
        )
    proposal = await s.get(Proposal, approval.proposal_id)
    if not proposal.stratum:
        return  # an escalation, or the rule pack's own fix: not a decision of the agent
    rules = {"at": now, **strata.rules_of(deps.settings, deps.agent_version)}
    if verdict == "take_over":
        # A person who takes a real proposal over did not accept it: it counts as wrong for the certificate. (Leaving
        # it out would let a stratum certify on the answers it was given.) It is not a label for the risk model,
        # which learns from judged proposals only.
        change = await strata.advance(s, proposal.stratum, **rules)
    else:
        change = await strata.record_label(
            s,
            key=proposal.stratum,
            correct=verdict == "approve",
            money_moved=False,
            source="human_review",
            case_id=approval.case_id,
            proposal_id=proposal.id,
            note=approval.decision_note,
            features=proposal.features,
            **rules,
        )
    await add_event(s, approval.case_id, "label", actor, now, data=change)


async def decide_audit(
    deps: Deps, approval_id: str, *, correct: bool, by: str, note: str | None = None
) -> dict:
    now = deps.now()
    async with deps.sessions() as s:
        approval = await s.get(Approval, approval_id, with_for_update=True)
        if approval is None or not approval.audit:
            raise KeyError(approval_id)
        if approval.status != "PENDING":
            return {"already": approval.status}
        proposal = await s.get(Proposal, approval.proposal_id)
        executions = (await s.scalars(select(Execution).where(Execution.proposal_id == proposal.id))).all()
        money_moved = any(
            x.action in {m.value for m in MONEY_ACTIONS} and x.amount_paise > 0 for x in executions
        )
        approval.status = "APPROVED" if correct else "REJECTED"
        approval.decided_at, approval.decided_by, approval.decision_note = now, by[:80], note
        change = {}
        if proposal.stratum:
            change = await strata.record_label(
                s,
                key=proposal.stratum,
                correct=correct,
                money_moved=money_moved,
                source="audit",
                case_id=approval.case_id,
                proposal_id=proposal.id,
                at=now,
                note=note,
                features=proposal.features,
                **strata.rules_of(deps.settings, deps.agent_version),
            )
        await add_event(
            s, approval.case_id, "audit", f"human:{by}", now, text=note, data={"correct": correct, **change}
        )
        await s.commit()
    return change
