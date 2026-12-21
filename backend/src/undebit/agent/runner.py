"""Open, run and resume cases. One case runs at a time (per-case lock), so a double click on "Approve"
or a retried webhook cannot resume a case twice."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command
from sqlalchemy import select

from undebit.cases import create_case
from undebit.db.models import Approval, Case, CaseEvent, Execution, Proposal
from undebit.deps import Deps


class CaseNotWaiting(Exception):
    """Resume was called for a case that is not waiting for a decision."""


class CaseRunner:
    def __init__(
        self,
        deps: Deps,
        graph: Any,
        *,
        redis: Any = None,
        callbacks: Callable[[Case], list[Any]] | None = None,
    ) -> None:
        self.deps = deps
        self.graph = graph
        self.redis = redis
        self._callbacks = callbacks or (lambda _case: [])
        self._locks: dict[str, asyncio.Lock] = {}

    def config(self, case: Case) -> RunnableConfig:
        return {
            "configurable": {"thread_id": case.id},
            "recursion_limit": 60,
            "callbacks": self._callbacks(case),
            "metadata": {
                "case_reference": case.reference,
                "langfuse_session_id": case.reference,
                "langfuse_tags": [f"channel:{case.channel}", f"llm:{self.deps.llm_label}"],
            },
            "run_name": f"case {case.reference}",
        }

    @contextlib.asynccontextmanager
    async def lock(self, case_id: str) -> AsyncIterator[None]:
        local = self._locks.setdefault(case_id, asyncio.Lock())
        async with local:
            if self.redis is None:
                yield
                return
            redis_lock = self.redis.lock(f"undebit:case:{case_id}", timeout=300, blocking_timeout=30)
            if not await redis_lock.acquire():
                raise TimeoutError(f"case {case_id} is busy")
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    await redis_lock.release()

    async def open(
        self, *, customer_id: str | None, channel: str, message: str | None, sweeper_txn: str | None = None
    ) -> Case:
        async with self.deps.sessions() as s:
            case = await create_case(
                s,
                customer_id=customer_id,
                channel=channel,
                message=message,
                at=self.deps.now(),
                txn_id=sweeper_txn,
            )
            await s.commit()
        await self.run(case)
        return case

    async def run(self, case: Case) -> dict[str, Any]:
        async with self.lock(case.id):
            return await self.graph.ainvoke(
                {
                    "case_id": case.id,
                    "customer_id": case.customer_id,
                    "sweeper_txn": case.txn_id if case.channel == "sweeper" else None,
                },
                self.config(case),
                durability="sync",
            )

    async def pending_interrupt(self, case_id: str) -> dict[str, Any] | None:
        snap = await self.graph.aget_state({"configurable": {"thread_id": case_id}})
        for item in getattr(snap, "interrupts", ()) or ():
            return {"interrupt_id": item.id, **(item.value or {})}
        return None

    async def resume(
        self, case_id: str, *, verdict: str, by: str, note: str | None = None, channel: str = "console"
    ) -> dict[str, Any]:
        async with self.deps.sessions() as s:
            case = await s.get(Case, case_id)
        if case is None:
            raise KeyError(case_id)
        async with self.lock(case_id):
            if await self.pending_interrupt(case_id) is None:
                raise CaseNotWaiting(case_id)
            return await self.graph.ainvoke(
                Command(resume={"verdict": verdict, "by": by, "note": note, "channel": channel}),
                self.config(case),
                durability="sync",
            )


async def case_view(deps: Deps, case_id: str) -> dict[str, Any] | None:
    """A case with its timeline, proposals, approvals and executions (used by the API and the console)."""
    async with deps.sessions() as s:
        case = await s.get(Case, case_id)
        if case is None:
            return None
        events = (
            await s.scalars(select(CaseEvent).where(CaseEvent.case_id == case_id).order_by(CaseEvent.id))
        ).all()
        proposals = (
            await s.scalars(select(Proposal).where(Proposal.case_id == case_id).order_by(Proposal.created_at))
        ).all()
        approvals = (
            await s.scalars(
                select(Approval).where(Approval.case_id == case_id).order_by(Approval.requested_at)
            )
        ).all()
        executions = (
            await s.scalars(select(Execution).where(Execution.case_id == case_id).order_by(Execution.id))
        ).all()
    return {
        "id": case.id,
        "reference": case.reference,
        "customer_id": case.customer_id,
        "txn_id": case.txn_id,
        "channel": case.channel,
        "status": case.status,
        "route": case.route,
        "intent": case.intent,
        "intent_confidence": case.intent_confidence,
        "decision": case.decision,
        "stratum": case.stratum,
        "flags": case.flags,
        "message": case.message,
        "reply": case.reply,
        "created_at": case.created_at.isoformat(),
        "updated_at": case.updated_at.isoformat(),
        "resolved_at": case.resolved_at.isoformat() if case.resolved_at else None,
        "events": [
            {"at": e.at.isoformat(), "kind": e.kind, "actor": e.actor, "text": e.text, "data": e.data}
            for e in events
        ],
        "proposals": [
            {
                "id": p.id,
                "attempt": p.attempt,
                "actions": p.actions,
                "customer_message": p.customer_message,
                "rationale": p.rationale,
                "guardrail_ok": p.guardrail_ok,
                "findings": p.findings,
                "risk_score": p.risk_score,
                "decision": p.decision,
                "gate_reasons": p.gate_reasons,
                "stratum": p.stratum,
                "created_at": p.created_at.isoformat(),
            }
            for p in proposals
        ],
        "approvals": [
            {
                "id": a.id,
                "proposal_id": a.proposal_id,
                "status": a.status,
                "reasons": a.reasons,
                "audit": a.audit,
                "requested_at": a.requested_at.isoformat(),
                "decided_at": a.decided_at.isoformat() if a.decided_at else None,
                "decided_by": a.decided_by,
                "note": a.decision_note,
            }
            for a in approvals
        ],
        "executions": [
            {
                "action": x.action,
                "amount_paise": x.amount_paise,
                "journal_id": x.journal_id,
                "external_ref": x.external_ref,
                "executed_at": x.executed_at.isoformat(),
            }
            for x in executions
        ],
    }
