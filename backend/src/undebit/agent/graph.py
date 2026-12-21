"""The resolution graph (LangGraph).

    START -> triage -> agent <-> tools
                 |        |
                 |      review --(blocked, retry)--> agent
                 |        |-- AUTO --> execute --> finish
                 |        '-- HUMAN -> request_approval -> await_approval (interrupt) -> execute | finish
                 '-- fraud / not a payment issue --> handoff --> finish

The LLM only appears in `agent`. Everything after `review` is deterministic code.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Annotated, Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt
from pydantic import ValidationError
from sqlalchemy import select
from typing_extensions import TypedDict

from undebit import ledger
from undebit.agent.messages import compose_reply
from undebit.agent.prompts import SYSTEM_PROMPT, context_message
from undebit.agent.tools import (
    SUBMIT_TOOLS,
    Escalate,
    ProposeResolution,
    assess,
    run_read_tool,
    tool_specs,
    txn_summary,
)
from undebit.autonomy import strata
from undebit.autonomy.gate import GateInput, decide, stratum_key
from undebit.cases import add_event, set_status
from undebit.db.models import Approval, Case, Execution, Notification, Proposal, Transaction
from undebit.deps import Deps
from undebit.domain import MONEY_ACTIONS, ActionType, CaseStatus, Decision, Route, rupees, to_paise
from undebit.guardrails.actions import ProposalIn, ProposedAction, check_proposal
from undebit.guardrails.injection import screen
from undebit.guardrails.pii import mask_text
from undebit.ledger import new_id
from undebit.ml.intent import route_from_transaction
from undebit.policy import Assessment

MAX_AGENT_STEPS = 10
FRAUD_THRESHOLD = 0.25


class CaseState(TypedDict, total=False):
    case_id: str
    customer_id: str | None
    sweeper_txn: str | None
    messages: Annotated[list[AnyMessage], add_messages]
    route: str
    route_source: str
    intent_confidence: float | None
    injection_flagged: bool
    injection_score: float
    steps: int
    attempts: int
    proposal_id: str | None
    decision: str | None
    gate_reasons: list[str]
    audit: bool
    stratum: str | None
    escalate_only: bool
    executable: list[dict[str, Any]]
    customer_message: str | None
    outcome: str | None
    tool_calls: int
    txn_id: str | None


def _last_ai(state: CaseState) -> AIMessage | None:
    for m in reversed(state.get("messages", [])):
        if isinstance(m, AIMessage):
            return m
    return None


def _assessment_view(a: Assessment) -> dict[str, Any]:
    return {
        "status": a.status,
        "transaction_date": a.t_date.isoformat(),
        "deadline": a.deadline.isoformat() if a.deadline else None,
        "days_delayed": a.days_delayed,
        "refund_due_rupees": a.refund_due_paise / 100,
        "compensation_owed_rupees": a.compensation_outstanding_paise / 100,
        "recommended_actions": [
            {"action": r.action.value, "amount_rupees": r.amount_paise / 100} for r in a.recommended
        ],
    }


def build_graph(deps: Deps, checkpointer: Any = None):
    settings = deps.settings

    # ------------------------------------------------------------------------------------ triage
    async def triage(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"])
            assert case is not None
            route, source, confidence, top, fraud_p = Route.UNSURE.value, "none", None, [], 0.0
            verdict = screen(case.message or "")
            if state.get("sweeper_txn"):
                txn = await s.get(Transaction, state["sweeper_txn"])
                route, source = route_from_transaction(txn.rail, txn.flow).value, "sweeper"
            elif deps.intent is not None and case.message:
                pred = deps.intent.predict(case.message)
                route, source, confidence, top, fraud_p = (
                    pred.route.value,
                    "intent_model",
                    pred.confidence,
                    pred.top,
                    pred.fraud_probability,
                )
                if fraud_p >= FRAUD_THRESHOLD:
                    route = Route.FRAUD.value
            case.route, case.intent_confidence = route, confidence
            case.intent = top[0][0] if top else None
            if verdict.flagged:
                case.flags = [*case.flags, "possible_prompt_injection"]
            await add_event(
                s,
                case.id,
                "triage",
                "intent_model",
                now,
                text=f"Route {route}" + (f" ({confidence:.2f})" if confidence is not None else ""),
                data={
                    "route": route,
                    "source": source,
                    "top_intents": top,
                    "fraud_probability": fraud_p,
                    "injection": {
                        "flagged": verdict.flagged,
                        "score": verdict.score,
                        "signals": verdict.signals,
                    },
                },
            )
            await set_status(s, case, CaseStatus.INVESTIGATING, now)
            ctx = context_message(
                reference=case.reference,
                now=now,
                channel=case.channel,
                route=route,
                confidence=confidence,
                injection_flagged=verdict.flagged,
                message=case.message,
                sweeper_txn=state.get("sweeper_txn"),
            )
            await s.commit()
        await deps.publish(state["case_id"], {"kind": "triage", "route": route})
        return {
            "route": route,
            "route_source": source,
            "intent_confidence": confidence,
            "injection_flagged": verdict.flagged,
            "injection_score": verdict.score,
            "messages": [HumanMessage(content=ctx)],
            "steps": 0,
            "attempts": 0,
            "tool_calls": 0,
        }

    def after_triage(state: CaseState) -> str:
        return "handoff" if state["route"] in (Route.FRAUD.value, Route.OTHER.value) else "agent"

    # ------------------------------------------------------------------------------------ handoff
    async def handoff(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        fraud = state["route"] == Route.FRAUD.value
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"])
            if fraud:
                text = (
                    "Thank you for telling us. Because this may be a payment you did not make, our fraud team will contact you "
                    f"today. Please do not share your PIN or OTP with anyone. Your reference number is {case.reference}."
                )
            else:
                text = f"Thanks for your message. This is not about a failed payment, so we have passed it to our support team. Your reference number is {case.reference}."
            await add_event(
                s, case.id, "handoff", "system", now, text="fraud team" if fraud else "general support"
            )
            await set_status(
                s,
                case,
                CaseStatus.ESCALATED,
                now,
                note="possible fraud" if fraud else "outside failed payments",
            )
            await s.commit()
        if fraud and deps.notify_approval:
            with contextlib.suppress(Exception):  # best effort: the case is already escalated
                await deps.notify_approval(
                    {"kind": "fraud_alert", "case_id": state["case_id"], "reference": case.reference}
                )
        return {"customer_message": text, "outcome": "handed_off", "decision": Decision.HUMAN.value}

    # ------------------------------------------------------------------------------------ agent
    async def agent(state: CaseState, config: RunnableConfig) -> dict[str, Any]:
        steps = state.get("steps", 0)
        if steps >= MAX_AGENT_STEPS:
            forced = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "escalate",
                        "id": f"forced_{steps}",
                        "args": {
                            "reason": "The agent used its step budget without finishing.",
                            "customer_message": "A colleague will review your case and get back to you.",
                        },
                    }
                ],
            )
            return {"messages": [forced], "steps": steps + 1}
        model = deps.llm.bind_tools(tool_specs())
        reply = await model.ainvoke([SystemMessage(content=SYSTEM_PROMPT), *state["messages"]], config=config)
        meta = getattr(reply, "response_metadata", {}) or {}
        if meta.get("stop_reason") == "refusal" or meta.get("finish_reason") == "refusal":
            reply = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "escalate",
                        "id": f"refusal_{steps}",
                        "args": {
                            "reason": "The model declined this request.",
                            "customer_message": "A colleague will review your case and get back to you.",
                        },
                    }
                ],
            )
        return {"messages": [reply], "steps": steps + 1}

    def after_agent(state: CaseState) -> str:
        ai = _last_ai(state)
        if ai is None or not ai.tool_calls:
            return "review"
        return "review" if any(tc["name"] in SUBMIT_TOOLS for tc in ai.tool_calls) else "tools"

    # ------------------------------------------------------------------------------------ tools
    async def tools(state: CaseState) -> dict[str, Any]:
        ai = _last_ai(state)
        assert ai is not None
        results = await asyncio.gather(
            *(run_read_tool(deps, state.get("customer_id"), tc["name"], tc["args"]) for tc in ai.tool_calls)
        )
        msgs = [
            ToolMessage(
                content=text, tool_call_id=tc["id"], name=tc["name"], status="error" if err else "success"
            )
            for tc, (text, err) in zip(ai.tool_calls, results, strict=True)
        ]
        return {"messages": msgs, "tool_calls": state.get("tool_calls", 0) + len(msgs)}

    # ------------------------------------------------------------------------------------ review
    async def review(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        ai = _last_ai(state)
        calls = list(ai.tool_calls) if ai and ai.tool_calls else []
        submit = [tc for tc in calls if tc["name"] in SUBMIT_TOOLS]
        replies: list[ToolMessage] = [
            ToolMessage(
                content=json.dumps({"skipped": "a proposal was submitted in the same turn"}),
                tool_call_id=tc["id"],
                name=tc["name"],
            )
            for tc in calls
            if tc["name"] not in SUBMIT_TOOLS
        ]
        for extra in submit[1:]:
            replies.append(
                ToolMessage(
                    content=json.dumps({"skipped": "only one proposal per turn"}),
                    tool_call_id=extra["id"],
                    name=extra["name"],
                )
            )
        attempts = state.get("attempts", 0) + 1
        customer_id = state.get("customer_id")

        call = (
            submit[0]
            if submit
            else {
                "name": "escalate",
                "id": None,
                "args": {
                    "reason": "The agent finished without submitting a proposal.",
                    "customer_message": "A colleague will review your case and get back to you.",
                },
            }
        )
        txn: Transaction | None = None
        assessment: Assessment | None = None
        if call["name"] == "escalate":
            try:
                esc = Escalate.model_validate(call["args"])
            except ValidationError:
                esc = Escalate(
                    reason="Escalation with unreadable arguments.",
                    customer_message="A colleague will get back to you.",
                )
            proposal = ProposalIn(
                None, (ProposedAction(ActionType.ESCALATE_TO_HUMAN, 0),), esc.customer_message, esc.reason
            )
        else:
            try:
                args = ProposeResolution.model_validate(call["args"])
            except ValidationError as exc:
                if attempts <= settings.max_replans:
                    replies.append(
                        ToolMessage(
                            content=json.dumps(
                                {
                                    "accepted": False,
                                    "error": "invalid arguments",
                                    "details": exc.errors(include_url=False),
                                },
                                default=str,
                            ),
                            tool_call_id=call["id"],
                            name=call["name"],
                            status="error",
                        )
                    )
                    return {"messages": replies, "attempts": attempts, "decision": Decision.BLOCK.value}
                args = None
            if args is None:
                proposal = ProposalIn(
                    None,
                    (ProposedAction(ActionType.ESCALATE_TO_HUMAN, 0),),
                    "A colleague will review your case and get back to you.",
                    "The agent's proposals could not be read.",
                )
            else:
                proposal = ProposalIn(
                    args.txn_id,
                    tuple(
                        ProposedAction(ActionType(a.action), to_paise(str(a.amount_rupees)))
                        for a in args.actions
                    ),
                    args.customer_message,
                    args.rationale,
                )
                txn, assessment = await assess(deps, customer_id, args.txn_id)

        result = check_proposal(
            proposal,
            assessment,
            txn_owned_by_customer=txn is not None,
            txn_amount_paise=txn.amount_paise if txn else None,
        )
        escalate_only = {a.action for a in proposal.actions} == {ActionType.ESCALATE_TO_HUMAN}
        route, route_source = state["route"], state.get("route_source", "")
        if route == Route.UNSURE.value and txn is not None and result.ok:
            route, route_source = route_from_transaction(txn.rail, txn.flow).value, "evidence"
        executable = list(result.executable)
        money_total = sum(a.amount_paise for a in executable if a.action in MONEY_ACTIONS)
        action_names = [a.action.value for a in executable] or [a.action.value for a in proposal.actions]
        key = (
            stratum_key(assessment.rule_id if assessment else None, action_names, money_total)
            if not escalate_only
            else None
        )
        found = [
            m
            for m in state.get("messages", [])
            if isinstance(m, ToolMessage) and m.name == "find_transactions"
        ]
        try:
            candidates = json.loads(found[-1].content).get("count", 0) if found else 0
        except (ValueError, AttributeError):
            candidates = 0
        features = {
            "candidates": candidates,
            "picked_status": txn.status if txn is not None else None,
            "steps": state.get("steps", 0),
            "tool_calls": state.get("tool_calls", 0),
            "attempt": attempts,
            "route": route,
            "route_source": route_source,
            "intent_confidence": state.get("intent_confidence"),
            "injection_score": state.get("injection_score", 0.0),
            "money_total_paise": money_total,
            "actions": action_names,
            "policy_status": assessment.status if assessment else None,
            "days_delayed": assessment.days_delayed if assessment else 0,
            "rule": assessment.rule_id if assessment else None,
        }
        risk_score = deps.risk.score(features) if deps.risk is not None and not escalate_only else None

        async with deps.sessions() as s:
            stratum_state = await strata.get_state(s, key) if key else None
            gate = decide(
                GateInput(
                    guardrail_ok=result.ok,
                    escalate_only=escalate_only,
                    route=route,
                    injection_flagged=state.get("injection_flagged", False),
                    money_total_paise=money_total,
                    stratum=stratum_state or strata.StratumState(key="escalation"),
                    risk_score=risk_score,
                    kill_switch=settings.kill_switch,
                ),
                max_amount_paise=settings.autonomy_max_amount_paise,
                risk_threshold=settings.risk_threshold,
                eps=settings.autonomy_epsilon,
                alpha=settings.autonomy_alpha,
                audit_rate=settings.audit_rate,
                rng=deps.rng,
            )
            decision, reasons = gate.decision, list(gate.reasons)
            message = result.safe_message or proposal.customer_message
            if decision == Decision.BLOCK and attempts > settings.max_replans:
                # Give up on the agent: a person decides, offered the policy's own fix and a code-written message.
                decision = Decision.HUMAN
                reasons = [
                    f"the agent's proposal failed review {attempts} time(s)",
                    *(f.message for f in result.blocking),
                ]
                if assessment is not None and assessment.covered:
                    executable = [
                        r for r in assessment.recommended if r.action != ActionType.ESCALATE_TO_HUMAN
                    ]
                    case_ref = (await s.get(Case, state["case_id"])).reference
                    message = compose_reply(
                        {"transaction_date": assessment.t_date.isoformat(), **_assessment_view(assessment)},
                        txn_summary(txn) if txn else None,
                        case_ref,
                    )
                else:
                    executable, escalate_only = [], True
            row = Proposal(
                id=new_id("prop"),
                case_id=state["case_id"],
                txn_id=proposal.txn_id if txn is not None else None,
                attempt=attempts,
                source="llm",
                actions=[
                    {"action": a.action.value, "amount_paise": a.amount_paise} for a in proposal.actions
                ],
                customer_message=mask_text(proposal.customer_message),
                rationale=mask_text(proposal.rationale),
                guardrail_ok=result.ok,
                findings=[
                    {"code": f.code, "severity": f.severity, "message": f.message} for f in result.findings
                ],
                risk_score=risk_score,
                decision=decision.value,
                gate_reasons=reasons,
                stratum=key,
                features=features,
                created_at=now,
            )
            s.add(row)
            case = await s.get(Case, state["case_id"])
            if txn is not None and (result.ok or case.txn_id is None):
                case.txn_id = txn.id
            case.route, case.stratum, case.decision = route, key, decision.value
            await add_event(
                s,
                case.id,
                "proposal",
                "agent",
                now,
                text=", ".join(
                    f"{a.action.value} {rupees(a.amount_paise)}" if a.amount_paise else a.action.value
                    for a in proposal.actions
                ),
                data={
                    "proposal_id": row.id,
                    "guardrail_ok": result.ok,
                    "findings": row.findings,
                    "decision": decision.value,
                    "reasons": reasons,
                    "stratum": key,
                    "risk": risk_score,
                    "attempt": attempts,
                },
            )
            await s.commit()
        await deps.publish(state["case_id"], {"kind": "proposal", "decision": decision.value})

        verdict = {"accepted": decision != Decision.BLOCK, "decision": decision.value}
        if decision == Decision.BLOCK:
            verdict.update(
                findings=[f.message for f in result.blocking],
                instructions="Fix these and call propose_resolution again, or call escalate.",
            )
        if call["id"]:
            replies.append(
                ToolMessage(content=json.dumps(verdict), tool_call_id=call["id"], name=call["name"])
            )
        update: dict[str, Any] = {
            "messages": replies,
            "attempts": attempts,
            "proposal_id": row.id,
            "decision": decision.value,
            "gate_reasons": reasons,
            "audit": gate.audit,
            "stratum": key,
            "escalate_only": escalate_only,
            "executable": [
                {"action": a.action.value, "amount_paise": a.amount_paise, "reason": a.reason}
                for a in executable
            ],
            "customer_message": message,
            "route": route,
            "route_source": route_source,
            "txn_id": txn.id if txn is not None else None,
        }
        return update

    def after_review(state: CaseState) -> str:
        decision = state.get("decision")
        if decision == Decision.BLOCK.value:
            return "agent"
        return "execute" if decision == Decision.AUTO.value else "request_approval"

    # ------------------------------------------------------------------------------------ approval
    async def request_approval(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        async with deps.sessions() as s:
            existing = await s.scalar(
                select(Approval).where(
                    Approval.proposal_id == state["proposal_id"], Approval.audit.is_(False)
                )
            )
            if existing is None:
                approval = Approval(
                    id=new_id("apr"),
                    case_id=state["case_id"],
                    proposal_id=state["proposal_id"],
                    status="PENDING",
                    reasons=state.get("gate_reasons", []),
                    requested_at=now,
                    audit=False,
                )
                s.add(approval)
                case = await s.get(Case, state["case_id"])
                await set_status(
                    s,
                    case,
                    CaseStatus.AWAITING_APPROVAL,
                    now,
                    note="; ".join(state.get("gate_reasons", []))[:500],
                )
                await s.commit()
                payload = await approval_payload(deps, approval.id)
                if deps.notify_approval:
                    try:
                        posted = await deps.notify_approval({"kind": "approval", **payload})
                        if posted:
                            approval.slack_channel, approval.slack_ts = (
                                posted.get("channel"),
                                posted.get("ts"),
                            )
                            s.add(approval)
                            await s.commit()
                    except Exception as exc:  # the console still shows the request
                        await add_event(
                            s, state["case_id"], "notify_failed", "system", now, text=str(exc)[:300]
                        )
                        await s.commit()
        await deps.publish(state["case_id"], {"kind": "awaiting_approval"})
        return {}

    async def await_approval(state: CaseState) -> dict[str, Any]:
        async with deps.sessions() as s:
            approval = await s.scalar(
                select(Approval).where(
                    Approval.proposal_id == state["proposal_id"], Approval.audit.is_(False)
                )
            )
        answer = interrupt(
            {"approval_id": approval.id, "case_id": state["case_id"], "proposal_id": state["proposal_id"]}
        )
        verdict = str(answer.get("verdict", "")).lower()
        if verdict not in ("approve", "reject", "take_over"):
            raise ValueError(f"unknown verdict {verdict!r}")
        now = deps.now()
        by = str(answer.get("by") or "unknown")[:80]
        note = (answer.get("note") or None) and str(answer["note"])[:2000]
        async with deps.sessions() as s:
            approval = await s.get(Approval, approval.id, with_for_update=True)
            approval.status = {"approve": "APPROVED", "reject": "REJECTED", "take_over": "TAKEN_OVER"}[
                verdict
            ]
            approval.decided_at, approval.decided_by, approval.decision_note = now, by, note
            approval.channel = answer.get("channel") or "console"
            await add_event(
                s,
                state["case_id"],
                "human_decision",
                f"human:{by}",
                now,
                text=note,
                data={"verdict": verdict, "approval_id": approval.id},
            )
            if state.get("stratum") and not state.get("escalate_only") and verdict in ("approve", "reject"):
                proposal = await s.get(Proposal, state["proposal_id"])
                change = await strata.record_label(
                    s,
                    key=state["stratum"],
                    correct=verdict == "approve",
                    money_moved=False,
                    source="human_review",
                    case_id=state["case_id"],
                    proposal_id=state["proposal_id"],
                    at=now,
                    eps=settings.autonomy_epsilon,
                    alpha=settings.autonomy_alpha,
                    note=note,
                    features=proposal.features,
                )
                await add_event(s, state["case_id"], "label", f"human:{by}", now, data=change)
            if verdict != "approve" or state.get("escalate_only") or not state.get("executable"):
                case = await s.get(Case, state["case_id"])
                await set_status(
                    s,
                    case,
                    CaseStatus.ESCALATED,
                    now,
                    actor=f"human:{by}",
                    note="a person now owns this case",
                )
            await s.commit()
        if verdict == "approve" and not state.get("escalate_only") and state.get("executable"):
            return {"outcome": "approved"}
        return {"outcome": "with_person"}

    def after_approval(state: CaseState) -> str:
        return "execute" if state.get("outcome") == "approved" else "finish"

    # ------------------------------------------------------------------------------------ execute
    async def execute(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        actions = state.get("executable", [])
        outcome = "executed"
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"], with_for_update=True)
            txn_id = state.get("txn_id") or case.txn_id
            txn = await s.get(Transaction, txn_id, with_for_update=True) if txn_id else None
            fresh = deps.policy.assess(await ledger.facts_for(s, txn), now) if txn is not None else None
            stale = [
                a
                for a in actions
                if a["action"] in {m.value for m in MONEY_ACTIONS}
                and (fresh is None or fresh.amount_for(ActionType(a["action"])) != a["amount_paise"])
            ]
            if stale:
                await add_event(
                    s,
                    case.id,
                    "execution_stopped",
                    "system",
                    now,
                    text="The facts changed between the decision and execution; nothing was paid.",
                    data={
                        "approved": actions,
                        "now": [r.action.value for r in fresh.recommended] if fresh else None,
                    },
                )
                await set_status(s, case, CaseStatus.ESCALATED, now, note="facts changed before execution")
                await s.commit()
                return {
                    "outcome": "facts_changed",
                    "customer_message": f"A colleague is finishing your case. Your reference number is {case.reference}.",
                }

            moved = False
            for a in actions:
                action = ActionType(a["action"])
                key = f"exec:{state['proposal_id']}:{action.value}"
                journal_id, external = None, None
                if action == ActionType.REVERSE_DEBIT:
                    journal, _ = await ledger.refund(
                        s, txn, a["amount_paise"], key=key, case_id=case.id, at=now
                    )
                    journal_id, moved = journal.id, True
                elif action == ActionType.PAY_COMPENSATION:
                    journal, _ = await ledger.pay_compensation(
                        s, txn, a["amount_paise"], key=key, case_id=case.id, at=now
                    )
                    journal_id, moved = journal.id, True
                elif action == ActionType.RAISE_BENEFICIARY_DISPUTE:
                    exists = await s.scalar(select(Execution).where(Execution.idempotency_key == key))
                    external = (
                        exists.external_ref
                        if exists
                        else await deps.rail.raise_dispute(s, txn, f"case {case.reference}")
                    )
                if await s.scalar(select(Execution).where(Execution.idempotency_key == key)) is None:
                    s.add(
                        Execution(
                            case_id=case.id,
                            proposal_id=state["proposal_id"],
                            action=action.value,
                            amount_paise=a["amount_paise"],
                            journal_id=journal_id,
                            external_ref=external,
                            executed_at=now,
                            idempotency_key=key,
                        )
                    )
            kinds = {a["action"] for a in actions}
            if kinds == {ActionType.WAIT_FOR_AUTO_REVERSAL.value}:
                status, outcome = CaseStatus.WAITING_ON_RAIL, "waiting_on_rail"
            else:
                status, outcome = CaseStatus.RESOLVED, ("paid" if moved else "closed")
            await add_event(
                s,
                case.id,
                "executed",
                "system",
                now,
                text=", ".join(
                    f"{a['action']} {rupees(a['amount_paise'])}" if a["amount_paise"] else a["action"]
                    for a in actions
                ),
                data={"decision": state.get("decision"), "audit": state.get("audit", False)},
            )
            await set_status(s, case, status, now)
            audit_id = None
            if state.get("decision") == Decision.AUTO.value and state.get("audit"):
                audit_id = new_id("apr")
                s.add(
                    Approval(
                        id=audit_id,
                        case_id=case.id,
                        proposal_id=state["proposal_id"],
                        status="PENDING",
                        reasons=["random audit of an autonomous decision"],
                        requested_at=now,
                        audit=True,
                    )
                )
            await s.commit()
        if audit_id and deps.notify_approval:
            with contextlib.suppress(Exception):  # the console still lists the audit
                await deps.notify_approval({"kind": "audit", **await approval_payload(deps, audit_id)})
        await deps.publish(state["case_id"], {"kind": "executed", "outcome": outcome})
        return {"outcome": outcome}

    # ------------------------------------------------------------------------------------ finish
    async def finish(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"])
            text = state.get("customer_message")
            if state.get("outcome") == "with_person" or not text:
                text = f"A colleague is reviewing your case and will reply soon. Your reference number is {case.reference}."
            case.reply = mask_text(text)
            case.updated_at = now
            s.add(Notification(case_id=case.id, channel=case.channel, body=case.reply, sent_at=now))
            await add_event(s, case.id, "reply_sent", "system", now, text=case.reply)
            await s.commit()
        await deps.publish(state["case_id"], {"kind": "reply", "text": text})
        return {"customer_message": text}

    g = StateGraph(CaseState)
    g.add_node("triage", triage)
    g.add_node("handoff", handoff)
    g.add_node("agent", agent)
    g.add_node("tools", tools)
    g.add_node("review", review)
    g.add_node("request_approval", request_approval)
    g.add_node("await_approval", await_approval)
    g.add_node("execute", execute)
    g.add_node("finish", finish)
    g.add_edge(START, "triage")
    g.add_conditional_edges("triage", after_triage, ["agent", "handoff"])
    g.add_edge("handoff", "finish")
    g.add_conditional_edges("agent", after_agent, ["tools", "review"])
    g.add_edge("tools", "agent")
    g.add_conditional_edges("review", after_review, ["agent", "execute", "request_approval"])
    g.add_edge("request_approval", "await_approval")
    g.add_conditional_edges("await_approval", after_approval, ["execute", "finish"])
    g.add_edge("execute", "finish")
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


async def approval_payload(deps: Deps, approval_id: str) -> dict[str, Any]:
    """Everything an approver needs, shared by Slack and the web console."""
    async with deps.sessions() as s:
        approval = await s.get(Approval, approval_id)
        proposal = await s.get(Proposal, approval.proposal_id)
        case = await s.get(Case, approval.case_id)
        txn = await s.get(Transaction, case.txn_id) if case.txn_id else None
    return {
        "approval_id": approval.id,
        "case_id": case.id,
        "reference": case.reference,
        "route": case.route,
        "customer_message": mask_text(case.message or "(no message: opened by the sweeper)"),
        "transaction": txn_summary(txn) if txn else None,
        "proposal": {
            "actions": proposal.actions,
            "reply": proposal.customer_message,
            "rationale": proposal.rationale,
            "findings": proposal.findings,
            "risk_score": proposal.risk_score,
            "stratum": proposal.stratum,
        },
        "reasons": approval.reasons,
        "audit": approval.audit,
    }
