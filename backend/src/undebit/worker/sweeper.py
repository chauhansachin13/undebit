"""The sweeper: the always-on part of Undebit.

Every tick it (1) pulls what the network reported (status changes, reversal files), (2) closes cases that
were waiting on the network once the money is back on time, (3) re-drives cases whose run stopped half way
and raises the disputes that a payment left undone, and (4) opens a case for every payment whose TAT has passed
with money still owed or compensation unpaid, whether or not the customer complained (RBI: compensation is paid
"suo moto, without waiting for a complaint"). Only unsettled payments are scanned, so the work does not grow
with history.
A PostgreSQL advisory lock makes sure only one sweeper runs at a time across processes.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Text, and_, cast, exists, func, or_, select, text
from sqlalchemy.orm import aliased

from undebit import ledger
from undebit.agent.graph import settle_up
from undebit.agent.runner import CaseRunner
from undebit.cases import add_event, create_case, set_status, tell_customer
from undebit.db.models import Approval, Case, CaseEvent, Execution, Notification, Proposal, Transaction
from undebit.deps import Deps
from undebit.domain import ActionType, CaseStatus, TxnStatus, rupees
from undebit.observability.tracing import log

# A payment with a case in one of these states is being handled (or a person owns it): do not open another.
BLOCKING_STATES = [
    CaseStatus.OPEN.value,
    CaseStatus.INVESTIGATING.value,
    CaseStatus.AWAITING_APPROVAL.value,
    CaseStatus.ESCALATED.value,
]
STALE_AFTER = timedelta(minutes=30)
CLAIM_STALE_AFTER = timedelta(minutes=5)  # an answer is applied and carried out within seconds
DISPUTE_WITHIN = timedelta(days=30)  # how long after a payment a missing dispute is still looked for
DISPUTE_RETRY = timedelta(hours=6)  # after the network refused one
PAGE = 500


async def _settle_if_done(txn: Transaction, status: str, comp_outstanding: int) -> None:
    if status in ("nothing_owed", "resolved_on_time") or (
        status == "resolved_late" and comp_outstanding == 0
    ):
        txn.settled = True


async def sweep_once(deps: Deps, runner: CaseRunner, *, limit: int = 50) -> dict[str, int]:
    now = deps.now()
    stats = {"rail_updates": 0, "closed_waiting": 0, "recovered": 0, "opened": 0, "settled": 0, "errors": 0}
    async with deps.sessions() as s:
        stats["rail_updates"] = await deps.rail.sync(s, now)
        await s.commit()

    # (2) waiting complaints whose money came back on time
    async with deps.sessions() as s:
        waiting = (await s.scalars(select(Case).where(Case.status == CaseStatus.WAITING_ON_RAIL.value))).all()
        for case in waiting:
            txn = await s.get(Transaction, case.txn_id) if case.txn_id else None
            if txn is None:
                continue
            try:
                a = deps.policy.assess(await ledger.facts_for(s, txn), now)
            except Exception as exc:
                stats["errors"] += 1
                log.warning("sweeper.assess_failed", txn=txn.id, error=str(exc))
                continue
            if a.status == "resolved_on_time":
                text = f"Good news: {rupees(txn.amount_paise)} is back in your account, within the RBI time limit. Reference {case.reference}."
                await tell_customer(s, case, text, now, actor="sweeper")
                await set_status(
                    s,
                    case,
                    CaseStatus.RESOLVED,
                    now,
                    actor="sweeper",
                    note="the network returned the money on time",
                )
                txn.settled = True
                stats["closed_waiting"] += 1
        await s.commit()

    # (3) runs that stopped half way (a crashed process, a task cancelled at shutdown), answers that nobody carried
    # out, and disputes that were not raised
    stats["recovered"] = await recover_cases(runner, await cut_off_cases(deps, now=now))
    for case_id in await missing_disputes(deps, now):
        try:
            await settle_up(deps, case_id)
        except Exception as exc:  # one broken case must not stop the others
            stats["errors"] += 1
            log.warning("sweeper.settle_up_failed", case_id=case_id, error=str(exc))

    # (4) unsettled payments past their deadline with something still owed
    due: list[tuple[str, str]] = []
    after_id = ""
    while len(due) < limit:
        async with deps.sessions() as s:
            page = (
                await s.scalars(
                    select(Transaction)
                    .where(
                        Transaction.settled.is_(False),
                        Transaction.initiated_at <= now,
                        Transaction.id > after_id,
                        or_(
                            Transaction.status.in_(
                                [
                                    TxnStatus.FAILED_DEBITED.value,
                                    TxnStatus.PENDING.value,
                                    TxnStatus.REVERSED.value,
                                ]
                            ),
                            and_(
                                Transaction.status == TxnStatus.SUCCESS.value,
                                Transaction.mandate_revoked.is_(True),
                            ),
                        ),
                    )
                    .order_by(Transaction.id)
                    .limit(PAGE)
                )
            ).all()
            if not page:
                break
            after_id = page[-1].id
            for txn in page:
                try:
                    a = deps.policy.assess(await ledger.facts_for(s, txn), now)
                except Exception as exc:  # one bad record must not stop the sweep for everyone else
                    stats["errors"] += 1
                    log.warning("sweeper.assess_failed", txn=txn.id, error=str(exc))
                    continue
                before = txn.settled
                await _settle_if_done(txn, a.status, a.compensation_outstanding_paise)
                stats["settled"] += int(txn.settled and not before)
                owed = a.refund_due_paise if a.status == "breached_open" else 0
                if not (owed or (a.status == "resolved_late" and a.compensation_outstanding_paise)):
                    continue
                if await _handled(s, txn.id, txn.customer_id, now):
                    continue
                due.append((txn.id, txn.customer_id))
                if len(due) >= limit:
                    break
            await s.commit()

    for txn_id, customer_id in due:
        async with deps.sessions() as s:
            if await _handled(s, txn_id, customer_id, now):  # re-check: a complaint may have picked it up
                continue
            case = await create_case(
                s, customer_id=customer_id, channel="sweeper", message=None, at=now, txn_id=txn_id
            )
            # Whoever complained and was told to wait hears of the follow-up when it is opened, not after it ran: an
            # autonomous one pays at once, and its outcome is the next thing they are told (cases.tell_customer).
            told_to_wait = await s.scalars(
                select(Case).where(Case.txn_id == txn_id, Case.status == CaseStatus.WAITING_ON_RAIL.value)
            )
            for old in told_to_wait.all():
                old.reply = (
                    f"Your money did not come back by the deadline. We have opened follow-up case {case.reference} "
                    "to refund you with compensation; you will get an update here when it is done."
                )
                s.add(Notification(case_id=old.id, channel=old.channel, body=old.reply, sent_at=now))
                await add_event(
                    s,
                    old.id,
                    "follow_up",
                    "sweeper",
                    now,
                    text=f"Deadline passed; follow-up case {case.reference} opened.",
                )
            await s.commit()
        await runner.run(case)
        stats["opened"] += 1
    if any(stats.values()):
        log.info("sweeper.tick", **stats)
    return stats


async def cut_off_cases(deps: Deps, *, now: datetime | None = None) -> dict[str, datetime | None]:
    """Cases whose run stopped half way, and cases where a person has answered and nobody carries the answer out, each
    with the run marker it has.

    With `now`, only those that have looked stuck for a while: another process may still be running them (it
    refreshes the case's marker every minute). Without it, all of them, which is right only where no other
    process runs cases and none has started yet (the one-process sandbox, at startup)."""
    unfinished: Any = Case.status.in_([CaseStatus.OPEN.value, CaseStatus.INVESTIGATING.value])
    marked: Any = Case.run_started_at.is_not(None)  # the run marker was never cleared
    # A person has answered, and the case still waits for them: the answer is not applied yet, or whoever applied it went
    # no further. No marker is needed for this, since that may have been a run that was taken for dead.
    asked = aliased(Approval)
    newest = select(func.max(asked.seq)).where(asked.case_id == Case.id, asked.audit.is_(False))
    answered = (
        select(Case.id, Case.run_started_at)
        .join(Approval, Case.id == Approval.case_id)
        .where(
            Case.status == CaseStatus.AWAITING_APPROVAL.value,
            Approval.seq == newest.scalar_subquery(),
            Approval.status != "PENDING",
        )
    )
    if now is not None:
        unfinished = and_(
            unfinished, Case.updated_at < now - STALE_AFTER, _no_sign_of_life(now - STALE_AFTER)
        )
        marked = Case.run_started_at < now - STALE_AFTER
        since = now - CLAIM_STALE_AFTER
        answered = answered.where(Approval.decided_at < since, _no_sign_of_life(since))
    async with deps.sessions() as s:
        stale = (await s.execute(select(Case.id, Case.run_started_at).where(or_(unfinished, marked)))).all()
        decided = (await s.execute(answered)).all()
    return {case_id: marker for case_id, marker in (*stale, *decided)}


async def missing_disputes(deps: Deps, now: datetime) -> list[str]:
    """Cases that were paid by a proposal which names a dispute with the network, where that dispute was not raised: the
    run that paid died right after the payment, or the network refused. This is read from what was carried out and not
    from a run or its marker, so it does not matter how that run went away. A run that has only just paid is given time
    to raise it itself. Whether the network still owes the money is looked at where the dispute is raised."""
    dispute, other = ActionType.RAISE_BENEFICIARY_DISPUTE.value, aliased(Execution)
    raised = exists().where(other.proposal_id == Execution.proposal_id, other.action == dispute)
    refused = exists().where(
        CaseEvent.case_id == Execution.case_id,
        CaseEvent.kind == "dispute_failed",
        CaseEvent.at > now - DISPUTE_RETRY,
    )
    async with deps.sessions() as s:
        found = await s.scalars(
            select(Execution.case_id)
            .join(Proposal, Proposal.id == Execution.proposal_id)
            .where(
                Execution.executed_at.between(now - DISPUTE_WITHIN, now - STALE_AFTER),
                Execution.action == ActionType.REVERSE_DEBIT.value,
                cast(Proposal.actions, Text).contains(dispute),
                ~raised,
                ~refused,
            )
            .order_by(Execution.id)
        )
        return list(found.all())


def _no_sign_of_life(since: datetime) -> Any:
    """No run has marked the case since then (a run refreshes its marker for as long as it lasts)."""
    return or_(Case.run_started_at.is_(None), Case.run_started_at < since)


async def recover_cases(runner: CaseRunner, cases: Mapping[str, datetime | None]) -> int:
    """Re-drive each case from its last checkpoint, one after the other (CaseRunner.recover is safe to repeat: approvals
    are reused and every money movement has an idempotency key). By the time a case's turn comes its run may have shown
    that it is alive; then its marker is another one, and it is left alone. Returns how many were re-driven."""
    recovered = 0
    for case_id, marker in cases.items():
        try:
            if await runner.recover(case_id, marker):
                recovered += 1
        except Exception as exc:  # one broken case must not stop the others
            log.warning("sweeper.recover_failed", case_id=case_id, error=str(exc))
    return recovered


async def _handled(s: Any, txn_id: str, customer_id: str | None, now: Any) -> bool:
    """Someone is on this payment already: a case for it that is not finished, or a complaint from the same
    customer that has not yet worked out which payment it is about (it may be this one; the next tick
    looks again)."""
    if (
        await s.scalar(
            select(Case.id).where(Case.txn_id == txn_id, Case.status.in_(BLOCKING_STATES)).limit(1)
        )
    ) is not None:
        return True
    if customer_id is None:
        return False
    return (
        await s.scalar(
            select(Case.id)
            .where(
                Case.customer_id == customer_id,
                Case.txn_id.is_(None),
                Case.status.in_([CaseStatus.OPEN.value, CaseStatus.INVESTIGATING.value]),
                # A stuck one is recovered, not waited for.
                or_(Case.updated_at >= now - STALE_AFTER, Case.run_started_at >= now - STALE_AFTER),
            )
            .limit(1)
        )
    ) is not None


# One PostgreSQL advisory-lock key for the sweeper leader ("udbt").
SWEEPER_LOCK_KEY = 0x75646274


async def sweep_with_lock(deps: Deps, runner: CaseRunner) -> dict[str, int] | None:
    """One tick, as the leader: a PostgreSQL advisory lock lets one sweeper run at a time across the API
    and any workers, with or without Redis. The lock belongs to a transaction, so it is released when
    the tick ends or the process dies, and it never expires in the middle of a long tick."""
    async with deps.sessions() as s:
        leader = await s.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": SWEEPER_LOCK_KEY})
        if not leader:
            return None
        try:
            return await sweep_once(deps, runner)
        finally:
            with contextlib.suppress(Exception):
                await s.rollback()  # ends the transaction, which releases the lock


async def run_forever(
    deps: Deps,
    runner: CaseRunner,
    *,
    interval_s: float = 60.0,
    refresh: Any = None,
    stop: asyncio.Event | None = None,
) -> None:
    """Sweep every interval_s seconds until stop is set (the sweep in progress always finishes first)."""
    stop = stop or asyncio.Event()
    while not stop.is_set():
        try:
            if refresh is not None:
                await refresh()
            await sweep_with_lock(deps, runner)
        except Exception as exc:  # keep sweeping; one bad tick must not stop the worker
            log.exception("sweeper.failed", error=str(exc))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
