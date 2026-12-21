"""A simulated payment network.

Each simulated transaction carries a hidden script in `Transaction.meta["sim"]`: whether it succeeds,
when a failure becomes known, and when (or whether) the network reverses the debit. As the clock moves,
`sync` turns the script into what a real switch would report: status changes and reversal events, which
are posted to the ledger.
"""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from undebit import ledger
from undebit.clock import Clock
from undebit.db.models import RailEvent, Transaction
from undebit.domain import TxnStatus
from undebit.rails.base import RailStatus


@dataclass(frozen=True)
class SimScript:
    outcome: str  # success | failed_not_debited | failed_debited
    confirm_after_h: float = 0.0  # failure becomes known this long after initiation (PENDING before)
    reversal_after_h: float | None = None  # the network reverses this long after initiation; None = stuck
    reversal_fraction: float = 1.0  # < 1 for a partial reversal


def new_utr() -> str:
    return str(secrets.randbelow(9 * 10**11) + 10**11)


class SimRail:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock

    async def create_txn(
        self,
        session: AsyncSession,
        *,
        txn_id: str,
        customer_id: str,
        rail: str,
        flow: str,
        amount_paise: int,
        counterparty: str,
        initiated_at: datetime,
        script: SimScript,
        counterparty_ref: str | None = None,
        domestic: bool = True,
        mandate_revoked: bool = False,
        underlying_rail: str | None = None,
        underlying_flow: str | None = None,
        description: str | None = None,
    ) -> Transaction:
        status = self._status_at(script, initiated_at, initiated_at)
        txn = Transaction(
            id=txn_id,
            customer_id=customer_id,
            rail=rail,
            flow=flow,
            amount_paise=amount_paise,
            counterparty=counterparty,
            counterparty_ref=counterparty_ref,
            utr=new_utr(),
            initiated_at=initiated_at,
            status=status.value,
            status_updated_at=initiated_at,
            domestic=domestic,
            mandate_revoked=mandate_revoked,
            underlying_rail=underlying_rail,
            underlying_flow=underlying_flow,
            description=description,
            meta={"sim": asdict(script)},
        )
        session.add(txn)
        await session.flush()
        if script.outcome != "failed_not_debited":
            await ledger.record_customer_debit(session, txn, initiated_at)
            session.add(
                RailEvent(
                    id=f"debit:{txn.id}",
                    txn_id=txn.id,
                    kind="DEBIT",
                    amount_paise=amount_paise,
                    at=initiated_at,
                )
            )
        if script.outcome == "success":
            session.add(
                RailEvent(
                    id=f"credit:{txn.id}",
                    txn_id=txn.id,
                    kind="CREDIT_BENEFICIARY",
                    amount_paise=amount_paise,
                    at=initiated_at,
                )
            )
        await session.flush()
        return txn

    @staticmethod
    def _status_at(script: SimScript, initiated_at: datetime, at: datetime) -> TxnStatus:
        if script.outcome == "success":
            return TxnStatus.SUCCESS
        if script.outcome == "failed_not_debited":
            return TxnStatus.FAILED_NOT_DEBITED
        hours = (at - initiated_at).total_seconds() / 3600
        if (
            script.reversal_after_h is not None
            and hours >= script.reversal_after_h
            and script.reversal_fraction >= 1
        ):
            return TxnStatus.REVERSED
        if hours < script.confirm_after_h:
            return TxnStatus.PENDING
        return TxnStatus.FAILED_DEBITED

    @staticmethod
    def script_of(txn: Transaction) -> SimScript | None:
        raw = (txn.meta or {}).get("sim")
        return SimScript(**raw) if raw else None

    async def _apply(self, session: AsyncSession, txn: Transaction, now: datetime) -> int:
        script = self.script_of(txn)
        if script is None:
            return 0
        applied = 0
        new_status = self._status_at(script, txn.initiated_at, now)
        if script.outcome == "failed_debited" and script.reversal_after_h is not None:
            reversal_at = txn.initiated_at + timedelta(hours=script.reversal_after_h)
            event_id = f"reversal:{txn.id}"
            if reversal_at <= now and await session.get(RailEvent, event_id) is None:
                amount = round(txn.amount_paise * script.reversal_fraction)
                session.add(
                    RailEvent(
                        id=event_id, txn_id=txn.id, kind="REVERSAL", amount_paise=amount, at=reversal_at
                    )
                )
                await ledger.apply_rail_reversal(session, txn, amount, event_id, reversal_at)
                applied += 1
        if new_status.value != txn.status:
            txn.status = new_status.value
            txn.status_updated_at = now
            applied += 1
        if applied:
            await session.flush()
        return applied

    async def sync(self, session: AsyncSession, now: datetime | None = None) -> int:
        now = now or self.clock.now()
        open_txns = (
            await session.scalars(
                select(Transaction).where(
                    Transaction.status.in_([TxnStatus.PENDING.value, TxnStatus.FAILED_DEBITED.value])
                )
            )
        ).all()
        total = 0
        for txn in open_txns:
            total += await self._apply(session, txn, now)
        return total

    async def live_status(self, session: AsyncSession, txn: Transaction) -> RailStatus:
        now = self.clock.now()
        await self._apply(session, txn, now)
        events = (
            await session.scalars(select(RailEvent).where(RailEvent.txn_id == txn.id).order_by(RailEvent.at))
        ).all()
        return RailStatus(
            txn_id=txn.id,
            status=txn.status,
            checked_at=now,
            events=[{"kind": e.kind, "amount_paise": e.amount_paise, "at": e.at.isoformat()} for e in events],
            detail=_detail(txn.status),
        )

    async def raise_dispute(self, session: AsyncSession, txn: Transaction, reason: str) -> str:
        ref = f"DSP{txn.utr[-8:]}{secrets.token_hex(2).upper()}"
        meta = dict(txn.meta or {})
        meta.setdefault("disputes", []).append(
            {"ref": ref, "reason": reason[:200], "at": self.clock.now().isoformat()}
        )
        txn.meta = meta
        await session.flush()
        return ref


def _detail(status: str) -> str:
    return {
        "SUCCESS": "Credited to the beneficiary / confirmed by the merchant.",
        "FAILED_NOT_DEBITED": "Declined before the debit; the customer was not charged.",
        "FAILED_DEBITED": "Debited, but the beneficiary or merchant side did not complete.",
        "PENDING": "Outcome not yet known at the switch (deemed / timed out).",
        "REVERSED": "The debit has been returned to the customer.",
    }.get(status, status)
