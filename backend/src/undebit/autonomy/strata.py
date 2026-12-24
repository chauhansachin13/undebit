"""Per-stratum evidence: answers in; certificates, the drift alarm and revocations out.

Every decision of a stratum counts once and in the order it was asked for (Approval.seq), never in the order people
answer: the counters stop at the first decision still waiting for an answer, and the drift alarm at the first audit
still waiting. So a slow answer about a wrong proposal cannot make a certificate easier to earn. Approved (or audited
correct) is right; rejected, audited wrong or taken over by a person is wrong. Taking autonomy away from a certified
stratum starts a new attempt from the decisions asked for after it; answers about earlier decisions do not count
towards it, and an uncertified stratum is never started afresh. The promised alpha is the chance of certifying a
stratum at or above its error budget within one attempt.

A stratum is tested only while the agent version that owns it runs, because eps, alpha and the prior are fixed per
version (agent/version.py). An answer that comes in after another version took over is counted, but it can only take a
certificate away, never give one.

The drift alarm (certify.esr_update) is fed only by audits, which are a uniform random sample of autonomous decisions
drawn when the decision is made, starting with the first decision after certification.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from undebit.autonomy.certify import (
    DRIFT_MULTIPLIERS,
    anytime_upper_bound,
    certified,
    esr_statistic,
    esr_update,
    should_revoke,
)
from undebit.autonomy.gate import StratumState, split_version
from undebit.config import Settings
from undebit.db.models import Approval, Label, Proposal, Stratum
from undebit.ledger import new_id

UNANSWERED = ("PENDING", "CLAIMED")  # CLAIMED: a person decided, the graph has not applied it yet
ABOVE_BUDGET = "evidence that the error rate is above budget"
WRONG_MONEY = "an audited autonomous decision moved money wrongly"
DRIFT = "error rate rose recently (e-detector)"
ORDER_LOCK_KEY = 0x7564626F  # PostgreSQL advisory-lock key for numbering decisions ("udbo")

Prior = tuple[float, float]


async def number_in_order(session: AsyncSession) -> None:
    """Take before inserting an approval or audit request, in the transaction that inserts it.

    The request's seq is drawn while this lock is held, and the lock is released at commit, so a request with a
    smaller number is always visible before one with a larger number. Without it a request could commit after a later
    one was counted, and be skipped for good."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ORDER_LOCK_KEY})


async def open_request(
    session: AsyncSession, *, case_id: str, proposal_id: str, reasons: list[str], at: datetime, audit: bool
) -> tuple[Approval, bool]:
    """The approval request (or the audit) of a proposal, and whether this call created it.

    A step that is cut off and run again gets the request it already made: every request is counted, so a decision
    with two of them would count twice."""
    await number_in_order(session)  # also keeps two runs of one step from both finding none
    found = await session.scalar(
        select(Approval).where(Approval.proposal_id == proposal_id, Approval.audit.is_(audit))
    )
    if found is not None:
        return found, False
    request = Approval(
        id=new_id("apr"),
        case_id=case_id,
        proposal_id=proposal_id,
        status="PENDING",
        reasons=reasons,
        requested_at=at,
        audit=audit,
    )
    session.add(request)
    return request, True


async def get_state(session: AsyncSession, key: str) -> StratumState:
    row = await session.get(Stratum, key)
    open_audits, oldest = (
        await session.execute(
            select(func.count().filter(Approval.audit.is_(True)), func.min(Approval.requested_at))
            .join(Proposal, Proposal.id == Approval.proposal_id)
            .where(Proposal.stratum == key, Approval.status.in_(UNANSWERED))
        )
    ).one()
    if row is None:
        return StratumState(key=key, pending_audits=open_audits or 0, oldest_pending_at=oldest)
    return StratumState(
        key=key,
        n=row.n,
        k=row.k,
        certified=row.certified,
        revoked=row.revoked,
        pending_audits=open_audits or 0,
        oldest_pending_at=oldest,
    )


async def record_label(
    session: AsyncSession,
    *,
    key: str,
    correct: bool,
    money_moved: bool,
    source: str,
    case_id: str,
    proposal_id: str,
    at: datetime,
    eps: float,
    alpha: float,
    note: str | None = None,
    features: dict[str, Any] | None = None,
    prior: Prior = (1.0, 1.0),
    drift_threshold: float = 0.0,
    version: str | None = None,
) -> dict[str, Any]:
    """Store one label (for the risk model and the record) and bring the stratum up to date. The approval or audit
    must already carry its answer. Returns what changed (for the case timeline)."""
    existing = await session.scalar(
        select(Label).where(Label.proposal_id == proposal_id, Label.source == source)
    )
    if existing is not None:
        return {"stratum": key, "duplicate": True}
    session.add(
        Label(
            case_id=case_id,
            proposal_id=proposal_id,
            stratum=key,
            correct=correct,
            source=source,
            note=note,
            features=features or {},
            created_at=at,
        )
    )
    if not correct and money_moved and source in ("audit", "reconciliation"):
        # Zero tolerance acts on the answer itself, in whatever order it came: one audited wrong payout is enough.
        row, newest = await _lock(session, key)
        if row.certified:
            _reset(row, WRONG_MONEY, at, newest)
            await session.flush()
            return {"stratum": key, "revoked": True, "reason": WRONG_MONEY, "n": row.n, "k": row.k}
        # Without a certificate there is no autonomy to take away: the answer counts as wrong like any other.
    return await advance(
        session,
        key,
        at=at,
        eps=eps,
        alpha=alpha,
        prior=prior,
        drift_threshold=drift_threshold,
        version=version,
    )


