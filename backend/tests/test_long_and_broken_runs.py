"""Runs that fail for good, take very long or go on days later, and two processes that work at the same time."""

import asyncio
from datetime import timedelta

import psycopg
import pytest
from sqlalchemy import select

from undebit import ledger
from undebit.agent import graph, runner
from undebit.agent.graph import build_graph
from undebit.agent.messages import holding_reply
from undebit.agent.runner import CaseNotWaiting, CaseRunner
from undebit.autonomy import strata
from undebit.autonomy.gate import StratumState
from undebit.bootstrap import DbSimClock, open_checkpoints, open_database
from undebit.cases import create_case
from undebit.config import Settings
from undebit.db import session as schema
from undebit.db.models import (
    Account,
    Approval,
    Case,
    CaseEvent,
    Execution,
    Notification,
    Proposal,
    Stratum,
    Transaction,
)
from undebit.db.session import create_schema, make_engine
from undebit.evals import scenarios
from undebit.worker.sweeper import cut_off_cases, recover_cases, sweep_once

from .conftest import ADMIN_URL
from .test_e2e import make
from .test_upgrade_review import Saver, certify_on_sight, cut_off, hang, only, rows

pytestmark = pytest.mark.db


async def bank(db, saver=None, **settings):
    """One process: its own connections, model and case locks, on the shared database and checkpoint store."""
    deps, _ = make(db, None, **settings)
    deps.agent_version = "v1"
    return deps, CaseRunner(deps, build_graph(deps, saver or Saver()))


async def told(db, case_id: str) -> list[str]:
    return [n.body for n in await rows(db, Notification, Notification.case_id == case_id)]


# ------------------------------------------------------------------------------------ what the customer is told


@pytest.mark.parametrize("alone", [True, False], ids=["autonomous", "approved"])
async def test_a_follow_up_is_announced_before_its_outcome(db, monkeypatch, alone):
    """A customer is told to wait, the money never comes, and the sweeper opens a follow-up case. An autonomous one pays
    at once: its outcome must be the last thing the customer hears, not "you will get an update when it is done"."""
    deps, runner_ = await bank(db)
    if alone:
        certify_on_sight(monkeypatch, deps)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_within_tat")))[0]
    first = await runner_.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    if not alone:
        await runner_.resume(first.id, verdict="approve", by="ops")
    async with db() as s:
        txn = await s.get(Transaction, sc.expected.target_txn)
        txn.meta = {
            **txn.meta,
            "sim": {**txn.meta["sim"], "reversal_after_h": None},
        }  # the money never comes back
        await s.commit()
    deps.clock.advance(hours=72)
    await sweep_once(deps, runner_)
    follow_up = (await rows(db, Case, Case.channel == "sweeper"))[0]
    if not alone:
        assert len(await told(db, first.id)) == 2  # told to wait, then of the follow-up
        await runner_.resume(follow_up.id, verdict="approve", by="ops")
    wait, opened, outcome = await told(db, first.id)
    assert "on its way back" in wait and f"follow-up case {follow_up.reference}" in opened
    assert outcome.startswith(f"Update on your case {first.reference}: ") and "We have refunded" in outcome
    case = (await rows(db, Case, Case.id == first.id))[0]
    assert (case.status, case.reply) == ("RESOLVED", outcome)  # and this is what the tracking page shows


async def test_a_run_that_breaks_for_good_after_paying_needs_nobody(db, monkeypatch):
    saver, alerts = Saver(), []
    deps, runner_ = await bank(db, saver, audit_rate=1.0)
    certify_on_sight(monkeypatch, deps)

    async def notify(payload):
        alerts.append(payload["kind"])
        saver.down = (
            saver.down or payload["kind"] == "audit"
        )  # paid and audited; from here on nothing is saved

    deps.notify_approval = notify
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner_.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    saver.down = False
    deps.clock.advance(hours=1)
    await sweep_once(deps, runner_)
    row = (await rows(db, Case))[0]
    assert row.status == "RESOLVED" and row.run_started_at is None
    assert len(await rows(db, CaseEvent, CaseEvent.kind == "run_failed")) == 3
    assert [r for r in await told(db, case.id) if "We have refunded" in r] == await told(db, case.id) != []
    assert len(await told(db, case.id)) == 1 and "case_alert" not in alerts


