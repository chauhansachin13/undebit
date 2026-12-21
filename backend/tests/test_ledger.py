import asyncio
from datetime import timedelta

import pytest

from undebit import ledger
from undebit.db.models import Customer, Transaction
from undebit.domain import TxnStatus

pytestmark = pytest.mark.db


async def seed(session, t0, amount=2_400_00, status=TxnStatus.FAILED_DEBITED):
    await ledger.ensure_system_accounts(session)
    session.add(Customer(id="cus_1", name="Asha", created_at=t0))
    await session.flush()
    await ledger.ensure_customer_account(session, "cus_1", "Asha")
    txn = Transaction(
        id="txn_1",
        customer_id="cus_1",
        rail="UPI",
        flow="p2p",
        amount_paise=amount,
        counterparty="Ravi",
        utr="612345678901",
        initiated_at=t0,
        status=status,
        status_updated_at=t0,
    )
    session.add(txn)
    await session.flush()
    await ledger.record_customer_debit(session, txn, t0)
    return txn


async def test_unbalanced_posting_is_refused(db, t0):
    async with db() as s:
        await ledger.ensure_system_accounts(s)
        with pytest.raises(ledger.LedgerError):
            await ledger.post(s, idempotency_key="k", kind="X", legs=[(ledger.SETTLEMENT, 100, 0)], at=t0)
        with pytest.raises(ledger.LedgerError):
            await ledger.post(s, idempotency_key="k", kind="X", legs=[(ledger.SETTLEMENT, 100, 100)], at=t0)


async def test_same_key_posts_once_and_conflicting_reuse_fails(db, t0):
    async with db() as s:
        txn = await seed(s, t0)
        j1, created1 = await ledger.refund(s, txn, 2_400_00, key="refund:case_1", case_id="case_1", at=t0)
        j2, created2 = await ledger.refund(s, txn, 2_400_00, key="refund:case_1", case_id="case_1", at=t0)
        assert created1 and not created2 and j1.id == j2.id
        assert await ledger.balance(s, "cust:cus_1") == 0  # -2400 debit +2400 refund, once
        with pytest.raises(ledger.IdempotencyConflict):
            await ledger.refund(s, txn, 1_00, key="refund:case_1", case_id="case_1", at=t0)


async def test_late_rail_reversal_after_our_refund_does_not_pay_twice(db, t0):
    async with db() as s:
        txn = await seed(s, t0)
        await ledger.refund(s, txn, 2_400_00, key="refund:c1", case_id="c1", at=t0 + timedelta(days=3))
        await ledger.apply_rail_reversal(s, txn, 2_400_00, "evt_1", t0 + timedelta(days=4))
        assert await ledger.balance(s, "cust:cus_1") == 0
        assert await ledger.balance(s, ledger.RECEIVABLE) == 0  # the network repaid what we fronted
        assert await ledger.balance(s, ledger.SETTLEMENT) == 0
        d, c = await ledger.trial_balance(s)
        assert d == c


async def test_money_facts_track_partial_and_full_return(db, t0):
    async with db() as s:
        txn = await seed(s, t0)
        await ledger.apply_rail_reversal(s, txn, 1_000_00, "evt_a", t0 + timedelta(days=1))
        m = await ledger.money_facts(s, txn.id)
        assert (m.debited, m.returned, m.outstanding, m.returned_in_full_at) == (
            2_400_00,
            1_000_00,
            1_400_00,
            None,
        )
        await ledger.apply_rail_reversal(s, txn, 1_400_00, "evt_b", t0 + timedelta(days=2))
        await ledger.pay_compensation(s, txn, 100_00, key="comp:c1", case_id="c1", at=t0 + timedelta(days=2))
        facts = await ledger.facts_for(s, txn)
        assert facts.status == TxnStatus.REVERSED
        assert facts.reversed_paise == 2_400_00 and facts.compensation_paid_paise == 100_00
        assert facts.reversal_completed_at == t0 + timedelta(days=2)


async def test_concurrent_writers_with_one_key_move_money_once(db, t0):
    async with db() as s:
        await seed(s, t0)
        await s.commit()

    async def attempt():
        async with db() as s:
            txn = await s.get(Transaction, "txn_1")
            journal, created = await ledger.refund(s, txn, 2_400_00, key="refund:race", case_id="c", at=t0)
            await s.commit()
            return journal.id, created

    results = await asyncio.gather(*(attempt() for _ in range(8)))
    assert len({jid for jid, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    async with db() as s:
        assert await ledger.balance(s, "cust:cus_1") == 0
