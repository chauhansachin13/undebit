"""Per-stratum evidence: labels in, certification and revocation out."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from undebit.autonomy.certify import anytime_upper_bound, certified, should_revoke
from undebit.autonomy.gate import StratumState
from undebit.db.models import Label, Stratum


async def get_state(session: AsyncSession, key: str) -> StratumState:
    row = await session.get(Stratum, key)
    if row is None:
        return StratumState(key=key)
    return StratumState(key=key, n=row.n, k=row.k, certified=row.certified, revoked=row.revoked)


async def record_label(
    session: AsyncSession,
    *,
    key: str,
    correct: bool,
    money_moved: bool,
    source: str,
    case_id: str,
    proposal_id: str,
    at: datetime,
    eps: float,
    alpha: float,
    note: str | None = None,
    features: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Store one label and update the stratum. Returns what changed (for the case timeline)."""
    existing = await session.scalar(
        select(Label).where(Label.proposal_id == proposal_id, Label.source == source)
    )
    if existing is not None:
        return {"stratum": key, "duplicate": True}
    session.add(
        Label(
            case_id=case_id,
            proposal_id=proposal_id,
            stratum=key,
            correct=correct,
            source=source,
            note=note,
            features=features or {},
            created_at=at,
        )
    )
    # Create the row if it is missing without racing another first label (two approvals of a new stratum at once).
    await session.execute(
        pg_insert(Stratum)
        .values(key=key, n=0, k=0, certified=False, revoked=False)
        .on_conflict_do_nothing(index_elements=["key"])
    )
    row = await session.get(Stratum, key, with_for_update=True, populate_existing=True)
    was_certified = row.certified
    row.n += 1
    row.k += 0 if correct else 1
    change: dict[str, Any] = {"stratum": key, "n": row.n, "k": row.k}

    wrong_money_found = (not correct) and money_moved and source in ("audit", "reconciliation")
    if wrong_money_found or should_revoke(row.k, row.n, eps, alpha):
        why = (
            "an audited autonomous decision moved money wrongly"
            if wrong_money_found
            else "evidence that the error rate is above budget"
        )
        row.revoked, row.revoked_at, row.revoke_reason = True, at, why
        row.certified, row.n, row.k = False, 0, 0
        change.update(revoked=True, reason=why)
    else:
        row.certified = certified(row.k, row.n, eps, alpha)
        if row.certified and not was_certified:
            row.certified_at, row.revoked = at, False
            change["certified"] = True
        elif was_certified and not row.certified:
            change["lost_certificate"] = True
    if not row.certified:
        # A certificate the stratum no longer holds has no date (revoked_at keeps the time of a revocation).
        row.certified_at = None
    row.upper_bound = anytime_upper_bound(row.k, row.n, alpha) if row.n else 1.0
    row.updated_at = at
    await session.flush()
    return change
