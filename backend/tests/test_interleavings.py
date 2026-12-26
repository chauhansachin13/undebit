"""Two runs of one case and the clicks of a person, interleaved at random, write by write.

test_two_runs.py puts one run to sleep and lets the other one finish. Here both are awake: a process that was taken for
dead goes on while another one works on its case, and a person answers whatever is asked in between. Their models need not
agree, and up to two of the processes die for good on the way. Whatever the order, what is paid must be what the person was
shown (or what the gate allowed), once, the customer must be told exactly that, once, and every answer must count once. A
failing seed names its order of events. UNDEBIT_TEST_SEEDS=0:5000 tries more of them."""

import asyncio
import contextlib
import os
import random
from collections import defaultdict

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select, text

from undebit.agent.graph import approval_payload, build_graph
from undebit.agent.messages import holding_reply
from undebit.agent.runner import CaseNotWaiting, CaseRunner
from undebit.db.models import (
    Approval,
    Base,
    Case,
    CaseEvent,
    Execution,
    Journal,
    LedgerEntry,
    Notification,
    Proposal,
    Stratum,
)
from undebit.evals import scenarios
from undebit.llm.scripted import ScriptedChatModel, call_tool, make_scripted_model
from undebit.worker.sweeper import sweep_once

from .test_e2e import make
from .test_two_runs import Store, sessions
from .test_upgrade_review import certify_on_sight, only, rows

pytestmark = pytest.mark.db
SEEDS = [int(n) for n in os.environ.get("UNDEBIT_TEST_SEEDS", "0:60").split(":")]

MODELS = {
    "right": lambda: make_scripted_model(0.0, seed=5),
    "right on the second try": lambda: make_scripted_model(1.0, seed=2, kinds=("amount_typo",)),
    "gives up": lambda: ScriptedChatModel(
        responder=lambda _m, _t: call_tool("escalate", reason="I cannot tell")
    ),
}


class Turns:
    """Of several processes that all stop after each of their writes, lets one go on at a time, for a few writes."""

    def __init__(self, seed: int) -> None:
        self.random, self.on = random.Random(seed), False
        self.gates: dict[str, list[asyncio.Event]] = defaultdict(list)
        self.moved, self.dead, self.trace = asyncio.Event(), set(), []

    def process(self, name: str):
        turns = self

        class Process:
            async def tick(self) -> None:
                if turns.on and name not in turns.dead:
                    gate = asyncio.Event()
                    turns.gates[name].append(gate)
                    turns.moved.set()
                    await gate.wait()
                if name in turns.dead:
                    raise asyncio.CancelledError

            checkpoint_stored = tick

        return Process()

    async def play(self, deaths: int, **processes) -> None:
        self.on = True
        tasks = {name: asyncio.create_task(coroutine) for name, coroutine in processes.items()}
        for task in tasks.values():
            task.add_done_callback(lambda _: self.moved.set())
        name, left = "", 0
        while live := [n for n, task in tasks.items() if not task.done()]:
            if name not in live or left == 0:
                name, left = self.random.choice(live), self.random.randint(1, 14)
                self.trace.append(f"{name} x{left}")
            while not self.gates[name] and not tasks[name].done():
                self.moved.clear()
                await asyncio.wait_for(self.moved.wait(), 10)
            if deaths and self.random.random() < 0.03:
                deaths -= 1
                self.dead.add(name)
                self.trace.append(f"{name} dies")
                tasks[name].cancel()
                for gate in self.gates[name]:  # LangGraph waits for the writes that it has begun
                    gate.set()
                await asyncio.wait({tasks[name]}, timeout=10)
            elif self.gates[name]:
                self.gates[name].pop(0).set()
                left -= 1
                await asyncio.sleep(0)
        self.on = False
        for task in tasks.values():
            if not task.cancelled():
                task.result()


