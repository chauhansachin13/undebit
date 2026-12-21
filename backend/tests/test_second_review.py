"""Regression tests for what a second, adversarial review still found after the first round of fixes.
Each test names the failure it pins down."""

import asyncio
import contextlib

import pytest
from sqlalchemy import func, select, text

from undebit import ledger
from undebit.api.app import IDEM_MEMORY_KEYS, _trim
from undebit.autonomy import strata
from undebit.autonomy.gate import StratumState
from undebit.cases import create_case, set_status
from undebit.db.models import Approval, Case, Execution
from undebit.domain import CaseStatus
from undebit.evals import scenarios
from undebit.guardrails.actions import amounts_in
from undebit.llm import scripted
from undebit.worker.sweeper import SWEEPER_LOCK_KEY, sweep_once, sweep_with_lock

from .test_e2e import intent_model, make  # noqa: F401

pytestmark = pytest.mark.db


def only(kind: str) -> dict[str, int]:
    w = dict.fromkeys(scenarios.WEIGHTS, 0)
    w[kind] = 1
    return w


async def run_marker(db, case_id: str):
    async with db() as s:
        return (await s.get(Case, case_id)).run_started_at


async def executions(db, case_id: str, action: str | None = None) -> int:
    async with db() as s:
        q = select(func.count()).select_from(Execution).where(Execution.case_id == case_id)
        if action:
            q = q.where(Execution.action == action)
        return int(await s.scalar(q))


