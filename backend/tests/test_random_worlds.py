"""One case in a world where anything can go wrong at any point, drawn at random.

The tests next to this one (test_two_runs.py, test_shown_is_what_runs.py, test_interleavings.py) each build a situation
that somebody thought of. This one draws its situations. A complaint arrives, and from then on several processes work on
the case. Each of them can stand still at any point and go on much later, be killed there, have one write fail, or lose
the answer of a write that was stored. In between a person clicks approve, reject or take over (also on a request that is
long answered), the sweeper comes by, at once or more than a day later, the network returns the money late, and the
sandbox restarts. Then nothing goes wrong any more: whoever stands still goes on, the sweeper runs four times, and what is
still asked is approved.

After that the case must be in order, whatever happened: it is over and no request is open, one proposal at most was
carried out and each of its actions once, with an approval or as a decision of the gate, the customer was told once and
what they were told is what was done, and every answer was counted once. `World.judge` is the full list.

A world has a setup (who decides, which models, how its events are drawn) and a seed. The seed fixes what is drawn, not
how the timing falls: with a fast heartbeat, and where a world chooses among several requests (it lists them by their
random ids), the same seed can play out in another way the next time. So a world that fails says what is wrong and then
everything that happened in it, line by line. By default a few seeds of every setup run, and the seeds that found a
defect before. UNDEBIT_TEST_WORLDS=0:250 runs that range of seeds in every setup."""

import asyncio
import contextlib
import os
import random
from collections import Counter

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from undebit import ledger
from undebit.agent import runner
from undebit.agent.graph import build_graph
from undebit.agent.runner import CaseNotWaiting, CaseRunner
from undebit.autonomy.audits import decide_audit
from undebit.db.models import (
    Approval,
    Case,
    CaseEvent,
    Execution,
    Notification,
    Proposal,
    Stratum,
    Transaction,
)
from undebit.evals import scenarios
from undebit.llm.scripted import make_scripted_model
from undebit.worker.sweeper import cut_off_cases, recover_cases, sweep_once

from .test_e2e import make
from .test_shown_is_what_runs import asks_for_a_person
from .test_upgrade_review import certify_on_sight, only

pytestmark = pytest.mark.db

MOSTLY_YES = ("approve", "approve", "approve", "approve", "reject", "take_over")
ALL_MODELS = ("same", "clumsy", "escalates")
# What a world is drawn from (see World). The first five have a long life with one event after the other; in the others
# ("d": dense) a run stands still, another takes the case over, a person clicks and processes die, in every order. In
# the last four ("t": time) more than a day can pass between two sweeps, in "tswitch" somebody also turns the stop switch
# on and off while the processes run, and in "tearly" most of those who click or go on die soon after.
SETUPS = {
    "person": {"auto": False},
    "auto": {"auto": True},
    "mixed": {},
    "models": {"models": ALL_MODELS},
    "beats": {"heartbeats": (0.01,)},
    "dperson": {"auto": False, "dense": True, "verdicts": MOSTLY_YES},
    "dmixed": {"dense": True, "verdicts": MOSTLY_YES},
    "dauto": {"auto": True, "dense": True},
    "dmodels": {
        "dense": True,
        "models": ALL_MODELS,
        "verdicts": ("approve", "approve", "approve", "approve", "reject"),
    },
    "dbeats": {"dense": True, "heartbeats": (0.01,)},
    "tperson": {"auto": False, "dense": True, "hours": (1, 1, 30), "verdicts": MOSTLY_YES},
    "tmixed": {"dense": True, "hours": (1, 1, 30), "verdicts": MOSTLY_YES},
    "tswitch": {"dense": True, "hours": (1, 30), "verdicts": MOSTLY_YES, "switch": True},
    "tearly": {"auto": False, "dense": True, "hours": (1, 30), "verdicts": MOSTLY_YES, "early": True},
}
MODELS = {  # "same" is the model that every process has anyway: it is right at once
    "clumsy": lambda: make_scripted_model(1.0, seed=2, kinds=("amount_typo",)),  # right on the second try
    "escalates": asks_for_a_person,
}
FEW = 6  # seeds 0 to 5 of every setup run by default
# Worlds that found a defect once, and run by default as well. In the first seven, the process that paid died right
# after the payment was stored, another run had written to the case's thread since, and the dispute that the approval
# named was never raised with the network. In "auto" two runs marked the case at the same time of day (the simulated
# clock stood still), the one that ended cleared the other's marker, and an approved payment was never made. In "tswitch"
# a run woke up a day after the stop switch had sent its proposal to a person, and asked a second time beside that
# request, which could then never be answered. In "tearly" a click died as soon as it was stored, a run that had been
# taken for dead applied it and died too, and nobody ever made the approved payment.
HARD = [
    ("dperson", 111),
    ("dperson", 158),
    ("dperson", 247),
    ("dmixed", 70),
    ("dauto", 83),
    ("tperson", 40),
    ("tmixed", 70),
    ("auto", 101),
    ("tswitch", 391),
    ("tearly", 312),
]
RANGE = os.environ.get("UNDEBIT_TEST_WORLDS")


