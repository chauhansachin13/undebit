"""The resolution graph (LangGraph).

    START -> triage -> agent <-> tools
                 |        |
                 |      review --(blocked, retry)--> agent
                 |        |-- AUTO --> execute --> finish
                 |        '-- HUMAN -> request_approval -> await_approval (interrupt) -> execute | finish
                 '-- fraud / not a payment issue --> handoff --> finish

The LLM only appears in `agent`. Everything after `review` is deterministic code.

Two runs of one case can overlap (see CaseRunner). Then two rules hold. What runs is read from the stored proposal, the one
an approver is shown, and no run can replace the proposal of another. And while a person is asked, or an answer waits to be
carried out, every run of the case goes to that request, whatever step it has reached.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import TypedDict

from undebit import ledger
from undebit.agent.messages import compose_reply, holding_reply, paid_reply
from undebit.agent.prompts import SYSTEM_PROMPT, context_message
from undebit.agent.tools import (
    SUBMIT_TOOLS,
    Escalate,
    ProposeResolution,
    assess,
    run_read_tool,
    rupees_to_paise,
    tool_specs,
    txn_summary,
)
from undebit.autonomy import strata
from undebit.autonomy.audits import VERDICT_STATUS, apply_verdict
from undebit.autonomy.gate import GateInput, GateResult, decide, split_version, stratum_key
from undebit.cases import add_event, set_status, tell_customer
from undebit.db.models import Approval, Case, Execution, Proposal, Transaction
from undebit.deps import Deps
from undebit.domain import MONEY_ACTIONS, ActionType, CaseStatus, Decision, Route, ist_date, rupees
from undebit.guardrails.actions import ProposalIn, ProposedAction, check_proposal
from undebit.guardrails.injection import screen
from undebit.guardrails.pii import mask_text
from undebit.guardrails.reply_facts import (
    ReplyFacts,
    describe_findings,
    finding_codes,
    reply_facts_for,
)
from undebit.ledger import step_id
from undebit.ml.intent import route_from_transaction
from undebit.policy import Assessment, RecommendedAction

MAX_AGENT_STEPS = 10
BY_CODE = "by_code"  # how the id of an escalation starts that code submitted in the model's place
ASK = "ask_a_person"  # the outcome of a step after which the case goes to the request of its proposal
TO_A_PERSON = (ProposedAction(ActionType.ESCALATE_TO_HUMAN, 0),)
RUNNING = (CaseStatus.OPEN.value, CaseStatus.INVESTIGATING.value)  # no request yet, and nothing carried out


class RunTakenOver(Exception):
    """Another process took this run for dead (its machine was suspended, say) and goes on with the case."""


class CaseState(TypedDict, total=False):
    case_id: str
    customer_id: str | None
    sweeper_txn: str | None
    messages: Annotated[list[AnyMessage], add_messages]
    agent_version: str | None  # the version that wrote the last message: a run can go on after a deploy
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
    instead_of: str | None  # the proposal that this one replaces: the facts changed after the decision


def _last_ai(state: CaseState) -> AIMessage | None:
    for m in reversed(state.get("messages", [])):
        if isinstance(m, AIMessage):
            return m
    return None


def _give_up(reason: str, step: int) -> AIMessage:
    """An escalation that code submits because the model cannot (go on). It carries no message to the customer: the
    model wrote none, so none may be shown or graded as the model's."""
    args = {"reason": reason, "customer_message": ""}
    return AIMessage(content="", tool_calls=[{"name": "escalate", "id": f"{BY_CODE}_{step}", "args": args}])


def _invalid_calls(ai: AIMessage) -> list[dict[str, Any]]:
    return [c for c in (getattr(ai, "invalid_tool_calls", None) or []) if c.get("id")]


def _answer_invalid(ai: AIMessage) -> list[ToolMessage]:
    """Every tool call id must get a reply, or the next request to the model is rejected."""
    return [
        ToolMessage(
            content=json.dumps(
                {
                    "error": "This tool call could not be read (invalid JSON arguments). Call it again with valid arguments.",
                    "details": str(c.get("error") or "")[:300],
                }
            ),
            tool_call_id=c["id"],
            name=c.get("name") or "unknown",
            status="error",
        )
        for c in _invalid_calls(ai)
    ]


def what_runs(proposal: Proposal) -> dict[str, Any]:
    """What code carries out once this proposal is decided on, as the state of a run. It is read from the stored row, which
    is what an approver is shown."""
    actions = [
        {"action": a["action"], "amount_paise": a["amount_paise"], "reason": ""}
        for a in (proposal.actions if proposal.guardrail_ok else [])
        if a["action"] != ActionType.ESCALATE_TO_HUMAN.value
    ]
    return {
        "proposal_id": proposal.id,
        "stratum": proposal.stratum,
        "escalate_only": not actions,
        "executable": actions,
        "txn_id": proposal.txn_id,
    }


def _ask(reasons: list[str]) -> dict[str, Any]:
    return {
        "outcome": ASK,
        "decision": Decision.HUMAN.value,
        "gate_reasons": list(reasons),
        "audit": False,
    }


def executes(proposal: Proposal) -> list[dict[str, Any]]:
    """What an approval of this proposal carries out, for the people and tools that are shown it. Empty: nothing is
    paid, and a person takes the case (an escalation, or a proposal that the guardrails refused)."""
    return [
        {"action": a["action"], "amount_paise": a["amount_paise"]} for a in what_runs(proposal)["executable"]
    ]


