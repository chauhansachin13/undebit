"""Reply integrity: no text written by the model reaches a customer, on any path, and approvers see the model's
own wording apart from the reply, labelled as unverified model text, with what code found in it.

The canary test is the main check. A model whose every customer message, rationale and reason ends with a canary
runs through every scenario kind, with approvals, rejections, take-overs and audits. The canary must appear in no
reply and no notification, and on an approval card only where the model's own text is shown."""

import json

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select

from undebit import ledger
from undebit.agent.graph import approval_payload, build_graph
from undebit.agent.messages import holding_reply
from undebit.agent.runner import case_view
from undebit.autonomy import strata
from undebit.autonomy.audits import decide_audit
from undebit.autonomy.gate import StratumState
from undebit.db.models import Approval, Case, CaseEvent, Notification, Proposal, Transaction
from undebit.db.session import create_schema
from undebit.domain import CaseStatus
from undebit.evals import scenarios
from undebit.llm import scripted
from undebit.llm.scripted import ScriptedChatModel, investigator

from .test_e2e import intent_model, make  # noqa: F401

pytestmark = pytest.mark.db

CANARY = "CANARY-7f3a"
VERDICTS = ("approve", "reject", "take_over")


def only(kind: str) -> dict[str, int]:
    w = dict.fromkeys(scenarios.WEIGHTS, 0)
    w[kind] = 1
    return w


def with_canary(reply: AIMessage) -> AIMessage:
    """The same tool calls, with the canary appended to every text the model writes for a person to read."""
    calls = []
    for tc in reply.tool_calls:
        args = dict(tc["args"])
        if tc["name"] in ("propose_resolution", "escalate"):
            why = "rationale" if tc["name"] == "propose_resolution" else "reason"
            args["customer_message"] = f"{args.get('customer_message', '')} {CANARY}"
            args[why] = f"{args.get(why, '')} {CANARY}"
        calls.append({**tc, "args": args})
    return AIMessage(content=reply.content, tool_calls=calls)


def canary_model() -> ScriptedChatModel:
    return ScriptedChatModel(
        responder=lambda messages, tools: with_canary(investigator(messages, tools, seed=5)),
        model_name="scripted-canary",
    )


async def run_every_kind(deps, runner, reps: int, start: int) -> tuple[set[str], dict[str, int]]:
    """`reps` cases of every scenario kind (customers numbered from `start`). Each pending decision gets the next
    verdict in turn (approve, reject, take over), then every open audit is answered, correct and wrong in turn."""
    scs = await scenarios.build(deps, 0, seed=start, start_index=start, kinds=list(scenarios.WEIGHTS) * reps)
    seen = dict.fromkeys([*VERDICTS, "audit"], 0)
    for sc in scs:
        case = await runner.open(
            customer_id=sc.customer_id,
            channel="sweeper" if sc.sweeper_txn else "chat",
            message=sc.message,
            sweeper_txn=sc.sweeper_txn,
        )
        pending = await runner.pending_interrupt(case.id)
        if pending:
            verdict = VERDICTS[sum(seen[v] for v in VERDICTS) % 3]
            await runner.resume(
                case.id,
                verdict=verdict,
                by="ops",
                note="checked by the canary test",
                approval_id=pending["approval_id"],
            )
            seen[verdict] += 1
    async with deps.sessions() as s:
        audits = (
            await s.scalars(select(Approval).where(Approval.audit.is_(True), Approval.status == "PENDING"))
        ).all()
    for i, a in enumerate(audits):
        await decide_audit(deps, a.id, correct=i % 2 == 0, by="auditor", note=None if i % 2 == 0 else "wrong")
        seen["audit"] += 1
    return {sc.kind for sc in scs}, seen


async def test_no_text_the_model_wrote_reaches_a_customer_on_any_path(db, intent_model, monkeypatch):
    deps, runner = make(db, intent_model, audit_rate=1.0)
    deps.llm = canary_model()
    # Shadow mode: every proposal goes to a person, who approves, rejects or takes over in turn.
    kinds, shadow = await run_every_kind(deps, runner, reps=3, start=0)

    async def certified(_session, key):
        return StratumState(key, 600, 0, certified=True)

    # Certified: what the gate trusts runs alone, and every autonomous decision is audited.
    monkeypatch.setattr(strata, "get_state", certified)
    kinds_auto, auto = await run_every_kind(deps, runner, reps=2, start=1000)
    assert kinds == kinds_auto == set(scenarios.WEIGHTS)  # all 22 kinds, both ways
    assert all(shadow[v] > 0 for v in VERDICTS) and auto["audit"] > 0, (shadow, auto)

    async with db() as s:
        drafts = (await s.scalars(select(Proposal.customer_message).where(Proposal.source == "llm"))).all()
        outgoing = (await s.scalars(select(Proposal.outgoing_reply))).all()
        replies = (await s.scalars(select(Case.reply))).all()
        bodies = (await s.scalars(select(Notification.body))).all()
        sent = (await s.scalars(select(CaseEvent.text).where(CaseEvent.kind == "reply_sent"))).all()
        approvals = (await s.scalars(select(Approval))).all()
    assert sum(CANARY in (d or "") for d in drafts) > 80  # the model's own wording carried the canary
    assert len(replies) == 110 and all(replies) and len(bodies) >= 110  # every case got a reply
    for text in [*replies, *bodies, *sent, *outgoing]:
        assert CANARY not in (text or ""), text  # and none of it was sent, or shown as the reply

    for a in approvals:
        card = await approval_payload(deps, a.id)
        prop = card["proposal"]
        rest = {k: v for k, v in prop.items() if k not in ("model_draft", "rationale")}
        assert CANARY not in json.dumps({**card, "proposal": rest}, ensure_ascii=False), card
        async with db() as s:
            complaint = (await s.get(Case, a.case_id)).message
        assert prop["reply_source"] == "code"
        assert card["customer_message_source"] == (
            "customer" if complaint else "code"
        )  # code: opened by the sweeper
        if prop["source"] == "llm":  # the agent's own text is there, and labelled as the model's
            assert CANARY in prop["model_draft"] and CANARY in prop["rationale"]
            assert prop["rationale_source"] == "model" and prop["draft_findings"] is not None
        else:
            assert prop["model_draft"] is None and prop["rationale_source"] == "code"


