from datetime import datetime, timedelta

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from undebit.domain import IST, ActionType, TxnStatus
from undebit.policy import PolicyEngine, TxnFacts, load_pack
from undebit.policy.engine import _pack_text, _parse_pack

ENGINE = PolicyEngine()
T0 = datetime(2026, 12, 1, 22, 30, tzinfo=IST)  # 10:30 pm IST on 1 December


def facts(
    rail="UPI",
    flow="p2p",
    status=TxnStatus.FAILED_DEBITED,
    amount=2_400_00,
    reversed_=0,
    comp_paid=0,
    reversal_at=None,
    **kw,
):
    return TxnFacts(
        txn_id="txn_1",
        rail=rail,
        flow=flow,
        status=status,
        amount_paise=amount,
        debited_paise=0 if status == TxnStatus.FAILED_NOT_DEBITED else amount,
        reversed_paise=reversed_,
        compensation_paid_paise=comp_paid,
        initiated_at=T0,
        reversal_completed_at=reversal_at,
        **kw,
    )


def at(days: int, hour: int = 12) -> datetime:
    return datetime(2026, 12, 1, hour, tzinfo=IST) + timedelta(days=days)


# Every annex row: (rail, flow, extra facts, expected rule id, TAT days)
ROWS = [
    ("ATM", "cash_withdrawal", {}, "atm.cash_not_dispensed", 5),
    ("CARD", "card_to_card", {}, "card.c2c_not_credited", 1),
    ("CARD", "pos", {}, "card.pos_not_confirmed", 5),
    ("CARD", "ecommerce", {}, "card.cnp_not_confirmed", 5),
    ("IMPS", "p2p", {}, "imps.beneficiary_not_credited", 1),
    ("UPI", "p2p", {}, "upi.p2p_not_credited", 1),
    ("UPI", "p2m", {}, "upi.p2m_not_confirmed", 5),
    ("AEPS", "merchant", {}, "aeps.merchant_not_confirmed", 5),
    ("AEPS", "transfer", {}, "aeps.beneficiary_not_credited", 5),
    ("APBS", "benefit_credit", {}, "apbs.beneficiary_not_credited", 1),
    ("NACH", "credit", {}, "nach.beneficiary_not_credited", 1),
    ("PPI", "onus_p2p", {}, "ppi.onus_not_credited", 1),
    ("PPI", "onus_p2m", {}, "ppi.onus_merchant_not_confirmed", 1),
    ("PPI", "offus", {"underlying_rail": "UPI", "underlying_flow": "p2m"}, "upi.p2m_not_confirmed", 5),
]


def test_pack_has_every_annex_row():
    pack = load_pack()
    assert {r.annex_row for r in pack.rules} == {
        "1(a)",
        "2(a)",
        "2(b)",
        "2(c)",
        "3(a)",
        "4(a)",
        "4(b)",
        "5(a)",
        "5(b)",
        "6(a)",
        "7(a)",
        "7(b)",
        "8(a)",
        "8(b)",
    }
    assert pack.compensation_per_day_paise == 100_00


@pytest.mark.parametrize("receiver", ["beneficiary", "originator", "", None])
def test_a_pack_that_pays_the_compensation_to_someone_else_is_refused(receiver):
    # The ledger always credits the customer who was debited. A pack that names anyone else used to be read
    # and then ignored: the sender was still paid, and still told so.
    raw = yaml.safe_load(_pack_text("rbi_tat_2019"))
    assert {r.compensation_to for r in _parse_pack(raw).rules} == {"remitter"}  # the shipped pack is fine

    next(r for r in raw["rules"] if r["id"] == "upi.p2p_not_credited")["compensation_to"] = receiver
    with pytest.raises(ValueError) as refused:
        _parse_pack(raw)
    message = str(refused.value)
    assert "upi.p2p_not_credited" in message and repr(receiver) in message
    assert "always credits the customer who was debited" in message


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (
            {"compensation_per_day_paise": 200_00},
            "only 10000 is built in",
        ),  # the replies would still say ₹100 a day
        ({"timezone": "UTC"}, "only 'Asia/Kolkata' is built in"),
        ({"currency": "USD"}, "only 'INR' is built in"),
        ({"grace_days": 1}, "pack: 'grace_days' is not read"),
        (
            {"rule": {"compensate_to": "beneficiary"}},
            "rule upi.p2p_not_credited: 'compensate_to' is not read",
        ),
        ({"match": {"channel": "app"}}, "rule upi.p2p_not_credited, match: 'channel' is not read"),
    ],
)
def test_a_pack_that_says_what_the_code_does_not_do_is_refused(change, says):
    # With ₹200 a day in the pack the engine paid ₹800 for four days, and the reply said "at ₹100 per day".
    raw = yaml.safe_load(_pack_text("rbi_tat_2019"))
    rule = next(r for r in raw["rules"] if r["id"] == "upi.p2p_not_credited")
    rule.update(change.pop("rule", {}))
    rule["match"].update(change.pop("match", {}))
    raw.update(change)
    with pytest.raises(ValueError) as refused:
        _parse_pack(raw)
    assert says in str(refused.value)