async def advance(
    session: AsyncSession,
    key: str,
    *,
    at: datetime,
    eps: float,
    alpha: float,
    prior: Prior = (1.0, 1.0),
    drift_threshold: float = 0.0,
    version: str | None = None,
) -> dict[str, Any]:
    """Count every answer that is next in line, in decision order, and act on what they say. `version` is the agent
    version that runs now; eps, alpha and the prior are its settings (see rules_of)."""
    row, newest = await _lock(session, key)
    change: dict[str, Any] = {"stratum": key}
    ours = split_version(key)[1] == version
    if row.last_seq is None:
        # A row from before decisions were counted in order: its counters hold the answers it had. The few decisions
        # waiting for an answer at that moment are not counted.
        row.last_seq = newest
    for seq, wrong in await _answered(session, key, after=row.last_seq):
        row.last_seq = seq
        row.n += 1
        row.k += wrong
        if not ours:
            # The settings at hand belong to another agent version, so this stratum's own test cannot be run now. A
            # wrong answer takes its certificate away; if that version comes back, its next answer runs the test.
            if wrong and row.certified:
                row.certified, row.certified_at, row.esr, row.esr_value = False, None, None, None
                row.upper_bound = None
                change["lost_certificate"] = True
            continue
        # Only a certified stratum has autonomy to take away. An uncertified one keeps every answer it has: starting
        # it afresh whenever it looks bad would hand a bad agent one attempt after another at a certificate.
        if row.certified and should_revoke(row.k, row.n, eps, alpha):
            _reset(row, ABOVE_BUDGET, at, newest)
            change.update(revoked=True, reason=ABOVE_BUDGET)
            change.pop("certified", None)
            break
        holds = certified(row.k, row.n, eps, alpha, *prior)
        if holds and not row.certified:
            row.certified, row.certified_at, row.revoked = True, at, False
            row.esr, row.esr_value, row.esr_last_seq = [0.0] * len(DRIFT_MULTIPLIERS), 0.0, newest
            change["certified"] = True
        elif row.certified and not holds:
            row.certified, row.certified_at = False, None
            row.esr = row.esr_value = None
            change["lost_certificate"] = True
            change.pop("certified", None)
    if ours and row.certified and row.esr is not None and drift_threshold > 0:
        state = list(row.esr)
        for seq, wrong in await _answered(session, key, after=row.esr_last_seq or 0, audits_only=True):
            state = esr_update(state, wrong, eps)
            row.esr_last_seq = seq
            if esr_statistic(state) >= drift_threshold:
                change.update(revoked=True, reason=DRIFT, detector=round(esr_statistic(state), 1))
                change.pop("certified", None)
                _reset(row, DRIFT, at, newest)
                break
        else:
            row.esr, row.esr_value = state, esr_statistic(state)
            change["detector"] = round(row.esr_value, 1)
    if not row.certified:
        row.certified_at = None  # also clears a date left on a row from before revocations cleared it
    if ours:
        row.upper_bound = anytime_upper_bound(row.k, row.n, alpha, *prior) if row.n else 1.0
    row.updated_at = at
    change.update(n=row.n, k=row.k)
    await session.flush()
    return change


def rules_of(settings: Settings, version: str | None) -> dict[str, Any]:
    """The certificate settings in force and the agent version they belong to, for record_label and advance."""
    return {
        "eps": settings.autonomy_epsilon,
        "alpha": settings.autonomy_alpha,
        "prior": settings.certificate_prior(),
        "drift_threshold": settings.drift_threshold(),
        "version": version,
    }


async def _lock(session: AsyncSession, key: str) -> tuple[Stratum, int]:
    """The stratum's row, locked, and the newest decision number so far."""
    # Create the row if it is missing without racing another first answer (two approvals of a new stratum at once).
    await session.execute(
        pg_insert(Stratum)
        .values(key=key, n=0, k=0, certified=False, revoked=False, last_seq=0)
        .on_conflict_do_nothing(index_elements=["key"])
    )
    row = await session.get(Stratum, key, with_for_update=True, populate_existing=True)
    return row, int(await session.scalar(select(func.max(Approval.seq))) or 0)


async def _answered(
    session: AsyncSession, key: str, *, after: int, audits_only: bool = False
) -> list[tuple[int, bool]]:
    """(seq, wrong) of the stratum's decisions after `after`, in order, up to the first one still unanswered."""
    q = (
        select(Approval.seq, Approval.status)
        .join(Proposal, Proposal.id == Approval.proposal_id)
        .where(Proposal.stratum == key, Approval.seq > after)
        .order_by(Approval.seq)
    )
    if audits_only:
        q = q.where(Approval.audit.is_(True))
    out: list[tuple[int, bool]] = []
    for seq, status in (await session.execute(q)).all():
        if status in UNANSWERED:
            break
        out.append((seq, status != "APPROVED"))
    return out


def _reset(row: Stratum, why: str, at: datetime, newest: int) -> None:
    """Revoke and start a new attempt: only decisions asked for after this moment count towards it."""
    row.revoked, row.revoked_at, row.revoke_reason = True, at, why
    row.certified, row.certified_at, row.n, row.k = False, None, 0, 0
    row.last_seq = newest
    row.esr = row.esr_value = None
    row.upper_bound = 1.0
    row.updated_at = at