async def state_at(s: AsyncSession, request: Approval) -> dict[str, Any]:
    """The state of a run that has asked for this decision, from what is stored with the request."""
    proposal = await s.get(Proposal, request.proposal_id)
    return {"case_id": request.case_id, **what_runs(proposal), **_ask(request.reasons)}


def _show_on_case(case: Case, proposal: Proposal) -> None:
    """The case shows the proposal that counts: the one a person is asked about, or that is carried out. Another run may
    have stored one of its own since."""
    case.decision, case.stratum = proposal.decision, proposal.stratum
    if what_runs(proposal)["executable"]:  # a hand-over names the payment of a proposal that was refused
        case.txn_id = proposal.txn_id or case.txn_id
    case.route = (proposal.features or {}).get("route") or case.route


def _to_run(a: Assessment | None) -> list[RecommendedAction]:
    """What the rule pack says code can carry out."""
    return [r for r in (a.recommended if a else ()) if r.action != ActionType.ESCALATE_TO_HUMAN]


def _stored(actions: Iterable[ProposedAction | RecommendedAction]) -> list[dict[str, Any]]:
    """Actions as a proposal's row keeps them."""
    return [{"action": a.action.value, "amount_paise": a.amount_paise} for a in actions]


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


def _reply(a: Assessment, txn: Transaction, reference: str) -> str:
    """What the customer is told once the actions of this assessment are carried out."""
    view = {"transaction_date": a.t_date.isoformat(), **_assessment_view(a)}
    return compose_reply(view, txn_summary(txn), reference)


async def show_request(deps: Deps, approval_id: str, kind: str) -> None:
    """Show a request in Slack, once. If a restart cut a step off before the post was recorded, the recovered run
    posts again (a duplicate message is harmless: the first answer wins)."""
    if deps.notify_approval is None:
        return
    async with deps.sessions() as s:
        request = await s.get(Approval, approval_id)
    if request.status != "PENDING" or request.slack_ts:
        return
    try:
        posted = await deps.notify_approval({"kind": kind, **await approval_payload(deps, approval_id)})
    except Exception as exc:  # the console still shows the request
        async with deps.sessions() as s:
            await add_event(s, request.case_id, "notify_failed", "system", deps.now(), text=str(exc)[:300])
            await s.commit()
        return
    if posted:
        async with deps.sessions() as s:
            await s.execute(
                update(Approval)
                .where(Approval.id == approval_id)
                .values(slack_channel=posted.get("channel"), slack_ts=posted.get("ts"))
            )
            await s.commit()


async def _raise_dispute(deps: Deps, case: Case, proposal: Proposal) -> None:
    """Separate from the money transaction: a failing network call must not undo a refund. The payment's row is locked
    first, so that two processes that both find the dispute missing do not both raise it."""
    key = f"exec:{proposal.id}:{ActionType.RAISE_BENEFICIARY_DISPUTE.value}"
    now = deps.now()
    try:
        async with deps.sessions() as s:
            txn = await s.get(Transaction, proposal.txn_id, with_for_update=True)
            if await s.scalar(select(Execution).where(Execution.idempotency_key == key)) is not None:
                return
            if await s.scalar(select(ledger.network_owes(proposal.txn_id))) <= 0:
                return  # it has returned the money since: there is nothing to dispute
            ref = await deps.rail.raise_dispute(s, txn, f"case {case.reference}")
            s.add(
                Execution(
                    case_id=case.id,
                    proposal_id=proposal.id,
                    action=ActionType.RAISE_BENEFICIARY_DISPUTE.value,
                    amount_paise=0,
                    txn_id=txn.id,
                    external_ref=ref,
                    executed_at=now,
                    idempotency_key=key,
                )
            )
            await s.commit()
    except Exception as exc:  # the money is already right, and the sweeper tries again (missing_disputes)
        async with deps.sessions() as s:
            await add_event(
                s, case.id, "dispute_failed", "system", now, text=f"{type(exc).__name__}: {str(exc)[:200]}"
            )
            await s.commit()


async def settle_up(deps: Deps, case_id: str) -> None:
    """What is left to do after the commit that carried a proposal out: the dispute with the network, and the audit's
    card in Slack. It is read from the stored rows, not from a run's state, so whoever finds it undone can do it: the
    run that paid, or the sweeper, for a case whose run died after the payment, wherever another run of the case (see
    CaseRunner) has moved the thread since. Doing it twice changes nothing."""
    async with deps.sessions() as s:
        case = await s.get(Case, case_id)
        ran = (await s.scalars(select(Execution).where(Execution.case_id == case_id))).all()
        proposals = [await s.get(Proposal, id_) for id_ in sorted({x.proposal_id for x in ran})]
        audits = await s.scalars(
            select(Approval.id).where(Approval.case_id == case_id, Approval.audit.is_(True))
        )
        audits = audits.all()
    for proposal in proposals:
        left = {a["action"] for a in what_runs(proposal)["executable"]} - {
            x.action for x in ran if x.proposal_id == proposal.id
        }
        if ActionType.RAISE_BENEFICIARY_DISPUTE.value in left and proposal.txn_id:
            await _raise_dispute(deps, case, proposal)
    for audit_id in audits:
        await show_request(deps, audit_id, "audit")


