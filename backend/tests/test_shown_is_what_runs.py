"""What a person is shown is what runs, also when two runs of one case are alive at once and do not agree.

Every run stores what it found as a proposal of its own. A request to a person belongs to one stored proposal, and
whatever is carried out is read from that row, not from the state of the run that happens to carry it out. While a person
is asked, or their answer waits to be carried out, every run of the case goes to that request, whatever step it had
reached. And what is left to do after a payment (the dispute with the network) is read from the database as well. Each
test here is a situation in which one of these went wrong before."""

import asyncio
import contextlib
from datetime import timedelta
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import delete, func, select, update

from undebit import ledger
from undebit.agent.graph import approval_payload, build_graph, executes, settle_up
from undebit.agent.messages import holding_reply
from undebit.agent.runner import CaseRunner
from undebit.db.models import Approval, Case, CaseEvent, Execution, Notification, Proposal, Transaction
from undebit.domain import Route
from undebit.evals import scenarios
from undebit.llm.scripted import ScriptedChatModel, call_tool
from undebit.worker.sweeper import cut_off_cases, missing_disputes, recover_cases, sweep_once

from .test_e2e import make
from .test_long_and_broken_runs import SlowModel
from .test_two_runs import Store, approved, one_more_step_and_then_death, sleep_after, the_case, two_banks
from .test_upgrade_review import certify_on_sight, only, rows

pytestmark = pytest.mark.db

REFUND = ["PAY_COMPENSATION", "RAISE_BENEFICIARY_DISPUTE", "REVERSE_DEBIT"]


def asks_for_a_person() -> ScriptedChatModel:
    """A model that cannot tell what the complaint is about."""
    unsure = call_tool("escalate", reason="I cannot tell which payment is meant")
    return ScriptedChatModel(responder=lambda _messages, _tools: unsure)


async def both_at_work(first, slow, second, other, sc) -> tuple[asyncio.Task, asyncio.Task]:
    """The first run is taken for dead (its process stood still for an hour) while it waits for its model. From then on
    both runs work on the case, and each of them waits for its model."""
    first.llm, second.llm = SlowModel(first.llm), SlowModel(second.llm)
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(first.llm.asked.wait(), 10)
    first.clock.advance(hours=1)
    sweep = asyncio.create_task(sweep_once(second, other))
    await asyncio.wait_for(second.llm.asked.wait(), 10)
    return run, sweep


async def done(db) -> list[str]:
    return sorted(x.action for x in await rows(db, Execution))


async def told(db) -> list[str]:
    return [n.body for n in await rows(db, Notification)]


async def disputes(db, sc) -> list[dict]:
    """The disputes that the network has for the payment."""
    async with db() as s:
        return ((await s.get(Transaction, sc.expected.target_txn)).meta or {}).get("disputes", [])


class Pause:
    """Stands one process still right after the next checkpoint that it stores, once `armed`."""

    def __init__(self) -> None:
        self.armed, self.asleep, self.awake = False, asyncio.Event(), asyncio.Event()

    async def tick(self) -> None:
        pass

    async def checkpoint_stored(self) -> None:
        if self.armed and not self.asleep.is_set():
            self.asleep.set()
            await self.awake.wait()


async def two_stores(db, pause: Pause, second_settings=None, **settings):
    """As two_banks, but the first process has a connection of its own to the checkpoint store, which `pause` stops."""
    first, _, second, _, sc = await two_banks(db, second_settings, **settings)
    shared = InMemorySaver()
    slow = CaseRunner(first, build_graph(first, Store(shared, pause)))
    return first, slow, second, CaseRunner(second, build_graph(second, shared)), sc


def stands_still_before_its_first_step(runner: CaseRunner) -> tuple[asyncio.Event, asyncio.Event]:
    """The process has marked its run, and then nothing: its graph has not started."""
    asleep, awake, invoke = asyncio.Event(), asyncio.Event(), runner.graph.ainvoke

    async def ainvoke(*args, **kwargs):
        asleep.set()
        await awake.wait()
        return await invoke(*args, **kwargs)

    runner.graph.ainvoke = ainvoke
    return asleep, awake


async def only_claimed(db, deps, verdict: str = "approve") -> None:
    """A person has answered, and the process that took the click died right after it stored that."""
    claim = {"status": "CLAIMED", "verdict": verdict, "decided_by": "ops", "decided_at": deps.now()}
    async with db() as s:
        await s.execute(update(Approval).values(**claim))
        await s.commit()


async def approved_and_dead_before_the_payment(db, deps, runner: CaseRunner) -> None:
    """A person approves the open request, and the process that handles the click dies when it is about to pay."""
    paying, live_status = asyncio.Event(), deps.rail.live_status

    async def hangs(*_args):
        paying.set()
        await asyncio.Event().wait()

    deps.rail.live_status = hangs
    (request,) = await rows(db, Approval, Approval.status == "PENDING")
    click = asyncio.create_task(
        runner.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    )
    await asyncio.wait_for(paying.wait(), 10)
    click.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await click
    deps.rail.live_status = live_status