@pytest.mark.parametrize("kind", ["upi_p2p_breached", "upi_p2p_within_tat", "upi_success_mistaken"])
async def test_a_case_an_earlier_release_settled_is_told_how_it_ended(db, monkeypatch, kind):
    """That release told the customer in the last step, after the one that settled the case, and maybe in the model's
    words. A refund is told in amounts; a case without one gets the reply that code wrote for it."""
    deps, runner_ = await bank(db)
    certify_on_sight(monkeypatch, deps)
    tell, calls = graph.tell_customer, []

    async def only_in_the_last_step(s, case, text, at):
        calls.append(text)
        if len(calls) > 1:
            await tell(s, case, text, at)

    monkeypatch.setattr(graph, "tell_customer", only_in_the_last_step)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only(kind)))[0]
    case = await runner_.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    if kind == "upi_p2p_breached":
        expected = (
            f"We have refunded ₹3,830 and paid ₹400 compensation. Your reference number is {case.reference}."
        )
    else:
        expected = calls[0]  # what this release says when it settles such a case
        assert ("on its way back" if kind == "upi_p2p_within_tat" else "was successful") in expected
    assert await told(db, case.id) == [expected]


# ---------------------------------------------------------------------------- a decision nobody can carry out


@pytest.mark.parametrize(
    "how", ["applying it fails", "it can never be applied", "paying fails", "given up after restarts"]
)
async def test_a_case_handed_to_a_person_is_not_paid_by_a_later_sweep(db, monkeypatch, how):
    """A person approves, but carrying it out fails for good: the customer is told that a colleague takes over. Nothing
    may pay on its own after that. The answer itself still counts, or the counters of its kind would stop."""
    saver, alerts = Saver(), []
    deps, runner_ = await bank(db, saver)

    async def notify(payload):
        alerts.append(payload["kind"])

    deps.notify_approval = notify
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner_.open(customer_id=sc.customer_id, channel="chat", message=sc.message)

    async def broken(*_args, **_kwargs):
        raise ConnectionError("out of reach")

    if how == "given up after restarts":
        async with db() as s:  # decided, and then each restart died before applying it
            request = await s.scalar(select(Approval))
            request.status, request.verdict = "CLAIMED", "approve"
            request.decided_by, request.decided_at = "ops", deps.now()
            await s.commit()
        await runner_.give_up(case.id, "its run was cut off by 3 restarts")
    else:
        name = "tell_customer" if how == "paying fails" else "apply_verdict"
        with monkeypatch.context() as m:
            m.setattr(graph, name, broken)
            if how == "it can never be applied":
                m.setattr(runner, name, broken)
            await runner_.resume(case.id, verdict="approve", by="ops")

    # The hand-over closes the decision as well: nothing is left for a sweep to do.
    assert (await rows(db, Approval))[0].status == "APPROVED" and await cut_off_cases(deps) == {}
    for _ in range(3):
        deps.clock.advance(hours=1)
        await sweep_once(deps, runner_)
    assert await cut_off_cases(deps) == {}  # nor does the next start take it up
    row = (await rows(db, Case))[0]
    assert (row.status, await told(db, case.id)) == ("ESCALATED", [holding_reply(case.reference)])
    assert await rows(db, Execution) == [] and alerts.count("case_alert") == 1
    assert len(await rows(db, CaseEvent, CaseEvent.kind == "run_failed")) == (
        1 if how == "given up after restarts" else 3
    )
    request = (await rows(db, Approval))[0]
    assert (request.status, request.decided_by) == ("APPROVED", "ops")
    with pytest.raises(CaseNotWaiting):
        await runner_.resume(case.id, verdict="approve", by="ops")
    if how == "it can never be applied":  # it is counted with the next answer of its kind
        async with db() as s:
            await strata.advance(s, row.stratum, at=deps.now(), **strata.rules_of(deps.settings, "v1"))
            await s.commit()
    async with db() as s:
        kind = await s.get(Stratum, row.stratum)
    assert (kind.n, kind.k) == (1, 0)


