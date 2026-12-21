"""The interface between Undebit and a payment network (switch, NPCI, card network).

A real deployment implements `RailAdapter` against its switch; `SimRail` implements it for demos,
tests and evals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from undebit.db.models import Transaction


@dataclass(frozen=True)
class RailStatus:
    txn_id: str
    status: str
    checked_at: datetime
    events: list[dict] = field(default_factory=list)
    detail: str = ""


class RailAdapter(Protocol):
    async def live_status(self, session: AsyncSession, txn: Transaction) -> RailStatus:
        """Ask the network for the current status, and record anything new it reports."""

    async def sync(self, session: AsyncSession, now: datetime) -> int:
        """Pull all pending updates (reversal files, status changes). Returns how many were applied."""

    async def raise_dispute(self, session: AsyncSession, txn: Transaction, reason: str) -> str:
        """Open a dispute with the counterparty bank. Returns the network's reference."""
