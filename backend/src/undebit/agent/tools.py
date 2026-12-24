"""Tools the agent can call.

Investigation tools are read-only (apart from recording what the network reports) and only ever see the
case's own customer. The two submission tools, `propose_resolution` and `escalate`, are not run here: the
graph sends them to the review step (guardrails and autonomy gate). No tool moves money.
"""

from __future__ import annotations

import inspect
import json
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from undebit import ledger
from undebit.db.models import RailEvent, Transaction
from undebit.deps import Deps
from undebit.domain import IST, TxnStatus, rupees

SUBMIT_TOOLS = ("propose_resolution", "escalate")
MAX_RUPEES = 10_00_00_000  # Rs 10 crore: anything larger is not a retail payment


def rupees_to_paise(value: float | int) -> int:
    """Rupees from a model's JSON number to integer paise, without float drift and without exponent tricks."""
    d = Decimal(str(value))
    if not d.is_finite() or d < 0 or d > MAX_RUPEES:
        raise ValueError(f"amount out of range: {value!r}")
    return int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


class FindTransactions(BaseModel):
    """Search the customer's payments. All filters are optional. Returns up to 10 matches, newest first.
    Start broad (amount only) and narrow down if there are many matches."""

    amount_rupees: float | None = Field(
        None,
        ge=0,
        le=MAX_RUPEES,
        allow_inf_nan=False,
        description="Amount the customer mentioned, in rupees.",
    )
    on_or_after: str | None = Field(None, description="Earliest payment date, YYYY-MM-DD (India time).")
    on_or_before: str | None = Field(None, description="Latest payment date, YYYY-MM-DD (India time).")
    counterparty: str | None = Field(None, description="Part of the merchant's or person's name.")
    only_problem_payments: bool = Field(
        False,
        description="If true, only failed, pending or reversed payments (leave false to also see successful ones).",
    )


class GetTransaction(BaseModel):
    """Full details of one payment: how much was debited, how much has come back, compensation already paid,
    and the events the network reported."""

    txn_id: str


class CheckRailStatus(BaseModel):
    """Ask the payment network for the live status of a payment. Call this before assess_policy:
    the stored status may be out of date."""

    txn_id: str


class AssessPolicy(BaseModel):
    """Apply the RBI turn-around-time rules to a payment: the deadline, days of delay, what is owed and the
    recommended actions with exact amounts. Your proposal must use these amounts."""

    txn_id: str


class ActionItem(BaseModel):
    action: Literal[
        "WAIT_FOR_AUTO_REVERSAL",
        "REVERSE_DEBIT",
        "PAY_COMPENSATION",
        "RAISE_BENEFICIARY_DISPUTE",
        "CLOSE_NO_ACTION",
    ]
    amount_rupees: float = Field(
        0,
        ge=0,
        le=MAX_RUPEES,
        allow_inf_nan=False,
        description="Rupees for REVERSE_DEBIT and PAY_COMPENSATION; 0 otherwise.",
    )


class ProposeResolution(BaseModel):
    """Submit your resolution for review. It is checked against the ledger and the rules before anything
    happens. Include every action assess_policy recommends, with its exact amount."""

    txn_id: str
    actions: list[ActionItem]
    customer_message: str = Field(
        description="Plain, short message to the customer: what happened, what you did, by when."
    )
    rationale: str = Field(description="One or two sentences for the reviewer: which facts support this.")


class Escalate(BaseModel):
    """Hand the case to a person: suspected fraud, no matching payment, a request outside failed payments,
    or anything you are not sure about."""

    reason: str
    customer_message: str = Field(description="Short message telling the customer a person will follow up.")


TOOL_SCHEMAS: list[type[BaseModel]] = [
    FindTransactions,
    GetTransaction,
    CheckRailStatus,
    AssessPolicy,
    ProposeResolution,
    Escalate,
]
TOOL_NAMES = {
    FindTransactions: "find_transactions",
    GetTransaction: "get_transaction",
    CheckRailStatus: "check_rail_status",
    AssessPolicy: "assess_policy",
    ProposeResolution: "propose_resolution",
    Escalate: "escalate",
}
SCHEMA_BY_NAME = {v: k for k, v in TOOL_NAMES.items()}


def tool_specs() -> list[dict[str, Any]]:
    """Tool definitions in the neutral format LangChain's bind_tools accepts. Docstrings lose their indentation here:
    Python 3.13 strips it when it compiles them and 3.12 does not, and the model and the agent's version
    (agent/version.py) must get the same text on both."""
    specs = []
    for schema, name in TOOL_NAMES.items():
        params = schema.model_json_schema()
        params.pop("title", None)
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": inspect.cleandoc(schema.__doc__ or ""),
                    "parameters": params,
                },
            }
        )
    return specs


def rs(paise: int) -> float:
    return round(paise / 100, 2)


def _date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def txn_summary(t: Transaction) -> dict[str, Any]:
    return {
        "txn_id": t.id,
        "date": t.initiated_at.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
        "amount_rupees": rs(t.amount_paise),
        "counterparty": t.counterparty,
        "rail": t.rail,
        "flow": t.flow,
        "status": t.status,
        "utr": t.utr,
        "domestic": t.domestic,
    }


async def _owned_txn(session, deps: Deps, customer_id: str | None, txn_id: str) -> Transaction | None:
    txn = await session.get(Transaction, txn_id)
    if txn is None or txn.customer_id != customer_id:
        return None
    return txn