@pytest.mark.parametrize(("rail", "flow", "extra", "rule_id", "tat"), ROWS)
def test_each_row_deadline_and_compensation(rail, flow, extra, rule_id, tat):
    f = facts(rail=rail, flow=flow, **extra)
    on_deadline = ENGINE.assess(f, at(tat))
    assert on_deadline.rule_id == rule_id
    assert on_deadline.status == "within_tat"
    assert on_deadline.deadline == T0.date() + timedelta(days=tat)
    assert on_deadline.compensation_outstanding_paise == 0
    assert [a.action for a in on_deadline.recommended] == [ActionType.WAIT_FOR_AUTO_REVERSAL]

    three_late = ENGINE.assess(f, at(tat + 3))
    assert three_late.status == "breached_open"
    assert three_late.days_delayed == 3
    assert three_late.refund_due_paise == 2_400_00
    assert three_late.compensation_outstanding_paise == 300_00
    assert three_late.amount_for(ActionType.REVERSE_DEBIT) == 2_400_00
    assert three_late.amount_for(ActionType.PAY_COMPENSATION) == 300_00


def test_t_is_the_ist_calendar_date_not_utc():
    # 22:30 IST on 1 Dec is 17:00 UTC on 1 Dec; 01:00 IST on 2 Dec is still 1 Dec in UTC.
    late_night = datetime(2026, 12, 2, 1, 0, tzinfo=IST)
    f = TxnFacts("t", "UPI", "p2p", TxnStatus.FAILED_DEBITED, 100_00, 100_00, 0, 0, late_night)
    assert ENGINE.assess(f, at(5)).t_date.isoformat() == "2026-12-02"


def test_success_means_nothing_owed():
    a = ENGINE.assess(facts(status=TxnStatus.SUCCESS), at(10))
    assert a.status == "nothing_owed"
    assert a.action_set == ("CLOSE_NO_ACTION",)
    assert a.refund_due_paise == 0 and a.compensation_outstanding_paise == 0


def test_not_debited_means_nothing_owed():
    a = ENGINE.assess(facts(status=TxnStatus.FAILED_NOT_DEBITED), at(10))
    assert a.status == "nothing_owed"


def test_reversed_on_time_closes():
    a = ENGINE.assess(facts(status=TxnStatus.REVERSED, reversed_=2_400_00, reversal_at=at(1, 9)), at(4))
    assert a.status == "resolved_on_time"
    assert a.action_set == ("CLOSE_NO_ACTION",)


def test_reversed_late_owes_compensation_until_paid():
    late = facts(status=TxnStatus.REVERSED, reversed_=2_400_00, reversal_at=at(4, 9))  # T+4 vs T+1
    a = ENGINE.assess(late, at(10))
    assert a.status == "resolved_late" and a.days_delayed == 3
    assert a.amount_for(ActionType.PAY_COMPENSATION) == 300_00
    assert ActionType.REVERSE_DEBIT.value not in a.action_set

    paid = facts(status=TxnStatus.REVERSED, reversed_=2_400_00, reversal_at=at(4, 9), comp_paid=300_00)
    assert ENGINE.assess(paid, at(10)).action_set == ("CLOSE_NO_ACTION",)