def dies_after_it_stored(deps, kind: str) -> asyncio.Event:
    """The process is gone right after the commit that stores an event of this kind, before that step's checkpoint."""
    dead, sessions = asyncio.Event(), deps.sessions
    there = select(func.count()).select_from(CaseEvent).where(CaseEvent.kind == kind)

    @contextlib.asynccontextmanager
    async def and_then_nothing():
        async with sessions() as s:
            commit = s.commit

            async def last_commit():
                await commit()
                if await s.scalar(there):
                    dead.set()
                    await asyncio.Event().wait()

            s.commit = last_commit
            yield s

    deps.sessions = and_then_nothing
    return dead


# ------------------------------------------------------------------------- two live runs that do not agree


@pytest.mark.parametrize(
    "unsure", [1, 0], ids=["the run that asks is unsure", "the run that sleeps is unsure"]
)
async def test_what_a_person_approves_is_what_they_were_shown(db, unsure):
    """Both runs are alive, and their models do not agree: one finds the refund, the other cannot tell and asks for a
    person. The first run has stored what it found and sleeps. The second one stores something else and asks a person
    about it. Then the first run wakes up. The approver's card shows the second run's proposal, and that is what
    their approval does: it used to carry out what the first run had found."""
    first, slow, second, other, sc = await two_banks(db)
    (first, second)[unsure].llm = asks_for_a_person()
    run, sweep = await both_at_work(first, slow, second, other, sc)
    asleep, awake = sleep_after(first, "proposal")
    first.llm.go.set()
    await asyncio.wait_for(asleep.wait(), 10)
    second.llm.go.set()
    await asyncio.wait_for(sweep, 10)
    awake.set()
    await asyncio.wait_for(run, 10)
    (request,) = await rows(db, Approval)
    card = (await approval_payload(second, request.id))["proposal"]
    assert request.status == "PENDING" and await done(db) == []

    await other.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    case = await the_case(db)
    assert await done(db) == sorted(a["action"] for a in card["executes"])
    assert await told(db) == [card["reply"]] and case.run_started_at is None
    if unsure:  # the card said that a person takes the case
        assert (
            card["actions"] == [{"action": "ESCALATE_TO_HUMAN", "amount_paise": 0}] and not card["executes"]
        )
        assert case.status == "ESCALATED" and card["reply"] == holding_reply(case.reference)
    else:
        assert case.status == "RESOLVED" and await done(db) == REFUND and "refunded ₹3,830" in case.reply


async def test_the_case_shows_the_proposal_that_a_person_is_asked_about(db):
    """Both runs have stored what they found, the unsure one last. The run that found the refund is the one that asks.
    The case list then shows the kind of case and the payment of the proposal on the card, not of the one stored last."""
    first, slow, second, other, sc = await two_banks(db)
    second.llm = asks_for_a_person()
    run, sweep = await both_at_work(first, slow, second, other, sc)
    (asleep, awake), (asleep_too, awake_too) = sleep_after(first, "proposal"), sleep_after(second, "proposal")
    first.llm.go.set()
    await asyncio.wait_for(asleep.wait(), 10)
    second.llm.go.set()
    await asyncio.wait_for(asleep_too.wait(), 10)
    assert (await the_case(db)).stratum is None  # the unsure run wrote last
    awake.set()
    await asyncio.wait_for(run, 10)
    awake_too.set()
    await asyncio.wait_for(sweep, 10)
    case = await the_case(db)
    (request,) = await rows(db, Approval)
    card = (await approval_payload(second, request.id))["proposal"]
    assert sorted(a["action"] for a in card["executes"]) == REFUND
    assert (case.stratum, case.decision, case.txn_id) == (card["stratum"], "HUMAN", sc.expected.target_txn)
    assert case.stratum is not None and case.status == "AWAITING_APPROVAL"