async def play_one(db, engine, seed: int, *, alone: bool) -> tuple[dict, list[str]]:
    """One case, from the complaint to the end. Returns what a person was shown for each request, and the order of
    events."""
    async with db() as s:
        for table in reversed(Base.metadata.sorted_tables):
            await s.execute(text(f'TRUNCATE "{table.name}" RESTART IDENTITY CASCADE'))
        await s.commit()
    turns = Turns(seed)
    pick, shared = turns.random, InMemorySaver()
    kind = pick.choice(["upi_p2p_breached", "upi_p2p_breached", "upi_p2p_within_tat", "upi_success_mistaken"])
    models = [pick.choice(list(MODELS)) for _ in range(2)]
    processes, clock = {}, None
    for name in ("first", "second", "person", "last"):
        process = turns.process(name)
        deps, _ = make(sessions(engine, process), None, audit_rate=1.0 if alone else 0.0)
        deps.agent_version, deps.llm = "v1", MODELS[models[name != "first"]]()
        clock = clock or deps.clock
        deps.clock = deps.rail.clock = clock
        processes[name] = (process, CaseRunner(deps, build_graph(deps, Store(shared, process))))
    (_, first), (sweeper, second), (console, person), (_, last) = processes.values()
    turns.trace.append(f"{kind}; first: {models[0]}; second: {models[1]}; {'alone' if alone else 'asks'}")
    sc = (await scenarios.build(first.deps, 1, seed=31, weights=only(kind)))[0]
    shown: dict[str, list] = {}

    async def answer(request: Approval, verdict: str, by: CaseRunner) -> None:
        card = await approval_payload(by.deps, request.id)
        shown[request.id] = card["proposal"]["actions"]
        turns.trace.append(f"{verdict}: {[a['action'] for a in shown[request.id]]}")
        await console.tick() if by is person else None
        with contextlib.suppress(CaseNotWaiting):
            await by.resume(request.case_id, verdict=verdict, by="ops", approval_id=request.id)

    async def open_requests() -> list[Approval]:
        return await rows(db, Approval, Approval.status == "PENDING", Approval.audit.is_(False))

    async def sweeps() -> None:
        """The first process is taken for dead, although it is not."""
        while not await rows(db, Case) and "first" not in turns.dead:
            await sweeper.tick()
        for hours in pick.choice([(1,), (1, 1), (30, 1)]):
            await sweeper.tick()
            clock.advance(hours=hours)
            await sweep_once(second.deps, second)

    async def clicks() -> None:
        for _ in range(6):
            await console.tick()
            for request in (await open_requests())[:1]:
                verdict = pick.choice(["approve", "approve", "approve", "reject", "take_over"])
                await answer(request, verdict, person)

    await turns.play(
        pick.choice([0, 0, 1, 2]),
        first=first.open(customer_id=sc.customer_id, channel="chat", message=sc.message),
        second=sweeps(),
        person=clicks(),
    )
    for _ in range(5):  # a new process sweeps, and what is still asked is answered there
        clock.advance(hours=1)
        await sweep_once(last.deps, last)
        for request in await open_requests():
            await answer(request, "approve", last)
    return shown, turns.trace


async def broken_rules(db, shown: dict[str, list], *, alone: bool) -> list[str]:
    """The rules that hold for every order of events, and here do not."""
    broken = []

    def rule(name: str, holds: bool, *seen) -> None:
        if not holds:
            broken.append(f"{name}: {seen}")

    failed = await rows(db, CaseEvent, CaseEvent.kind.in_(["run_failed", "dispute_failed"]))
    rule("nothing failed", not failed, [e.text for e in failed])
    done = await rows(db, Execution)
    async with db() as s:
        by_us = select(Journal.id).where(Journal.idempotency_key.startswith("exec:"))
        paid = await s.scalars(
            select(LedgerEntry.credit_paise).where(
                LedgerEntry.account_id.startswith("cust:"),
                LedgerEntry.credit_paise > 0,
                LedgerEntry.journal_id.in_(by_us),
            )
        )
        paid = sorted(paid.all())
    rule("the ledger agrees", paid == sorted(x.amount_paise for x in done if x.amount_paise), paid)
    rule("the payment is refunded once", [x.action for x in done].count("REVERSE_DEBIT") <= 1, done)
    answers = [
        (p.stratum, r.verdict)
        for r in await rows(db, Approval, Approval.audit.is_(False))
        for p in await rows(db, Proposal, Proposal.id == r.proposal_id)
    ]
    for kind in await rows(db, Stratum):
        verdicts = [verdict for key, verdict in answers if key == kind.key]
        before = 500 if alone else 0  # see certify_on_sight
        counted, wrong = kind.n - before, sum(v != "approve" for v in verdicts)
        rule(
            "every answer counts once", (counted, kind.k) == (len(verdicts), wrong), kind.n, kind.k, verdicts
        )
    for case in await rows(db, Case):  # the sweeper opens one of its own if the complaint's names no payment
        await rules_of_a_case(db, case, [x for x in done if x.case_id == case.id], shown, rule)
    return broken


