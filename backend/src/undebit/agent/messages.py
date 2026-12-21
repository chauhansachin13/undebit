"""Customer-facing wording, composed by code from the policy assessment.

Used by the scripted model and as the safe fallback when a person approves the policy's own fix.
"""

from __future__ import annotations

from typing import Any

from undebit.domain import rupees, to_paise


def compose_reply(a: dict[str, Any], txn: dict[str, Any] | None, reference: str) -> str:
    amount = rupees(to_paise(str(txn["amount_rupees"]))) if txn else "your payment"
    who = f" to {txn['counterparty']}" if txn else ""
    when = f" on {a.get('transaction_date')}" if a.get("transaction_date") else ""
    refund = rupees(to_paise(str(a.get("refund_due_rupees", 0))))
    comp = rupees(to_paise(str(a.get("compensation_owed_rupees", 0))))
    status = a.get("status")
    if status == "within_tat":
        if any(r["action"] == "REVERSE_DEBIT" for r in a.get("recommended_actions", [])):
            body = f"The debit of {refund}{when} should not have happened. We are refunding {refund} to your account now."
        else:
            body = (
                f"Your payment of {amount}{who}{when} did not complete, and the money is on its way back. "
                f"Under RBI rules it must reach you by {a.get('deadline')}. If it is late, you will get ₹100 for every day of delay, without asking."
            )
    elif status == "breached_open":
        body = (
            f"We are sorry. Your payment of {amount}{who}{when} should have come back by {a.get('deadline')}. "
            f"We have refunded {refund} and paid {comp} compensation ({a.get('days_delayed')} day(s) at ₹100 per day, as RBI rules require)."
        )
    elif status == "resolved_late":
        body = f"Your money came back {a.get('days_delayed')} day(s) after the RBI deadline of {a.get('deadline')}. We have credited {comp} as compensation."
    elif status == "resolved_on_time":
        body = f"Your payment of {amount}{who} was returned to your account within the RBI time limit. Nothing more is owed."
    else:
        utr = f" (UTR {txn['utr']})" if txn else ""
        body = f"Your payment of {amount}{who}{when} was successful{utr}. If the receiver cannot see it, they can ask their bank using this UTR."
    return f"{body} Your reference number is {reference}."
