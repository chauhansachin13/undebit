"""Case records and their append-only timeline."""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from undebit.db.models import Case, CaseEvent
from undebit.domain import IST, CaseStatus
from undebit.guardrails.pii import mask_any, mask_text

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I


def new_reference(at: datetime) -> str:
    """Human-friendly ODR reference, e.g. UDB-261221-7F3K9QX2 (32^8 per day, so references cannot be guessed)."""
    return f"UDB-{at.astimezone(IST):%y%m%d}-" + "".join(secrets.choice(_ALPHABET) for _ in range(8))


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
    event = CaseEvent(case_id=case_id, at=at, kind=kind, actor=actor, text=text, data=mask_any(data or {}))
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
