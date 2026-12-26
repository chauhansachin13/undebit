"""Double-entry ledger.

Every money movement is one `Journal` whose entries balance (total debits == total credits) and which
carries a unique idempotency key: posting the same key twice returns the first journal and moves no
money. Customer accounts are liabilities of the bank, so a customer's balance is credits minus debits.

Accounts:
    cust:<customer_id>            the customer's account
    settlement:network            money in flight with the payment network
    receivable:network_disputes   money we fronted to a customer and will recover from the network
    expense:compensation          RBI TAT compensation paid out
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from undebit.db.models import Account, Journal, LedgerEntry, Transaction
from undebit.domain import TxnStatus
from undebit.policy import TxnFacts

SETTLEMENT = "settlement:network"
RECEIVABLE = "receivable:network_disputes"
COMP_EXPENSE = "expense:compensation"

SYSTEM_ACCOUNTS = {
    SETTLEMENT: ("settlement", "Network settlement (in flight)"),
    RECEIVABLE: ("receivable", "Receivable from network disputes"),
    COMP_EXPENSE: ("expense", "RBI TAT compensation"),
}


class LedgerError(Exception):
    pass


class IdempotencyConflict(LedgerError):
    """The key was used before for a different posting."""


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def step_id(prefix: str, *parts: object) -> str:
    """The same id for the same parts. A step that is cut off and run again then writes its row again, not a second
    one."""
    return f"{prefix}_{hashlib.sha256('|'.join(map(str, parts)).encode()).hexdigest()[:16]}"


def customer_account(customer_id: str) -> str:
    return f"cust:{customer_id}"


async def ensure_system_accounts(session: AsyncSession) -> None:
    """Another process may be doing the same at this moment."""
    accounts = [{"id": id_, "kind": kind, "name": name} for id_, (kind, name) in SYSTEM_ACCOUNTS.items()]
    await session.execute(insert(Account).values(accounts).on_conflict_do_nothing())


async def ensure_customer_account(session: AsyncSession, customer_id: str, name: str) -> str:
    acc_id = customer_account(customer_id)
    if await session.get(Account, acc_id) is None:
        session.add(Account(id=acc_id, kind="customer", customer_id=customer_id, name=name))
        await session.flush()
    return acc_id


async def post(
    session: AsyncSession,
    *,
    idempotency_key: str,
    kind: str,
    legs: list[tuple[str, int, int]],
    at: datetime,
    txn_id: str | None = None,
    case_id: str | None = None,
    memo: str | None = None,
) -> tuple[Journal, bool]:
    """Post a balanced journal. Returns (journal, created). legs = [(account_id, debit, credit), ...]."""
    legs = [(a, d, c) for a, d, c in legs if d or c]
    if not legs:
        raise LedgerError("empty posting")
    for acc, debit, credit in legs:
        if debit < 0 or credit < 0 or (debit and credit):
            raise LedgerError(f"bad leg for {acc}: debit={debit} credit={credit}")
    total_d, total_c = sum(d for _, d, _ in legs), sum(c for _, _, c in legs)
    if total_d != total_c:
        raise LedgerError(f"unbalanced posting: debits {total_d} != credits {total_c}")

    existing = await session.scalar(select(Journal).where(Journal.idempotency_key == idempotency_key))
    if existing is not None:
        return await _check_replay(session, existing, kind, total_d), False

    journal = Journal(
        id=new_id("jrn"),
        idempotency_key=idempotency_key,
        kind=kind,
        txn_id=txn_id,
        case_id=case_id,
        memo=memo,
        created_at=at,
    )
    journal.entries = [LedgerEntry(account_id=a, debit_paise=d, credit_paise=c) for a, d, c in legs]
    try:
        async with session.begin_nested():
            session.add(journal)
            await session.flush()
    except IntegrityError:
        # Lost a race with another writer using the same key: return the winner.
        existing = await session.scalar(select(Journal).where(Journal.idempotency_key == idempotency_key))
        if existing is None:
            raise
        return await _check_replay(session, existing, kind, total_d), False
    return journal, True


async def _check_replay(session: AsyncSession, journal: Journal, kind: str, total: int) -> Journal:
    amount = await session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.debit_paise), 0)).where(
            LedgerEntry.journal_id == journal.id
        )
    )
    if journal.kind != kind or int(amount or 0) != total:
        raise IdempotencyConflict(
            f"key {journal.idempotency_key!r} was used for {journal.kind} {amount}, not {kind} {total}"
        )
    return journal


async def balance(session: AsyncSession, account_id: str) -> int:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(LedgerEntry.credit_paise), 0),
                func.coalesce(func.sum(LedgerEntry.debit_paise), 0),
            ).where(LedgerEntry.account_id == account_id)
        )
    ).one()
    return int(row[0]) - int(row[1])


async def trial_balance(session: AsyncSession) -> tuple[int, int]:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(LedgerEntry.debit_paise), 0),
                func.coalesce(func.sum(LedgerEntry.credit_paise), 0),
            )
        )
    ).one()
    return int(row[0]), int(row[1])


# ---------------------------------------------------------------------------------------------- postings


async def record_customer_debit(session: AsyncSession, txn: Transaction, at: datetime) -> Journal:
    journal, _ = await post(
        session,
        idempotency_key=f"debit:{txn.id}",
        kind="CUSTOMER_DEBIT",
        legs=[(customer_account(txn.customer_id), txn.amount_paise, 0), (SETTLEMENT, 0, txn.amount_paise)],
        at=at,
        txn_id=txn.id,
        memo=f"{txn.rail} {txn.flow} to {txn.counterparty}",
    )
    return journal


async def apply_rail_reversal(
    session: AsyncSession, txn: Transaction, amount: int, event_id: str, at: datetime
) -> Journal:
    """The network returned `amount`. Whatever the customer is still owed goes to the customer; the rest
    repays a refund we already fronted (so a late reversal never pays the customer twice)."""
    # Lock the payment first, so a refund being executed at the same moment cannot also be counted as outstanding.
    await session.execute(select(Transaction.id).where(Transaction.id == txn.id).with_for_update())
    facts = await money_facts(session, txn.id)
    to_customer = min(amount, facts.outstanding)
    to_receivable = amount - to_customer
    journal, _ = await post(
        session,
        idempotency_key=f"rail_reversal:{event_id}",
        kind="RAIL_REVERSAL",
        legs=[
            (SETTLEMENT, amount, 0),
            (customer_account(txn.customer_id), 0, to_customer),
            (RECEIVABLE, 0, to_receivable),
        ],
        at=at,
        txn_id=txn.id,
        memo="Reversal received from the network"
        + (" (recovers an earlier refund)" if to_receivable else ""),
    )
    return journal


async def refund(
    session: AsyncSession, txn: Transaction, amount: int, *, key: str, case_id: str | None, at: datetime
) -> tuple[Journal, bool]:
    return await post(
        session,
        idempotency_key=key,
        kind="REFUND",
        legs=[(RECEIVABLE, amount, 0), (customer_account(txn.customer_id), 0, amount)],
        at=at,
        txn_id=txn.id,
        case_id=case_id,
        memo="Refund of a failed debit after the TAT deadline; to be recovered from the network",
    )


async def pay_compensation(
    session: AsyncSession, txn: Transaction, amount: int, *, key: str, case_id: str | None, at: datetime
) -> tuple[Journal, bool]:
    return await post(
        session,
        idempotency_key=key,
        kind="COMPENSATION",
        legs=[(COMP_EXPENSE, amount, 0), (customer_account(txn.customer_id), 0, amount)],
        at=at,
        txn_id=txn.id,
        case_id=case_id,
        memo="RBI TAT compensation (Rs 100 per day of delay)",
    )


async def network_owes(session: AsyncSession, txn_id: str) -> int:
    """What the network still has to return for a payment that we refunded first, in paise."""
    owed = await session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.debit_paise - LedgerEntry.credit_paise), 0))
        .join(Journal, Journal.id == LedgerEntry.journal_id)
        .where(Journal.txn_id == txn_id, LedgerEntry.account_id == RECEIVABLE)
    )
    return int(owed)


# ---------------------------------------------------------------------------------------------- facts


@dataclass(frozen=True)
class MoneyFacts:
    debited: int
    returned: int  # rail reversals that reached the customer + our refunds
    compensation_paid: int
    returned_in_full_at: datetime | None

    @property
    def outstanding(self) -> int:
        return max(0, self.debited - self.returned)


async def money_facts(session: AsyncSession, txn_id: str) -> MoneyFacts:
    rows = (
        await session.execute(
            select(Journal.kind, Journal.created_at, LedgerEntry.debit_paise, LedgerEntry.credit_paise)
            .join(LedgerEntry, LedgerEntry.journal_id == Journal.id)
            .join(Account, Account.id == LedgerEntry.account_id)
            .where(Journal.txn_id == txn_id, Account.kind == "customer")
            .order_by(Journal.created_at, Journal.id)
        )
    ).all()
    # Two passes: the debit total first, so a reversal stamped at (or before) the debit's time is still counted right.
    debited = sum(debit for kind, _, debit, _ in rows if kind == "CUSTOMER_DEBIT")
    returned = comp = 0
    full_at: datetime | None = None
    for kind, at, _debit, credit in rows:
        if kind in ("RAIL_REVERSAL", "REFUND"):
            returned += credit
            if debited and returned >= debited and full_at is None:
                full_at = at
        elif kind == "COMPENSATION":
            comp += credit
    return MoneyFacts(debited=debited, returned=returned, compensation_paid=comp, returned_in_full_at=full_at)


async def facts_for(session: AsyncSession, txn: Transaction) -> TxnFacts:
    m = await money_facts(session, txn.id)
    status = TxnStatus(txn.status)
    if m.debited and m.outstanding == 0 and status in (TxnStatus.FAILED_DEBITED, TxnStatus.PENDING):
        status = TxnStatus.REVERSED
    return TxnFacts(
        txn_id=txn.id,
        rail=txn.rail,
        flow=txn.flow,
        status=status,
        amount_paise=txn.amount_paise,
        debited_paise=m.debited,
        reversed_paise=m.returned,
        compensation_paid_paise=m.compensation_paid,
        initiated_at=txn.initiated_at,
        reversal_completed_at=m.returned_in_full_at,
        domestic=txn.domestic,
        mandate_revoked=txn.mandate_revoked,
        underlying_rail=txn.underlying_rail,
        underlying_flow=txn.underlying_flow,
    )