def worlds() -> list[tuple[str, int]]:
    """The worlds to run, each a setup and a seed."""
    if RANGE:
        return [(setup, seed) for setup in SETUPS for seed in range(*(int(n) for n in RANGE.split(":")))]
    few = [(setup, seed) for setup in SETUPS for seed in range(FEW)]
    return few + [world for world in HARD if world not in few]


class Killed(ConnectionError):
    """What a process gets where it is killed, or where a write of it fails or loses its answer."""


class Process:
    """One process that works on the case, and what will go wrong in it: at the point where `countdown` reaches zero it
    stands still (until `thaw`), is killed, has that write fail, or loses the answer of that write."""

    def __init__(self, name: str, trace) -> None:
        self.name, self.trace = name, trace
        self.dead, self.lose, self.gate = False, False, None
        self.action, self.countdown = None, None
        self.tasks: list[tuple[str, asyncio.Task]] = []

    def plan(self, action: str, countdown: int) -> None:
        self.action, self.countdown = action, countdown

    async def point(self, what: str, write: bool = False) -> None:
        """The process is about to do `what`: to write something, to open a transaction, to read the checkpoint, to ask
        its model or to post to Slack. Every point counts for standing still and for being killed, and only a write for
        failing and for losing its answer."""
        if self.dead:
            raise Killed(what)
        while self.gate is not None:
            await self.gate.wait()
            if self.dead:
                raise Killed(what)
        if self.countdown is None or not (write or self.action in ("freeze", "kill")):
            return
        self.countdown -= 1
        if self.countdown > 0:
            return
        action, self.countdown = self.action, None
        self.trace(f"{self.name}: {action} at {what}")
        if action == "freeze":
            self.gate = asyncio.Event()
            await self.point(what)
        elif action == "kill":
            self.dead = True
            raise Killed(what)
        elif action == "fail":
            raise Killed("one write failed: " + what)
        elif action == "lose":
            self.lose = True

    async def after(self, what: str) -> None:
        """The write is stored. Its answer can get lost on the way back."""
        if self.lose:
            self.lose = False
            raise Killed("the answer of a write got lost: " + what)
        await self.point("after " + what)

    async def before_commit(self) -> None:
        """A commit is a write. But no process stands still inside a transaction: its locks would stop everybody else,
        which is another story."""
        if self.dead:
            raise Killed("commit")
        if self.countdown is not None and self.action in ("fail", "lose", "kill"):
            await self.point("commit", write=True)

    def thaw(self) -> None:
        if self.gate is not None:
            gate, self.gate = self.gate, None
            gate.set()

    def kill(self) -> None:
        self.dead = True
        self.thaw()

    @property
    def busy(self) -> bool:
        self.tasks = [(name, task) for name, task in self.tasks if not task.done()]
        return bool(self.tasks)


class Store(InMemorySaver):
    """One process's connection to the checkpoint store that all processes use. Every write of it has a name, so that
    the trace can say where a process stood still."""

    def __init__(self, shared: InMemorySaver, process: Process) -> None:
        super().__init__()
        self.storage, self.writes, self.blobs, self.process = (
            shared.storage,
            shared.writes,
            shared.blobs,
            process,
        )

    async def aget_tuple(self, *args, **kwargs):
        await self.process.point("read of the checkpoint")
        return await super().aget_tuple(*args, **kwargs)

    async def aput(self, config, checkpoint, metadata, versions):
        what = f"checkpoint {metadata.get('source')} {metadata.get('step')}"
        await self.process.point(what, write=True)
        out = await super().aput(config, checkpoint, metadata, versions)
        await self.process.after(what)
        return out

    async def aput_writes(self, config, writes, task_id, task_path=""):
        await self.process.point("output of a step", write=True)
        await super().aput_writes(config, writes, task_id, task_path)
        await self.process.after("output of a step")