async def test_an_approver_may_have_a_long_name(db):
    """The timeline says "human:" before the name, which must still fit."""
    deps, runner_ = await bank(db)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner_.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    await runner_.resume(case.id, verdict="approve", by="A" * 80)
    assert (await rows(db, Case))[0].status == "RESOLVED"
    assert (await rows(db, CaseEvent, CaseEvent.kind == "run_failed")) == []


@pytest.mark.parametrize("kind", ["approval", "audit"])
async def test_a_request_whose_slack_post_was_cut_off_is_posted_after_the_restart(db, monkeypatch, kind):
    deps, runner_ = await bank(db, audit_rate=1.0)
    if kind == "audit":
        certify_on_sight(monkeypatch, deps)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    reached, posts = asyncio.Event(), []
    deps.notify_approval = hang(reached, kind)
    await cut_off(runner_, sc, reached)

    async def post(payload):
        posts.append((payload["kind"], payload["approval_id"]))
        return {"channel": "C1", "ts": "1.2"}

    deps.notify_approval = post
    deps.clock.advance(hours=1)
    await sweep_once(deps, runner_)
    request = (await rows(db, Approval))[0]
    assert request.audit is (kind == "audit")
    assert posts == [(kind, request.id)] and request.slack_ts == "1.2"


# --------------------------------------------------------------------------------- two processes, one database


class SlowModel:
    """Answers only once `go` is set."""

    def __init__(self, model) -> None:
        self.model, self.asked, self.go = model, asyncio.Event(), asyncio.Event()

    def bind_tools(self, tools):
        bound, slow = self.model.bind_tools(tools), self

        class Bound:
            async def ainvoke(self, *args, **kwargs):
                slow.asked.set()
                await slow.go.wait()
                return await bound.ainvoke(*args, **kwargs)

        return Bound()


