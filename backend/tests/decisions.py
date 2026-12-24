"""Rows a real decision leaves behind: a case, the proposal it was about, and the approval or audit request for it."""

from undebit.autonomy import strata
from undebit.db.models import Approval, Case, Proposal


async def ask(s, i: int, key: str, at, *, status: str = "PENDING", audit: bool = False) -> str:
    """Case i with one proposal in stratum `key` and one request for it, numbered as the graph numbers them."""
    await strata.number_in_order(s)
    s.add(
        Case(
            id=f"case_{i}",
            reference=f"UDB-T{i:05d}",
            channel="chat",
            status="OPEN",
            flags=[],
            created_at=at,
            updated_at=at,
        )
    )
    row = {"source": "llm", "actions": [], "guardrail_ok": True, "stratum": key, "created_at": at}
    s.add(Proposal(id=f"prop_{i}", case_id=f"case_{i}", **row))
    await s.flush()
    s.add(
        Approval(
            id=f"apr_{i}",
            case_id=f"case_{i}",
            proposal_id=f"prop_{i}",
            status=status,
            requested_at=at,
            audit=audit,
        )
    )
    await s.flush()
    return f"apr_{i}"
