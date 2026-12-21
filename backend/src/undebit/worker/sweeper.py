"""The sweeper: the always-on part of Undebit.

Every tick it (1) pulls what the network reported (status changes, reversal files), (2) closes cases that
were waiting on the network once the money is back on time, and (3) opens a case for every failed payment
whose TAT has passed with money still outstanding or compensation unpaid, whether or not the customer
complained (RBI: compensation is paid "suo moto, without waiting for a complaint").
With Redis, only one sweeper runs at a time across processes.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from sqlalchemy import select

from undebit import ledger
from undebit.agent.runner import CaseRunner
from undebit.cases import add_event, set_status
from undebit.db.models import Case, Notification, Transaction
from undebit.deps import Deps
from undebit.domain import CaseStatus, TxnStatus, rupees
from undebit.observability.tracing import log

OPEN_STATES = [CaseStatus.OPEN.value, CaseStatus.INVESTIGATING.value, CaseStatus.AWAITING_APPROVAL.value]


async def sweep_once(deps: Deps, runner: CaseRunner, *, limit: int = 50) -> dict[str, int]:
    now = deps.now()
    stats = {"rail_updates": 0, "closed_waiting": 0, "opened": 0}
    async with deps.sessions() as s:
        stats["rail_updates"] = await deps.rail.sync(s, now)
        await s.commit()

    # (2) waiting cases whose money came back
    async with deps.sessions() as s:
        waiting = (await s.scalars(select(Case).where(Case.status == CaseStatus.WAITING_ON_RAIL.value))).all()
        for case in waiting:
            txn = await s.get(Transaction, case.txn_id) if case.txn_id else None
            if txn is None:
                continue
            a = deps.policy.assess(await ledger.facts_for(s, txn), now)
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
                stats["closed_waiting"] += 1
        await s.commit()

    # (3) failed payments past their deadline with something still owed
    async with deps.sessions() as s:
        candidates = (
            await s.scalars(
                select(Transaction)
                .where(
                    Transaction.status.in_(
                        [TxnStatus.FAILED_DEBITED.value, TxnStatus.PENDING.value, TxnStatus.REVERSED.value]
                    ),
                    Transaction.initiated_at <= now,
                )
                .order_by(Transaction.initiated_at)
                .limit(2000)
            )
        ).all()
        due: list[tuple[str, str, list[Case]]] = []
        for txn in candidates:
            a = deps.policy.assess(await ledger.facts_for(s, txn), now)
            owed = a.refund_due_paise if a.status == "breached_open" else 0
            if not (owed or (a.status == "resolved_late" and a.compensation_outstanding_paise)):
                continue
            cases = (await s.scalars(select(Case).where(Case.txn_id == txn.id))).all()
            if any(c.status in OPEN_STATES for c in cases):
                continue  # someone is already on it
            due.append(
                (txn.id, txn.customer_id, [c for c in cases if c.status == CaseStatus.WAITING_ON_RAIL.value])
            )
            if len(due) >= limit:
                break

    for txn_id, customer_id, waiting_cases in due:
        case = await runner.open(customer_id=customer_id, channel="sweeper", message=None, sweeper_txn=txn_id)
        stats["opened"] += 1
        if waiting_cases:
            async with deps.sessions() as s:
                for old in waiting_cases:
                    old_row = await s.get(Case, old.id)
                    await add_event(
                        s,
                        old_row.id,
                        "follow_up",
                        "sweeper",
                        now,
                        text=f"Deadline passed; follow-up case {case.reference} opened.",
                    )
                    await set_status(
                        s,
                        old_row,
                        CaseStatus.RESOLVED,
                        now,
                        actor="sweeper",
                        note=f"handed to follow-up case {case.reference}",
                    )
                await s.commit()
    if any(stats.values()):
        log.info("sweeper.tick", **stats)
    return stats


async def run_forever(
    deps: Deps, runner: CaseRunner, *, interval_s: float = 60.0, redis: Any = None, refresh: Any = None
) -> None:
    while True:
        try:
            if refresh is not None:
                await refresh()
            if redis is None:
                await sweep_once(deps, runner)
            else:
                lock = redis.lock("undebit:sweeper", timeout=max(30, int(interval_s * 5)), blocking_timeout=0)
                if await lock.acquire():
                    try:
                        await sweep_once(deps, runner)
                    finally:
                        with contextlib.suppress(Exception):
                            await lock.release()
        except Exception as exc:  # keep sweeping; one bad tick must not stop the worker
            log.exception("sweeper.failed", error=str(exc))
        await asyncio.sleep(interval_s)
