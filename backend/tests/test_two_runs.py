"""Two runs of one case. A process can stand still for hours in the middle of a run (a suspended machine, a very slow
model) and then go on as if nothing had happened, while another process has long taken the case over. These tests put the
first run to sleep at each of its writes in turn, let a second process go on with the case, wake the first one up, and
compare the case with one that only one run ever touched: the same request, answered once, the same payments and
counters, and one reply."""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from undebit.agent.graph import build_graph
from undebit.agent.runner import CaseRunner
from undebit.bootstrap import open_checkpoints
from undebit.db.models import Approval, Base, Case, CaseEvent, Execution, Notification, Stratum
from undebit.domain import Route
from undebit.evals import scenarios
from undebit.llm.scripted import make_scripted_model
from undebit.worker.sweeper import sweep_once

from .test_cut_off_anywhere import outcome
from .test_e2e import intent_model, make  # noqa: F401
from .test_long_and_broken_runs import SlowModel
from .test_upgrade_review import certify_on_sight, only, rows

pytestmark = pytest.mark.db


class Nap:
    """Counts the writes of one process and stops it at number `at` until `awake`. With `dies` the process is gone for
    good after it has stored that many checkpoints since it woke up."""

    def __init__(self, at: int | None, dies: int | None) -> None:
        self.at, self.dies, self.count, self.stored = at, dies, 0, 0
        self.asleep, self.awake, self.gone = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def tick(self) -> None:
        self.count += 1
        if self.count == self.at:
            self.asleep.set()
        if self.asleep.is_set():
            await self.awake.wait()

    async def checkpoint_stored(self) -> None:
        if self.awake.is_set():
            self.stored += 1
            if self.stored == self.dies:
                self.gone.set()
                await asyncio.Event().wait()
        await self.tick()


class Store(InMemorySaver):
    """One process's connection to the checkpoint store that both processes use."""

    def __init__(self, shared: InMemorySaver, nap: Nap) -> None:
        super().__init__()
        self.storage, self.writes, self.blobs, self.nap = shared.storage, shared.writes, shared.blobs, nap

    async def aput(self, *args, **kwargs):
        await self.nap.tick()
        out = await super().aput(*args, **kwargs)
        await self.nap.checkpoint_stored()
        return out

    async def aput_writes(self, *args, **kwargs):
        await self.nap.tick()
        await super().aput_writes(*args, **kwargs)


def sessions(engine, nap: Nap):
    class Session(AsyncSession):
        async def commit(self) -> None:
            await super().commit()
            await nap.tick()

    return async_sessionmaker(engine, class_=Session, expire_on_commit=False)


async def everything(db) -> dict[str, list]:
    async with db() as s:
        return {
            t.name: [tuple(row) for row in await s.execute(select(t).order_by(*t.primary_key.columns))]
            for t in Base.metadata.sorted_tables
        }