async def find_transactions(deps: Deps, customer_id: str | None, args: FindTransactions) -> dict[str, Any]:
    async with deps.sessions() as s:
        q = select(Transaction).where(Transaction.customer_id == customer_id)
        if args.amount_rupees is not None:
            q = q.where(Transaction.amount_paise == rupees_to_paise(args.amount_rupees))
        start, end = _date(args.on_or_after), _date(args.on_or_before)
        if start:
            q = q.where(Transaction.initiated_at >= datetime.combine(start, time.min, IST))
        if end:
            q = q.where(Transaction.initiated_at < datetime.combine(end + timedelta(days=1), time.min, IST))
        if args.counterparty:
            q = q.where(Transaction.counterparty.ilike(f"%{args.counterparty.strip()[:60]}%"))
        if args.only_problem_payments:
            q = q.where(
                Transaction.status.in_(
                    [TxnStatus.FAILED_DEBITED.value, TxnStatus.PENDING.value, TxnStatus.REVERSED.value]
                )
            )
        q = (
            q.where(Transaction.initiated_at <= deps.now())
            .order_by(Transaction.initiated_at.desc())
            .limit(10)
        )
        rows = (await s.scalars(q)).all()
    return {"count": len(rows), "transactions": [txn_summary(t) for t in rows]}


async def get_transaction(deps: Deps, customer_id: str | None, args: GetTransaction) -> dict[str, Any]:
    async with deps.sessions() as s:
        txn = await _owned_txn(s, deps, customer_id, args.txn_id)
        if txn is None:
            return {"error": f"No payment {args.txn_id} for this customer."}
        m = await ledger.money_facts(s, txn.id)
        events = (
            await s.scalars(select(RailEvent).where(RailEvent.txn_id == txn.id).order_by(RailEvent.at))
        ).all()
    return {
        **txn_summary(txn),
        "debited_rupees": rs(m.debited),
        "returned_rupees": rs(m.returned),
        "outstanding_rupees": rs(m.outstanding),
        "compensation_paid_rupees": rs(m.compensation_paid),
        "events": [
            {
                "kind": e.kind,
                "amount_rupees": rs(e.amount_paise),
                "at": e.at.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
            }
            for e in events
        ],
    }


async def check_rail_status(deps: Deps, customer_id: str | None, args: CheckRailStatus) -> dict[str, Any]:
    async with deps.sessions() as s:
        txn = await _owned_txn(s, deps, customer_id, args.txn_id)
        if txn is None:
            return {"error": f"No payment {args.txn_id} for this customer."}
        status = await deps.rail.live_status(s, txn)
        await s.commit()
    return {
        "txn_id": status.txn_id,
        "status": status.status,
        "detail": status.detail,
        "checked_at": status.checked_at.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
        "events": [{**e, "amount_rupees": rs(e.pop("amount_paise", 0))} for e in status.events],
    }


async def assess(deps: Deps, customer_id: str | None, txn_id: str):
    """(transaction, assessment) for an owned transaction, computed fresh by code."""
    async with deps.sessions() as s:
        txn = await _owned_txn(s, deps, customer_id, txn_id)
        if txn is None:
            return None, None
        # Refresh from the network here, in code: whether money is owed must never depend on the model
        # having remembered to call check_rail_status.
        await deps.rail.live_status(s, txn)
        facts = await ledger.facts_for(s, txn)
        await s.commit()
    return txn, deps.policy.assess(facts, deps.now())


async def assess_policy(deps: Deps, customer_id: str | None, args: AssessPolicy) -> dict[str, Any]:
    _txn, a = await assess(deps, customer_id, args.txn_id)
    if a is None:
        return {"error": f"No payment {args.txn_id} for this customer."}
    return {
        "txn_id": a.txn_id,
        "rule": a.rule_id,
        "annex_row": a.annex_row,
        "status": a.status,
        "transaction_date": a.t_date.isoformat(),
        "deadline": a.deadline.isoformat() if a.deadline else None,
        "today": a.as_of.isoformat(),
        "days_delayed": a.days_delayed,
        "refund_due_rupees": rs(a.refund_due_paise),
        "compensation_owed_rupees": rs(a.compensation_outstanding_paise),
        "recommended_actions": [
            {"action": r.action.value, "amount_rupees": rs(r.amount_paise), "reason": r.reason}
            for r in a.recommended
        ],
        "explanation": a.explanation,
        "citation": a.citation,
        "amount_text": {
            "refund": rupees(a.refund_due_paise),
            "compensation": rupees(a.compensation_outstanding_paise),
        },
    }


READ_TOOLS = {
    "find_transactions": find_transactions,
    "get_transaction": get_transaction,
    "check_rail_status": check_rail_status,
    "assess_policy": assess_policy,
}


async def run_read_tool(
    deps: Deps, customer_id: str | None, name: str, raw_args: dict[str, Any]
) -> tuple[str, bool]:
    """Run one read tool. Returns (json text, is_error)."""
    fn = READ_TOOLS.get(name)
    if fn is None:
        return json.dumps({"error": f"Unknown tool {name}."}), True
    try:
        args = SCHEMA_BY_NAME[name].model_validate(raw_args or {})
    except ValidationError as exc:
        return json.dumps(
            {"error": "Invalid arguments", "details": exc.errors(include_url=False)}, default=str
        ), True
    try:
        result = await fn(deps, customer_id, args)  # type: ignore[operator]
    except Exception as exc:  # a tool failure goes back to the model as an error, it does not strand the case
        return json.dumps({"error": f"{name} failed: {type(exc).__name__}: {str(exc)[:200]}"}), True
    return json.dumps(result, default=str), "error" in result