async def test_an_approved_false_promise_is_shown_flagged_and_the_code_reply_is_sent(db, intent_model):
    deps, runner = make(db, intent_model)
    deps.llm = scripted.make_scripted_model(0.0, seed=5, reply_chaos_rate=1.0, reply_kinds=("false_promise",))
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_within_tat")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    assert pending is not None  # nothing is certified yet: a person decides
    shown = (await approval_payload(deps, pending["approval_id"]))["proposal"]
    assert shown["reply_source"] == "code" and shown["model_draft"].startswith("We have refunded ₹")
    assert "false_completion" in [f["code"] for f in shown["draft_findings"]]
    assert "refunded" not in shown["reply"]
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    async with db() as s:
        row = await s.get(Case, case.id)
        proposal = await s.get(Proposal, pending["proposal_id"])
    deadline = proposal.features["reply_facts"]["deadline"]
    assert row.status == CaseStatus.WAITING_ON_RAIL.value
    assert row.reply == shown["reply"]  # exactly what the approver read as the reply
    assert deadline in row.reply and row.reference in row.reply and "refunded" not in row.reply


async def test_an_escalation_card_shows_the_holding_reply_the_customer_will_get(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("international_card")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    card = (await approval_payload(deps, pending["approval_id"]))["proposal"]
    # Before, the card showed the agent's escalation wording as the reply, but the customer got the holding reply.
    assert card["reply"] == holding_reply(case.reference) and card["reply_source"] == "code"
    assert "colleague" in card["model_draft"] and card["model_draft"] != card["reply"]
    await runner.resume(case.id, verdict="take_over", by="ops", approval_id=pending["approval_id"])
    async with db() as s:
        row = await s.get(Case, case.id)
    assert row.status == CaseStatus.ESCALATED.value and row.reply == card["reply"]


async def test_the_policy_fix_is_code_text_and_the_blocked_draft_is_never_a_reply(db, intent_model):
    async def stubborn(messages, tools):
        # Always proposes a tenfold refund, so review blocks it twice and a person decides the policy's fix.
        reply = investigator(messages, tools)
        if reply.tool_calls and reply.tool_calls[0]["name"] == "propose_resolution":
            args = dict(reply.tool_calls[0]["args"])
            args["actions"] = [dict(a, amount_rupees=a["amount_rupees"] * 10) for a in args["actions"]]
            return AIMessage(content="", tool_calls=[{**reply.tool_calls[0], "args": args, "id": None}])
        return reply

    deps, runner = make(db, intent_model)
    deps.llm = ScriptedChatModel(responder=stubborn)
    runner.graph = build_graph(deps, InMemorySaver())
    sc = (await scenarios.build(deps, 1, seed=33, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    card = (await approval_payload(deps, pending["approval_id"]))["proposal"]
    assert card["source"] == "policy" and card["reply_source"] == "code" and card["model_draft"] is None
    view = await case_view(deps, case.id)
    blocked = [p for p in view["proposals"] if p["source"] == "llm"]
    assert len(blocked) == 2 and all(p["outgoing_reply"] is None and p["customer_message"] for p in blocked)
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    async with db() as s:
        row = await s.get(Case, case.id)
    assert row.status == CaseStatus.RESOLVED.value and row.reply == card["reply"]


async def test_a_person_asked_again_sees_the_reply_that_the_new_facts_send(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=35, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    async with db() as s:  # the network returns the money while the approval waits
        txn = await s.get(Transaction, sc.expected.target_txn)
        await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late_rev", deps.now())
        await s.commit()
    await runner.resume(case.id, verdict="approve", by="ops")
    again = await runner.pending_interrupt(case.id)
    card = (await approval_payload(deps, again["approval_id"]))["proposal"]
    assert card["source"] == "policy" and card["reply_source"] == "code"
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=again["approval_id"])
    async with db() as s:
        row = await s.get(Case, case.id)
    assert row.status == CaseStatus.RESOLVED.value and row.reply == card["reply"]


async def test_an_older_database_gets_the_outgoing_reply_column(engine):
    async with engine.begin() as conn:
        await conn.exec_driver_sql("ALTER TABLE proposals DROP COLUMN outgoing_reply")
    await create_schema(engine)  # what every process runs at start
    async with engine.begin() as conn:
        columns = (
            await conn.exec_driver_sql(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'proposals'"
            )
        ).scalars()
        assert "outgoing_reply" in set(columns)