@pytest.mark.parametrize("thread_says", ["a person takes the case", "there is more to pay"])
async def test_an_answer_carries_out_the_stored_proposal_whatever_the_thread_says(db, thread_says):
    """The state of a case's thread is written by whichever run was there last. If it says something else than the
    stored proposal that the approver is shown, the stored proposal is what their answer carries out."""
    bank, runner = make(db, None)
    sc = (await scenarios.build(bank, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    (request,) = await rows(db, Approval)
    card = (await approval_payload(bank, request.id))["proposal"]
    more = [{"action": "REVERSE_DEBIT", "amount_paise": 38_300_00, "reason": ""}]
    wrong = {"escalate_only": thread_says == "a person takes the case", "executable": more}
    await runner.graph.aupdate_state(runner.config(case), wrong, as_node="request_approval")
    await runner.graph.ainvoke(
        None, runner.config(case), durability="sync"
    )  # the thread waits again, with that state
    assert (await runner.pending_interrupt(case.id))["approval_id"] == request.id

    await runner.resume(case.id, verdict="approve", by="ops", approval_id=request.id)
    paid = {x.action: x.amount_paise for x in await rows(db, Execution)}
    assert paid == {a["action"]: a["amount_paise"] for a in card["executes"]} and sorted(paid) == REFUND
    assert (await the_case(db)).status == "RESOLVED"


def test_what_an_approval_carries_out_is_read_from_the_stored_proposal():
    refund = [
        {"action": "REVERSE_DEBIT", "amount_paise": 1500_00},
        {"action": "RAISE_BENEFICIARY_DISPUTE", "amount_paise": 0},
    ]
    to_a_person = [{"action": "ESCALATE_TO_HUMAN", "amount_paise": 0}]
    assert executes(Proposal(actions=refund, guardrail_ok=True)) == refund
    assert executes(Proposal(actions=to_a_person, guardrail_ok=True)) == []
    # A request of an earlier release can belong to a proposal that the guardrails refused: approving it pays nothing.
    assert executes(Proposal(actions=refund, guardrail_ok=False)) == []


async def test_a_run_that_pays_alone_pays_what_it_found_itself(db, monkeypatch):
    """The first run may pay alone and has stored its refund. The second run then stores that it cannot tell. The first
    one pays what it found and tells the customer so (it used to send the second run's holding reply with the money),
    and the proposal that is audited is the one that was paid."""
    first, slow, second, other, sc = await two_banks(db, audit_rate=1.0)
    certify_on_sight(monkeypatch, first)
    second.llm = asks_for_a_person()
    run, sweep = await both_at_work(first, slow, second, other, sc)
    (asleep, awake), (asleep_too, awake_too) = sleep_after(first, "proposal"), sleep_after(second, "proposal")
    first.llm.go.set()
    await asyncio.wait_for(asleep.wait(), 10)
    second.llm.go.set()
    await asyncio.wait_for(asleep_too.wait(), 10)
    awake.set()
    await asyncio.wait_for(run, 10)
    awake_too.set()
    await asyncio.wait_for(sweep, 10)

    case = await the_case(db)
    (audit,) = await rows(db, Approval)
    (paid,) = await rows(db, Proposal, Proposal.id == audit.proposal_id)
    assert (case.status, case.decision, case.run_started_at) == ("RESOLVED", "AUTO", None)
    assert audit.audit and {x.proposal_id for x in await rows(db, Execution)} == {paid.id}
    assert (
        await done(db) == REFUND
        and await told(db) == [paid.outgoing_reply]
        and "refunded ₹3,830" in case.reply
    )


async def test_a_run_that_wakes_up_after_another_proposal_was_paid_raises_no_dispute(db):
    """A person approved a refund with a dispute, and the process that was to pay it stood still. The network returned
    the money late, so the process that took over asked again, and only the compensation was approved and paid. Then the
    first process wakes up, with the refund and the dispute still in its state. It used to raise that dispute."""
    pause = Pause()
    first, slow, second, other, sc = await two_stores(db, pause)
    await slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    (request,) = await rows(db, Approval)
    pause.armed = True
    run = asyncio.create_task(
        slow.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    )
    await asyncio.wait_for(pause.asleep.wait(), 10)
    assert [r.status for r in await rows(db, Approval)] == ["APPROVED"] and await done(db) == []
    async with db() as s:
        txn = await s.get(Transaction, sc.expected.target_txn)
        await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late", second.now())
        await s.commit()
    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1
    (again,) = await rows(db, Approval, Approval.status == "PENDING")
    card = (await approval_payload(second, again.id))["proposal"]
    assert [a["action"] for a in card["executes"]] == ["PAY_COMPENSATION"]
    await other.resume(again.case_id, verdict="approve", by="ops", approval_id=again.id)
    assert await done(db) == ["PAY_COMPENSATION"]

    pause.awake.set()
    await asyncio.wait_for(run, 10)
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None) and await done(db) == ["PAY_COMPENSATION"]
    assert await told(db) == [card["reply"]] and await disputes(db, sc) == []


@pytest.mark.parametrize("hours", [0, 26], ids=["at once", "a day later, with more compensation owed"])
async def test_a_decision_that_the_gate_stopped_is_not_carried_out_alone_after_a_restart(
    db, monkeypatch, hours
):
    """The agent decided alone. When it came to pay, the kill switch was on: it stored that a person decides, and its
    process died before the checkpoint of that step. The switch is off again when the case is recovered. The stored
    proposal says that a person decides, so a person is asked. It used to be paid without one, and shown as a person's
    decision. A day later the compensation has grown, and the person is asked about that day's amounts."""
    first, slow, second, other, sc = await two_banks(db)
    certify_on_sight(monkeypatch, first)
    asleep, awake = sleep_after(first, "proposal")
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(asleep.wait(), 10)
    first.clock.advance(hours=hours)
    first.settings.kill_switch = True  # somebody stops the agent, in this process
    dead = dies_after_it_stored(first, "execution_stopped")
    awake.set()
    await asyncio.wait_for(dead.wait(), 10)
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run

    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1
    case = await the_case(db)
    (request,) = await rows(db, Approval)
    assert (case.status, case.decision) == ("AWAITING_APPROVAL", "HUMAN") and await done(db) == []
    assert (request.status, request.audit) == ("PENDING", False)
    card = (await approval_payload(second, request.id))["proposal"]
    owed = {a["action"]: a["amount_paise"] for a in card["executes"]}
    assert owed["PAY_COMPENSATION"] == (500_00 if hours else 400_00)  # what is owed on the day of the request
    case = await approved(db, other)
    (executed,) = await rows(db, CaseEvent, CaseEvent.kind == "executed")
    assert case.decision == "HUMAN" and executed.data["decision"] == "HUMAN" and await done(db) == REFUND
    assert {x.action: x.amount_paise for x in await rows(db, Execution)} == owed


async def test_a_proposal_that_was_refused_twice_is_shown_as_the_hand_over_it_is(db):
    """The agent proposes a refund for a payment that the rules do not cover (a card payment abroad), twice. The
    guardrails refuse it, and the rule pack has no resolution of its own to offer. The request that a person gets used
    to show the refused refund under "approve and execute", although an approval paid nothing. It now shows what an
    approval does: nothing is carried out, a person takes the case, and the customer gets the holding reply."""
    bank, runner = make(db, None)
    sc = (await scenarios.build(bank, 1, seed=5, weights=only("international_card")))[0]
    refund = call_tool(
        "propose_resolution",
        txn_id=sc.expected.target_txn,
        actions=[{"action": "REVERSE_DEBIT", "amount_rupees": 1500}],
        customer_message="We have refunded ₹1,500.",
        rationale="The customer was debited.",
    )
    bank.llm = ScriptedChatModel(responder=lambda _messages, _tools: refund)
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    (request,) = await rows(db, Approval)
    card = (await approval_payload(bank, request.id))["proposal"]
    assert card["actions"] == [{"action": "ESCALATE_TO_HUMAN", "amount_paise": 0}] and card["executes"] == []
    assert (card["source"], card["reply_source"], card["model_draft"]) == ("policy", "code", None)
    assert card["reply"] == holding_reply(case.reference) and "no resolution" in card["rationale"]
    stored = {p.source: p for p in await rows(db, Proposal) if p.id == request.proposal_id or p.attempt == 2}
    assert (
        stored["llm"].guardrail_ok is False and stored["llm"].outgoing_reply is None
    )  # kept, as what was refused

    await runner.resume(case.id, verdict="approve", by="ops", approval_id=request.id)
    case = await the_case(db)
    assert case.status == "ESCALATED" and await done(db) == [] and await told(db) == [card["reply"]]


async def ends_in_order(db, second, other, *, asked: int) -> None:
    """Whatever is asked is answered with yes. The case must end paid and told once, after so many requests, each of them
    answered."""
    for _ in range(3):
        waiting = await rows(db, Approval, Approval.status == "PENDING")
        assert len(waiting) <= 1  # never two open requests for one case: only the newest can be answered
        if waiting and (await the_case(db)).run_started_at is None:  # else a dead process has left its marker
            # No sweep has to look at a case that waits for a person, nor does the next start.
            later = second.now() + timedelta(hours=1)
            assert await cut_off_cases(second, now=later) == await cut_off_cases(second) == {}
        for request in waiting:
            await other.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
        second.clock.advance(hours=1)
        await sweep_once(second, other)
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None) and await told(db) == [case.reply]
    assert [r.status for r in await rows(db, Approval)] == ["APPROVED"] * asked
    assert "PAY_COMPENSATION" in await done(db)
    assert await cut_off_cases(second, now=second.now()) == {}  # and no sweep comes back to it


