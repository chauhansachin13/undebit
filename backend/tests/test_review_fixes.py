"""Regression tests for defects found in an independent review. Each test names the failure it pins down."""

import asyncio
import json
from datetime import timedelta

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import func, select

from undebit import ledger
from undebit.agent.graph import build_graph
from undebit.agent.runner import CaseNotWaiting, CaseRunner
from undebit.agent.tools import run_read_tool
from undebit.autonomy import strata
from undebit.db.models import Approval, Case, Customer, Execution, Journal, Proposal, Stratum, Transaction
from undebit.evals import scenarios
from undebit.llm.scripted import ScriptedChatModel, investigator
from undebit.rails.sim import SimRail, SimScript
from undebit.worker.sweeper import sweep_once

from .test_e2e import NOW, intent_model, make  # noqa: F401

pytestmark = pytest.mark.db


def only(kind: str, n: int = 1) -> dict[str, int]:
    w = dict.fromkeys(scenarios.WEIGHTS, 0)
    w[kind] = 1
    return w


async def money_moved(db, case_id: str) -> int:
    async with db() as s:
        total = await s.scalar(
            select(func.coalesce(func.sum(Execution.amount_paise), 0)).where(
                Execution.case_id == case_id, Execution.action.in_(["REVERSE_DEBIT", "PAY_COMPENSATION"])
            )
        )
    return int(total)


async def test_a_failed_apply_is_retried_from_the_claimed_decision_and_never_replayed_as_another(
    db,
    intent_model,
    monkeypatch,
):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)

    calls = {"n": 0}
    real = strata.record_label

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database blip while labelling")
        return await real(*args, **kwargs)

    monkeypatch.setattr(strata, "record_label", flaky)
    await runner.resume(case.id, verdict="approve", by="ops.a")  # fails once, retried from the claim
    with pytest.raises(CaseNotWaiting):
        await runner.resume(case.id, verdict="reject", by="ops.b", note="too late, already decided")
    async with db() as s:
        row = await s.get(Case, case.id)
        approval = await s.scalar(select(Approval).where(Approval.case_id == case.id))
    assert row.status == "RESOLVED" and approval.status == "APPROVED" and approval.decided_by == "ops.a"
    paid = await money_moved(db, case.id)
    assert paid == sc.expected.actions["REVERSE_DEBIT"] + sc.expected.actions["PAY_COMPENSATION"]


