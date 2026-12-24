"""Shared vocabulary: rails, transaction states, actions, routes and money helpers.

Money is always an integer number of paise. Dates that the rules count (T, R) are calendar dates in
Asia/Kolkata.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class Rail(StrEnum):
    UPI = "UPI"
    IMPS = "IMPS"
    CARD = "CARD"
    ATM = "ATM"
    AEPS = "AEPS"
    APBS = "APBS"
    NACH = "NACH"
    PPI = "PPI"


class TxnStatus(StrEnum):
    """What the rail last reported about a transaction."""

    SUCCESS = "SUCCESS"  # money reached the beneficiary / merchant / cash dispensed
    FAILED_NOT_DEBITED = "FAILED_NOT_DEBITED"  # failed, the customer was never debited
    FAILED_DEBITED = "FAILED_DEBITED"  # customer debited, the other side did not complete
    PENDING = "PENDING"  # outcome not known yet ("deemed" at the switch)
    REVERSED = "REVERSED"  # failed and the debit has come back to the customer


class ActionType(StrEnum):
    WAIT_FOR_AUTO_REVERSAL = "WAIT_FOR_AUTO_REVERSAL"
    REVERSE_DEBIT = "REVERSE_DEBIT"
    PAY_COMPENSATION = "PAY_COMPENSATION"
    RAISE_BENEFICIARY_DISPUTE = "RAISE_BENEFICIARY_DISPUTE"
    CLOSE_NO_ACTION = "CLOSE_NO_ACTION"
    ESCALATE_TO_HUMAN = "ESCALATE_TO_HUMAN"


MONEY_ACTIONS = frozenset({ActionType.REVERSE_DEBIT, ActionType.PAY_COMPENSATION})


class Route(StrEnum):
    """Where triage sends a customer message."""

    FAILED_TRANSFER = "failed_transfer"
    MERCHANT_PAYMENT = "merchant_payment"
    DUPLICATE_DEBIT = "duplicate_debit"
    ATM_CASH = "atm_cash"
    WALLET_LOAD = "wallet_load"
    MANDATE = "mandate"
    FRAUD = "fraud"
    OTHER = "other"
    UNSURE = "unsure"


IN_SCOPE_ROUTES = frozenset(
    {
        Route.FAILED_TRANSFER,
        Route.MERCHANT_PAYMENT,
        Route.DUPLICATE_DEBIT,
        Route.ATM_CASH,
        Route.WALLET_LOAD,
        Route.MANDATE,
    }
)


class CaseStatus(StrEnum):
    OPEN = "OPEN"
    INVESTIGATING = "INVESTIGATING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    WAITING_ON_RAIL = "WAITING_ON_RAIL"  # within TAT, we told the customer the deadline
    RESOLVED = "RESOLVED"
    ESCALATED = "ESCALATED"  # a person owns it now
    REJECTED = "REJECTED"  # nothing owed (e.g. payment was successful)


class Decision(StrEnum):
    AUTO = "AUTO"
    HUMAN = "HUMAN"
    BLOCK = "BLOCK"


def rupees(paise: int) -> str:
    """Format paise as Indian rupees with Indian digit grouping, e.g. 123456700 -> '₹12,34,567'."""
    sign = "-" if paise < 0 else ""
    paise = abs(paise)
    whole, frac = divmod(paise, 100)
    s = str(whole)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join([*groups, tail])
    return f"{sign}₹{s}" + (f".{frac:02d}" if frac else "")


def to_paise(rupee_amount: float | int | str) -> int:
    """Parse a rupee amount ("2,400", "2400.50", 2400) into paise without float drift."""
    text = str(rupee_amount).replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    if "." in text:
        whole, frac = text.split(".", 1)
        frac = (frac + "00")[:2]
    else:
        whole, frac = text, "00"
    return int(whole or "0") * 100 + int(frac)


def ist_date(moment: datetime) -> date:
    """Calendar date of an aware datetime in Asia/Kolkata."""
    if moment.tzinfo is None:
        raise ValueError("naive datetime: pass an aware datetime")
    return moment.astimezone(IST).date()


def amount_band(paise: int) -> str:
    """Coarse amount band used in autonomy strata."""
    if paise <= 2_000_00:
        return "<=2k"
    if paise <= 10_000_00:
        return "<=10k"
    if paise <= 1_00_000_00:
        return "<=1L"
    return ">1L"


# Every amount of a band is above this. The first band also holds decisions that pay nothing, which no limit stops.
BAND_FLOOR = {"<=2k": -1, "<=10k": 2_000_00, "<=1L": 10_000_00, ">1L": 1_00_000_00}
