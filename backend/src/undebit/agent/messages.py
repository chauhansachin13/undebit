"""Customer-facing wording, composed by code from the policy assessment.

Every reply a customer gets is written here or in the graph's other fixed texts, never by the model: the reply sent
after executed actions on a payment the rules cover (autonomous or approved by a person) says the amounts that were
executed, and a case that waits for a person gets the holding reply. The scripted model uses compose_reply too.
"""

from __future__ import annotations

from typing import Any

from undebit.domain import rupees, to_paise


def holding_reply(reference: str) -> str:
    """What the customer is told while a person owns the case: no facts, no promise, only the reference."""
    return f"A colleague is reviewing your case and will reply soon. Your reference number is {reference}."


def paid_reply(refund_paise: int, compensation_paise: int, reference: str) -> str:
    """What was paid, and nothing else: for a case an earlier release settled without a reply written by code."""
    paid = [f"refunded {rupees(refund_paise)}"] if refund_paise else []
    paid += [f"paid {rupees(compensation_paise)} compensation"] if compensation_paise else []
    if not paid:
        return holding_reply(reference)
    return f"We have {' and '.join(paid)}. Your reference number is {reference}."


def compose_reply(a: dict[str, Any], txn: dict[str, Any] | None, reference: str) -> str:
    # Without the payment's details the sentences still read well ("Your payment on 2026-12-20 ..."), never
    # "Your payment of your payment ...".
    payment = (
        f"Your payment of {rupees(to_paise(str(txn['amount_rupees'])))} to {txn['counterparty']}"
        if txn
        else "Your payment"
    )
    when = f" on {a.get('transaction_date')}" if a.get("transaction_date") else ""
    refund = rupees(to_paise(str(a.get("refund_due_rupees", 0))))
    comp_paise = to_paise(str(a.get("compensation_owed_rupees", 0)))
    comp = rupees(comp_paise)
    status = a.get("status")
    if status == "within_tat":
        if any(r["action"] == "REVERSE_DEBIT" for r in a.get("recommended_actions", [])):
            body = f"The debit of {refund}{when} should not have happened. We are refunding {refund} to your account now."
        else:
            body = (
                f"{payment}{when} did not complete, and the money is on its way back. "
                f"Under RBI rules it must reach you by {a.get('deadline')}. If it is late, you will get ₹100 for every day of delay, without asking."
            )
    elif status == "breached_open":
        late = f"We are sorry. {payment}{when} should have come back by {a.get('deadline')}. "
        if comp_paise:
            body = late + (
                f"We have refunded {refund} and paid {comp} compensation ({a.get('days_delayed')} day(s) at ₹100 per day, as RBI rules require)."
            )
        else:  # the compensation for these days was paid earlier: never "paid ₹0 compensation"
            body = late + f"We have refunded {refund}. Compensation for the delay was already paid."
    elif status == "resolved_late":
        came_back = f"Your money came back {a.get('days_delayed')} day(s) after the RBI deadline of {a.get('deadline')}."
        if comp_paise:
            body = f"{came_back} We have credited {comp} as compensation."
        else:
            body = f"{came_back} The compensation for the delay was already paid, so nothing more is owed."
    elif status == "resolved_on_time":
        body = f"{payment} was returned to your account within the RBI time limit. Nothing more is owed."
    elif status == "nothing_owed" and txn and txn.get("status") == "SUCCESS":
        if txn.get("utr"):
            body = f"{payment}{when} was successful (UTR {txn['utr']}). If the receiver cannot see it, they can ask their bank using this UTR."
        else:
            body = f"{payment}{when} was successful. If the receiver cannot see it, they can ask their bank to trace it."
    elif status == "nothing_owed" and txn and txn.get("status") == "FAILED_NOT_DEBITED":
        body = f"{payment}{when} did not go through, and your account was not debited, so nothing is owed."
    elif status == "nothing_owed" and txn:
        body = f"{payment}{when} has not taken any money from your account, so nothing is owed."
    elif status == "nothing_owed":  # without the payment's details, claim nothing about how it went
        body = f"We checked your payment{when}: nothing is owed under the RBI rules."
    else:  # a status this text does not know: promise nothing
        body = "A colleague is reviewing your case and will reply soon."
    return f"{body} Your reference number is {reference}."