async def stopped_beside_a_run_that_is_about_to_pay(db, monkeypatch):
    """A run has decided alone and stands still before it pays (`pause`). Another run comes to pay the same proposal, is
    stopped by the kill switch and asks a person about it."""
    pause = Pause()
    first, slow, second, other, sc = await two_stores(db, pause, {"kill_switch": True})
    certify_on_sight(monkeypatch, first)

    async def publish(_case_id, event):  # it stands still right after the checkpoint of `review`
        pause.armed = pause.armed or event["kind"] == "proposal"

    first.publish = publish
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(pause.asleep.wait(), 10)
    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1
    (request,) = await rows(db, Approval)
    (proposal,) = await rows(db, Proposal)
    assert request.status == "PENDING" and (proposal.id, proposal.decision) == (request.proposal_id, "HUMAN")
    return pause, first, run, second, other, sc


@pytest.mark.parametrize("answer", ["open", "only claimed", "applied"])
@pytest.mark.parametrize("then", ["a day passes", "the network returns the money"])
async def test_a_run_that_decided_alone_joins_the_request_about_its_own_proposal(
    db, monkeypatch, then, answer
):
    """What is owed changes, and the first run wakes up. It must go to the other run's request, whether it is open or
    answered already. It used to ask a second time, about the new amounts: only the newest request of a case can be
    answered, so the first one stayed open for good, and with it the counters of its kind of case."""
    pause, first, run, second, other, sc = await stopped_beside_a_run_that_is_about_to_pay(db, monkeypatch)
    if answer == "applied":
        await approved_and_dead_before_the_payment(db, second, other)
    elif answer == "only claimed":
        await only_claimed(db, second)
    if then == "a day passes":
        first.clock.advance(hours=24)
    else:
        async with db() as s:
            txn = await s.get(Transaction, sc.expected.target_txn)
            await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late", second.now())
            await s.commit()
    pause.awake.set()
    await asyncio.wait_for(run, 10)
    # A day more of compensation is paid on the same approval. When the money has come back, a person is asked again.
    await ends_in_order(db, second, other, asked=1 if then == "a day passes" else 2)


@pytest.mark.parametrize(("verdict", "status"), [("reject", "REJECTED"), ("take_over", "TAKEN_OVER")])
async def test_a_run_that_decided_alone_applies_a_refusal_that_was_only_claimed(
    db, monkeypatch, verdict, status
):
    """The answer to that request is no, and more is owed by the time the first run wakes up. It used to drop the answer:
    it asked again about the new amounts, and paid if the next answer was yes."""
    pause, first, run, second, *_ = await stopped_beside_a_run_that_is_about_to_pay(db, monkeypatch)
    await only_claimed(db, second, verdict)
    first.clock.advance(hours=24)
    pause.awake.set()
    await asyncio.wait_for(run, 10)
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("ESCALATED", None) and await done(db) == []
    assert [r.status for r in await rows(db, Approval)] == [status]
    assert await told(db) == [holding_reply(case.reference)]
    first.clock.advance(hours=1)
    assert await cut_off_cases(second, now=second.now()) == {}