async def two_processes(db, **settings):
    saver = Saver()
    slow, slow_runner = await bank(db, saver, **settings)
    other, other_runner = await bank(db, saver, **settings)
    other.clock = other.rail.clock = slow.clock
    slow.llm = SlowModel(slow.llm)
    sc = (await scenarios.build(slow, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    run = asyncio.create_task(
        slow_runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    )
    await asyncio.wait_for(slow.llm.asked.wait(), 10)
    return slow, slow_runner, other, other_runner, run


async def test_a_slow_run_keeps_its_case(db, monkeypatch):
    """A model that thinks for two hours is slow, not dead."""
    monkeypatch.setattr(runner, "HEARTBEAT_S", 0.01)
    slow, _, other, other_runner, run = await two_processes(db)
    for _ in range(8):
        slow.clock.advance(hours=0.25)
        await asyncio.sleep(0.1)  # a few heartbeats
        assert (await sweep_once(other, other_runner))["recovered"] == 0
    slow.llm.go.set()
    await asyncio.wait_for(run, 10)
    case = (await rows(db, Case))[0]
    assert case.status == "AWAITING_APPROVAL" and case.run_started_at is None
    assert len(await rows(db, Approval)) == 1


async def test_a_run_that_shows_a_sign_of_life_before_its_turn_keeps_its_case(db, monkeypatch):
    """A sweep lists the runs that look dead and takes the cases over one after the other, each for as long as its model
    needs. By the time it is this one's turn, its process has woken up and refreshed the marker."""
    monkeypatch.setattr(runner, "HEARTBEAT_S", 0.01)
    slow, _, other, other_runner, run = await two_processes(db)
    listed = await cut_off_cases(other, now=other.now() + timedelta(hours=1))
    assert len(listed) == 1
    slow.clock.advance(hours=1)
    await asyncio.sleep(0.1)  # a few heartbeats
    assert await recover_cases(other_runner, listed) == 0
    slow.llm.go.set()
    await asyncio.wait_for(run, 10)
    assert (await rows(db, Case))[0].status == "AWAITING_APPROVAL" and len(await rows(db, Approval)) == 1
    assert (await rows(db, CaseEvent, CaseEvent.kind == "run_failed")) == []


async def suspend(monkeypatch, runner_) -> asyncio.Event:
    """The machine of this process is suspended before its next sign of life, until the event is set."""
    awake, still_mine = asyncio.Event(), runner_._still_mine

    async def asleep(case_id, marker):
        await awake.wait()
        return await still_mine(case_id, marker)

    monkeypatch.setattr(runner_, "_still_mine", asleep)
    await asyncio.sleep(0.05)
    return awake


async def test_a_run_that_was_taken_over_stops(db, monkeypatch):
    """Its run looks dead, another process goes on with the case, and then it wakes up."""
    monkeypatch.setattr(runner, "HEARTBEAT_S", 0.01)
    slow, slow_runner, other, other_runner, run = await two_processes(db)
    awake = await suspend(monkeypatch, slow_runner)
    slow.clock.advance(hours=2)
    assert (await sweep_once(other, other_runner))["recovered"] == 1
    awake.set()
    await asyncio.wait_for(run, 10)  # it stops by itself, although its model never answered
    case, request = (await rows(db, Case))[0], (await rows(db, Approval))[0]
    assert case.status == "AWAITING_APPROVAL" and len(await rows(db, Approval)) == 1
    assert await rows(db, CaseEvent, CaseEvent.kind == "run_failed") == []
    await other_runner.resume(case.id, verdict="approve", by="ops", approval_id=request.id)
    assert len(await told(db, case.id)) == 1
    assert [x.action for x in await rows(db, Execution)].count("REVERSE_DEBIT") == 1


async def test_a_run_that_stops_leaves_the_marker_of_the_one_that_took_over(db, monkeypatch):
    """Without the marker nobody would find the case again if that one is cut off too."""
    monkeypatch.setattr(runner, "HEARTBEAT_S", 0.01)
    slow, slow_runner, other, other_runner, run = await two_processes(db)
    awake = await suspend(monkeypatch, slow_runner)
    other.llm = SlowModel(other.llm)
    slow.clock.advance(hours=2)
    sweep = asyncio.create_task(sweep_once(other, other_runner))
    await asyncio.wait_for(other.llm.asked.wait(), 10)
    awake.set()
    await asyncio.wait_for(run, 10)
    sweep.cancel()
    await asyncio.gather(sweep, return_exceptions=True)
    other.llm.go.set()
    slow.clock.advance(hours=1)
    assert (await sweep_once(other, other_runner))["recovered"] == 1
    assert (await rows(db, Case))[0].status == "AWAITING_APPROVAL" and len(await rows(db, Approval)) == 1


async def test_a_run_that_wakes_up_after_its_case_went_to_a_person_pays_nothing(db, monkeypatch):
    """It was about to pay on its own. While it slept, the process that took it over failed for good and told the
    customer that a colleague takes care of the case. It may wake up long before its next look at the marker."""
    saver, asleep, awake = Saver(), asyncio.Event(), asyncio.Event()
    slow, slow_runner = await bank(db, saver)
    certify_on_sight(monkeypatch, slow)
    other, other_runner = await bank(db, saver)
    other.clock = other.rail.clock = slow.clock

    async def sleeping(_case_id, event):
        if event["kind"] == "proposal":  # decided; the next step pays
            asleep.set()
            await awake.wait()

    async def unreachable(*_args, **_kwargs):
        raise ConnectionError("the network is out of reach")

    slow.publish = sleeping
    monkeypatch.setattr(other.rail, "live_status", unreachable)
    sc = (await scenarios.build(slow, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    run = asyncio.create_task(
        slow_runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    )
    await asyncio.wait_for(asleep.wait(), 10)
    slow.clock.advance(hours=1)
    assert (await sweep_once(other, other_runner))["recovered"] == 1
    awake.set()
    await asyncio.wait_for(run, 10)
    case = (await rows(db, Case))[0]
    assert (case.status, await told(db, case.id)) == ("ESCALATED", [holding_reply(case.reference)])
    assert await rows(db, Execution) == []


async def test_a_run_that_wakes_up_after_its_case_went_to_a_person_asks_nobody(db):
    """Its model answers at last, and the decision would need an approval. But the process that took the case over has
    failed for good, the customer knows that a colleague takes care of it, and that colleague has been told."""
    slow, _, other, other_runner, run = await two_processes(db)

    class Broken:
        def bind_tools(self, _tools):
            return self

        async def ainvoke(self, *_args, **_kwargs):
            raise ConnectionError("the model is out of reach")

    other.llm = Broken()
    slow.clock.advance(hours=1)
    assert (await sweep_once(other, other_runner))["recovered"] == 1
    slow.llm.go.set()
    await asyncio.wait_for(run, 10)
    case = (await rows(db, Case))[0]
    assert (case.status, await told(db, case.id)) == ("ESCALATED", [holding_reply(case.reference)])
    assert await rows(db, Approval) == []


async def test_a_run_that_was_overtaken_does_not_rewrite_what_was_paid(db, monkeypatch):
    """Its model answers at last, after another process has paid and audited the case. Judged now, nothing is owed any
    more; that must not replace the proposal which the payments and the audit belong to."""
    slow, _, other, other_runner, run = await two_processes(db, audit_rate=1.0)
    certify_on_sight(monkeypatch, other)
    slow.clock.advance(hours=1)
    assert (await sweep_once(other, other_runner))["recovered"] == 1
    columns = [c.name for c in Proposal.__table__.columns]
    before = [{c: getattr(p, c) for c in columns} for p in await rows(db, Proposal)]
    assert {a["action"] for a in before[0]["actions"]} >= {"REVERSE_DEBIT", "PAY_COMPENSATION"}
    slow.llm.go.set()
    await asyncio.wait_for(run, 10)
    assert [{c: getattr(p, c) for c in columns} for p in await rows(db, Proposal)] == before
    case = (await rows(db, Case))[0]
    assert (case.status, case.decision, len(await told(db, case.id))) == ("RESOLVED", "AUTO", 1)
    assert await rows(db, CaseEvent, CaseEvent.kind == "run_failed") == []
    assert len(await rows(db, Approval)) == 1  # the audit


async def test_a_decision_belongs_to_the_version_that_wrote_it(db, monkeypatch):
    """Version 2 is deployed (or rolled back to) while version 1's proposal is on its way to review. Version 2 holds a
    certificate; version 1, which made the decision, does not."""
    saver, reached = Saver(), asyncio.Event()
    old, old_runner = await bank(db, saver)
    new, new_runner = await bank(db, saver)
    new.agent_version, new.clock = "v2", old.clock
    new.rail.clock = old.clock
    check = graph.check_proposal

    def stopped_here(*args, **kwargs):
        if not reached.is_set():
            reached.set()
            raise asyncio.CancelledError  # the server stops for the deployment
        return check(*args, **kwargs)

    monkeypatch.setattr(graph, "check_proposal", stopped_here)
    sc = (await scenarios.build(old, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    await cut_off(old_runner, sc, reached)
    get_state = strata.get_state

    async def only_version_2_is_certified(session, key):
        state = await get_state(session, key)
        return StratumState(key, 500, 0, certified=True) if key.endswith("|v=v2") else state

    monkeypatch.setattr(strata, "get_state", only_version_2_is_certified)
    old.clock.advance(hours=1)
    assert (await sweep_once(new, new_runner))["recovered"] == 1
    case = (await rows(db, Case))[0]
    assert case.stratum.endswith("|v=v1") and case.status == "AWAITING_APPROVAL"
    assert (await rows(db, Proposal))[0].features["agent_version"] == "v1"
    assert await rows(db, Execution) == []


@pytest.mark.parametrize("how", ["the facts changed", "paying failed"])
async def test_a_case_a_person_had_to_finish_is_not_shown_as_the_agents_alone(db, monkeypatch, how):
    deps, runner_ = await bank(db)
    certify_on_sight(monkeypatch, deps)
    live_status = deps.rail.live_status

    async def at_the_payment(s, txn):
        if await rows(db, Proposal):
            if how == "paying failed":
                raise ConnectionError("the network is out of reach")
            # The network has just returned the money: only the compensation is still owed.
            txn.meta = {**txn.meta, "sim": {**txn.meta["sim"], "reversal_after_h": 1}}
        return await live_status(s, txn)

    monkeypatch.setattr(deps.rail, "live_status", at_the_payment)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner_.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    case = (await rows(db, Case))[0]
    if how == "the facts changed":
        assert case.status == "AWAITING_APPROVAL"
        monkeypatch.setattr(deps.rail, "live_status", live_status)
        await runner_.resume(case.id, verdict="approve", by="ops")
        case = (await rows(db, Case))[0]
        assert case.status == "RESOLVED"
    else:
        assert case.status == "ESCALATED"
    assert case.decision == "HUMAN"


async def test_a_sweep_waits_for_a_complaint_that_is_still_being_worked_on(db, monkeypatch):
    """A slow complaint has not said yet which payment it is about: the sweeper must not open a second case for it."""
    monkeypatch.setattr(runner, "HEARTBEAT_S", 0.01)
    slow, _, other, other_runner, run = await two_processes(db)
    slow.clock.advance(hours=1)
    await asyncio.sleep(0.1)
    assert (await sweep_once(other, other_runner))["opened"] == 0
    slow.llm.go.set()
    await asyncio.wait_for(run, 10)
    assert len(await rows(db, Case)) == 1


async def test_a_case_that_died_before_its_first_step_is_still_recovered(db):
    deps, runner_ = await bank(db)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    async with db() as s:
        await create_case(s, customer_id=sc.customer_id, channel="chat", message=sc.message, at=deps.now())
        await s.commit()
    assert await cut_off_cases(deps, now=deps.now() + timedelta(minutes=29)) == {}
    deps.clock.advance(hours=1)
    assert (await sweep_once(deps, runner_))["recovered"] == 1


async def test_processes_can_start_together_on_an_empty_database(pg_url):
    """Each finds nothing there and creates it: our tables, the first rows, and LangGraph's tables."""
    name = pg_url.rsplit("/", 1)[1] + "_new"
    url = f"{pg_url.rsplit('/', 1)[0]}/{name}"
    settings = Settings(
        _env_file=None, database_url=url.replace("postgresql://", "postgresql+psycopg://", 1), sim_clock=True
    )

    async def together(start):
        done = await asyncio.gather(*(start() for _ in range(3)), return_exceptions=True)
        assert [d for d in done if isinstance(d, BaseException)] == []
        return done

    async def first_rows():
        engine, _, clock = await open_database(settings)
        await engine.dispose()
        return clock.now()

    async def checkpoints():
        pool, _ = await open_checkpoints(url)
        await pool.close()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        for _ in range(6):
            assert len(set(await together(first_rows))) == 1  # one clock for all
            await together(checkpoints)
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute("DROP SCHEMA public CASCADE")
                conn.execute("CREATE SCHEMA public")
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


async def test_the_first_rows_can_be_written_by_several_processes_at_once(db):
    async def accounts():
        async with db() as s:
            await ledger.ensure_system_accounts(s)
            await s.commit()

    await asyncio.gather(*(accounts() for _ in range(4)))
    assert {a.id for a in await rows(db, Account)} == set(ledger.SYSTEM_ACCOUNTS)
    clocks = [DbSimClock(db) for _ in range(4)]
    await asyncio.gather(*(c.refresh() for c in clocks))
    assert len({c.now() for c in clocks}) == 1


async def test_two_processes_can_start_together_on_the_database_of_an_earlier_release(pg_url):
    name = pg_url.rsplit("/", 1)[1] + "_old"
    url = f"{pg_url.rsplit('/', 1)[0]}/{name}".replace("postgresql://", "postgresql+psycopg://", 1)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    engines = [make_engine(url) for _ in range(3)]
    try:
        await asyncio.gather(*(create_schema(e) for e in engines))  # an empty database first
        for _ in range(5):
            async with engines[0].begin() as conn:
                for table, added, statement in schema._ADDED:
                    if "ADD COLUMN" in statement:
                        await conn.exec_driver_sql(
                            f"ALTER TABLE {table} DROP COLUMN IF EXISTS {added} CASCADE"
                        )
            await asyncio.gather(*(create_schema(e) for e in engines))
    finally:
        for e in engines:
            await e.dispose()
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
