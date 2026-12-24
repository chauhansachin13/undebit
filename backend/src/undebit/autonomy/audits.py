"""Post-hoc audits of autonomous decisions.

A random share of AUTO decisions (settings.audit_rate) gets an audit request, drawn when the decision is made and
independently of what is in it. Audit answers are the only unbiased evidence about autonomous behaviour, so they feed
the stratum counters and, in decision order, the drift alarm (autonomy/strata.py); one audited wrong payout revokes
the stratum at once.
"""

from __future__ import annotations

from sqlalchemy import select

from undebit.autonomy import strata
from undebit.cases import add_event
from undebit.db.models import Approval, Execution, Proposal
from undebit.deps import Deps
from undebit.domain import MONEY_ACTIONS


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
                eps=deps.settings.autonomy_epsilon,
                alpha=deps.settings.autonomy_alpha,
                note=note,
                features=proposal.features,
                prior=deps.settings.certificate_prior(),
                drift_threshold=deps.settings.drift_threshold(),
            )
        await add_event(
            s, approval.case_id, "audit", f"human:{by}", now, text=note, data={"correct": correct, **change}
        )
        await s.commit()
    return change