async def test_a_run_that_asks_again_waits_for_an_open_request_about_the_first_proposal(db, monkeypatch):
    """The kill switch stops a decision at the payment. That run stores the stop and stands still before it asks. A day
    later the sweeper of another process goes on: more is owed by now, so it stores the new amounts, and stands still
    too. The first run wakes up and asks about its proposal. The other run must not ask about the new amounts while that
    request is open. The answer to it is enough: a day more of compensation is paid on the same approval."""
    first, slow, second, other, sc = await two_banks(db)
    certify_on_sight(monkeypatch, first)

    def stands_still_after(deps, count: int) -> tuple[asyncio.Event, asyncio.Event]:
        """The process stops right after the commit that stores this many `execution_stopped` events."""
        asleep, awake, sessions = asyncio.Event(), asyncio.Event(), deps.sessions
        there = select(func.count()).select_from(CaseEvent).where(CaseEvent.kind == "execution_stopped")

        @contextlib.asynccontextmanager
        async def slow_sessions():
            async with sessions() as s:
                commit = s.commit

                async def and_wait():
                    await commit()
                    async with sessions() as look:
                        stored = await look.scalar(there)
                    if stored >= count and not asleep.is_set():
                        asleep.set()
                        await awake.wait()

                s.commit = and_wait
                yield s

        deps.sessions = slow_sessions
        return asleep, awake

    async def publish(_case_id, event):
        if event["kind"] == "proposal":
            first.settings.kill_switch = True  # between the decision and the payment somebody stops the agent

    first.publish = publish
    asleep, awake = stands_still_after(first, 1)
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(asleep.wait(), 10)
    first.clock.advance(hours=24)
    asleep_too, awake_too = stands_still_after(second, 2)
    sweep = asyncio.create_task(sweep_once(second, other))
    await asyncio.wait_for(asleep_too.wait(), 10)
    awake.set()
    await asyncio.wait_for(run, 10)
    (request,) = await rows(db, Approval)
    awake_too.set()
    await asyncio.wait_for(sweep, 10)
    assert [r.id for r in await rows(db, Approval, Approval.status == "PENDING")] == [request.id]
    await ends_in_order(db, second, other, asked=1)