async def test_concurrent_approve_and_reject_one_wins_and_money_follows_the_winner(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=32, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    # Two processes without a shared lock: give the second its own runner (its own in-process locks).
    other = CaseRunner(deps, runner.graph)
    results = await asyncio.gather(
        runner.resume(case.id, verdict="approve", by="ops.a"),
        other.resume(case.id, verdict="reject", by="ops.b", note="wrong payment, do not pay"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, CaseNotWaiting) for r in results) == 1
    async with db() as s:
        approval = await s.scalar(select(Approval).where(Approval.case_id == case.id))
    assert approval.status in ("APPROVED", "REJECTED")
    assert (await money_moved(db, case.id) > 0) == (approval.status == "APPROVED")


async def test_give_up_path_shows_and_executes_the_same_policy_fix(db, intent_model):
    async def stubborn(messages, tools):
        # Always proposes a tenfold refund, so review blocks it twice.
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
    async with db() as s:
        approval = await s.scalar(select(Approval).where(Approval.case_id == case.id))
        shown = await s.get(Proposal, approval.proposal_id)
        row = await s.get(Case, case.id)
    assert shown.source == "policy" and shown.stratum is None
    assert {a["action"]: a["amount_paise"] for a in shown.actions if a["amount_paise"]} == {
        k: v for k, v in sc.expected.actions.items() if v
    }
    assert row.txn_id == sc.expected.target_txn
    await runner.resume(case.id, verdict="approve", by="ops")
    async with db() as s:
        executed = {
            x.action: x.amount_paise
            for x in (await s.scalars(select(Execution).where(Execution.case_id == case.id))).all()
        }
        labels = await s.scalar(select(func.count()).select_from(Stratum))
    assert {k: v for k, v in executed.items() if v} == {k: v for k, v in sc.expected.actions.items() if v}
    assert labels == 0  # the policy's own fix earns the agent no credit


async def test_approval_after_midnight_pays_todays_compensation(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=34, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    deps.clock.advance(hours=24)  # the approver acts the next day
    await runner.resume(case.id, verdict="approve", by="ops")
    async with db() as s:
        row = await s.get(Case, case.id)
        executed = {
            x.action: x.amount_paise
            for x in (await s.scalars(select(Execution).where(Execution.case_id == case.id))).all()
        }
    assert row.status == "RESOLVED"
    assert executed["PAY_COMPENSATION"] == sc.expected.actions["PAY_COMPENSATION"] + 100_00


async def test_when_the_network_returns_the_money_before_execution_a_person_is_asked_again(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=35, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    async with db() as s:  # the network reverses the debit while the approval waits
        txn = await s.get(Transaction, sc.expected.target_txn)
        await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late_rev", deps.now())
        await s.commit()
    await runner.resume(case.id, verdict="approve", by="ops")
    async with db() as s:
        row = await s.get(Case, case.id)
        refunds = await s.scalar(
            select(func.count())
            .select_from(Journal)
            .where(Journal.kind == "REFUND", Journal.case_id == case.id)
        )
        pending = await s.scalar(
            select(Approval).where(Approval.case_id == case.id, Approval.status == "PENDING")
        )
        proposal = await s.get(Proposal, pending.proposal_id)
    assert refunds == 0  # nothing paid twice
    assert row.status == "AWAITING_APPROVAL" and proposal.source == "policy"
    assert {a["action"] for a in proposal.actions} == {
        "PAY_COMPENSATION"
    }  # only the late-reversal compensation is left


async def test_sweeper_does_not_reopen_a_payment_a_person_rejected(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=36, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    await runner.resume(
        case.id, verdict="reject", by="ops", note="suspicious, the fraud team will call the customer"
    )
    stats = await sweep_once(deps, runner)
    assert stats["opened"] == 0


async def test_sweeper_settles_old_payments_and_still_finds_a_new_breach(db, intent_model):
    deps, runner = make(db, intent_model)
    await scenarios.build(deps, 30, seed=37, weights=only("upi_p2p_reversed_on_time"))
    first = await sweep_once(deps, runner)
    assert first["settled"] >= 30 and first["opened"] == 0
    async with db() as s:
        unsettled = await s.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.settled.is_(False), Transaction.status == "REVERSED")
        )
    assert unsettled == 0  # history drops out of the scan
    await scenarios.build(deps, 1, seed=38, start_index=500, weights=only("upi_p2m_breached"))
    assert (await sweep_once(deps, runner))["opened"] == 1


async def test_sweeper_finds_a_nach_debit_after_the_mandate_was_revoked(db, intent_model):
    deps, runner = make(db, intent_model)
    async with db() as s:
        await ledger.ensure_system_accounts(s)
        s.add(Customer(id="cus_nach", name="Meera", created_at=NOW - timedelta(days=100)))
        await s.flush()
        await ledger.ensure_customer_account(s, "cus_nach", "Meera")
        await SimRail(deps.clock).create_txn(
            s,
            txn_id="txn_nach",
            customer_id="cus_nach",
            rail="NACH",
            flow="mandate_debit",
            amount_paise=12_000_00,
            counterparty="HomeLoan EMI",
            initiated_at=NOW - timedelta(days=4),
            script=SimScript("success"),
            mandate_revoked=True,
        )
        await s.commit()
    assert (await sweep_once(deps, runner))["opened"] == 1


async def test_absurd_amounts_come_back_as_tool_errors(db, intent_model):
    deps, _ = make(db, intent_model)
    for value in (1e16, float("inf"), -5):
        text, err = await run_read_tool(deps, "cus_x", "find_transactions", {"amount_rupees": value})
        assert err and "error" in json.loads(text)


async def test_unreadable_tool_calls_are_answered_and_the_case_continues(db, intent_model):
    seen = {"first": True}

    def responder(messages, tools):
        if seen["first"]:
            seen["first"] = False
            return AIMessage(
                content="",
                invalid_tool_calls=[
                    {
                        "name": "find_transactions",
                        "args": "{bad json",
                        "id": "call_bad",
                        "error": "JSONDecodeError",
                    }
                ],
            )
        return investigator(messages, tools)

    deps, runner = make(db, intent_model)
    deps.llm = ScriptedChatModel(responder=responder)
    runner.graph = build_graph(deps, InMemorySaver())
    sc = (await scenarios.build(deps, 1, seed=39, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    snap = await runner.graph.aget_state({"configurable": {"thread_id": case.id}})
    answered = [
        m for m in snap.values["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == "call_bad"
    ]
    assert answered and answered[0].status == "error"
    assert await runner.pending_interrupt(case.id)  # the investigation went on to a proposal


async def test_a_model_that_keeps_failing_hands_the_case_to_a_person(db, intent_model):
    def broken(messages, tools):
        raise TimeoutError("model provider timed out")

    deps, runner = make(db, intent_model)
    deps.llm = ScriptedChatModel(responder=broken)
    runner.graph = build_graph(deps, InMemorySaver())
    sc = (await scenarios.build(deps, 1, seed=40, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    async with db() as s:
        row = await s.get(Case, case.id)
    assert row.status == "ESCALATED" and row.reference in (row.reply or "")


async def test_reversal_stamped_at_the_debit_time_does_not_break_facts(db, t0):
    # Journal ids are random, so with equal timestamps the reversal can be read before the debit.
    async with db() as s:
        await ledger.ensure_system_accounts(s)
        s.add(Customer(id="cus_tie", name="Ravi", created_at=t0))
        await s.flush()
        await ledger.ensure_customer_account(s, "cus_tie", "Ravi")
        for i in range(20):
            txn = Transaction(
                id=f"txn_tie{i}",
                customer_id="cus_tie",
                rail="UPI",
                flow="p2p",
                amount_paise=500_00,
                counterparty="Asha",
                utr=f"6999999999{i:02d}",
                initiated_at=t0,
                status="FAILED_DEBITED",
                status_updated_at=t0,
            )
            s.add(txn)
            await s.flush()
            await ledger.record_customer_debit(s, txn, t0)
            await ledger.apply_rail_reversal(s, txn, 500_00, f"same_time_{i}", t0)
            facts = await ledger.facts_for(s, txn)
            assert facts.reversed_paise == 500_00 and facts.reversal_completed_at == t0


async def test_first_labels_of_a_new_stratum_do_not_race(db, t0):
    async def label(i: int):
        async with db() as s:
            s.add(
                Case(
                    id=f"case_r{i}",
                    reference=f"UDB-R{i}",
                    channel="chat",
                    status="OPEN",
                    flags=[],
                    created_at=t0,
                    updated_at=t0,
                )
            )
            s.add(Proposal(id=f"prop_r{i}", case_id=f"case_r{i}", source="llm", actions=[], created_at=t0))
            await s.flush()
            await strata.record_label(
                s,
                key="new|STRATUM|<=2k",
                correct=True,
                money_moved=False,
                source="human_review",
                case_id=f"case_r{i}",
                proposal_id=f"prop_r{i}",
                at=t0,
                eps=0.01,
                alpha=0.05,
            )
            await s.commit()

    await asyncio.gather(*(label(i) for i in range(6)))
    async with db() as s:
        row = await s.get(Stratum, "new|STRATUM|<=2k")
    assert row.n == 6
