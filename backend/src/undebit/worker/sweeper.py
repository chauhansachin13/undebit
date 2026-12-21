"""The sweeper: the always-on part of Undebit.

Every tick it (1) pulls what the network reported (status changes, reversal files), (2) closes cases that
were waiting on the network once the money is back on time, (3) re-drives cases whose run stopped half way,
and (4) opens a case for every payment whose TAT has passed with money still owed or compensation unpaid,
whether or not the customer complained (RBI: compensation is paid "suo moto, without waiting for a
complaint"). Only unsettled payments are scanned, so the work does not grow with history.
A PostgreSQL advisory lock makes sure only one sweeper runs at a time across processes.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, or_, select, text

from undebit import ledger
from undebit.agent.runner import CaseRunner
from undebit.cases import add_event, set_status
from undebit.db.models import Approval, Case, Notification, Transaction
from undebit.deps import Deps
from undebit.domain import CaseStatus, TxnStatus, rupees
from undebit.observability.tracing import log

# A payment with a case in one of these states is being handled (or a person owns it): do not open another.
BLOCKING_STATES = [
    CaseStatus.OPEN.value,
    CaseStatus.INVESTIGATING.value,
    CaseStatus.AWAITING_APPROVAL.value,
    CaseStatus.ESCALATED.value,
]
STALE_AFTER = timedelta(minutes=30)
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
                case.reply = text
                s.add(Notification(case_id=case.id, channel=case.channel, body=text, sent_at=now))
                await add_event(s, case.id, "reply_sent", "sweeper", now, text=text)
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

    # (3) runs that stopped half way (a crashed process, a task cancelled at shutdown) or decisions
    # claimed but never applied
    async with deps.sessions() as s:
        stale = (
            await s.scalars(
                select(Case.id).where(
                    or_(
                        and_(
                            Case.status.in_([CaseStatus.OPEN.value, CaseStatus.INVESTIGATING.value]),
                            Case.updated_at < now - STALE_AFTER,
                        ),
                        Case.run_started_at < now - STALE_AFTER,  # the run marker was never cleared
                    )
                )
            )
        ).all()
        claimed = (
            await s.scalars(
                select(Approval.case_id).where(
                    Approval.status == "CLAIMED", Approval.decided_at < now - timedelta(minutes=5)
                )
            )
        ).all()
    for case_id in {*stale, *claimed}:
        with contextlib.suppress(Exception):
            if await runner.recover(case_id):
                stats["recovered"] += 1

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
            waiting = (
                await s.scalars(
                    select(Case).where(Case.txn_id == txn_id, Case.status == CaseStatus.WAITING_ON_RAIL.value)
                )
            ).all()
        case = await runner.open(customer_id=customer_id, channel="sweeper", message=None, sweeper_txn=txn_id)
        stats["opened"] += 1
        if waiting:
            async with deps.sessions() as s:
                for old in waiting:
                    row = await s.get(Case, old.id)
                    row.reply = (
                        f"Your money did not come back by the deadline. We have opened follow-up case {case.reference} "
                        "to refund you with compensation; you will get an update here when it is done."
                    )
                    s.add(Notification(case_id=row.id, channel=row.channel, body=row.reply, sent_at=now))
                    await add_event(
                        s,
                        row.id,
                        "follow_up",
                        "sweeper",
                        now,
                        text=f"Deadline passed; follow-up case {case.reference} opened.",
                    )
                await s.commit()
    if any(stats.values()):
        log.info("sweeper.tick", **stats)
    return stats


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
                Case.updated_at >= now - STALE_AFTER,  # a stuck one is recovered, not waited for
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