async def test_a_thread_of_an_earlier_release_cannot_settle_a_case_with_nothing(db):
    """In the release before, two runs shared one proposal row. Its thread could say "approved, pay the refund" while the
    stored row was the other run's escalation. If that process died before it paid, this release goes on from the
    thread and reads what to carry out from the row: nothing. The case then goes to a person. It must not count as
    resolved with nothing done, where nobody looks at it."""
    bank, runner = make(db, None)
    bank.llm = asks_for_a_person()
    sc = (await scenarios.build(bank, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    refund = [{"action": "REVERSE_DEBIT", "amount_paise": 3830_00, "reason": ""}]
    old_thread = {"outcome": "approved", "decision": "HUMAN", "escalate_only": False, "executable": refund}
    async with db() as s:  # the old process had applied the approval
        await s.execute(update(Approval).values(status="APPROVED", verdict="approve", decided_by="ops"))
        await s.commit()
    await runner.graph.aupdate_state(runner.config(case), old_thread, as_node="await_approval")
    await runner.graph.ainvoke(None, runner.config(case), durability="sync")
    case = await the_case(db)
    assert case.status == "ESCALATED" and await done(db) == []
    assert await told(db) == [holding_reply(case.reference)]


@pytest.mark.parametrize("answer", ["open", "only claimed"])
async def test_a_request_of_an_earlier_release_is_not_left_behind(db, answer):
    """The same shared row, but here the thread says "decided alone, pay the refund", and a person is asked about the
    escalation in the row. This release goes on from that thread. It used to hand the case to a person there and then,
    beside the request, which nobody could answer after that."""
    bank, runner = make(db, None)
    bank.llm = asks_for_a_person()
    sc = (await scenarios.build(bank, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    refund = [{"action": "REVERSE_DEBIT", "amount_paise": 3830_00, "reason": ""}]
    old_thread = {"decision": "AUTO", "escalate_only": False, "executable": refund}
    await runner.graph.aupdate_state(runner.config(case), old_thread, as_node="review")
    async with db() as s:  # the process that asked died before it cleared its marker
        await s.execute(update(Case).values(run_started_at=bank.now()))
        await s.commit()
    (request,) = await rows(db, Approval)
    if answer == "only claimed":
        await only_claimed(db, bank)
    bank.clock.advance(hours=1)
    await recover_cases(runner, await cut_off_cases(bank, now=bank.now()))
    if answer == "open":
        assert (await the_case(db)).status == "AWAITING_APPROVAL"
        await runner.resume(case.id, verdict="approve", by="ops", approval_id=request.id)
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("ESCALATED", None) and await done(db) == []
    assert [r.status for r in await rows(db, Approval)] == ["APPROVED"]
    assert await told(db) == [holding_reply(case.reference)]
    bank.clock.advance(hours=1)
    assert await cut_off_cases(bank, now=bank.now()) == {}


# ------------------------------------------------------------------------- an answer that still has to be carried out


@pytest.mark.parametrize("then", ["goes on", "dies after one more checkpoint"])
@pytest.mark.parametrize("answer", ["applied", "only claimed"])
@pytest.mark.parametrize(
    "stood_still", ["before its first step", "in triage, sure of fraud", "after it decided alone"]
)
async def test_an_approved_payment_is_made_wherever_an_overtaken_run_left_the_thread(
    db, monkeypatch, stood_still, answer, then
):
    """A run stands still, another process takes the case over and asks a person, and the answer is approve. The
    process that handles the click dies: before it has applied the decision, or before it has paid. Then the first run
    wakes up at a step that the case has long left behind, and writes to the case's thread. Whoever goes on from there
    (that run itself or, if it dies too, the sweeper) is at such a step. These steps used to stop there, and the
    approved payment was never made."""
    pause, alone = Pause(), stood_still == "after it decided alone"
    first, slow, second, other, sc = await two_stores(db, pause, {"kill_switch": True} if alone else None)
    if alone:
        certify_on_sight(monkeypatch, first)
        asleep, awake = sleep_after(first, "proposal")
    elif stood_still == "in triage, sure of fraud":  # its next step hands the case to the fraud team
        fraud = SimpleNamespace(
            route=Route.FRAUD, confidence=0.9, top=[("fraud", 0.9)], fraud_probability=1.0
        )
        first.intent = SimpleNamespace(
            meta={}, fraud_threshold=lambda cap: cap, predict=lambda _message: fraud
        )
        asleep, awake = sleep_after(first, "triage")
    else:
        asleep, awake = stands_still_before_its_first_step(slow)
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(asleep.wait(), 10)
    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1
    if answer == "applied":
        await approved_and_dead_before_the_payment(db, second, other)
    else:
        await only_claimed(db, second)

    pause.armed = then != "goes on"
    awake.set()
    if pause.armed:
        await asyncio.wait_for(pause.asleep.wait(), 10)
        run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(run, 10)
    for _ in range(2):
        first.clock.advance(hours=1)
        await sweep_once(second, other)
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None) and await done(db) == REFUND
    assert [r.status for r in await rows(db, Approval)] == ["APPROVED"] and await told(db) == [case.reply]


class SleepsAtTheInterrupt(InMemorySaver):
    """One process's connection to the checkpoint store. It stands still while it stores that its run waits for a
    person."""

    def __init__(self, shared: InMemorySaver) -> None:
        super().__init__()
        self.storage, self.writes, self.blobs = shared.storage, shared.writes, shared.blobs
        self.asleep, self.awake = asyncio.Event(), asyncio.Event()

    async def aput_writes(self, config, writes, task_id, task_path=""):
        if any(channel == "__interrupt__" for channel, _ in writes):
            self.asleep.set()
            await self.awake.wait()
        await super().aput_writes(config, writes, task_id, task_path)


async def test_a_run_that_ends_does_not_clear_the_marker_of_the_run_that_took_its_place(db):
    """The sandbox's clock stands still until somebody moves it, so two runs can mark a case at the same time of day. The
    first run stands still while it stores that it waits for a person. The click is handled by another process, which
    dies when it is about to pay. The first run then ends as usual and clears its marker. That must not be the marker of
    the process that died: the sweeper finds the approved case by it."""
    first, _, second, _, sc = await two_banks(db)
    shared = InMemorySaver()
    store = SleepsAtTheInterrupt(shared)
    slow, other = (
        CaseRunner(first, build_graph(first, store)),
        CaseRunner(second, build_graph(second, shared)),
    )
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(store.asleep.wait(), 10)
    await approved_and_dead_before_the_payment(db, second, other)
    store.awake.set()
    await asyncio.wait_for(run, 10)
    assert (await the_case(db)).run_started_at is not None and await done(db) == []

    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None) and await done(db) == REFUND


async def test_a_case_that_is_being_paid_is_not_handed_to_a_person_at_the_same_moment(db):
    """After its fourth restart in a row the sandbox gives a case up, at the moment at which the approver's click is being
    paid. The hand-over waits for the payment and then finds the case settled. It used to read the case before the
    payment was stored: the customer got the refund, then the message that a colleague is looking at the case, and the
    paid case sat in the queue of a person."""
    first, slow, _, _, sc = await two_banks(db)
    await slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    alerts: list[str] = []

    async def notify(payload):
        alerts.append(payload["kind"])

    first.notify_approval = notify
    paying, go, live_status = asyncio.Event(), asyncio.Event(), first.rail.live_status

    async def slowly(s, txn):
        paying.set()
        await go.wait()
        return await live_status(s, txn)

    first.rail.live_status = slowly
    (request,) = await rows(db, Approval)
    click = asyncio.create_task(
        slow.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    )
    await asyncio.wait_for(paying.wait(), 10)
    given_up = asyncio.create_task(slow.give_up(request.case_id, "its run was cut off by 3 restarts"))
    await asyncio.sleep(0.2)
    assert not given_up.done()  # it waits for the payment
    go.set()
    await asyncio.wait_for(asyncio.gather(click, given_up), 10)
    case = await the_case(db)
    assert case.status == "RESOLVED" and "refunded ₹3,830" in case.reply
    assert await told(db) == [case.reply] and alerts == []


# ------------------------------------------------------------------------- what is left to do after a payment


async def test_the_dispute_is_raised_although_the_payer_died_and_the_thread_is_elsewhere(db):
    """The process that pays dies right after the payment is stored, before it has raised the dispute with the network. A
    run that was overtaken earlier writes to the case's thread after that, so the thread no longer leads to the step that
    paid. The sweeper reads what is left to do from the database. The dispute used to be forgotten."""
    first, slow, second, other, sc = await two_banks(db)
    first.llm = SlowModel(first.llm)
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(first.llm.asked.wait(), 10)
    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1

    raising, raise_dispute = asyncio.Event(), second.rail.raise_dispute

    async def hangs(*_args):
        raising.set()
        await asyncio.Event().wait()

    second.rail.raise_dispute = hangs
    (request,) = await rows(db, Approval)
    click = asyncio.create_task(
        other.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    )
    await asyncio.wait_for(raising.wait(), 10)
    click.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await click
    second.rail.raise_dispute = raise_dispute
    assert await done(db) == ["PAY_COMPENSATION", "REVERSE_DEBIT"] and await disputes(db, sc) == []

    await one_more_step_and_then_death(first, run)
    first.clock.advance(hours=1)
    asked: list[str] = []

    class NobodyAsks:
        def bind_tools(self, _tools):
            asked.append("the model")
            return self

    second.llm = NobodyAsks()  # the thread now leads to a step of the overtaken run, but the case is over
    assert (await sweep_once(second, other))["recovered"] == 1
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None) and await done(db) == REFUND
    assert len(await disputes(db, sc)) == 1 and len(await told(db)) == 1 and asked == []


@pytest.mark.parametrize("ends", ["finds the case settled", "dies, and the case is given up"])
async def test_the_dispute_is_raised_although_the_run_that_paid_had_been_overtaken(db, monkeypatch, ends):
    """A run that was taken for dead wakes up, pays on its own, and dies before it has raised the dispute. The case's
    marker belongs to the run that took over, which is still at work. When that run ends because it finds the case
    settled, or dies too and the case is given up after its restarts, the marker must not just be cleared: the sweeper
    finds a case only by its marker, and the dispute was forgotten for good. Whoever clears the marker of a paid case
    does what is left to do first."""
    first, slow, second, other, sc = await two_banks(db)
    certify_on_sight(monkeypatch, first)
    run, sweep = await both_at_work(first, slow, second, other, sc)
    raising = asyncio.Event()

    async def hangs(*_args):
        raising.set()
        await asyncio.Event().wait()

    first.rail.raise_dispute = hangs
    first.llm.go.set()
    await asyncio.wait_for(raising.wait(), 10)
    run.cancel()  # the process that paid is gone
    with contextlib.suppress(asyncio.CancelledError):
        await run
    assert await done(db) == ["PAY_COMPENSATION", "REVERSE_DEBIT"] and await disputes(db, sc) == []

    if ends == "finds the case settled":
        second.llm.go.set()
        await asyncio.wait_for(sweep, 10)
    else:
        sweep.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sweep
        await other.give_up((await the_case(db)).id, "its run was cut off by 3 restarts")
    for _ in range(2):
        first.clock.advance(hours=1)
        await sweep_once(second, other)
    case = await the_case(db)
    assert (case.status, case.decision, case.run_started_at) == ("RESOLVED", "AUTO", None)
    assert await done(db) == REFUND and len(await disputes(db, sc)) == 1 and len(await told(db)) == 1


async def wakes_up_and_dies(db, first, slow, second, other, sc, at: str) -> None:
    """Nobody marks the case any more: a run that was taken for dead wakes up at a request whose answer is stored and
    whose click died at once. It applies that answer, and dies when it calls the network after that (`at`: with what)."""
    first.llm = SlowModel(first.llm)
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(first.llm.asked.wait(), 10)
    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1
    await only_claimed(db, second)
    calling, call = asyncio.Event(), getattr(first.rail, at)

    async def hangs(*args):
        if not await rows(db, Approval, Approval.status == "APPROVED"):
            return await call(*args)
        calling.set()
        await asyncio.Event().wait()

    setattr(first.rail, at, hangs)
    first.llm.go.set()
    await asyncio.wait_for(calling.wait(), 10)
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run
    assert (await the_case(db)).run_started_at is None


async def paid_and_dead_before_the_dispute(db, first, slow, second, other, sc) -> None:
    await wakes_up_and_dies(db, first, slow, second, other, sc, at="raise_dispute")
    assert (await the_case(db)).status == "RESOLVED"
    assert await done(db) == ["PAY_COMPENSATION", "REVERSE_DEBIT"] and await disputes(db, sc) == []


async def test_an_applied_answer_is_carried_out_although_nobody_marks_the_case(db):
    """The run that applied the answer died before it paid. There is no marker, and no answer that still has to be
    applied. The sweeper used to look for these two only, and the approved payment was never made. That the case still
    waits for a person who has answered is enough to find it."""
    first, slow, second, other, sc = await two_banks(db)
    await wakes_up_and_dies(db, first, slow, second, other, sc, at="live_status")
    (request,) = await rows(db, Approval)
    assert ((await the_case(db)).status, request.status) == ("AWAITING_APPROVAL", "APPROVED")
    assert (await sweep_once(second, other))[
        "recovered"
    ] == 0  # a run that has just applied it is given time to pay
    first.clock.advance(minutes=10)
    assert (await sweep_once(second, other))["recovered"] == 1
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None) and await done(db) == REFUND
    assert len(await rows(db, Approval)) == 1 and await told(db) == [case.reply]
    first.clock.advance(hours=1)
    assert await cut_off_cases(second, now=second.now()) == {}