async def rules_of_a_case(db, case: Case, done: list[Execution], shown: dict[str, list], rule) -> None:
    stored = {p.id: p for p in await rows(db, Proposal, Proposal.case_id == case.id)}
    asked = await rows(db, Approval, Approval.case_id == case.id, Approval.audit.is_(False))
    told = [n.body for n in await rows(db, Notification, Notification.case_id == case.id)]
    rule("it is over", case.status in ("RESOLVED", "WAITING_ON_RAIL", "ESCALATED"), case.status)
    rule("no run marker is left", case.run_started_at is None)
    answered = [r.status for r in asked]
    rule("every request is answered", not {"PENDING", "CLAIMED"} & set(answered), answered)
    rule("one proposal is carried out", len({x.proposal_id for x in done}) <= 1, done)
    if not done:
        rule("a person has it", case.status == "ESCALATED", case.status)
        rule("the customer hears that a colleague has it", told == [holding_reply(case.reference)], told)
        yes = [shown[r.id] for r in asked if r.verdict == "approve"]
        rule("a yes is carried out", not yes or yes[-1][0]["action"] == "ESCALATE_TO_HUMAN", yes)
        return
    ran, actions = stored[done[0].proposal_id], {x.action: x.amount_paise for x in done}
    grew = await rows(db, CaseEvent, CaseEvent.case_id == case.id, CaseEvent.kind == "compensation_updated")
    planned = {a["action"]: a["amount_paise"] for a in ran.actions}
    if grew:  # another day of delay: today's figure is paid
        planned["PAY_COMPENSATION"] = max(planned.get("PAY_COMPENSATION", 0), actions["PAY_COMPENSATION"])
    rule("each action is carried out once", len(actions) == len(done), actions)
    rule("what ran is what is stored", actions == planned, actions, ran.actions)
    rule("the customer hears what ran", told[:1] == [ran.outgoing_reply], told, ran.outgoing_reply)
    waited = set(actions) == {"WAIT_FOR_AUTO_REVERSAL"}  # then the customer also hears that the money is back
    rule("the customer hears it once", len(told) == 1 or waited, told)
    request = next((r for r in asked if r.proposal_id == ran.id), None)
    audits = await rows(db, Approval, Approval.case_id == case.id, Approval.audit.is_(True))
    decided = (ran.decision, case.decision)
    if request is None:
        rule("only the gate lets a decision run alone", decided == ("AUTO", "AUTO"), decided)
        rule("it is audited once", [r.proposal_id for r in audits] == [ran.id], audits)
        return
    rule("a person said yes", request.verdict == "approve", request.verdict)
    rule(
        "what ran is what they saw", shown.get(request.id) == ran.actions, shown.get(request.id), ran.actions
    )
    rule("the case says who decided", decided == ("HUMAN", "HUMAN"), decided)
    rule("a person's decision is not audited", not audits, audits)


@pytest.mark.parametrize("seed", range(*SEEDS))
async def test_whatever_the_order_what_was_shown_is_what_runs(db, engine, monkeypatch, seed):
    alone = seed % 3 == 2
    if alone:
        certify_on_sight(monkeypatch, make(db, None)[0])
    shown, trace = await play_one(db, engine, seed, alone=alone)
    broken = await broken_rules(db, shown, alone=alone)
    assert not broken, "\n".join([*broken, "order: " + ", ".join(trace)])