async def one_case(
    db,
    engine,
    model,
    kind: str,
    at: int | None,
    *,
    verdict,
    order="before",
    dies=None,
    clumsy=None,
    hours=1,
    **settings,
) -> tuple[int, dict]:
    """One case from complaint to end. The first process sleeps at its write number `at`; some hours later the second one
    sweeps. The first wakes up before a person answers, or (order="after") when that is done. The model of the `clumsy`
    one (0: first, 1: second) needs two attempts, so the two runs have different proposals."""
    async with db() as s:
        for table in reversed(Base.metadata.sorted_tables):
            await s.execute(text(f'TRUNCATE "{table.name}" RESTART IDENTITY CASCADE'))
        await s.commit()
    nap, shared = Nap(at, dies), InMemorySaver()
    first, _ = make(sessions(engine, nap), model, **settings)
    second, _ = make(db, model, **settings)
    first.agent_version = second.agent_version = "v1"
    second.clock = second.rail.clock = first.clock
    if clumsy is not None:
        (first, second)[clumsy].llm = make_scripted_model(1.0, seed=2, kinds=("amount_typo",))
    slow = CaseRunner(first, build_graph(first, Store(shared, nap)))
    other = CaseRunner(second, build_graph(second, shared))
    sc = (await scenarios.build(second, 1, seed=31, weights=only(kind)))[0]

    async def answers() -> None:
        """A person answers what the queue shows, until it is empty."""
        while verdict:
            async with db() as s:
                request = await s.scalar(
                    select(Approval).where(Approval.status == "PENDING", Approval.audit.is_(False))
                )
            if request is None:
                return
            await other.resume(request.case_id, verdict=verdict, by="ops", approval_id=request.id)

    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    signals = [asyncio.create_task(e.wait()) for e in (nap.asleep, nap.gone)]
    await asyncio.wait({run, signals[0]}, return_when=asyncio.FIRST_COMPLETED, timeout=10)
    first.clock.advance(hours=hours)
    await sweep_once(second, other)
    if order == "after":
        await answers()
    before = await everything(db)
    nap.awake.set()
    await asyncio.wait({run, signals[1]}, return_when=asyncio.FIRST_COMPLETED, timeout=10)
    if not run.done():
        run.cancel()
    for signal in signals:
        signal.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run
    if (
        nap.gone.is_set()
    ):  # a dead process leaves its run marker; the next sweep looks at the case and clears it
        async with db() as s:
            await s.execute(update(Case).values(run_started_at=None))
            await s.commit()
    after = await everything(db)
    changed = {name: after[name] for name in after if after[name] != before[name]}
    assert not changed, f"asleep at write {at}: the first run changed {changed}"
    await answers()
    first.clock.advance(hours=1)
    await sweep_once(second, other)  # nothing is left to do, whatever happened
    async with db() as s:
        case_id = await s.scalar(select(Case.id))
    got = await outcome(db, case_id)
    if (
        clumsy is not None or hours > 24
    ):  # one attempt or two, and (if the amounts change in between) maybe the rule pack's own fix
        del got["proposals"], got["strata"]
    got["failures"] = len(await rows(db, CaseEvent, CaseEvent.kind == "run_failed"))
    return nap.count, got


@pytest.mark.parametrize(
    "kind, verdict, how",
    [
        ("upi_p2p_breached", "approve", {}),
        ("upi_p2p_breached", "approve", {"order": "after"}),
        ("upi_p2p_breached", "approve", {"dies": 1}),
        ("upi_p2p_breached", "approve", {"dies": 2}),
        ("upi_p2p_breached", "reject", {"order": "after"}),
        ("upi_p2p_breached", "approve", {"clumsy": 1}),
        ("upi_p2p_breached", "approve", {"clumsy": 0}),
        ("upi_p2p_breached", "approve", {"hours": 30}),
        ("upi_p2p_breached", None, {"audit_rate": 1.0}),
        ("fraud_claim", None, {}),
    ],
    ids=[
        "approved",
        "approved while it slept",
        "dead after a checkpoint",
        "dead after two",
        "rejected while it slept",
        "two proposals",
        "two proposals, the other way round",
        "the amounts changed while it slept",
        "autonomous",
        "fraud",
    ],
)
async def test_a_run_that_wakes_up_changes_nothing(db, engine, monkeypatch, intent_model, kind, verdict, how):
    if "audit_rate" in how:
        certify_on_sight(monkeypatch, make(db, None)[0])
    writes, expected = await one_case(db, engine, intent_model, kind, None, verdict=verdict, **how)
    assert expected["cases"] == 1 and len(expected["replies"]) == 1 and not expected["marked"]
    wrong = []
    for at in range(1, writes + 1):
        _, got = await one_case(db, engine, intent_model, kind, at, verdict=verdict, **how)
        if got != expected:
            wrong.append((at, {k: (got[k], expected[k]) for k in expected if got[k] != expected[k]}))
    assert not wrong, "\n".join(f"asleep at write {at} of {writes}: {diff}" for at, diff in wrong)