def build_graph(deps: Deps, checkpointer: Any = None):
    settings = deps.settings
    rule_ids = tuple(r.id for r in deps.policy.pack.rules)  # internal codes a reply must not show

    def ask_gate(inp: GateInput, now: datetime, *, draw_audit: bool = True) -> GateResult:
        return decide(
            inp,
            max_amount_paise=settings.autonomy_max_amount_paise,
            risk_threshold=settings.risk_threshold,
            eps=settings.autonomy_epsilon,
            alpha=settings.autonomy_alpha,
            audit_rate=settings.audit_rate if draw_audit else 0.0,
            rng=deps.rng if draw_audit else None,
            prior=settings.certificate_prior(),
            now=now,
            max_pending_audits=settings.autonomy_max_pending_audits,
            max_answer_age_hours=settings.autonomy_max_answer_age_hours,
        )

    async def _store(s: AsyncSession, proposal: Proposal, *step: object) -> tuple[Proposal, bool]:
        """Store a judgement under an id made from its step and from what it says, and tell whether it is new. A step that is
        cut off and run again finds its own row. A second run of the case that judges otherwise gets another row: it cannot
        replace the one that the first run is about to ask a person about, or to carry out."""
        says = (proposal.txn_id, proposal.actions, proposal.outgoing_reply, proposal.stratum)
        who = (proposal.source, proposal.guardrail_ok, proposal.decision)
        proposal.id = step_id("prop", *step, *who, *says)
        found = await s.get(Proposal, proposal.id)
        if found is not None:
            return found, False
        s.add(proposal)
        await s.flush()
        return proposal, True

    def _by_the_rules(
        case: Case,
        txn: Transaction | None,
        assessment: Assessment | None,
        *,
        attempt: int,
        reasons: list[str],
        rationale: str,
        features: dict[str, Any],
        now: datetime,
    ) -> Proposal:
        """The rule pack's own proposal, for a person to decide on. It is shown exactly as it would be carried out: the fix,
        or, where the rules know none, that a person takes the case. It earns no label for the agent's stratum."""
        fix = _to_run(assessment) if txn is not None else []
        message = _reply(assessment, txn, case.reference) if fix else holding_reply(case.reference)
        if not fix:
            rationale = (
                "The rule pack has no resolution that code can carry out here, so a person takes the case."
            )
        if assessment is not None and txn is not None:
            facts = reply_facts_for(
                assessment, fix, case.reference, txn.amount_paise, counterparty=txn.counterparty
            )
            features = {**features, "reply_facts": facts.to_json()}
        return Proposal(
            case_id=case.id,
            txn_id=txn.id if txn is not None else None,
            attempt=attempt,
            source="policy",
            actions=_stored(fix or TO_A_PERSON),
            customer_message=mask_text(message),
            outgoing_reply=mask_text(message),
            rationale=rationale,
            guardrail_ok=True,
            findings=[],
            risk_score=None,
            decision=Decision.HUMAN.value,
            gate_reasons=reasons,
            stratum=None,
            features=features,
            created_at=now,
        )

    async def _ahead(s: AsyncSession, case: Case, state: CaseState) -> dict[str, Any] | None:
        """Two runs of a case can overlap: one was taken for dead, another went on, and then the first woke up. A run must not
        repeat a step that the case has left behind. While a person is asked, or their answer waits to be carried out, this
        returns the state that goes to that request: from there every run can finish the case, also the last one alive. A
        settled case needs no run at all. None: this run goes on."""
        if case.status in RUNNING:
            return None
        if case.status != CaseStatus.AWAITING_APPROVAL.value:
            raise RunTakenOver(case.id)
        request = await strata.newest_request(s, case.id)
        if request is None:
            return None
        # This run's own request. Not so for a run that decided alone: the request about the same proposal is then
        # another run's, which the gate stopped.
        own = request.proposal_id == state.get("proposal_id") and state.get("decision") != Decision.AUTO.value
        # The request before it: it was answered, and then the facts changed. While it is open nobody asks again, since
        # only the newest request of a case can be answered.
        before = request.proposal_id == state.get("instead_of") and request.status not in strata.UNANSWERED
        return None if own or before else await state_at(s, request)

    # ------------------------------------------------------------------------------------ triage
    async def triage(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"])
            assert case is not None
            route, source, confidence, top, fraud_p = Route.UNSURE.value, "none", None, [], 0.0
            verdict = screen(case.message or "")
            fraud_cut, fraud_certified = settings.fraud_threshold_max, False
            if deps.intent is not None:
                fraud_cut = deps.intent.fraud_threshold(settings.fraud_threshold_max)
                fraud_certified = bool(
                    ((deps.intent.meta.get("thresholds") or {}).get("fraud") or {}).get("certified")
                )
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
                if fraud_p >= fraud_cut:  # certified (see ml/intent.py), and never above the configured cap
                    route = Route.FRAUD.value
            await s.refresh(case, with_for_update=True)
            ahead = await _ahead(s, case, {})
            if ahead is not None:
                return ahead
            case.route, case.intent_confidence = route, confidence
            case.intent = top[0][0] if top else None
            if verdict.flagged and "possible_prompt_injection" not in case.flags:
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
                    "fraud_threshold": fraud_cut,
                    "fraud_threshold_certified": fraud_certified,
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
        if state.get("outcome") == ASK:
            return "request_approval"
        return "handoff" if state["route"] in (Route.FRAUD.value, Route.OTHER.value) else "agent"

    # ------------------------------------------------------------------------------------ handoff
    async def handoff(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        fraud = state["route"] == Route.FRAUD.value
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"], with_for_update=True)
            # Escalated: this step committed before its run was cut off.
            done = case.status == CaseStatus.ESCALATED.value
            ahead = None if done else await _ahead(s, case, {})
            if ahead is not None:
                return ahead
            if fraud:
                text = (
                    "Thank you for telling us. Because this may be a payment you did not make, our fraud team will contact you "
                    f"today. Please do not share your PIN or OTP with anyone. Your reference number is {case.reference}."
                )
            else:
                text = f"Thanks for your message. This is not about a failed payment, so we have passed it to our support team. Your reference number is {case.reference}."
            if not done:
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
                await tell_customer(s, case, text, now)
            await s.commit()
        if fraud and deps.notify_approval:
            with contextlib.suppress(Exception):  # best effort: the case is already escalated
                await deps.notify_approval(
                    {"kind": "fraud_alert", "case_id": state["case_id"], "reference": case.reference}
                )
        return {"outcome": "handed_off", "decision": Decision.HUMAN.value}

    def after_handoff(state: CaseState) -> str:
        return "request_approval" if state.get("outcome") == ASK else "finish"

    # ------------------------------------------------------------------------------------ agent
    async def agent(state: CaseState, config: RunnableConfig) -> dict[str, Any]:
        steps = state.get("steps", 0)
        if steps >= MAX_AGENT_STEPS:
            forced = _give_up("The agent used its step budget without finishing.", steps)
            return {"messages": [forced], "steps": steps + 1, "agent_version": deps.agent_version}
        model = deps.llm.bind_tools(tool_specs())
        reply = await model.ainvoke([SystemMessage(content=SYSTEM_PROMPT), *state["messages"]], config=config)
        meta = getattr(reply, "response_metadata", {}) or {}
        if meta.get("stop_reason") == "refusal" or meta.get("finish_reason") == "refusal":
            reply = _give_up("The model declined this request.", steps)
        return {"messages": [reply], "steps": steps + 1, "agent_version": deps.agent_version}

    def after_agent(state: CaseState) -> str:
        ai = _last_ai(state)
        if ai is None or not (ai.tool_calls or _invalid_calls(ai)):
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
        msgs += _answer_invalid(ai)
        # Remember which payment the agent is working on as soon as it checks one, so the sweeper sees this case.
        looked_at = [
            tc["args"].get("txn_id")
            for tc, (_, err) in zip(ai.tool_calls, results, strict=True)
            if tc["name"] in ("check_rail_status", "assess_policy") and not err
        ]
        if looked_at and looked_at[-1]:
            async with deps.sessions() as s:
                case = await s.get(Case, state["case_id"])
                if case.txn_id is None:
                    case.txn_id = str(looked_at[-1])[:40]
                    await s.commit()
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
        replies += _answer_invalid(ai) if ai else []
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

        by_model = bool(submit) and not str(submit[0]["id"]).startswith(BY_CODE)  # who wrote its texts
        call = (
            submit[0]
            if submit
            else {
                "name": "escalate",
                "id": None,
                "args": {
                    "reason": "The agent finished without submitting a proposal.",
                    "customer_message": "",
                },
            }
        )
        txn: Transaction | None = None
        assessment: Assessment | None = None
        if call["name"] == "escalate":
            try:
                esc = Escalate.model_validate(call["args"])
            except ValidationError:
                by_model = False
                esc = Escalate(reason="Escalation with unreadable arguments.", customer_message="")
            proposal = ProposalIn(None, TO_A_PERSON, esc.customer_message, esc.reason)
        else:
            try:
                args = ProposeResolution.model_validate(call["args"])
                paise = [rupees_to_paise(a.amount_rupees) for a in args.actions]
            except (ValidationError, ValueError, ArithmeticError) as exc:
                if attempts <= settings.max_replans:
                    replies.append(
                        ToolMessage(
                            content=json.dumps(
                                {
                                    "accepted": False,
                                    "error": "invalid arguments",
                                    "details": exc.errors(include_url=False)
                                    if isinstance(exc, ValidationError)
                                    else str(exc)[:300],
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
                by_model = False
                proposal = ProposalIn(None, TO_A_PERSON, "", "The agent's proposals could not be read.")
            else:
                proposal = ProposalIn(
                    args.txn_id,
                    tuple(
                        ProposedAction(ActionType(a.action), amount)
                        for a, amount in zip(args.actions, paise, strict=True)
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
        # Whose decision it is: another version may have written it before this one was deployed, and certificates,
        # answers and audits belong to the version that decided.
        version = state.get("agent_version", deps.agent_version)
        key = (
            stratum_key(assessment.rule_id if assessment else None, action_names, money_total, version)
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
            "agent_version": version,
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
            case = await s.get(Case, state["case_id"], with_for_update=True)
            ahead = await _ahead(s, case, {})
            if ahead is not None:
                return ahead
            stratum_state = await strata.get_state(s, key) if key else None
            gate = ask_gate(
                GateInput(
                    guardrail_ok=result.ok,
                    escalate_only=escalate_only,
                    route=route,
                    injection_flagged=state.get("injection_flagged", False),
                    money_total_paise=money_total,
                    stratum=stratum_state or strata.StratumState(key="escalation"),
                    risk_score=risk_score,
                    kill_switch=settings.kill_switch,
                    risk_required=settings.require_risk_model,
                ),
                now,
            )
            decision, reasons = gate.decision, list(gate.reasons)
            reference = case.reference
            facts = (
                reply_facts_for(
                    assessment, executable, reference, txn.amount_paise, counterparty=txn.counterparty
                )
                if assessment is not None and txn is not None
                else None
            )
            if facts is not None:  # what a reply may say (the eval grades sent replies with it)
                features["reply_facts"] = facts.to_json()
            # The model's own wording (masked; empty when code wrote this proposal in its place). It is kept on the
            # proposal and shown to approvers as unverified model text; it is never sent.
            draft = result.safe_message
            features["written_by"] = "model" if by_model else "code"
            if result.ok and by_model:
                # Split into atomic facts and checked against what code computed (amounts, dates, reference,
                # claims that money was paid, links, requests for an OTP or PIN). It decides nothing.
                features["draft_findings"] = finding_codes(
                    draft,
                    facts or ReplyFacts(reference),
                    year=facts.as_of.year if facts and facts.as_of else ist_date(now).year,
                    rule_ids=rule_ids,
                )
            if (
                result.ok
                and not escalate_only
                and assessment is not None
                and assessment.covered
                and txn is not None
            ):
                # The reply sent once the actions run is written by code from the facts and amounts that are
                # executed, for an autonomous decision and for one a person approves alike: nobody reads an
                # autonomous reply before it goes out, and a person approves the actions and amounts, not the
                # wording. It is sent only if the actions run; otherwise the customer gets the holding reply.
                message = _reply(assessment, txn, reference)
            else:
                # Nothing runs without a person (an escalation), or nothing runs at all (the guardrails stopped
                # the proposal): what the customer can get is the holding reply, never the model's text.
                message = holding_reply(reference)
            stopped = decision == Decision.BLOCK
            gave_up = stopped and attempts > settings.max_replans
            if gave_up:  # on the agent: a person decides on the rule pack's own proposal
                decision = Decision.HUMAN
                reasons = [
                    f"the agent's proposal failed review {attempts} time(s)",
                    *(f.message for f in result.blocking),
                ]
            row, new = await _store(
                s,
                Proposal(
                    case_id=case.id,
                    txn_id=proposal.txn_id if txn is not None else None,
                    attempt=attempts,
                    source="llm",
                    actions=_stored(proposal.actions),
                    # The model's own wording: shown to approvers as unverified model text, never sent.
                    customer_message=draft,
                    # What the customer gets for this proposal, written by code: the reply sent once its actions run
                    # (approval cards, audits and the case view show exactly this), or for an escalation the holding
                    # reply. None for a proposal the guardrails stopped: nothing of it reaches the customer.
                    outgoing_reply=None if stopped else mask_text(message),
                    rationale=mask_text(proposal.rationale),
                    guardrail_ok=result.ok,
                    findings=[
                        {"code": f.code, "severity": f.severity, "message": f.message}
                        for f in result.findings
                    ],
                    risk_score=risk_score,
                    decision=gate.decision.value,
                    gate_reasons=reasons,
                    stratum=key,
                    features=features,
                    created_at=now,
                ),
                case.id,
                attempts,
            )
            decided = row
            if gave_up:
                rules = _by_the_rules(
                    case,
                    txn,
                    assessment,
                    attempt=attempts,
                    reasons=reasons,
                    rationale="The rule pack's own resolution, offered after the agent failed review.",
                    features=features,
                    now=now,
                )
                decided, _ = await _store(s, rules, case.id, attempts)
            has_fix = gave_up and not what_runs(decided)["escalate_only"]
            if txn is not None and (not stopped or has_fix or case.txn_id is None):
                case.txn_id = txn.id
            case.route, case.stratum, case.decision = route, decided.stratum, decision.value
            if new:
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
                        "stratum": decided.stratum,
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
        return {
            "messages": replies,
            "attempts": attempts,
            "decision": decision.value,
            "gate_reasons": reasons,
            "audit": gate.audit,
            "route": route,
            "route_source": route_source,
            **what_runs(decided),
        }

    def after_review(state: CaseState) -> str:
        decision = state.get("decision")
        if decision == Decision.BLOCK.value:
            return "agent"
        return "execute" if decision == Decision.AUTO.value else "request_approval"

    # ------------------------------------------------------------------------------------ approval
    async def request_approval(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"], with_for_update=True)
            ahead = await _ahead(s, case, state)
            if ahead is not None:
                return ahead
            approval, created = await strata.open_request(
                s,
                case_id=state["case_id"],
                proposal_id=state["proposal_id"],
                reasons=state.get("gate_reasons", []),
                at=now,
                audit=False,
            )
            if created:
                _show_on_case(case, await s.get(Proposal, state["proposal_id"]))
                await set_status(
                    s,
                    case,
                    CaseStatus.AWAITING_APPROVAL,
                    now,
                    note="; ".join(state.get("gate_reasons", []))[:500],
                )
            await s.commit()  # also when it existed already: the numbering lock is held until here
        await show_request(deps, approval.id, "approval")
        await deps.publish(state["case_id"], {"kind": "awaiting_approval"})
        return {}

    async def await_approval(state: CaseState) -> dict[str, Any]:
        async with deps.sessions() as s:
            approval = await s.scalar(
                select(Approval).where(
                    Approval.proposal_id == state["proposal_id"], Approval.audit.is_(False)
                )
            )
        if approval.status == "PENDING":
            interrupt(
                {"approval_id": approval.id, "case_id": state["case_id"], "proposal_id": state["proposal_id"]}
            )
        # The decision is the one claimed atomically in the database (CaseRunner.resume), which then runs this step
        # again: LangGraph carries no answer of its own, which it could replay after a failure.
        now = deps.now()
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"], with_for_update=True)
            approval = await s.get(Approval, approval.id, with_for_update=True)
            verdict = approval.verdict
            if verdict not in VERDICT_STATUS:
                raise RuntimeError(f"approval {approval.id} has no decision")
            run = what_runs(await s.get(Proposal, approval.proposal_id))
            carry_out = verdict == "approve" and not run["escalate_only"]
            if approval.status == "CLAIMED":  # else applied already, and the run was cut off right after
                await apply_verdict(s, deps, approval, now)
                if not carry_out:
                    await set_status(
                        s,
                        case,
                        CaseStatus.ESCALATED,
                        now,
                        actor=f"human:{approval.decided_by or 'unknown'}",
                        note="a person now owns this case",
                    )
                    await tell_customer(s, case, holding_reply(case.reference), now)
                await s.commit()
        # Whatever this run had in mind before it came here: a person has answered, and what runs is what they were shown.
        return {
            **run,
            "decision": Decision.HUMAN.value,
            "outcome": "approved" if carry_out else "with_person",
        }

    def after_approval(state: CaseState) -> str:
        return "execute" if state.get("outcome") == "approved" else "finish"

    # ------------------------------------------------------------------------------------ execute
    async def execute(state: CaseState) -> dict[str, Any]:
        now = deps.now()
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"], with_for_update=True)
            proposal = await s.get(Proposal, state["proposal_id"])
            executed = await s.scalar(
                select(func.count()).select_from(Execution).where(Execution.proposal_id == proposal.id)
            )
            ahead = None if executed else await _ahead(s, case, state)
            if executed:
                step = await _carried_out_before(s, proposal)
            elif ahead is not None:
                step = {"ask": ahead}
            else:
                step = await _carry_out(s, state, case, proposal, now)
            await s.commit()
        if "ask" in step:
            return step["ask"]
        await settle_up(deps, case.id)  # after the commit: nothing in it can undo or repeat a payment
        await deps.publish(state["case_id"], {"kind": "executed", "outcome": step["outcome"]})
        return {"outcome": step["outcome"], "executable": step["actions"]}

    async def _carried_out_before(s: AsyncSession, proposal: Proposal) -> dict[str, Any]:
        """This step committed, then its run was cut off (a restart, say). Judged again, the facts would now say that
        nothing is owed; so nothing is judged or paid again, and only the steps after the commit are left."""
        committed = await s.scalars(
            select(Execution).where(Execution.proposal_id == proposal.id).order_by(Execution.id)
        )
        amounts = {x.action: x.amount_paise for x in committed.all()}
        for a in what_runs(proposal)["executable"]:
            amounts.setdefault(a["action"], a["amount_paise"])  # the dispute, when it was still to be raised
        actions = [{"action": k, "amount_paise": v, "reason": ""} for k, v in amounts.items()]
        if set(amounts) == {ActionType.WAIT_FOR_AUTO_REVERSAL.value}:
            outcome = "waiting_on_rail"
        else:
            outcome = "paid" if any(amounts.values()) else "closed"
        return {"actions": actions, "outcome": outcome}

    async def _reasons_to_ask(
        s: AsyncSession,
        state: CaseState,
        proposal: Proposal,
        actions: list[dict[str, Any]],
        fresh: Assessment | None,
        now: datetime,
    ) -> list[str]:
        """The gate once more, just before an autonomous decision runs, on what would be paid now. A run can be cut off
        between the gate and this step and go on days later: by then autonomy may have been taken away or paused, or
        the compensation grown past a limit."""
        key = proposal.stratum
        money = sum(a["amount_paise"] for a in actions if ActionType(a["action"]) in MONEY_ACTIONS)
        kind = stratum_key(fresh.rule_id if fresh else None, [a["action"] for a in actions], money)
        if not key or split_version(key)[0] != kind:
            return [f"what is owed changed after the decision, which makes it another kind of case ({kind})"]
        gate = ask_gate(
            GateInput(
                guardrail_ok=True,
                escalate_only=False,
                route=state["route"],
                injection_flagged=state.get("injection_flagged", False),
                money_total_paise=money,
                stratum=await strata.get_state(s, key),
                risk_score=proposal.risk_score,
                kill_switch=settings.kill_switch,
                risk_required=settings.require_risk_model,
            ),
            now,
            draw_audit=False,  # drawn when the decision was made
        )
        if gate.decision == Decision.AUTO:
            return []
        return ["decided without a person, then stopped before it ran: " + gate.reasons[0], *gate.reasons[1:]]

    async def _ask_again(
        s: AsyncSession,
        case: Case,
        proposal: Proposal,
        txn: Transaction | None,
        fresh: Assessment | None,
        reasons: list[str],
        now: datetime,
    ) -> dict[str, Any]:
        """What is owed is not what was decided on: a person decides on what the rule pack says now. Returns the state that
        asks them."""
        rules = _by_the_rules(
            case,
            txn,
            fresh,
            attempt=0,
            reasons=reasons,
            rationale="Re-computed by the rule pack at execution time.",
            features={},
            now=now,
        )
        again, new = await _store(s, rules, proposal.id, "again")
        case.decision = Decision.HUMAN.value  # whoever decided before: a person decides what runs now
        if new:
            await add_event(s, case.id, "execution_stopped", "system", now, text="; ".join(reasons)[:500])
        return {**what_runs(again), **_ask(reasons), "instead_of": proposal.id}

    async def _carry_out(
        s: AsyncSession, state: CaseState, case: Case, proposal: Proposal, now: datetime
    ) -> dict[str, Any]:
        """Pay and record a decision, in the caller's transaction. Returns what was done, or {"ask": state update}
        when a person has to decide after all."""
        alone = state["decision"] == Decision.AUTO.value
        # The gate stopped this decision once already, and that is stored: a person decides, whatever the gate would
        # say today. The run that stored it died before it asked, or another run of the case is about to pay it too.
        stopped = alone and proposal.decision != Decision.AUTO.value
        _show_on_case(case, proposal)
        actions, txn_id = what_runs(proposal)["executable"], proposal.txn_id
        if not actions:
            # Nothing to carry out: a person takes the case. This release ends the approval of such a proposal one step
            # earlier. A thread that the release before left at this step can still come here: there two runs shared
            # one proposal row, and the thread of one could say "approved" about the escalation of the other.
            note = "its proposal carries nothing out; a person takes the case"
            await set_status(s, case, CaseStatus.ESCALATED, now, note=note)
            await tell_customer(s, case, holding_reply(case.reference), now)
            return {"actions": [], "outcome": "with_person"}
        money_names = {m.value for m in MONEY_ACTIONS}
        txn = await s.get(Transaction, txn_id, with_for_update=True) if txn_id else None
        if txn is not None:
            await deps.rail.live_status(s, txn)  # the network may have reversed it since the decision
        fresh = deps.policy.assess(await ledger.facts_for(s, txn), now) if txn is not None else None

        # Time-of-use check: amounts always come from the rule pack at the moment of payment.
        approved = {a["action"]: a["amount_paise"] for a in actions}
        now_owed = {r.action.value: r.amount_paise for r in fresh.recommended} if fresh else {}
        approved_money = {k: v for k, v in approved.items() if k in money_names}
        owed_money = {k: v for k, v in now_owed.items() if k in money_names}
        changed = approved_money != owed_money or (set(approved) - {"RAISE_BENEFICIARY_DISPUTE"}) != (
            set(now_owed) - {"RAISE_BENEFICIARY_DISPUTE"}
        )
        if changed:
            only_compensation_grew = (
                fresh is not None
                and approved_money.get("REVERSE_DEBIT") == owed_money.get("REVERSE_DEBIT")
                and set(approved) - {"PAY_COMPENSATION"} == set(now_owed) - {"PAY_COMPENSATION"}
                and owed_money.get("PAY_COMPENSATION", 0) >= approved_money.get("PAY_COMPENSATION", 0)
            )
            if only_compensation_grew:
                # Another day of delay passed since the decision: pay today's figure, as the rules require,
                # and tell the customer that figure.
                actions = [
                    {"action": r.action.value, "amount_paise": r.amount_paise, "reason": r.reason}
                    for r in fresh.recommended
                    if r.action.value in approved or r.action == ActionType.PAY_COMPENSATION
                ]
            else:
                # Anything else changed (the network returned money, the deadline passed, ...): ask again.
                redo = _to_run(fresh)
                reason = (
                    "the facts changed after the decision: approved "
                    + (", ".join(f"{k} {rupees(v)}" if v else k for k, v in approved.items()) or "nothing")
                    + "; now the rules say "
                    + (
                        ", ".join(
                            f"{r.action.value} {rupees(r.amount_paise)}" if r.amount_paise else r.action.value
                            for r in redo
                        )
                        or "a person should decide"
                    )
                )
                return {"ask": await _ask_again(s, case, proposal, txn, fresh, [reason], now)}

        if alone:
            reasons = (
                list(proposal.gate_reasons)
                if stopped
                else await _reasons_to_ask(s, state, proposal, actions, fresh, now)
            )
            if reasons:
                # Stored on the proposal, so that no later run of the case carries it out alone, also if this one is cut
                # off before it has asked.
                proposal.decision = case.decision = Decision.HUMAN.value
                proposal.gate_reasons = reasons
                if changed:
                    # The approver has to see what is owed today, not on the day of the decision.
                    return {"ask": await _ask_again(s, case, proposal, txn, fresh, reasons, now)}
                if not stopped:
                    stop = "; ".join(reasons)[:500]
                    await add_event(s, case.id, "execution_stopped", "system", now, text=stop)
                return {"ask": _ask(reasons)}
        if changed:
            await add_event(
                s,
                case.id,
                "compensation_updated",
                "system",
                now,
                text=f"Compensation updated to {rupees(owed_money.get('PAY_COMPENSATION', 0))} for the days since the decision.",
            )
        if fresh is not None and (changed or proposal.outgoing_reply is None):
            # None: decided by a release that still sent the model's wording.
            # What is sent, and what audits and the case page show.
            proposal.outgoing_reply = mask_text(_reply(fresh, txn, case.reference))

        moved = False
        for a in actions:
            action = ActionType(a["action"])
            if action == ActionType.RAISE_BENEFICIARY_DISPUTE:
                continue  # an external call: made after the money is committed (below)
            key = f"exec:{proposal.id}:{action.value}"
            journal_id = None
            if action == ActionType.REVERSE_DEBIT:
                journal, _ = await ledger.refund(s, txn, a["amount_paise"], key=key, case_id=case.id, at=now)
                journal_id, moved = journal.id, True
            elif action == ActionType.PAY_COMPENSATION:
                journal, _ = await ledger.pay_compensation(
                    s, txn, a["amount_paise"], key=key, case_id=case.id, at=now
                )
                journal_id, moved = journal.id, True
            if await s.scalar(select(Execution).where(Execution.idempotency_key == key)) is None:
                s.add(
                    Execution(
                        case_id=case.id,
                        proposal_id=proposal.id,
                        action=action.value,
                        amount_paise=a["amount_paise"],
                        txn_id=txn.id if txn else None,
                        journal_id=journal_id,
                        executed_at=now,
                        idempotency_key=key,
                    )
                )
        kinds = {a["action"] for a in actions}
        if kinds == {ActionType.WAIT_FOR_AUTO_REVERSAL.value}:
            status, outcome = CaseStatus.WAITING_ON_RAIL, "waiting_on_rail"
        else:
            status, outcome = CaseStatus.RESOLVED, ("paid" if moved else "closed")
        if txn is not None and status == CaseStatus.RESOLVED:
            await s.flush()
            after = deps.policy.assess(await ledger.facts_for(s, txn), now)
            if (
                after.refund_due_paise == 0
                and after.compensation_outstanding_paise == 0
                and after.status != "within_tat"
            ):
                txn.settled = True  # nothing is or can become owed: the sweeper can stop looking at it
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
            data={"decision": proposal.decision, "audit": alone and state.get("audit", False)},
        )
        await set_status(s, case, status, now)
        await tell_customer(s, case, proposal.outgoing_reply or holding_reply(case.reference), now)
        if alone and state.get("audit"):
            await strata.open_request(
                s,
                case_id=case.id,
                proposal_id=proposal.id,
                reasons=["random audit of an autonomous decision"],
                at=now,
                audit=True,
            )
        return {"actions": actions, "outcome": outcome}

    def after_execute(state: CaseState) -> str:
        return "request_approval" if state.get("outcome") == ASK else "finish"

    # ------------------------------------------------------------------------------------ finish
    async def finish(state: CaseState) -> dict[str, Any]:
        async with deps.sessions() as s:
            case = await s.get(Case, state["case_id"], with_for_update=True)
            if case.reply is None:
                # Settled by an earlier release, which told the customer in this step, and maybe in the model's words.
                paid = await s.execute(
                    select(Execution.action, Execution.amount_paise).where(Execution.case_id == case.id)
                )
                amounts = {action: paise for action, paise in paid.all()}
                text = paid_reply(
                    amounts.get("REVERSE_DEBIT", 0), amounts.get("PAY_COMPENSATION", 0), case.reference
                )
                if not any(amounts.values()) and case.status != CaseStatus.ESCALATED.value:
                    # Closed, or waiting for the network: nobody is looking at it. The reply that was approved is code's.
                    proposal = await s.get(Proposal, state["proposal_id"])
                    text = proposal.outgoing_reply or text
                await tell_customer(s, case, text, deps.now())
            await s.commit()
        await deps.publish(state["case_id"], {"kind": "reply", "text": case.reply})
        return {"customer_message": case.reply}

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
    g.add_conditional_edges("triage", after_triage, ["agent", "handoff", "request_approval"])
    g.add_conditional_edges("handoff", after_handoff, ["finish", "request_approval"])
    g.add_conditional_edges("agent", after_agent, ["tools", "review"])
    g.add_edge("tools", "agent")
    g.add_conditional_edges("review", after_review, ["agent", "execute", "request_approval"])
    g.add_edge("request_approval", "await_approval")
    g.add_conditional_edges("await_approval", after_approval, ["execute", "finish"])
    g.add_conditional_edges("execute", after_execute, ["request_approval", "finish"])
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


async def approval_payload(deps: Deps, approval_id: str) -> dict[str, Any]:
    """Everything an approver needs, shared by Slack and the web console."""
    async with deps.sessions() as s:
        approval = await s.get(Approval, approval_id)
        proposal = await s.get(Proposal, approval.proposal_id)
        case = await s.get(Case, approval.case_id)
        txn_id = proposal.txn_id or case.txn_id
        txn = await s.get(Transaction, txn_id) if txn_id else None
    return approval_view(approval, proposal, case, txn)


def approval_view(
    approval: Approval, proposal: Proposal, case: Case, txn: Transaction | None
) -> dict[str, Any]:
    """approval_payload from rows already loaded (the API loads a whole page of them in one query).

    `executes` is what an approval carries out (nothing, for an escalation: then a person takes the case whatever the
    answer). Every text says who wrote it. `reply` is what the customer gets if the proposal is approved (for an
    audit: the reply that was sent), written by code. Once the request is decided, `customer_got` is what the customer was told
    since (nothing yet: None), which after a rejection is another text. The agent's own wording (`model_draft`) and
    reasoning are model text, unverified, and never sent; `draft_findings` is what code found in that wording. Rows
    made before replies were kept apart from the agent's wording have no outgoing reply: their text is shown as the
    reply, labelled as the model's, since code cannot tell who wrote it."""
    by_agent = proposal.source == "llm"
    by_code = proposal.outgoing_reply is not None or not by_agent
    decided = approval.status not in strata.UNANSWERED
    return {
        "approval_id": approval.id,
        "case_id": case.id,
        "reference": case.reference,
        "route": case.route,
        # What the customer wrote (not a reply), unless code says that there was no complaint.
        "customer_message": mask_text(case.message or "(no message: opened by the sweeper)"),
        "customer_message_source": "customer" if case.message else "code",
        "transaction": txn_summary(txn) if txn else None,
        "proposal": {
            "actions": proposal.actions,
            "executes": executes(proposal),
            "reply": proposal.outgoing_reply
            if proposal.outgoing_reply is not None
            else proposal.customer_message,
            "reply_source": "code" if by_code else "model",
            "model_draft": (proposal.customer_message or None) if by_agent else None,
            "draft_findings": describe_findings((proposal.features or {}).get("draft_findings")),
            "rationale": proposal.rationale,
            "rationale_source": rationale_source(proposal),
            "findings": proposal.findings,
            "risk_score": proposal.risk_score,
            "stratum": proposal.stratum,
            "source": proposal.source,
        },
        "reasons": approval.reasons,
        "audit": approval.audit,
        "status": approval.status,
        "customer_got": case.reply if decided else None,
    }


def rationale_source(proposal: Proposal) -> str:
    """Who wrote a proposal's reasoning: the model, unless code submitted it (the rule pack's own fix, or an escalation
    in the place of a model that did not come to an end)."""
    by_model = proposal.source == "llm" and (proposal.features or {}).get("written_by") != "code"
    return "model" if by_model else "code"