def test_partial_reversal_refunds_only_the_rest():
    a = ENGINE.assess(facts(reversed_=1_000_00), at(3))
    assert a.refund_due_paise == 1_400_00
    assert a.amount_for(ActionType.REVERSE_DEBIT) == 1_400_00


def test_credit_push_breach_adds_dispute_but_merchant_payment_does_not():
    assert "RAISE_BENEFICIARY_DISPUTE" in ENGINE.assess(facts(), at(3)).action_set
    assert "RAISE_BENEFICIARY_DISPUTE" not in ENGINE.assess(facts(flow="p2m"), at(8)).action_set


def test_nach_debit_after_mandate_revoked_is_refunded_by_the_bank_inside_tat():
    f = facts(rail="NACH", flow="mandate_debit", status=TxnStatus.SUCCESS, mandate_revoked=True)
    a = ENGINE.assess(f, at(0))
    assert a.rule_id == "nach.debit_after_mandate_revoked"
    assert a.amount_for(ActionType.REVERSE_DEBIT) == 2_400_00
    ok = facts(rail="NACH", flow="mandate_debit", status=TxnStatus.SUCCESS, mandate_revoked=False)
    assert ENGINE.assess(ok, at(0)).covered is False


def test_international_goes_to_a_person():
    a = ENGINE.assess(facts(rail="CARD", flow="ecommerce", domestic=False), at(30))
    assert a.covered is False
    assert a.action_set == ("ESCALATE_TO_HUMAN",)


def test_unknown_flow_goes_to_a_person():
    assert ENGINE.assess(facts(rail="UPI", flow="lite_wallet"), at(3)).action_set == ("ESCALATE_TO_HUMAN",)


def test_fully_reversed_without_r_is_rejected():
    with pytest.raises(ValueError):
        facts(status=TxnStatus.REVERSED, reversed_=2_400_00, reversal_at=None)


@settings(max_examples=300, deadline=None)
@given(
    row=st.sampled_from(ROWS),
    amount=st.integers(min_value=1, max_value=5_00_000_00),
    reversed_fraction=st.floats(min_value=0, max_value=1),
    comp_paid=st.integers(min_value=0, max_value=5_000_00),
    day=st.integers(min_value=0, max_value=60),
)
def test_properties(row, amount, reversed_fraction, comp_paid, day):
    rail, flow, extra, _, tat = row
    reversed_ = int(amount * reversed_fraction)
    full = reversed_ >= amount
    f = TxnFacts(
        "t",
        rail,
        flow,
        TxnStatus.REVERSED if full else TxnStatus.FAILED_DEBITED,
        amount,
        amount,
        reversed_,
        comp_paid,
        T0,
        reversal_completed_at=at(min(day, 30), 9) if full else None,
        **extra,
    )
    a = ENGINE.assess(f, at(day))
    # never negative, never more than the outstanding debit
    assert 0 <= a.refund_due_paise <= amount - min(reversed_, amount)
    assert a.compensation_outstanding_paise >= 0
    assert a.compensation_outstanding_paise == max(0, a.compensation_accrued_paise - comp_paid)
    # compensation is exactly Rs 100 for each day beyond the deadline
    assert a.compensation_accrued_paise == a.days_delayed * 100_00
    # inside the TAT no money moves for rail-reversed rows
    if day <= tat and not full:
        assert a.action_set == ("WAIT_FOR_AUTO_REVERSAL",)
    # money actions match the computed amounts
    assert a.amount_for(ActionType.REVERSE_DEBIT) in (0, a.refund_due_paise)
    assert a.amount_for(ActionType.PAY_COMPENSATION) in (0, a.compensation_outstanding_paise)


@given(day=st.integers(min_value=0, max_value=40))
def test_compensation_grows_by_one_day_at_a_time(day):
    f = facts(rail="ATM", flow="cash_withdrawal")
    today, tomorrow = ENGINE.assess(f, at(day)), ENGINE.assess(f, at(day + 1))
    step = tomorrow.compensation_accrued_paise - today.compensation_accrued_paise
    assert step == (100_00 if day + 1 > 5 else 0)