@pytest.mark.parametrize("money", ["is still out", "has come back"])
async def test_a_dispute_is_found_missing_without_any_marker(db, money):
    """The sweeper looks for payments whose proposal names a dispute that was not raised. It does not need a marker on
    the case, so it does not matter how the run that paid went away. If the network has returned the money by then,
    there is nothing to dispute."""
    first, slow, second, other, sc = await two_banks(db)
    await paid_and_dead_before_the_dispute(db, first, slow, second, other, sc)
    if money == "has come back":
        async with db() as s:
            txn = await s.get(Transaction, sc.expected.target_txn)
            await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late", second.now())
            await s.commit()
    await sweep_once(second, other)
    assert await disputes(db, sc) == []  # a run that has just paid is given time to do it itself
    for _ in range(3):
        first.clock.advance(hours=1)
        await sweep_once(second, other)
    assert len(await disputes(db, sc)) == (1 if money == "is still out" else 0)
    assert len(await told(db)) == 1 and (await the_case(db)).status == "RESOLVED"


async def test_a_dispute_that_the_network_refused_is_raised_later(db):
    """The refund stands, and the refusal is noted on the case. The sweeper tries again some hours later, not at every
    tick. The dispute used to be left at that for good."""
    first, slow, second, other, sc = await two_banks(db)
    tried: list[int] = []
    raise_dispute = second.rail.raise_dispute

    async def out_of_reach(*args):
        tried.append(len(tried))
        if len(tried) < 3:
            raise ConnectionError("the network is out of reach")
        return await raise_dispute(*args)

    first.rail.raise_dispute = second.rail.raise_dispute = out_of_reach
    await slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    (request,) = await rows(db, Approval)
    await slow.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    assert (await the_case(db)).status == "RESOLVED" and await disputes(db, sc) == []
    hours = []
    for hour in range(1, 16):
        first.clock.advance(hours=1)
        before = len(tried)
        await sweep_once(second, other)
        if len(tried) > before:
            hours.append(hour)
    assert hours == [6, 12] and len(await disputes(db, sc)) == 1  # and nothing after it was raised
    assert (
        len(await rows(db, CaseEvent, CaseEvent.kind == "dispute_failed")) == 2 and await done(db) == REFUND
    )