def sessions(engine, process: Process):
    """One process's sessions with the database."""

    class Session(AsyncSession):
        async def commit(self) -> None:
            try:
                await process.before_commit()
            except Killed:
                await self.rollback()
                raise
            await super().commit()
            await process.after("commit")

    maker = async_sessionmaker(engine, class_=Session, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def session():
        await process.point("begin")
        async with maker() as s:
            yield s

    return session


class Model:
    """One process's model. Asking it is a point at which the process can stand still."""

    def __init__(self, model, process: Process) -> None:
        self.model, self.process = model, process

    def bind_tools(self, tools):
        bound, process = self.model.bind_tools(tools), self.process

        class Bound:
            async def ainvoke(self, *args, **kwargs):
                await process.point("model")
                return await bound.ainvoke(*args, **kwargs)

        return Bound()


def will(process: Process) -> str:
    return f" (will {process.action} in {process.countdown})" if process.countdown else ""


def brief(out) -> object:
    """What a piece of work returned, for the trace: of the state of a run everything but the messages."""
    if hasattr(out, "id"):
        return "case"
    if isinstance(out, dict):
        return {k: v for k, v in out.items() if v and k not in ("messages", "case_id", "customer_id")}
    return out


async def start_up(process: Process) -> int:
    """What the sandbox does when it starts: it goes on with every run that was cut off, without waiting."""
    return await recover_cases(process.runner, await cut_off_cases(process.deps))


def wrong_with_a_case(case, done, told, requests, events, proposals, *, alone: bool) -> list[str]:
    """What is wrong with one case: `done` is what was carried out for it, `told` what its customer was sent."""
    wrong: list[str] = []
    actions = sorted(x.action for x in done)
    if case.status in ("OPEN", "INVESTIGATING", "AWAITING_APPROVAL"):
        asked = sorted((r for r in requests if r.case_id == case.id and not r.audit), key=lambda r: r.seq)
        newest, marker = [r.status for r in asked][-1:], "set" if case.run_started_at else "none"
        wrong.append(f"case ends {case.status} ({case.channel}) newest request {newest} marker {marker}")
    elif case.run_started_at is not None:
        wrong.append("marker left")
    if len(told) != 1 and case.channel == "chat" and alone:
        wrong.append(f"{len(told)} replies to the customer")
    if told and case.reply != told[-1]:
        wrong.append("the tracking page is not the last reply")
    carried_out = sorted({x.proposal_id for x in done})
    if len(carried_out) > 1:
        wrong.append(f"executions of {len(carried_out)} proposals: {actions}")
    if case.status == "ESCALATED" and done:
        wrong.append(f"with a person although executed: {actions}")
    if case.status == "RESOLVED" and not done:
        wrong.append("resolved without an execution")
    if case.reply and "colleague is reviewing" in case.reply and case.status != "ESCALATED":
        wrong.append(f"told that a colleague looks at it, but {case.status} {actions}")
    refund = any(x.action == "REVERSE_DEBIT" and x.amount_paise for x in done)
    if case.reply and refund and "refunded" not in case.reply:
        wrong.append("refunded but not told")
    paid_alone = any(
        e.kind == "executed" and e.case_id == case.id and (e.data or {}).get("decision") == "AUTO"
        for e in events
    )
    for proposal in (proposals[key] for key in carried_out):
        shown = {a["action"] for a in proposal.actions}
        ran = {x.action for x in done if x.proposal_id == proposal.id}
        if ran - shown:
            wrong.append(f"executed {sorted(ran)} but the proposal says {sorted(shown)}")
        yes = [r for r in requests if r.proposal_id == proposal.id and not r.audit and r.verdict == "approve"]
        if not yes and not paid_alone:
            wrong.append("executed without an approval and not as an autonomous decision")
        if paid_alone and (case.decision != "AUTO" or proposal.decision != "AUTO"):
            wrong.append(f"paid alone, recorded as case {case.decision} / proposal {proposal.decision}")
        if ran == {"RAISE_BENEFICIARY_DISPUTE"}:
            wrong.append("a dispute for a proposal that never ran")
        owed = "RAISE_BENEFICIARY_DISPUTE" in shown - ran
        if case.status == "RESOLVED" and owed and not any(e.kind == "dispute_failed" for e in events):
            wrong.append("the dispute that was announced was never raised")
    return wrong


class World:
    """One complaint and all that happens to its case, drawn from `seed`.

    kinds: what the complaint can be about. auto: whether a process may pay alone (None: each process draws it, as if the
    kill switch were on in some of them). models: what the model of a process can be like (see MODELS). heartbeats: how
    often a run can refresh its marker, in seconds. verdicts: what a person can click. dense: see SETUPS. hours: how long
    after the last event a sweep of a dense world can come (None: always an hour). switch: whether the stop switch is
    turned in a dense world, in one process at a time (each reads its settings when it starts). early: in a dense world,
    most of the processes that take a click or go on die soon after."""

    def __init__(
        self,
        db,
        engine,
        monkeypatch,
        seed: int,
        *,
        kinds=("upi_p2p_breached",),
        auto: bool | None = None,
        models=("same",),
        heartbeats=(60.0,),
        verdicts=("approve", "approve", "approve", "reject", "take_over"),
        dense: bool = False,
        hours=None,
        switch: bool = False,
        early: bool = False,
    ) -> None:
        self.db, self.engine, self.monkeypatch, self.pick = db, engine, monkeypatch, random.Random(seed)
        self.kinds, self.auto, self.models, self.heartbeats = kinds, auto, models, heartbeats
        self.verdicts, self.dense, self.hours = verdicts, dense, hours
        self.switch, self.early = switch, early
        self.lines: list[str] = []  # everything that happened, in its order
        self.errors: list[str] = []
        self.processes: list[Process] = []
        self.trace, self.shared, self.returned = self.lines.append, InMemorySaver(), False
        self.bank, _ = make(db, None)  # the hands of the world itself: nothing goes wrong in them
        self.clock = self.bank.clock

    def new_process(self) -> Process:
        process = Process(f"P{len(self.processes) + 1}", self.trace)
        auto = self.auto if self.auto is not None else self.pick.random() < 0.5
        deps, _ = make(sessions(self.engine, process), None, kill_switch=not auto, audit_rate=1.0)
        deps.agent_version = "v1"
        deps.clock = deps.rail.clock = self.clock
        model = self.pick.choice(self.models)
        if model in MODELS:
            deps.llm = MODELS[model]()
        deps.llm = Model(deps.llm, process)

        async def post(payload) -> None:
            await process.point("slack " + payload.get("kind", "?"))

        deps.notify_approval = post
        process.deps, process.runner = deps, CaseRunner(deps, build_graph(deps, Store(self.shared, process)))
        self.processes.append(process)
        self.trace(f"{process.name} starts (auto={auto}, model={model})")
        return process

    def start(self, process: Process, name: str, work) -> None:
        """The process begins a piece of work. How it ends goes to the trace."""

        async def guarded() -> None:
            try:
                out = await work
            except CaseNotWaiting:
                self.trace(f"{process.name}: {name}: the case is not waiting")
            except Killed as exc:
                self.trace(f"{process.name}: {name} ended: {exc}")
            except asyncio.CancelledError:
                self.trace(f"{process.name}: {name} cancelled")
            except Exception as exc:
                self.trace(f"{process.name}: {name} FAILED {type(exc).__name__}: {exc}")
                self.errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
            else:
                self.trace(f"{process.name}: {name} done -> {brief(out)}"[:260])

        process.tasks.append((name, asyncio.create_task(guarded())))

    def maybe_plan(self, process: Process) -> None:
        """Most of the time something goes wrong in what the process does next, unless that is planned already."""
        if process.countdown is None and self.pick.random() < 0.8:
            action = self.pick.choice(["freeze"] * 8 + ["kill"] * 2 + ["fail", "lose"])
            process.plan(action, self.pick.randint(1, 45))

    async def quiet(self, limit: float = 8.0) -> None:
        """Waits until every process has nothing to do or stands still."""

        def all_quiet() -> bool:
            return all(not p.busy or p.gate is not None for p in self.processes)

        loop = asyncio.get_running_loop()
        end = loop.time() + limit
        while loop.time() < end:
            await asyncio.sleep(0.002)
            if all_quiet():
                await asyncio.sleep(0.006)
                if all_quiet():
                    return
        at_work = [
            (p.name, [name for name, _ in p.tasks]) for p in self.processes if p.busy and p.gate is None
        ]
        self.trace("NOT QUIET: " + str(at_work))
        self.errors.append("not quiet")

    async def rows(self, model, *where) -> list:
        """In the order of their keys. For requests that is no order in time: their ids are random."""
        async with self.db() as s:
            return (
                await s.scalars(select(model).where(*where).order_by(*model.__table__.primary_key.columns))
            ).all()

    async def state(self) -> str:
        cases = [
            (c.channel, c.status, "marked" if c.run_started_at else "-", c.decision)
            for c in await self.rows(Case)
        ]
        requests = [(r.status, r.verdict, "audit" if r.audit else "") for r in await self.rows(Approval)]
        done = [(x.proposal_id[-4:], x.action, x.amount_paise) for x in await self.rows(Execution)]
        return f"{cases} requests={requests} done={done} told={len(await self.rows(Notification))}"

    async def run(self) -> list[str]:
        """Plays the world to its end. Returns what is wrong then."""
        pick = self.pick
        self.monkeypatch.setattr(runner, "HEARTBEAT_S", pick.choice(self.heartbeats))
        first = self.new_process()
        kind = pick.choice(self.kinds)
        self.sc = (await scenarios.build(self.bank, 1, seed=31, weights=only(kind)))[0]
        if self.auto is not False:
            certify_on_sight(self.monkeypatch, make(self.db, None)[0])
        first.plan(pick.choice(["freeze"] * 9 + ["fail"]), pick.randint(1, 70))
        self.trace("a complaint arrives")
        complaint = {"customer_id": self.sc.customer_id, "channel": "chat", "message": self.sc.message}
        self.start(first, "open", first.runner.open(**complaint))
        await self.quiet()
        await (self.dense_life() if self.dense else self.long_life())
        await self.calm_end()
        await self.stop()
        self.trace("      = " + await self.state())
        return await self.judge()

    async def long_life(self) -> None:
        """One event after the other: a process that stands still goes on or is killed, the sweeper comes by, a person
        clicks, an audit is answered, the money comes back, or the sandbox restarts."""
        pick = self.pick
        for _ in range(pick.randint(4, 18)):
            alive = [p for p in self.processes if not p.dead]
            frozen = [p for p in alive if p.gate is not None]
            free = [p for p in alive if p.gate is None and not p.busy]
            pending = [
                r for r in await self.rows(Approval, Approval.audit.is_(False)) if r.status == "PENDING"
            ]
            events = ["move"] * (8 if frozen else 0) + ["later sweep"] * 3 + ["click"] * (5 if pending else 0)
            events += ["kill frozen"] * (2 if frozen else 0) + ["stale click", "return", "audit", "restart"]
            event = pick.choice(events)
            if event == "move":
                p = pick.choice(frozen)
                action = pick.choice(["freeze"] * 8 + ["kill", "fail", "lose"])
                p.plan(action, pick.choice([1, 1, 2, 2, 3, 4, 5, 7, 10, 15, 25]))
                self.trace(f"{p.name} goes on" + will(p))
                p.thaw()
            elif event == "kill frozen":
                p = pick.choice(frozen)
                self.trace(f"{p.name} is killed")
                p.kill()
            elif event == "restart":
                if pick.random() < 0.7:
                    continue
                for p in alive:
                    p.kill()
                await self.quiet()
                p = self.new_process()
                self.trace(f"everything restarts as {p.name} (sandbox start-up recovery)")
                self.maybe_plan(p)
                self.start(p, "start-up", start_up(p))
            elif event == "later sweep":
                hours = pick.choice([0.1, 1, 1, 1, 1, 30])
                self.clock.advance(hours=hours)
                p = pick.choice(free) if free else self.new_process()
                self.maybe_plan(p)
                self.trace(f"+{hours} h, {p.name} sweeps" + will(p))
                self.start(p, "sweep", sweep_once(p.deps, p.runner))
            elif event in ("click", "stale click"):  # stale: also on a request that is answered
                requests = await self.rows(Approval, Approval.audit.is_(False))
                requests = [r for r in requests if event == "stale click" or r.status == "PENDING"]
                if not requests:
                    continue
                r = pick.choice(requests)
                p = pick.choice(free) if free else self.new_process()
                verdict = pick.choice(self.verdicts)
                self.maybe_plan(p)
                self.trace(f"a person clicks {verdict} at {p.name} on {r.id[-4:]} ({r.status})" + will(p))
                self.start(
                    p, "click", p.runner.resume(r.case_id, verdict=verdict, by="ops", approval_id=r.id)
                )
            elif event == "audit":
                audits = await self.rows(Approval, Approval.audit.is_(True), Approval.status == "PENDING")
                if audits:
                    self.trace("an audit is answered")
                    await decide_audit(self.bank, audits[0].id, correct=pick.random() < 0.7, by="ops")
            elif event == "return":
                if self.returned or pick.random() < 0.6:
                    continue
                self.returned = True
                if not await self.money_comes_back():
                    continue
            await self.quiet()

    async def dense_life(self) -> None:
        """One run stands still, another takes the case over, a person clicks, processes die, and the first run goes on,
        in every order. Every sweep and every click is the work of a new process."""
        pick = self.pick

        def how(process: Process, kill: float = 0.35, freeze: float = 0.35, most: int = 26) -> str:
            """Draws what will go wrong in the process, if anything."""
            x = pick.random()
            if x < kill:
                process.plan("kill", pick.randint(1, most))
            elif x < kill + freeze:
                process.plan("freeze", pick.randint(1, most))
            elif x < kill + freeze + 0.06:
                process.plan(pick.choice(["fail", "lose"]), pick.randint(1, most))
            return will(process)

        clicks, goes_on = {}, {"kill": 0.25, "most": 10}
        if self.early:
            clicks, goes_on = (
                {"kill": 0.8, "freeze": 0.1, "most": 5},
                {"kill": 0.7, "freeze": 0.1, "most": 16},
            )

        async def sweep(hours: float, **odds) -> None:
            self.clock.advance(hours=hours)
            p = self.new_process()
            self.trace(f"+{hours} h, {p.name} sweeps" + how(p, **odds))
            self.start(p, "sweep", sweep_once(p.deps, p.runner))
            await self.quiet()

        async def later_sweep() -> None:
            await sweep(pick.choice(self.hours) if self.hours else 1, kill=0.15, freeze=0.25, most=40)

        async def click() -> None:
            requests = [
                r for r in await self.rows(Approval, Approval.audit.is_(False)) if r.status == "PENDING"
            ]
            if requests:
                r = requests[-1]
                p = self.new_process()
                verdict = pick.choice(self.verdicts)
                self.trace(f"a person clicks {verdict} at {p.name} on {r.id[-4:]}" + how(p, **clicks))
                self.start(
                    p, "click", p.runner.resume(r.case_id, verdict=verdict, by="ops", approval_id=r.id)
                )
                await self.quiet()

        async def move() -> None:
            frozen = [p for p in self.processes if not p.dead and p.gate is not None]
            if frozen:
                p = pick.choice(frozen)
                self.trace(f"{p.name} goes on" + how(p, **goes_on))
                p.thaw()
                await self.quiet()

        async def back() -> None:
            if not (self.returned or pick.random() < 0.5):
                self.returned = True
                await self.money_comes_back()

        async def turn_the_switch() -> None:
            alive = [p for p in self.processes if not p.dead]
            if alive:
                settings = (p := pick.choice(alive)).deps.settings
                settings.kill_switch = not settings.kill_switch
                self.trace(f"the stop switch of {p.name} is {'on' if settings.kill_switch else 'off'} now")

        if self.switch:
            await turn_the_switch()
        await sweep(1, kill=0.15, freeze=0.3, most=50)
        events = [move, move, move, click, click, later_sweep, back]
        if self.early:
            events += [move, click, click]
        if self.switch:
            events += [turn_the_switch, turn_the_switch]
        for _ in range(pick.randint(3, 9)):
            await pick.choice(events)()

    async def money_comes_back(self) -> bool:
        """The network returns the money, late, unless the bank has refunded it by now. Says whether it did."""
        refunds = select(func.count()).select_from(Execution).where(Execution.action == "REVERSE_DEBIT")
        async with self.db() as s:
            txn = await s.get(Transaction, self.sc.expected.target_txn)
            late = not await s.scalar(refunds)
            if late:
                await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late", self.clock.now())
            await s.commit()
        if late:
            self.trace("the network returns the money, late")
        return late

    async def calm_end(self) -> None:
        """Nothing goes wrong any more. Whoever stands still goes on, a healthy process sweeps four times, an hour apart,
        and what is still asked gets a yes."""
        self.trace("--- nothing goes wrong any more")
        rest = [p for p in self.processes if not p.dead]
        self.pick.shuffle(rest)
        for p in rest:
            p.countdown, p.lose = None, False
            p.thaw()
            await self.quiet()
        healthy = [p for p in self.processes if not p.dead and not p.busy]
        last = healthy[0] if healthy else self.new_process()
        for _ in range(4):
            self.clock.advance(hours=1)
            self.start(last, "sweep", sweep_once(last.deps, last.runner))
            await self.quiet()
            for r in await self.rows(Approval, Approval.status == "PENDING"):
                if r.audit:
                    await decide_audit(self.bank, r.id, correct=True, by="ops")
                else:
                    self.trace(f"a person approves {r.id[-4:]}")
                    click = last.runner.resume(r.case_id, verdict="approve", by="ops", approval_id=r.id)
                    self.start(last, "click", click)
                    await self.quiet()

    async def stop(self) -> None:
        """Ends what is still at work (in a world that went well, nothing is), so that it cannot write into the tables of
        the next world."""
        left = [task for p in self.processes for _, task in p.tasks if not task.done()]
        for p in self.processes:
            p.kill()
        for task in left:
            task.cancel()
        if left:
            await asyncio.wait(left, timeout=10)

    async def judge(self) -> list[str]:
        """What is wrong at the end. Nothing, if the bank did its work."""
        wrong: list[str] = []
        cases, requests = await self.rows(Case), await self.rows(Approval)
        done, events = await self.rows(Execution), await self.rows(CaseEvent)
        proposals = {p.id: p for p in await self.rows(Proposal)}
        notes = await self.rows(Notification)
        for r in requests:
            if r.status in ("PENDING", "CLAIMED"):
                wrong.append(f"request left {r.status}{' (audit)' if r.audit else ''}")
        answered = [r for r in requests if r.status not in ("PENDING", "CLAIMED") and not r.audit]
        decided = [e for e in events if e.kind == "human_decision"]
        if len(decided) != len(answered):
            wrong.append(f"{len(answered)} answered requests but {len(decided)} decisions in the timeline")
        for case in cases:  # the sweeper opens one of its own if the complaint's names no payment
            mine = [x for x in done if x.case_id == case.id]
            told = [n.body for n in notes if n.case_id == case.id]
            wrong += wrong_with_a_case(case, mine, told, requests, events, proposals, alone=len(cases) == 1)
        async with self.db() as s:
            txn = await s.get(Transaction, self.sc.expected.target_txn)
            assessment = self.bank.policy.assess(await ledger.facts_for(s, txn), self.clock.now())
        refunded = sum(x.amount_paise for x in done if x.action == "REVERSE_DEBIT")
        if refunded > txn.amount_paise:
            wrong.append(f"refunded {refunded} for {txn.amount_paise}")
        for action, times in Counter(x.action for x in done).items():
            if times > 1:
                wrong.append(f"{action} executed {times} times")
        if assessment.compensation_outstanding_paise < 0:
            wrong.append("compensation overpaid")
        # Every answer about a decision of the agent itself counts once (a certificate on sight starts at 500).
        answers = sum(
            r.status not in ("PENDING", "CLAIMED")
            and bool(proposals[r.proposal_id].stratum and proposals[r.proposal_id].guardrail_ok)
            for r in requests
        )
        kinds = await self.rows(Stratum)
        counted = sum(k.n for k in kinds) - 500 * sum(1 for k in kinds if k.n >= 500)
        if counted != answers and not any(k.revoked for k in kinds):
            wrong.append(f"{answers} answers about the agent, counted {counted}")
        return wrong + ["error: " + e for e in self.errors]


@pytest.mark.parametrize("setup, seed", worlds())
async def test_whatever_goes_wrong_the_case_is_in_order_at_the_end(db, engine, monkeypatch, setup, seed):
    world = World(db, engine, monkeypatch, seed, **SETUPS[setup])
    wrong = await world.run()
    assert not wrong, "\n".join([*wrong, "what happened:", *world.lines])