# ------------------------------------------------------------------------- two processes that do not agree


async def two_banks(db, second_settings=None, saver=None, **settings):
    """The two processes of the tests below, and one complaint about a refund that is overdue."""
    saver = saver or InMemorySaver()
    first, _ = make(db, None, **settings)
    second, _ = make(db, None, **{**settings, **(second_settings or {})})
    first.agent_version = second.agent_version = "v1"
    second.clock = second.rail.clock = first.clock
    sc = (await scenarios.build(first, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    runners = [CaseRunner(d, build_graph(d, saver)) for d in (first, second)]
    return first, runners[0], second, runners[1], sc


def sleep_after(deps, kind: str) -> tuple[asyncio.Event, asyncio.Event]:
    """The process stops right after it has committed a step (`kind`: what that step publishes)."""
    asleep, awake = asyncio.Event(), asyncio.Event()

    async def publish(_case_id, event):
        if event["kind"] == kind:
            asleep.set()
            await awake.wait()

    deps.publish = publish
    return asleep, awake


async def one_more_step_and_then_death(process, run) -> None:
    """The model that the process waits for answers. The process stores that step, asks its model the next question, and
    is gone for good."""
    asked_again, model = asyncio.Event(), process.llm.model

    class Hangs:
        def bind_tools(self, _tools):
            return self

        async def ainvoke(self, *_args, **_kwargs):
            asked_again.set()
            await asyncio.Event().wait()

    process.llm.go.set()
    process.llm = Hangs()
    await asyncio.wait_for(asked_again.wait(), 10)
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run
    process.llm = model


async def the_case(db) -> Case:
    return (await rows(db, Case))[0]


async def approved(db, runner) -> Case:
    """A person approves the one open request, and the case is paid and told once."""
    requests = await rows(db, Approval, Approval.audit.is_(False))
    assert [r.status for r in requests] == ["PENDING"]
    await runner.resume(requests[0].case_id, verdict="approve", by="ops", approval_id=requests[0].id)
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None) and "refunded" in case.reply
    assert [r.status for r in await rows(db, Approval)] == ["APPROVED"]
    assert [x.action for x in await rows(db, Execution)].count("REVERSE_DEBIT") == 1
    assert len(await rows(db, Notification)) == 1
    return case


async def test_a_run_that_saw_fraud_does_not_hand_over_a_case_that_waits_for_an_answer(db):
    """The first process has a model that takes the message for fraud, the second one (another release) does not."""
    first, slow, _, other, sc = await two_banks(db)

    fraud = SimpleNamespace(route=Route.FRAUD, confidence=0.9, top=[("fraud", 0.9)], fraud_probability=1.0)
    first.intent = SimpleNamespace(meta={}, fraud_threshold=lambda cap: cap, predict=lambda _message: fraud)
    asleep, awake = sleep_after(first, "triage")
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(asleep.wait(), 10)
    first.clock.advance(hours=1)
    assert (await sweep_once(other.deps, other))["recovered"] == 1
    assert (await the_case(db)).status == "AWAITING_APPROVAL"
    awake.set()
    await asyncio.wait_for(run, 10)
    assert (await the_case(db)).status == "AWAITING_APPROVAL" and await rows(db, Notification) == []
    await approved(db, other)


async def test_a_run_that_decided_alone_does_not_pay_while_a_person_is_asked(db, monkeypatch):
    """It was about to pay on its own. While it slept, somebody restarted the bank with the kill switch on, so the
    process that took over asked a person. The old process knows nothing of the switch."""
    first, slow, _, other, sc = await two_banks(db, {"kill_switch": True})
    certify_on_sight(monkeypatch, first)
    asleep, awake = sleep_after(first, "proposal")
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(asleep.wait(), 10)
    first.clock.advance(hours=1)
    assert (await sweep_once(other.deps, other))["recovered"] == 1
    awake.set()
    await asyncio.wait_for(run, 10)
    assert (await the_case(db)).status == "AWAITING_APPROVAL" and await rows(db, Execution) == []
    case = await approved(db, other)
    assert [(r.n, r.k) for r in await rows(db, Stratum, Stratum.key == case.stratum)] == [(501, 0)]


async def test_an_approved_payment_is_made_although_another_run_hid_the_approval(db):
    """A person approved, and the process that applied it died before it paid. Then the first process woke up, stored one
    more step and died too. The case is recovered from that step, behind which nobody is asked again."""
    first, slow, second, other, sc = await two_banks(db)
    first.llm = SlowModel(first.llm)
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(first.llm.asked.wait(), 10)
    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1

    paying, live_status = asyncio.Event(), second.rail.live_status

    async def hangs(*_args):
        paying.set()
        await asyncio.Event().wait()

    second.rail.live_status = hangs
    request = (await rows(db, Approval))[0]
    answer = asyncio.create_task(
        other.resume(request.case_id, verdict="approve", by="ops", approval_id=request.id)
    )
    await asyncio.wait_for(paying.wait(), 10)
    answer.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await answer
    second.rail.live_status = live_status
    assert [r.status for r in await rows(db, Approval)] == ["APPROVED"] and await rows(db, Execution) == []

    await one_more_step_and_then_death(first, run)
    first.clock.advance(hours=1)
    assert (await sweep_once(second, other))["recovered"] == 1
    case = await the_case(db)
    assert (case.status, case.run_started_at) == ("RESOLVED", None)
    assert [x.action for x in await rows(db, Execution)].count("REVERSE_DEBIT") == 1
    assert len(await rows(db, Approval)) == len(await rows(db, Notification)) == 1


async def test_a_request_that_another_run_hid_can_be_answered_with_the_real_checkpoint_store(db, pg_url):
    """The other tests keep the checkpoints in memory. This one has them in PostgreSQL, as a deployment does."""
    pool, saver = await open_checkpoints(pg_url)
    try:
        first, slow, second, other, sc = await two_banks(db, saver=saver)
        first.llm = SlowModel(first.llm)
        run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
        await asyncio.wait_for(first.llm.asked.wait(), 10)
        first.clock.advance(hours=1)
        assert (await sweep_once(second, other))["recovered"] == 1
        case = await the_case(db)
        assert case.status == "AWAITING_APPROVAL" and await other.pending_interrupt(case.id)
        await one_more_step_and_then_death(first, run)
        assert await other.pending_interrupt(case.id) is None  # the thread is somewhere else now
        await approved(db, other)
    finally:
        await pool.close()


async def test_a_run_that_fails_while_another_has_asked_leaves_the_request_open(db):
    """Both runs are alive. The older one is done first and asks a person; then the model of the one that owns the case
    fails for good. It must not close the request, which would count as a wrong proposal that nobody rejected."""
    first, slow, second, other, sc = await two_banks(db)
    first.llm, second.llm = SlowModel(first.llm), SlowModel(second.llm)
    run = asyncio.create_task(slow.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(first.llm.asked.wait(), 10)
    first.clock.advance(hours=1)
    sweep = asyncio.create_task(sweep_once(second, other))
    await asyncio.wait_for(second.llm.asked.wait(), 10)
    first.llm.go.set()
    await asyncio.wait_for(run, 10)
    assert [r.status for r in await rows(db, Approval)] == ["PENDING"]

    class Broken:
        def bind_tools(self, _tools):
            return self

        async def ainvoke(self, *_args, **_kwargs):
            raise ConnectionError("the model is out of reach")

    waiting, second.llm = second.llm, Broken()
    waiting.go.set()
    assert (await asyncio.wait_for(sweep, 10))["errors"] == 0
    assert (await the_case(db)).status == "AWAITING_APPROVAL"
    await approved(db, slow)