async def test_a_refund_without_a_dispute_is_not_looked_at_again(db):
    """A failed payment to a shop: the shop's bank did not confirm it, and there is nobody to dispute it with."""
    bank, runner = make(db, None)
    sc = (await scenarios.build(bank, 1, seed=31, weights=only("upi_p2m_breached")))[0]
    await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    (request,) = await rows(db, Approval)
    await runner.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    assert await done(db) == ["PAY_COMPENSATION", "REVERSE_DEBIT"]
    assert await missing_disputes(bank, bank.now() + timedelta(hours=1)) == []


async def test_a_case_that_cannot_be_settled_up_does_not_stop_the_sweep(db, monkeypatch):
    """A payment that is overdue still gets its case at the same tick, and the dispute is raised at the next one."""
    first, slow, second, other, sc = await two_banks(db)
    await paid_and_dead_before_the_dispute(db, first, slow, second, other, sc)
    await scenarios.build(first, 1, seed=32, start_index=1, weights=only("upi_p2p_breached"))
    first.clock.advance(hours=1)
    with monkeypatch.context() as broken:

        async def fails(deps, case_id):
            raise RuntimeError("a row that nobody can read")

        broken.setattr("undebit.worker.sweeper.settle_up", fails)
        stats = await sweep_once(second, other)
    assert stats["errors"] == 1 and stats["opened"] == 1 and await disputes(db, sc) == []
    await sweep_once(second, other)
    assert len(await disputes(db, sc)) == 1


@pytest.mark.parametrize("money", ["is still out", "has come back"])
async def test_two_processes_that_find_the_dispute_missing_raise_it_once(db, money):
    """And not at all if the network has returned the money by then: a dispute is there to get it back."""
    first, slow, second, _, sc = await two_banks(db)
    await slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    case = await approved(db, slow)
    async with db() as s:  # as if the process had died before it raised the dispute
        await s.execute(delete(Execution).where(Execution.action == "RAISE_BENEFICIARY_DISPUTE"))
        txn = await s.get(Transaction, sc.expected.target_txn)
        txn.meta = {k: v for k, v in txn.meta.items() if k != "disputes"}
        if money == "has come back":
            await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late", first.now())
        await s.commit()
    await asyncio.gather(settle_up(first, case.id), settle_up(second, case.id))
    if money == "has come back":
        assert await done(db) == ["PAY_COMPENSATION", "REVERSE_DEBIT"] and await disputes(db, sc) == []
    else:
        assert await done(db) == REFUND and len(await disputes(db, sc)) == 1
    assert await rows(db, CaseEvent, CaseEvent.kind == "dispute_failed") == []
