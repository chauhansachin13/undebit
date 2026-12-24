"""Open, run and resume cases. One case runs at a time (per-case lock), so a double click on "Approve"
or a retried webhook cannot resume a case twice."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from undebit.autonomy import strata
from undebit.cases import add_event, create_case, set_status
from undebit.db.models import Approval, Case, CaseEvent, Execution, Notification, Proposal
from undebit.deps import Deps
from undebit.domain import CaseStatus
from undebit.guardrails.reply_facts import describe_findings


class CaseNotWaiting(Exception):
    """Resume was called for a case that is not waiting for a decision."""


@dataclass
class _CaseLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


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
        self._locks: dict[str, _CaseLock] = {}

    def config(self, case: Case) -> RunnableConfig:
        return {
            "configurable": {"thread_id": case.id},
            "recursion_limit": 60,
            "callbacks": self._callbacks(case),
            "metadata": {
                "case_reference": case.reference,
                "langfuse_session_id": case.reference,
                "langfuse_tags": [
                    f"channel:{case.channel}",
                    f"llm:{self.deps.llm_label}",
                    *([f"agent:{self.deps.agent_version}"] if self.deps.agent_version else []),
                ],
                "agent_version": self.deps.agent_version,
            },
            "run_name": f"case {case.reference}",
        }

    @contextlib.asynccontextmanager
    async def lock(self, case_id: str) -> AsyncIterator[None]:
        """Serialises runs of one case in this process (and across processes with Redis). Correctness does
        not depend on it: decisions are claimed with a conditional UPDATE in the database."""
        entry = self._locks.get(case_id)
        if entry is None:
            entry = self._locks[case_id] = _CaseLock()
        entry.users += 1  # holders and waiters: the entry is dropped only when nobody uses it
        try:
            async with entry.lock:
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
        finally:
            entry.users -= 1
            if entry.users == 0 and self._locks.get(case_id) is entry:
                del self._locks[case_id]  # keep the map from growing with every case ever handled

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
            return await self._drive(case, self._first_input(case))

    @staticmethod
    def _first_input(case: Case) -> dict[str, Any]:
        return {
            "case_id": case.id,
            "customer_id": case.customer_id,
            "sweeper_txn": case.txn_id if case.channel == "sweeper" else None,
        }

    async def _drive(self, case: Case, inp: Any, attempts: int = 3) -> dict[str, Any]:
        """Run the graph; on failure retry from the last checkpoint, then hand the case to a person.
        A model timeout or a database blip must never leave a case stuck where nobody looks at it.

        The case carries a run marker while this runs. A run that ends (finished, waiting for a person, or
        handed over after failing) clears it. A run that is cut off (process killed, task cancelled at
        shutdown) leaves it, and the sweeper re-drives the case from its last checkpoint."""
        await self._mark_run(case.id, running=True)
        for attempt in range(1, attempts + 1):
            try:
                out = await self.graph.ainvoke(inp, self.config(case), durability="sync")
            except Exception as exc:
                await self._note_failure(case, attempt, exc, final=attempt == attempts)
                if attempt == attempts:
                    await self._mark_run(case.id, running=False)
                    return {}
                await asyncio.sleep(0.2 * attempt)
                pending = await self.pending_interrupt(case.id)
                inp = Command(resume={"approval_id": pending.get("approval_id")}) if pending else None
            else:
                await self._mark_run(case.id, running=False)
                return out
        return {}

    async def _mark_run(self, case_id: str, *, running: bool) -> None:
        async def write() -> None:
            async with self.deps.sessions() as s:
                await s.execute(
                    update(Case)
                    .where(Case.id == case_id)
                    .values(run_started_at=self.deps.now() if running else None)
                )
                await s.commit()

        if running:
            await write()
        else:
            # A failed clear only costs the sweeper one look at the case, which then clears it.
            with contextlib.suppress(Exception):
                await write()

    async def _note_failure(self, case: Case, attempt: int, exc: Exception, *, final: bool) -> None:
        now = self.deps.now()
        async with self.deps.sessions() as s:
            row = await s.get(Case, case.id)
            await add_event(
                s,
                case.id,
                "run_failed",
                "system",
                now,
                text=f"attempt {attempt}: {type(exc).__name__}: {str(exc)[:300]}",
                data={"attempt": attempt, "final": final},
            )
            if final:
                row.run_started_at = None  # with the hand-over, so that no restart takes the case up again
                await self._close_open_request(s, case.id, now)
            if final and row.status not in (CaseStatus.RESOLVED.value, CaseStatus.ESCALATED.value):
                row.reply = (
                    "We are looking into your case and a colleague will reply soon. "
                    f"Your reference number is {row.reference}."
                )
                s.add(Notification(case_id=row.id, channel=row.channel, body=row.reply, sent_at=now))
                await set_status(
                    s,
                    row,
                    CaseStatus.ESCALATED,
                    now,
                    note="automatic processing failed; a person must finish it",
                )
            await s.commit()
        if final and self.deps.notify_approval:
            with contextlib.suppress(Exception):
                await self.deps.notify_approval(
                    {
                        "kind": "case_alert",
                        "case_id": case.id,
                        "reference": case.reference,
                        "reason": f"automatic processing failed ({type(exc).__name__})",
                    }
                )

    async def _close_open_request(self, s: AsyncSession, case_id: str, now: datetime) -> None:
        """The run is over and a person has the whole case, so nobody can answer a request that is still open (its
        click would find no run waiting). It is closed as taken over. Left open, it would stop the counters of its
        kind of decision for good, because they read answers in decision order."""
        requests = (
            await s.scalars(
                select(Approval)
                .where(Approval.case_id == case_id, Approval.audit.is_(False), Approval.status == "PENDING")
                .with_for_update()
            )
        ).all()
        for request in requests:
            request.status, request.verdict = "TAKEN_OVER", "take_over"
            request.decided_at, request.decided_by = now, "system"
            request.decision_note = "The case failed before anyone could answer, so a person took it over."
            await s.flush()
            proposal = await s.get(Proposal, request.proposal_id)
            if proposal.stratum:
                change = await strata.advance(
                    s,
                    proposal.stratum,
                    at=now,
                    **strata.rules_of(self.deps.settings, self.deps.agent_version),
                )
                await add_event(s, case_id, "label", "system", now, data=change)

    async def give_up(self, case_id: str, reason: str) -> None:
        """Stop re-driving a case and hand it to a person (a case whose runs keep getting cut off)."""
        async with self.deps.sessions() as s:
            case = await s.get(Case, case_id)
        if case is None:
            return
        await self._note_failure(case, 0, RuntimeError(reason), final=True)
        await self._mark_run(case_id, running=False)

    async def recover(self, case_id: str) -> bool:
        """Re-drive a case whose run stopped half way (process restart, crash, a task cancelled at
        shutdown). Every step is safe to run again: approvals are reused and every money movement has an
        idempotency key. Returns True if it ran."""
        async with self.deps.sessions() as s:
            case = await s.get(Case, case_id)
        if case is None:
            return False
        async with self.lock(case_id):
            snap = await self.graph.aget_state({"configurable": {"thread_id": case_id}})
            pending = await self.pending_interrupt(case_id)
            if pending:
                async with self.deps.sessions() as s:
                    status = await s.scalar(
                        select(Approval.status).where(Approval.id == pending.get("approval_id"))
                    )
                if status in (None, "PENDING"):
                    await self._mark_run(case_id, running=False)
                    return False  # still waiting for a person: nothing to recover
                # Decided. The run was cut off before it applied the decision (CLAIMED), or just after it did and
                # before that was in the checkpoint; applying it again changes nothing.
                await self._drive(case, Command(resume={"approval_id": pending.get("approval_id")}))
                return True
            if snap.tasks:
                # Continue from the last checkpoint. Not `snap.next`: a step whose output is stored is no longer
                # listed there, although a run cut off before the checkpoint after it still has to go on.
                await self._drive(case, None)
                return True
            if not snap.values and case.status == CaseStatus.OPEN.value:
                await self._drive(case, self._first_input(case))  # cut off before its first step
                return True
            await self._mark_run(case_id, running=False)
            return False  # finished

    async def pending_interrupt(self, case_id: str) -> dict[str, Any] | None:
        snap = await self.graph.aget_state({"configurable": {"thread_id": case_id}})
        for item in getattr(snap, "interrupts", ()) or ():
            return {"interrupt_id": item.id, **(item.value or {})}
        return None

    async def resume(
        self,
        case_id: str,
        *,
        verdict: str,
        by: str,
        note: str | None = None,
        channel: str = "console",
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply a person's decision. `approval_id` is the request they saw: if a newer request has replaced
        it (the facts changed and a person is being asked again), their click does not count for the new one."""
        async with self.deps.sessions() as s:
            case = await s.get(Case, case_id)
        if case is None:
            raise KeyError(case_id)
        if verdict not in ("approve", "reject", "take_over"):
            raise ValueError(f"unknown verdict {verdict!r}")
        async with self.lock(case_id):
            pending = await self.pending_interrupt(case_id)
            if pending is None or (approval_id is not None and pending.get("approval_id") != approval_id):
                raise CaseNotWaiting(case_id)
            # First decision wins, enforced by the database: only one UPDATE can move the approval off PENDING.
            async with self.deps.sessions() as s:
                result = await s.execute(
                    update(Approval)
                    .where(Approval.id == pending.get("approval_id"), Approval.status == "PENDING")
                    .values(
                        status="CLAIMED",
                        verdict=verdict,
                        decided_by=by[:80],
                        decided_at=self.deps.now(),
                        decision_note=(note or None) and note[:2000],
                        channel=channel,
                    )
                )
                await s.commit()
            if result.rowcount != 1:
                raise CaseNotWaiting(case_id)
            return await self._drive(case, Command(resume={"approval_id": pending.get("approval_id")}))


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
            await s.scalars(
                select(Proposal)
                .where(Proposal.case_id == case_id)
                # The policy's own fix is stored in the same moment as the proposal it replaces: it comes after it.
                .order_by(Proposal.created_at, Proposal.source)
            )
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
                "source": p.source,
                "actions": p.actions,
                # source llm: the model's own wording, never sent; the reply is outgoing_reply, written by code.
                "customer_message": p.customer_message,
                "outgoing_reply": p.outgoing_reply,
                "draft_findings": describe_findings((p.features or {}).get("draft_findings")),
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
