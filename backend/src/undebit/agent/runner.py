"""Open, run and resume cases. One case runs at a time: in this process a lock per case sees to it, so a double click
on "Approve" or a retried webhook cannot resume a case twice. Between processes the run marker does
(Case.run_started_at): it is refreshed while a run is alive, others leave the case alone as long as it is fresh, and a
run that finds its marker replaced stops."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from langchain_core.runnables import RunnableConfig
from sqlalchemy import select, update

from undebit.agent.graph import RunTakenOver, executes, rationale_source, settle_up, state_at
from undebit.agent.messages import holding_reply
from undebit.autonomy import strata
from undebit.autonomy.audits import VERDICT_STATUS, apply_verdict
from undebit.cases import add_event, create_case, set_status, tell_customer
from undebit.db.models import Approval, Case, CaseEvent, Execution, Notification, Proposal
from undebit.deps import Deps
from undebit.domain import CaseStatus, Decision
from undebit.guardrails.reply_facts import describe_findings
from undebit.observability.tracing import log

HEARTBEAT_S = (
    60.0  # how often a run refreshes its marker (the sweeper takes one of half an hour ago for dead)
)
UNSETTLED = (CaseStatus.OPEN.value, CaseStatus.INVESTIGATING.value, CaseStatus.AWAITING_APPROVAL.value)
CARRIED_OUT = (CaseStatus.RESOLVED.value, CaseStatus.WAITING_ON_RAIL.value)


class CaseNotWaiting(Exception):
    """Resume was called for a case that is not waiting for a decision."""


@dataclass
class _Marker:
    """The run marker as this run last wrote it."""

    at: datetime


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
        """Serialises runs of one case in this process, and with Redis short ones between processes. Between
        processes correctness does not depend on it: decisions are claimed with a conditional UPDATE in the database,
        and a run is taken over only when its marker is old."""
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

    async def _drive(
        self, case: Case, inp: Any, marker: _Marker | None = None, attempts: int = 3
    ) -> dict[str, Any]:
        """Run the graph; on failure retry from the last checkpoint, then hand the case to a person.
        A model timeout or a database blip must never leave a case stuck where nobody looks at it.

        The case carries a run marker while this runs, refreshed every minute. A run that ends (finished, waiting for
        a person, or handed over after failing) clears it. A run that is cut off (process killed, task cancelled at
        shutdown) leaves it, and the sweeper re-drives the case from its last checkpoint."""
        marker = marker or await self._mark_run(case.id)
        for attempt in range(1, attempts + 1):
            try:
                if attempt > 1 and (await self.graph.aget_state(self.config(case))).values:
                    inp = None  # go on from the last checkpoint, if there is one
                out = await self._invoke(case, inp, marker)
            except Exception as exc:
                if isinstance(exc, RunTakenOver) or not await self._still_mine(case.id, marker):
                    log.warning("run.taken_over", case_id=case.id)
                    await self._leave(case.id, marker)
                    return {}
                await self._note_failure(case, attempt, exc, final=attempt == attempts)
                if attempt == attempts:
                    return {}
                await asyncio.sleep(0.2 * attempt)
            else:
                await self._clear_marker(case.id, marker)
                return out
        return {}

    async def _invoke(self, case: Case, inp: Any, marker: _Marker) -> dict[str, Any]:
        """One go at the graph, with the marker kept fresh for as long as it takes."""
        run = asyncio.create_task(self.graph.ainvoke(inp, self.config(case), durability="sync"))
        try:
            while not (await asyncio.wait({run}, timeout=HEARTBEAT_S))[0]:
                if not await self._still_mine(case.id, marker):
                    raise RunTakenOver(case.id)
            return run.result()
        finally:
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

    def _stamp(self) -> datetime:
        """The time, with a random fraction of a second in the place of its own. A run knows its marker by its value,
        so no two runs may write the same one, also where the clock stands still (the sandbox's does, until somebody
        moves it)."""
        return self.deps.now().replace(microsecond=secrets.randbelow(1_000_000))

    async def _mark_run(self, case_id: str) -> _Marker:
        marker = _Marker(self._stamp())
        async with self.deps.sessions() as s:
            await s.execute(update(Case).where(Case.id == case_id).values(run_started_at=marker.at))
            await s.commit()
        return marker

    async def _take_over(self, case_id: str, seen: datetime | None) -> _Marker | None:
        """Mark a case whose run looks dead as ours, unless its marker is no longer the one that looked dead: then that
        run is alive after all (or another has begun), and it keeps the case."""
        marker = _Marker(self._stamp())
        async with self.deps.sessions() as s:
            done = await s.execute(
                update(Case)
                .where(Case.id == case_id, Case.run_started_at.is_not_distinct_from(seen))
                .values(run_started_at=marker.at)
            )
            await s.commit()
        return marker if done.rowcount == 1 else None

    async def _still_mine(self, case_id: str, marker: _Marker) -> bool:
        """Refresh the marker. False if it is not the one this run wrote last: another process has the case now."""
        now = self._stamp()
        try:
            async with self.deps.sessions() as s:
                done = await s.execute(
                    update(Case)
                    .where(Case.id == case_id, Case.run_started_at == marker.at)
                    .values(run_started_at=now)
                )
                await s.commit()
        except (
            Exception
        ):  # the database is out of reach, for the others too: go on, and ask again in a minute
            return True
        if done.rowcount != 1:
            return False
        marker.at = now
        return True

    async def _leave(self, case_id: str, marker: _Marker) -> None:
        """This run stops because the case has gone on without it. If the case was paid, the run that paid may have been
        one without a marker (it was taken for dead, woke up and paid) and may have died right after the payment. Then
        the marker that this run is about to clear is the only thing by which the sweeper would find the case, so what
        is left to do after a payment is done here, first. If that fails the marker stays, and the sweeper comes back."""
        try:
            async with self.deps.sessions() as s:
                status = await s.scalar(select(Case.status).where(Case.id == case_id))
            if status in CARRIED_OUT:
                await settle_up(self.deps, case_id)
        except Exception as exc:
            log.warning("run.not_settled_up", case_id=case_id, error=str(exc)[:300])
            return
        await self._clear_marker(case_id, marker)

    async def _clear_marker(self, case_id: str, marker: _Marker) -> None:
        """The run is over. Does nothing if another run has set its own marker by now."""
        clear = (
            update(Case)
            .where(Case.id == case_id, Case.run_started_at == marker.at)
            .values(run_started_at=None)
        )
        # A failed clear only costs the sweeper one look at the case, which then clears it.
        with contextlib.suppress(Exception):
            async with self.deps.sessions() as s:
                await s.execute(clear)
                await s.commit()

    async def _note_failure(self, case: Case, attempt: int, exc: Exception, *, final: bool) -> None:
        now = self.deps.now()
        needs_person = False
        async with self.deps.sessions() as s:
            # Locked first, as every step of a run does: a payment of this case that is being stored at this moment is
            # waited for and then seen, not overwritten.
            row = await s.get(Case, case.id, with_for_update=True)
            await add_event(
                s,
                case.id,
                "run_failed",
                "system",
                now,
                text=f"attempt {attempt}: {type(exc).__name__}: {str(exc)[:300]}",
                data={"attempt": attempt, "final": final},
            )
            paid = final and row.status in CARRIED_OUT
            if final and not paid:
                row.run_started_at = None  # with the hand-over, so that no restart takes the case up again
                request = await strata.newest_request(s, case.id)
                if request is not None and request.status == "CLAIMED":
                    # Decided, but nothing carries it out any more: the case goes to a person. The decision still
                    # counts, or it would stop the counters of its kind for good (they read answers in order).
                    await s.refresh(request, with_for_update=True)
                    if request.status == "CLAIMED":
                        try:
                            async with s.begin_nested():
                                await apply_verdict(s, self.deps, request, now)
                        except Exception as failed:  # maybe what has failed all along: the hand-over must not
                            log.warning("run.verdict_not_applied", case_id=case.id, error=str(failed)[:300])
                            await s.refresh(request)
                            request.status = VERDICT_STATUS[request.verdict]  # counted with the next answer
                # A case that is settled needs nobody: what was done and what the customer was told are stored
                # together, and only the bookkeeping after that failed. And while its request is open, a person is
                # asked already: the answer starts the case again (resume).
                asked = request is not None and request.status == "PENDING"
                needs_person = row.status in UNSETTLED and not asked
            if needs_person:
                if row.decision == Decision.AUTO.value:
                    row.decision = Decision.HUMAN.value  # it decided alone, but nothing came of it
                await set_status(
                    s,
                    row,
                    CaseStatus.ESCALATED,
                    now,
                    note="automatic processing failed; a person must finish it",
                )
                await tell_customer(s, row, holding_reply(row.reference), now)
            await s.commit()
        if paid:
            # The case is settled, and this run will not come back to it. What a payment still leaves to do (see _leave)
            # is done before the marker goes; if it cannot be done now, the marker stays for the sweeper.
            try:
                await settle_up(self.deps, case.id)
            except Exception as failed:
                log.warning("run.not_settled_up", case_id=case.id, error=str(failed)[:300])
            else:
                async with self.deps.sessions() as s:
                    await s.execute(update(Case).where(Case.id == case.id).values(run_started_at=None))
                    await s.commit()
        if needs_person and self.deps.notify_approval:
            with contextlib.suppress(Exception):
                await self.deps.notify_approval(
                    {
                        "kind": "case_alert",
                        "case_id": case.id,
                        "reference": case.reference,
                        "reason": f"automatic processing failed ({type(exc).__name__})",
                    }
                )

    async def give_up(self, case_id: str, reason: str) -> None:
        """Stop re-driving a case and hand it to a person (a case whose runs keep getting cut off)."""
        async with self.deps.sessions() as s:
            case = await s.get(Case, case_id)
        if case is None:
            return
        await self._note_failure(case, 0, RuntimeError(reason), final=True)

    async def recover(self, case_id: str, seen: datetime | None) -> bool:
        """Re-drive a case whose run stopped half way (process restart, crash, a task cancelled at
        shutdown). `seen` is the run marker with which it was found. Every step is safe to run again: approvals are
        reused and every money movement has an idempotency key. Returns True if there was a run
        to finish."""
        async with self.lock(case_id):
            marker = await self._take_over(case_id, seen)
            if marker is None:
                return False
            async with self.deps.sessions() as s:
                case = await s.get(Case, case_id)
            snap = await self.graph.aget_state({"configurable": {"thread_id": case_id}})
            if case.status in CARRIED_OUT and case.reply is not None:
                # Paid and told, and the run that paid is gone. All that can be left is read from the database (_leave). The
                # thread is not followed: another run may have written there last, at a step that asks the model once
                # more about a case that is over. (Without a reply an earlier release settled it: its thread still
                # leads to the step that tells the customer.)
                await self._leave(case_id, marker)
                return bool(snap.tasks)
            pending = await self.pending_interrupt(case_id)
            if pending:
                async with self.deps.sessions() as s:
                    status = await s.scalar(
                        select(Approval.status).where(Approval.id == pending.get("approval_id"))
                    )
                if status in (None, "PENDING"):
                    await self._clear_marker(case_id, marker)
                    return False  # still waiting for a person: nothing to recover
                # Decided. The run was cut off before it applied the decision (CLAIMED), or just after it did and
                # before that was in the checkpoint; applying it again changes nothing.
            if snap.tasks:
                # Continue from the last checkpoint. Not `snap.next`: a step whose output is stored is no longer
                # listed there, although a run cut off before the checkpoint after it still has to go on.
                await self._drive(case, None, marker)
                return True
            if not snap.values and case.status == CaseStatus.OPEN.value:
                await self._drive(case, self._first_input(case), marker)  # cut off before its first step
                return True
            await self._clear_marker(case_id, marker)
            return False  # finished

    async def pending_interrupt(self, case_id: str) -> dict[str, Any] | None:
        snap = await self.graph.aget_state({"configurable": {"thread_id": case_id}})
        for item in getattr(snap, "interrupts", ()) or ():
            return {"interrupt_id": item.id, **(item.value or {})}
        return None

    async def _back_to_request(self, case: Case, approval_id: str | None) -> dict[str, Any] | None:
        """The newest request of the case is open, but the case's thread does not wait at it: its run failed right after it
        asked, or a second run of the case (see RunTakenOver) wrote there last and was then cut off. Take the thread
        back to the request, so that it can be answered."""
        async with self.deps.sessions() as s:
            request = await strata.newest_request(s, case.id)
            if request is None or request.status != "PENDING" or approval_id not in (None, request.id):
                return None
            state = await state_at(s, request)
        await self.graph.aupdate_state(self.config(case), state, as_node="review")
        await self._drive(case, None)
        return await self.pending_interrupt(case.id)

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
            if pending is None or approval_id not in (None, pending.get("approval_id")):
                pending = await self._back_to_request(case, approval_id)
            if pending is None or approval_id not in (None, pending.get("approval_id")):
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
            return await self._drive(case, None)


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
                # In the same moment: the agent's attempts in their order, then the policy's own fix, which replaces them.
                .order_by(Proposal.created_at, Proposal.source, Proposal.attempt, Proposal.id)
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
        told = set((await s.scalars(select(Notification.body).where(Notification.case_id == case_id))).all())
    # The last one is the one that counts: what a person was asked about last, or what ran. A second run of the case (see
    # CaseRunner) may have stored a proposal after it, which nobody was asked about and which never ran.
    counts = [a.proposal_id for a in approvals] + [x.proposal_id for x in executions]
    proposals = sorted(proposals, key=lambda p: bool(counts) and p.id == counts[-1])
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
                "executes": executes(p),  # what an approval carries out; empty: a person takes the case
                # source llm: the model's own wording, never sent; the reply is outgoing_reply, written by code.
                "customer_message": p.customer_message,
                "outgoing_reply": p.outgoing_reply,
                # Whether the customer was sent this proposal's text: not after a rejection, for example, and never that
                # of a proposal the guardrails stopped, although the next one can have the same words.
                "reply_sent": p.decision != Decision.BLOCK.value
                and (p.outgoing_reply or p.customer_message) in told,
                "draft_findings": describe_findings((p.features or {}).get("draft_findings")),
                "rationale": p.rationale,
                "rationale_source": rationale_source(p),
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