async def test_a_run_cut_off_while_posting_to_slack_is_finished_by_the_sweeper(db, intent_model):
    deps, runner = make(db, intent_model)
    started = asyncio.Event()

    async def slow_post(payload):
        if payload.get("kind") == "approval":
            started.set()
            await asyncio.sleep(30)  # chat.postMessage still in flight when the server stops
        return None

    deps.notify_approval = slow_post
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    task = asyncio.create_task(runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()  # what the API's shutdown does to a background run
    with contextlib.suppress(asyncio.CancelledError):
        await task
    async with db() as s:
        case = await s.scalar(select(Case))
    assert await run_marker(db, case.id) is not None  # the cut-off run stays visible
    assert await runner.pending_interrupt(case.id) is None  # and nobody could decide it

    posts = []

    async def record(payload):
        posts.append(payload)
        return {"channel": "C1", "ts": "1.0"}

    deps.notify_approval = record
    deps.clock.advance(hours=2)
    stats = await sweep_once(deps, runner)
    assert stats["recovered"] == 1 and stats["opened"] == 0
    pending = await runner.pending_interrupt(case.id)
    assert pending is not None
    async with db() as s:
        approvals = (await s.scalars(select(Approval).where(Approval.case_id == case.id))).all()
    assert [a.id for a in approvals] == [pending["approval_id"]]  # reused, not duplicated
    assert [p["kind"] for p in posts] == ["approval"]  # the Slack post that was cut off goes out
    assert await run_marker(db, case.id) is None

    await runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    async with db() as s:
        assert (await s.get(Case, case.id)).status == CaseStatus.RESOLVED.value
    assert await executions(db, case.id, "REVERSE_DEBIT") == 1


async def test_a_run_cut_off_while_moving_money_is_finished_once_by_the_sweeper(
    db, intent_model, monkeypatch
):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    started = asyncio.Event()
    real = ledger.refund

    async def slow_refund(*args, **kwargs):
        started.set()
        await asyncio.sleep(30)
        return await real(*args, **kwargs)

    monkeypatch.setattr(ledger, "refund", slow_refund)
    task = asyncio.create_task(
        runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    )
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    monkeypatch.setattr(ledger, "refund", real)
    async with db() as s:
        assert (await s.get(Approval, pending["approval_id"])).status == "APPROVED"
    assert await run_marker(db, case.id) is not None
    assert await executions(db, case.id) == 0

    deps.clock.advance(hours=2)
    assert (await sweep_once(deps, runner))["recovered"] == 1
    async with db() as s:
        assert (await s.get(Case, case.id)).status == CaseStatus.RESOLVED.value
    assert await executions(db, case.id, "REVERSE_DEBIT") == 1
    assert await run_marker(db, case.id) is None

    deps.clock.advance(days=5)
    await sweep_once(deps, runner)
    assert await executions(db, case.id, "REVERSE_DEBIT") == 1  # finished once, never paid twice


async def test_the_case_lock_keeps_one_holder_while_it_is_handed_over(db, intent_model):
    _deps, runner = make(db, intent_model)
    inside, peak = 0, 0
    release_first = asyncio.Event()
    late = []

    async def hold(name: str, until: asyncio.Event | None = None) -> None:
        nonlocal inside, peak
        async with runner.lock("case_x"):
            inside += 1
            peak = max(peak, inside)
            if until is not None:
                await until.wait()
            else:
                await asyncio.sleep(0)
            inside -= 1
        if name == "A":  # arrives exactly while the lock is being handed to B
            late.append(asyncio.create_task(hold("C")))

    a = asyncio.create_task(hold("A", release_first))
    await asyncio.sleep(0)
    b = asyncio.create_task(hold("B"))
    await asyncio.sleep(0)
    release_first.set()
    await asyncio.gather(a, b)
    await asyncio.gather(*late)
    assert peak == 1
    assert runner._locks == {}  # and the map is empty again


async def test_sweeper_waits_while_a_complaint_is_still_finding_its_payment(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    async with db() as s:
        complaint = await create_case(
            s, customer_id=sc.customer_id, channel="chat", message=sc.message, at=deps.now()
        )
        await s.commit()
    assert (await sweep_once(deps, runner))["opened"] == 0  # it may be about this payment: no second case
    async with db() as s:
        row = await s.get(Case, complaint.id)
        await set_status(s, row, CaseStatus.RESOLVED, deps.now(), note="it was about another payment")
        await s.commit()
    assert (await sweep_once(deps, runner))["opened"] == 1


async def test_one_sweeper_at_a_time_without_redis(db, intent_model):
    deps, runner = make(db, intent_model)
    async with db() as s:
        assert await s.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": SWEEPER_LOCK_KEY})
        assert await sweep_with_lock(deps, runner) is None  # another sweeper holds the lock
        await s.rollback()
    assert isinstance(await sweep_with_lock(deps, runner), dict)


async def test_an_autonomous_reply_is_written_by_code_not_by_the_model(db, intent_model, monkeypatch):
    deps, runner = make(db, intent_model)

    async def certified(_session, key):
        return StratumState(key, 600, 0, certified=True)

    monkeypatch.setattr(strata, "get_state", certified)
    # The model promises an amount in words, which no amount check can read.
    monkeypatch.setattr(
        scripted, "_compose", lambda *a, **k: "Good news: INR fifty thousand reaches you today."
    )
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    async with db() as s:
        row = await s.get(Case, case.id)
    assert row.decision == "AUTO" and row.status == CaseStatus.RESOLVED.value
    assert "fifty thousand" not in row.reply
    assert row.reference in row.reply and "₹" in row.reply


@pytest.mark.parametrize(
    "promise, paise",
    [
        ("We will refund 50 thousand rupees today.", 50_000_00),
        ("You will get 1.5 lakh rupees.", 1_50_000_00),
        ("Rs 50k credited", 50_000_00),
        ("2 crore rupees", 2_00_00_000_00),
        ("INR 2400 kindly wait", 2_400_00),
    ],
)
def test_amounts_with_a_multiplier_word_are_read(promise, paise):
    assert amounts_in(promise) == [paise]


@pytest.mark.parametrize("reference", ["UDB-261221-RS9LH8JZ", "UDB-261221-ABCD9RS", "UDB-261221-INR42XYZ"])
def test_a_case_reference_is_never_read_as_an_amount(reference):
    # Found in the stress run: the random reference UDB-261221-RS9LH8JZ was read as "Rs 9", which blocked a
    # correct reply and sent the case to a person. Amounts are never glued to letters, digits or hyphens.
    reply = (
        f"We have refunded ₹5,700 and paid ₹200 (2 day(s) at ₹100 per day). Your reference is {reference}."
    )
    assert amounts_in(reply) == [5_700_00, 200_00, 100_00]


def test_the_in_memory_idempotency_map_is_bounded():
    keys = {str(i): "case" for i in range(IDEM_MEMORY_KEYS + 5)}
    _trim(keys)
    assert len(keys) == IDEM_MEMORY_KEYS and "0" not in keys and str(IDEM_MEMORY_KEYS + 4) in keys
