"""Database schema (SQLAlchemy 2 typed ORM). Money is integer paise; timestamps are timezone-aware."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}  # noqa: RUF012 (SQLAlchemy reads this class attribute)


TS = DateTime(timezone=True)


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(20))
    vpa: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(TS)


class Account(Base):
    """Chart of accounts. Customer accounts are liabilities: balance = credits - debits."""

    __tablename__ = "accounts"
    id: Mapped[str] = mapped_column(String(60), primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))  # customer | suspense | settlement | receivable | expense
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"))
    name: Mapped[str] = mapped_column(String(120))


class Transaction(Base):
    __tablename__ = "transactions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    rail: Mapped[str] = mapped_column(String(10))
    flow: Mapped[str] = mapped_column(String(30))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    counterparty: Mapped[str] = mapped_column(String(120))
    counterparty_ref: Mapped[str | None] = mapped_column(String(120))
    utr: Mapped[str] = mapped_column(String(22), unique=True)
    initiated_at: Mapped[datetime] = mapped_column(TS, index=True)
    status: Mapped[str] = mapped_column(String(24))
    status_updated_at: Mapped[datetime] = mapped_column(TS)
    domestic: Mapped[bool] = mapped_column(Boolean, default=True)
    mandate_revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    underlying_rail: Mapped[str | None] = mapped_column(String(10))
    underlying_flow: Mapped[str | None] = mapped_column(String(30))
    description: Mapped[str | None] = mapped_column(String(200))
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # True once nothing is or can become owed (returned on time, or refunded with compensation paid). The sweeper
    # only scans unsettled payments, so its work does not grow with history.
    settled: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    __table_args__ = (CheckConstraint("amount_paise > 0", name="ck_txn_amount_positive"),)


class RailEvent(Base):
    __tablename__ = "rail_events"
    id: Mapped[str] = mapped_column(String(60), primary_key=True)
    txn_id: Mapped[str] = mapped_column(ForeignKey("transactions.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # DEBIT | CREDIT_BENEFICIARY | REVERSAL | STATUS
    amount_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    at: Mapped[datetime] = mapped_column(TS)
    detail: Mapped[str | None] = mapped_column(String(200))


class Journal(Base):
    """One balanced posting. The idempotency key makes every money movement safe to retry."""

    __tablename__ = "journals"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    kind: Mapped[str] = mapped_column(
        String(30)
    )  # CUSTOMER_DEBIT | RAIL_REVERSAL | REFUND | COMPENSATION | RECOVERY
    txn_id: Mapped[str | None] = mapped_column(ForeignKey("transactions.id"), index=True)
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    memo: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(TS)
    entries: Mapped[list[LedgerEntry]] = relationship(back_populates="journal", cascade="all, delete-orphan")


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    journal_id: Mapped[str] = mapped_column(ForeignKey("journals.id"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    debit_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    credit_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    journal: Mapped[Journal] = relationship(back_populates="entries")

    __table_args__ = (
        CheckConstraint("debit_paise >= 0 AND credit_paise >= 0", name="ck_entry_non_negative"),
        CheckConstraint("(debit_paise = 0) <> (credit_paise = 0)", name="ck_entry_one_side"),
    )


class Case(Base):
    __tablename__ = "cases"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    reference: Mapped[str] = mapped_column(String(30), unique=True)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), index=True)
    txn_id: Mapped[str | None] = mapped_column(ForeignKey("transactions.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))  # chat | email | api | sweeper
    status: Mapped[str] = mapped_column(String(24), index=True)
    route: Mapped[str | None] = mapped_column(String(30))
    intent: Mapped[str | None] = mapped_column(String(60))
    intent_confidence: Mapped[float | None] = mapped_column(Float)
    message: Mapped[str | None] = mapped_column(Text)
    decision: Mapped[str | None] = mapped_column(String(10))
    stratum: Mapped[str | None] = mapped_column(String(160))
    summary: Mapped[str | None] = mapped_column(Text)
    reply: Mapped[str | None] = mapped_column(Text)
    flags: Mapped[list[Any]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(TS, index=True)
    updated_at: Mapped[datetime] = mapped_column(TS)
    resolved_at: Mapped[datetime | None] = mapped_column(TS)
    trace_id: Mapped[str | None] = mapped_column(String(40))
    # Set while a run of the case's graph is in flight. A run that ends clears it; a run that is cut off
    # (process killed, task cancelled at shutdown) leaves it, so the sweeper can find and re-drive the case.
    run_started_at: Mapped[datetime | None] = mapped_column(TS, index=True)


class CaseEvent(Base):
    """Append-only audit trail for a case."""

    __tablename__ = "case_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    at: Mapped[datetime] = mapped_column(TS)
    kind: Mapped[str] = mapped_column(String(40))
    actor: Mapped[str] = mapped_column(String(80))
    text: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Proposal(Base):
    __tablename__ = "proposals"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    txn_id: Mapped[str | None] = mapped_column(ForeignKey("transactions.id"))
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(20))  # llm | policy
    actions: Mapped[list[Any]] = mapped_column(JSON)
    # source llm: the model's own wording (masked), shown to approvers as unverified text and never sent.
    # source policy: the code's text, the same as outgoing_reply.
    customer_message: Mapped[str | None] = mapped_column(Text)
    # The reply the customer gets for this proposal, written by code from the facts that run (for an escalation, the
    # holding reply). None when the guardrails stopped the proposal, and on rows made before this column existed.
    outgoing_reply: Mapped[str | None] = mapped_column(Text)
    rationale: Mapped[str | None] = mapped_column(Text)
    guardrail_ok: Mapped[bool | None] = mapped_column(Boolean)
    findings: Mapped[list[Any]] = mapped_column(JSON, default=list)
    risk_score: Mapped[float | None] = mapped_column(Float)
    decision: Mapped[str | None] = mapped_column(String(10))
    gate_reasons: Mapped[list[Any]] = mapped_column(JSON, default=list)
    stratum: Mapped[str | None] = mapped_column(String(160))
    features: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(TS)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    proposal_id: Mapped[str] = mapped_column(ForeignKey("proposals.id"), index=True)
    # PENDING -> CLAIMED (a person decided; the graph has not applied it yet) -> APPROVED | REJECTED | TAKEN_OVER
    status: Mapped[str] = mapped_column(String(16), index=True)
    verdict: Mapped[str | None] = mapped_column(
        String(16)
    )  # approve | reject | take_over, written once by the claim
    reasons: Mapped[list[Any]] = mapped_column(JSON, default=list)
    requested_at: Mapped[datetime] = mapped_column(TS)
    decided_at: Mapped[datetime | None] = mapped_column(TS)
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decision_note: Mapped[str | None] = mapped_column(Text)
    channel: Mapped[str | None] = mapped_column(String(20))
    slack_channel: Mapped[str | None] = mapped_column(String(40))
    slack_ts: Mapped[str | None] = mapped_column(String(40))
    audit: Mapped[bool] = mapped_column(Boolean, default=False)  # post-hoc audit of an autonomous decision
    # The order in which decisions were asked for. The certificate counters and the drift alarm read answers in
    # this order, not in the order people give them, so a slow answer cannot change what they conclude.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), index=True)


class Execution(Base):
    __tablename__ = "executions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    proposal_id: Mapped[str] = mapped_column(ForeignKey("proposals.id"), index=True)
    action: Mapped[str] = mapped_column(String(40))
    amount_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    txn_id: Mapped[str | None] = mapped_column(ForeignKey("transactions.id"))
    journal_id: Mapped[str | None] = mapped_column(ForeignKey("journals.id"))
    external_ref: Mapped[str | None] = mapped_column(String(80))
    executed_at: Mapped[datetime] = mapped_column(TS, index=True)  # the sweeper looks through the recent ones
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)


class Stratum(Base):
    __tablename__ = "strata"
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, default=0)
    k: Mapped[int] = mapped_column(Integer, default=0)
    certified: Mapped[bool] = mapped_column(Boolean, default=False)
    certified_at: Mapped[datetime | None] = mapped_column(TS)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    revoked_at: Mapped[datetime | None] = mapped_column(TS)
    revoke_reason: Mapped[str | None] = mapped_column(String(200))
    upper_bound: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[datetime | None] = mapped_column(TS)
    # Decisions with an approval seq up to last_seq are in n and k, or were left out by a reset. NULL on rows
    # made before decisions were counted in order: their counters keep what they had and start here.
    last_seq: Mapped[int | None] = mapped_column(BigInteger)
    # The drift alarm (certify.esr_update): one value per alternative, None while the stratum is not certified.
    # It is fed only by audits of decisions made after certification, up to esr_last_seq.
    esr: Mapped[list[Any] | None] = mapped_column(JSON)
    esr_value: Mapped[float | None] = mapped_column(Float)
    esr_last_seq: Mapped[int | None] = mapped_column(BigInteger)
    # The certificate settings of the agent version that owns this stratum (strata.advance), kept so that its answers
    # are tested by them even while another version runs. NULL until that version has counted an answer itself.
    rules: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class Label(Base):
    """Was a decision right? Feeds the strata counters and the risk model."""

    __tablename__ = "labels"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    proposal_id: Mapped[str] = mapped_column(ForeignKey("proposals.id"))
    stratum: Mapped[str] = mapped_column(String(160), index=True)
    correct: Mapped[bool] = mapped_column(Boolean)
    source: Mapped[str] = mapped_column(String(20))  # human_review | audit | eval | reconciliation
    note: Mapped[str | None] = mapped_column(Text)
    features: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(TS)

    __table_args__ = (UniqueConstraint("proposal_id", "source", name="uq_label_once_per_source"),)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))
    body: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(TS)


class SimState(Base):
    """Simulated clock for demos and evals (one row)."""

    __tablename__ = "sim_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    now: Mapped[datetime] = mapped_column(TS)


Index("ix_cases_status_created", Case.status, Case.created_at)
Index("ix_txn_customer_time", Transaction.customer_id, Transaction.initiated_at)
