"""Case records and their append-only timeline."""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from undebit.db.models import Case, CaseEvent, Notification
from undebit.domain import IST, CaseStatus
from undebit.guardrails.pii import mask_any, mask_text

_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # no O/I
_ALPHABET = _LETTERS + "23456789"  # no 0/1


def new_reference(at: datetime) -> str:
    """Human-friendly ODR reference, e.g. UDB-261221-F73K9QX2 (24 x 32^7 per day, so references cannot be guessed).
    The part after the date starts with a letter: eight digits there, right after the six of the date, read like a
    card number, and the masking of personal data then rewrote one reference in some hundred thousand."""
    rest = "".join(secrets.choice(_ALPHABET) for _ in range(7))
    return f"UDB-{at.astimezone(IST):%y%m%d}-{secrets.choice(_LETTERS)}{rest}"


async def create_case(
    session: AsyncSession,
    *,
    customer_id: str | None,
    channel: str,
    message: str | None,
    at: datetime,
    txn_id: str | None = None,
) -> Case:
    case = Case(
        id=f"case_{secrets.token_hex(8)}",
        reference=new_reference(at),
        customer_id=customer_id,
        txn_id=txn_id,
        channel=channel,
        status=CaseStatus.OPEN.value,
        message=message,
        flags=[],
        created_at=at,
        updated_at=at,
    )
    session.add(case)
    await session.flush()
    await add_event(
        session,
        case.id,
        "case_opened",
        "customer" if message else "system",
        at,
        text=mask_text(message)
        if message
        else "Opened by the sweeper (no complaint needed: compensation is paid suo moto).",
        data={"channel": channel, "reference": case.reference},
    )
    return case


async def add_event(
    session: AsyncSession,
    case_id: str,
    kind: str,
    actor: str,
    at: datetime,
    *,
    text: str | None = None,
    data: dict[str, Any] | None = None,
) -> CaseEvent:
    event = CaseEvent(
        case_id=case_id, at=at, kind=kind, actor=actor[:80], text=text, data=mask_any(data or {})
    )
    session.add(event)
    await session.flush()
    return event


async def set_status(
    session: AsyncSession,
    case: Case,
    status: CaseStatus,
    at: datetime,
    *,
    actor: str = "system",
    note: str | None = None,
) -> None:
    if case.status == status.value:
        return
    old = case.status
    case.status = status.value
    case.updated_at = at
    if status in (CaseStatus.RESOLVED, CaseStatus.REJECTED):
        case.resolved_at = at
    await add_event(session, case.id, "status", actor, at, text=note, data={"from": old, "to": status.value})


async def tell_customer(
    session: AsyncSession, case: Case, text: str, at: datetime, *, actor: str = "system"
) -> None:
    """The reply to the customer. It is stored in the transaction that settles the case, so what was done and what the
    customer is told become true together: a run that is cut off can neither pay without telling, nor tell twice, nor
    tell later what is no longer so. An earlier complaint about the same payment that was told to wait gets the
    outcome as well."""
    case.reply = mask_text(text)
    case.updated_at = at
    session.add(Notification(case_id=case.id, channel=case.channel, body=case.reply, sent_at=at))
    await add_event(session, case.id, "reply_sent", actor, at, text=case.reply)
    resolved = case.status == CaseStatus.RESOLVED.value
    if case.txn_id is None or not (resolved or case.status == CaseStatus.ESCALATED.value):
        return
    waiting = await session.scalars(
        select(Case).where(
            Case.txn_id == case.txn_id, Case.id != case.id, Case.status == CaseStatus.WAITING_ON_RAIL.value
        )
    )
    for old in waiting.all():
        old.reply = mask_text(
            f"Update on your case {old.reference}: "
            + (text if resolved else f"a colleague is now handling it (see {case.reference}).")
        )
        session.add(Notification(case_id=old.id, channel=old.channel, body=old.reply, sent_at=at))
        await add_event(
            session, old.id, "follow_up_done", "system", at, text=f"Handled in case {case.reference}."
        )
        await set_status(
            session,
            old,
            CaseStatus.RESOLVED if resolved else CaseStatus.ESCALATED,
            at,
            note=f"handled in case {case.reference}",
        )


async def timeline(session: AsyncSession, case_id: str) -> list[CaseEvent]:
    return list(
        (
            await session.scalars(
                select(CaseEvent).where(CaseEvent.case_id == case_id).order_by(CaseEvent.id)
            )
        ).all()
    )


async def get_by_reference(session: AsyncSession, reference: str) -> Case | None:
    return await session.scalar(select(Case).where(Case.reference == reference))
