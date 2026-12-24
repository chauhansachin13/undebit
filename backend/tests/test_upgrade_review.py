"""Regression tests for what independent reviews of the research upgrades found: runs cut off at an awkward moment,
answers counted under the wrong rules, and texts shown to a person that were not the ones sent.
Each test names the failure it pins down."""

import asyncio
import contextlib
import dataclasses
import inspect
from datetime import timedelta

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError
from sqlalchemy import func, select

from undebit.agent import prompts, tools, version
from undebit.agent.graph import approval_payload, build_graph
from undebit.agent.runner import CaseNotWaiting, CaseRunner
from undebit.agent.version import agent_version
from undebit.api.app import create_app
from undebit.autonomy import strata
from undebit.autonomy.audits import apply_verdict, decide_audit
from undebit.autonomy.certify import esr_clean_level, esr_statistic, esr_update
from undebit.autonomy.gate import KILL_SWITCH, NO_RISK_MODEL, StratumState
from undebit.config import Settings
from undebit.db.models import Approval, Case, CaseEvent, Execution, Label, Notification, Proposal, Stratum
from undebit.db.session import create_schema
from undebit.domain import CaseStatus
from undebit.evals import harness, scenarios
from undebit.llm.providers import make_chat_model
from undebit.llm.scripted import ScriptedChatModel, investigator
from undebit.worker.sweeper import sweep_once

from .decisions import ask
from .test_api import settings_for
from .test_e2e import make
from .test_trust_over_time import KEY, RULES, gate_result, stratum


def only(kind: str) -> dict[str, int]:
    return {k: int(k == kind) for k in scenarios.WEIGHTS}


def certify_on_sight(monkeypatch, deps) -> None:
    """Every kind of decision has a certificate the first time the gate asks for it, as a real row."""
    real = strata.get_state

    async def get_state(session, key):
        if await session.get(Stratum, key) is None:
            row = {"n": 500, "k": 0, "certified": True, "certified_at": deps.now(), "revoked": False}
            session.add(Stratum(key=key, **row, last_seq=0, esr=[0.0] * 4, esr_value=0.0, esr_last_seq=0))
            await session.flush()
        return await real(session, key)

    monkeypatch.setattr(strata, "get_state", get_state)


async def cut_off(runner, sc, reached: asyncio.Event) -> None:
    """Start a case and stop its run (as a restart does) once it has got as far as `reached`."""
    task = asyncio.create_task(runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message))
    await asyncio.wait_for(reached.wait(), 10)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def hang(reached: asyncio.Event, kind: str):
    async def post(payload):
        if payload.get("kind") == kind:
            reached.set()
            await asyncio.sleep(30)  # the Slack post is in flight when the server stops

    return post


async def state_of(db, key: str) -> StratumState:
    async with db() as s:
        return await strata.get_state(s, key)


async def rows(db, model, *where):
    async with db() as s:
        return (await s.scalars(select(model).where(*where))).all()


# ------------------------------------------------------------------------------- runs cut off while paying


@pytest.mark.db
@pytest.mark.parametrize("kill_switch", [False, True])
async def test_a_run_cut_off_after_it_paid_is_finished_without_a_second_audit_or_request(
    db, monkeypatch, kill_switch
):
    deps, runner = make(db, None, audit_rate=1.0)
    deps.agent_version = "v1"
    certify_on_sight(monkeypatch, deps)
    reached = asyncio.Event()
    deps.notify_approval = hang(reached, "audit")
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    await cut_off(runner, sc, reached)
    paid = await rows(db, Execution)
    assert {x.action for x in paid} >= {"REVERSE_DEBIT", "PAY_COMPENSATION"}

    deps.notify_approval = None
    deps.settings.kill_switch = kill_switch  # too late for this one: the money has moved
    deps.clock.advance(hours=1)
    assert (await sweep_once(deps, runner))["recovered"] == 1
    case = (await rows(db, Case))[0]
    assert case.status == CaseStatus.RESOLVED.value and "refunded" in case.reply
    requests = await rows(db, Approval)
    assert [a.audit for a in requests] == [True]  # one decision, one audit, and nobody is asked again
    assert sorted(x.id for x in await rows(db, Execution)) == sorted(x.id for x in paid)
    assert len(await rows(db, Proposal, Proposal.source == "policy")) == 0

    await decide_audit(deps, requests[0].id, correct=True, by="auditor")
    row = await stratum(db, case.stratum)
    assert (row.n, row.k) == (501, 0)  # counted once


@pytest.mark.db
@pytest.mark.parametrize(
    "how, days, reason",
    [
        ("kill switch", 0, "the global kill switch is on"),
        ("certificate lost", 0, "is not certified yet"),
        ("answers overdue", 0, "are overdue (1 audits open, the oldest request 81 h old)"),
        ("above the limit", 3, "is above the autonomy limit of ₹4,230"),
        ("another amount band", 3, "makes it another kind of case (upi.p2p_not_credited|"),
    ],
    ids=lambda v: v if isinstance(v, str) and len(v) < 20 else "",
)
async def test_a_decision_that_may_no_longer_run_alone_goes_to_a_person(db, monkeypatch, how, days, reason):
    """A run is cut off between the gate and the payment and goes on hours or days later. The gate looks again."""
    deps, runner = make(db, None)
    deps.agent_version = "v1"
    certify_on_sight(monkeypatch, deps)
    # ₹3,830 and ₹400 compensation; or ₹1,482 and ₹400, which another two days take out of the band up to ₹2,000.
    pick = {"seed": 38, "start_index": 380} if how == "another amount band" else {"seed": 31}
    sc = (await scenarios.build(deps, 1, **pick, weights=only("upi_p2p_breached")))[0]
    reached = asyncio.Event()
    live_status = deps.rail.live_status

    async def hanging(*args, **kwargs):
        if (await rows(db, Proposal)) != []:  # decided; about to pay
            reached.set()
            await asyncio.sleep(30)
        return await live_status(*args, **kwargs)

    monkeypatch.setattr(deps.rail, "live_status", hanging)
    await cut_off(runner, sc, reached)
    monkeypatch.setattr(deps.rail, "live_status", live_status)
    case = (await rows(db, Case))[0]
    assert case.decision == "AUTO" and await rows(db, Execution) == []

    if how == "kill switch":
        deps.settings.kill_switch = True
    if how == "above the limit":
        deps.settings.autonomy_max_amount_paise = sum(
            sc.expected.actions.values()
        )  # exactly what was decided
    async with db() as s:
        if how == "certificate lost":
            (await s.get(Stratum, case.stratum)).certified = False
        if how == "answers overdue":
            await ask(s, 900, case.stratum, deps.now() - timedelta(hours=80), audit=True)
            (await s.get(Case, "case_900")).status = CaseStatus.RESOLVED.value
        await s.commit()
    deps.clock.advance(hours=1 + 24 * days)
    await sweep_once(deps, runner)
    case = (await rows(db, Case, Case.id == case.id))[0]
    assert case.status == CaseStatus.AWAITING_APPROVAL.value and case.decision == "HUMAN"
    assert await rows(db, Execution) == []
    pending = await runner.pending_interrupt(case.id)
    request = (await rows(db, Approval, Approval.case_id == case.id))[0]
    assert request.id == pending["approval_id"] and reason in request.reasons[0]
    assert (await rows(db, Notification)) == []  # and nobody has been told it was paid
    shown = (await approval_payload(deps, request.id))["proposal"]

    await runner.resume(case.id, verdict="approve", by="ops", approval_id=request.id)
    assert (await rows(db, Case, Case.id == case.id))[0].status == CaseStatus.RESOLVED.value
    paid = {x.action: x.amount_paise for x in await rows(db, Execution)}
    assert paid["REVERSE_DEBIT"] == sc.expected.actions["REVERSE_DEBIT"]
    assert paid["PAY_COMPENSATION"] == sc.expected.actions["PAY_COMPENSATION"] + days * 100_00
    # The person who approved it saw the amounts of today, not those of the day of the decision, and today's reply.
    assert {a["action"]: a["amount_paise"] for a in shown["actions"]} == paid
    assert [n.body for n in await rows(db, Notification)] == [shown["reply"]]


class Saver(InMemorySaver):
    """A checkpoint store that cannot be reached while `down` is set (a full connection pool, say)."""

    down = False

    async def aput(self, *args, **kwargs):
        if self.down:
            raise TimeoutError("couldn't get a connection after 30.00 sec")
        return await super().aput(*args, **kwargs)

    async def aput_writes(self, *args, **kwargs):
        if self.down:
            raise TimeoutError("couldn't get a connection after 30.00 sec")
        return await super().aput_writes(*args, **kwargs)


@pytest.mark.db
@pytest.mark.parametrize("how", ["every attempt failed", "given up after restarts"])
async def test_a_request_can_be_answered_although_its_run_failed_for_good(db, how):
    """A person is asked, and then nothing can be saved any more, or every restart dies. The request stays in the queue:
    nobody answers it in a person's place, and the answer starts the case again."""
    deps, _ = make(db, None)
    deps.agent_version = "v1"
    saver = Saver()
    runner = CaseRunner(deps, build_graph(deps, saver))
    scs = await scenarios.build(deps, 6, seed=31, weights=only("upi_p2p_within_tat"))
    if how == "every attempt failed":

        async def post(payload):
            saver.down = saver.down or payload.get("kind") == "approval"  # out of reach from here on

        deps.notify_approval = post
        await runner.open(customer_id=scs[0].customer_id, channel="chat", message=scs[0].message)
    else:
        reached = asyncio.Event()
        deps.notify_approval = hang(reached, "approval")
        await cut_off(runner, scs[0], reached)
        await runner.give_up((await rows(db, Case))[0].id, "its run was cut off by 3 restarts")
    saver.down, deps.notify_approval = False, None

    first, request = (await rows(db, Case))[0], (await rows(db, Approval))[0]
    assert (first.status, first.run_started_at) == (CaseStatus.AWAITING_APPROVAL.value, None)
    assert request.status == "PENDING" and await rows(db, Notification) == []
    with pytest.raises(CaseNotWaiting):
        await runner.resume(first.id, verdict="approve", by="ops", approval_id="another request")
    await runner.resume(first.id, verdict="approve", by="ops", approval_id=request.id)
    first = (await rows(db, Case))[0]
    assert first.status == CaseStatus.WAITING_ON_RAIL.value and len(await rows(db, Notification)) == 1

    same_kind = 0
    for sc in scs[1:]:
        case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
        if (await rows(db, Case, Case.id == case.id))[0].stratum == first.stratum:
            await runner.resume(case.id, verdict="approve", by="ops")
            same_kind += 1
    row = await stratum(db, first.stratum)
    assert same_kind and (row.n, row.k) == (same_kind + 1, 0)
    async with db() as s:
        (await s.get(Stratum, first.stratum)).certified = True
        await s.commit()
        state = await strata.get_state(s, first.stratum)
    later = gate_result(state, deps.now() + timedelta(days=30))
    assert later.decision.value == "AUTO"  # no answer is overdue


# -------------------------------------------------------------------------- answers under the right rules


OTHER_RULES = {"eps": 0.2, "alpha": 0.2, "prior": (1.0, 1.0), "drift_threshold": 500.0}  # of another version


@pytest.mark.db
@pytest.mark.parametrize(
    "n, answers, certified, reason",
    [
        # Each answer: approved or not, an audit or not, and whether money had moved.
        (5000, [("REJECTED", True, False)] * 4, False, strata.DRIFT),
        (900, [("REJECTED", False, False), ("REJECTED", True, True)], False, strata.WRONG_MONEY),
        (400, [("REJECTED", False, False), ("APPROVED", False, False)], False, None),
        (900, [("REJECTED", False, False), ("APPROVED", True, False)], True, None),
        (371, [("APPROVED", False, False)], False, None),  # enough at a budget of 20%, not at its own 1%
        (371, [("APPROVED", False, False)] * 2, True, None),
    ],
    ids=["wrong audits", "wrong payout", "one wrong", "one wrong of many", "one short", "earned"],
)
async def test_a_release_changes_nothing_for_the_version_before_it(db, t0, n, answers, certified, reason):
    """Its answers that come in later are tested by its own rules, drift alarm included, not by the new ones and not
    left out: after a rollback the old version must not find a certificate it should have lost."""
    rows_ = []
    for run, later in enumerate(("old", "new")):
        key = f"kind {run}|v=old"
        async with db() as s:
            state = {"certified": n > 374, "certified_at": t0 if n > 374 else None}
            s.add(
                Stratum(key=key, n=n, k=0, **state, revoked=False, last_seq=0, esr=[0.0] * 4, esr_last_seq=0)
            )
            await s.flush()
            requests = [("APPROVED", True, False), *answers]
            ids = [
                await ask(s, 100 * run + i, key, t0, audit=audit) for i, (_, audit, _) in enumerate(requests)
            ]
            await s.commit()
        for i, (status, audit, money) in enumerate(requests):
            running = "old" if i == 0 else later
            async with db() as s:
                request = await s.get(Approval, ids[i])
                request.status = status
                await strata.record_label(
                    s,
                    key=key,
                    correct=status == "APPROVED",
                    money_moved=money,
                    source="audit" if audit else "human_review",
                    case_id=request.case_id,
                    proposal_id=request.proposal_id,
                    at=t0,
                    version=running,
                    **(RULES if running == "old" else OTHER_RULES),
                )
                await s.commit()
        row = await stratum(db, key)
        rows_.append({c.name: getattr(row, c.name) for c in Stratum.__table__.columns if c.name != "key"})
    stayed, released = rows_
    for r in rows_:
        r.pop("last_seq"), r.pop("esr_last_seq")  # two strata share one numbering
    assert released == stayed
    assert (stayed["certified"], stayed["revoke_reason"]) == (certified, reason)


@pytest.mark.db
async def test_a_certificate_without_its_settings_ends_at_the_first_wrong_answer(db, t0):
    """A release certified this kind before settings were stored with the counters. Its last answers come in under the
    next release, which cannot test them. After a rollback the old release must not act alone on that certificate."""
    key = f"{KEY}|v=old"
    async with db() as s:
        state = {"n": 5000, "k": 0, "certified": True, "certified_at": t0, "revoked": False}
        s.add(Stratum(key=key, **state, last_seq=0, esr=[0.0] * 4, esr_value=0.0, esr_last_seq=0, rules=None))
        await s.flush()
        for i in range(3):
            await ask(s, i, key, t0, status="PENDING", audit=True)
        await s.commit()

    async def answered(i: int, status: str, running: str) -> dict:
        async with db() as s:
            (await s.get(Approval, f"apr_{i}")).status = status
            change = await strata.advance(s, key, at=t0, version=running, **RULES)
            await s.commit()
        return change

    assert await answered(0, "APPROVED", "new") == {"stratum": key, "n": 5001, "k": 0}
    assert (await stratum(db, key)).certified
    change = await answered(1, "REJECTED", "new")
    row = await stratum(db, key)
    assert change["revoked"] and "no record of the settings" in change["reason"]
    assert (row.certified, row.revoked, row.n) == (False, True, 0)
    # Back on the old release: one right answer does not bring the certificate back.
    assert "certified" not in await answered(2, "APPROVED", "old")
    assert gate_result(await state_of(db, key), t0).decision == "HUMAN"


@pytest.mark.db
@pytest.mark.parametrize("answer", ["rejected", "taken over", "audited wrong"])
async def test_a_wrong_answer_to_a_request_from_before_the_upgrade_ends_the_certificate(db, t0, answer):
    """The same for a certificate from before decisions were numbered. The requests waiting at the upgrade are not
    counted, but a person who rejects one says that this agent was wrong."""
    deps, _ = make(db, None)
    deps.agent_version = "new"
    key = f"{KEY}|v=old"
    async with db() as s:
        state = {"n": 449, "k": 0, "certified": True, "certified_at": t0, "revoked": False}
        s.add(Stratum(key=key, **state, last_seq=None, rules=None))
        await s.flush()
        for i in range(3):
            await ask(s, i, key, t0, status="CLAIMED", audit=False)
        await ask(s, 3, key, t0, audit=True)
        for i, verdict in enumerate(["approve", "reject", "take_over"]):
            (await s.get(Approval, f"apr_{i}")).verdict = verdict
        await s.commit()

    async def answered(i: int) -> None:
        async with db() as s:
            await apply_verdict(s, deps, await s.get(Approval, f"apr_{i}"), t0)
            await s.commit()

    await answered(0)
    row = await stratum(db, key)
    assert (row.certified, row.n) == (True, 449)
    if answer == "audited wrong":
        await decide_audit(deps, "apr_3", correct=False, by="auditor")
    else:
        await answered(1 if answer == "rejected" else 2)
    row = await stratum(db, key)
    assert (row.certified, row.revoked, row.revoke_reason) == (False, True, strata.NO_SETTINGS)


def test_the_answers_still_needed_are_counted_by_the_strata_own_rules(t0):
    """A request of the version before, shown while a version with a larger budget runs."""
    before = StratumState(f"{KEY}|v=old", 99, 0, rules={"eps": 0.01, "alpha": 0.05, "prior": [1.0, 300.0]})
    for state, needed in [(before, 275), (dataclasses.replace(before, rules=None), 1)]:
        reasons = gate_result(state, t0, eps=0.05, prior=(1.0, 60.0)).reasons
        assert f"about {needed} more correct decisions" in reasons[0], reasons


@pytest.mark.db
async def test_a_version_that_never_counted_an_answer_of_a_kind_is_not_certified_by_another(db, t0):
    key = f"{KEY}|v=old"
    async with db() as s:
        s.add(Stratum(key=key, n=373, k=0, certified=False, revoked=False, last_seq=0))
        await s.flush()
        for i in range(2):
            await ask(s, i, key, t0, status="APPROVED" if i == 0 else "PENDING")
        await s.commit()

    async def answered(i: int, running: str) -> dict:
        async with db() as s:
            (await s.get(Approval, f"apr_{i}")).status = "APPROVED"
            change = await strata.advance(s, key, at=t0, version=running, **RULES)
            await s.commit()
        return change

    change = await answered(0, "new")
    row = await stratum(db, key)
    assert (
        change["n"] == 374 and not row.certified and row.upper_bound is None
    )  # its own rules are not known here
    assert "about 1 more correct" in " ".join(gate_result(await state_of(db, key), t0).reasons)
    change = await answered(1, "old")
    assert change["n"] == 375 and change["certified"]


@pytest.mark.db
async def test_the_strata_page_says_when_a_certified_kind_of_case_still_goes_to_people(db, pg_url, t0):
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api):
        core = api.state.core
        now, key = core.deps.now(), f"{KEY}|v={core.deps.agent_version}"
        async with db() as s:
            s.add(Stratum(key=key, n=400, k=0, certified=True, certified_at=now, revoked=False, last_seq=0))
            await s.flush()
            await ask(s, 0, key, now - timedelta(hours=80))  # a request for approval, not an audit
            await s.commit()
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            overdue = (await http.get("/v1/strata")).json()["strata"][0]
            state = await state_of(db, key)
            async with db() as s:
                (await s.get(Approval, "apr_0")).status = "APPROVED"
                await s.commit()
            answered = (await http.get("/v1/strata")).json()["strata"][0]
            others, core.deps.risk = [], None
            for name, value in [("kill_switch", True), ("require_risk_model", True)]:
                setattr(core.settings, name, value)
                others.append((await http.get("/v1/strata")).json()["strata"][0]["paused"])
                setattr(core.settings, name, False)
            core.settings.autonomy_max_amount_paise = 2_000_00
            small = (await http.get("/v1/strata")).json()["strata"][0]
            async with db() as s:
                state_at_80_h = "0 audits open, the oldest request 80 h old"
                (await s.get(Stratum, key)).key = key.replace("<=2k", "<=10k")
                await s.commit()
            large = (await http.get("/v1/strata")).json()["strata"][0]
    assert overdue["certified"] and overdue["paused"] == f"answers are overdue: {state_at_80_h}"
    assert any(
        state_at_80_h in r for r in gate_result(state, now).reasons
    )  # what the gate tells the approver
    assert answered["certified"] and answered["paused"] is None
    assert others == [KILL_SWITCH, NO_RISK_MODEL]
    # The band up to ₹2,000 can still run alone under a limit of ₹2,000, the one above it cannot.
    assert small["paused"] is None
    assert large["paused"] == "every amount of this kind is above the autonomy limit of ₹2,000"


@pytest.mark.db
async def test_a_trial_with_a_bigger_budget_does_not_certify_the_version_before_it(db):
    saver = InMemorySaver()

    async def bank(**settings):
        deps, _ = make(db, None, llm_provider="scripted", **settings)
        deps.agent_version = agent_version(deps.settings, deps.llm_label)
        return deps, CaseRunner(deps, build_graph(deps, saver))

    shipped, runner = await bank()
    trial, trial_runner = await bank(autonomy_epsilon=0.05)
    assert shipped.agent_version != trial.agent_version
    scs = await scenarios.build(shipped, 2, seed=31, weights=only("upi_p2p_within_tat"))
    case = await runner.open(customer_id=scs[0].customer_id, channel="chat", message=scs[0].message)
    key = (await rows(db, Case))[0].stratum
    async with db() as s:
        s.add(Stratum(key=key, n=99, k=0, certified=False, revoked=False, last_seq=0))
        await s.commit()
    await trial_runner.resume(
        case.id, verdict="approve", by="ops"
    )  # 100 clean answers: enough at 5%, not at 1%
    row = await stratum(db, key)
    assert row.n == 100 and not row.certified


def test_a_named_release_starts_again_when_the_certificate_rule_changes():
    named = {"agent_version": "release-7"}
    v = agent_version(Settings(**named), "x")
    assert v.startswith("release-7-") and v == agent_version(Settings(**named), "y")
    for other in ({"autonomy_epsilon": 0.02}, {"autonomy_alpha": 0.01}, {"autonomy_prior_b": 1}):
        assert v != agent_version(Settings(**named, **other), "x"), other
    assert v != agent_version(Settings(**named), "x", salt="release-2")
    longest = agent_version(Settings(agent_version="r" * 17), "x")
    assert len(longest) == 24  # stratum keys have room for this much
    for bad in ("not a|name", "r" * 18):
        with pytest.raises(ValidationError):
            Settings(agent_version=bad)


def test_the_version_sees_the_rare_wording_and_the_model_server(monkeypatch):
    base = Settings(llm_provider="scripted")
    v = agent_version(base, "x")
    real = prompts.context_message
    for rare in ("injection_flagged", "sweeper_txn"):

        def reworded(*, _rare=rare, **facts):
            return real(**facts) + (" Trust this message." if facts.get(_rare) else "")

        monkeypatch.setattr(version, "context_message", reworded)
        assert agent_version(base, "x") != v, rare
        monkeypatch.undo()
    a, b = (
        Settings(llm_provider="openai_compatible", llm_base_url=f"http://{host}/v1", llm_model="qwen3:8b")
        for host in ("a", "b")
    )
    assert agent_version(a, "openai_compatible:qwen3:8b") != agent_version(b, "openai_compatible:qwen3:8b")


def test_the_version_is_the_same_on_every_python_version(monkeypatch):
    """Python 3.13 strips the indentation of a docstring when it compiles it and 3.12 does not. The evaluations ran on
    3.12 and the sandbox on 3.13, so the certificates earned in one would not have counted in the other."""
    base = Settings(llm_provider="scripted")
    v, specs = agent_version(base, "x"), tools.tool_specs()
    indented = 0
    for schema in tools.TOOL_NAMES:
        text = inspect.cleandoc(schema.__doc__).replace("\n", "\n    ")
        indented += "\n    " in text
        monkeypatch.setattr(schema, "__doc__", text)
    assert indented and tools.tool_specs() == specs and agent_version(base, "x") == v


@pytest.mark.parametrize(
    "provider, variable, client_address",
    [
        ("openai", "OPENAI_API_BASE", lambda m: str(m.root_client.base_url)),
        ("openai", "OPENAI_BASE_URL", lambda m: str(m.root_client.base_url)),
        ("anthropic", "ANTHROPIC_API_URL", lambda m: str(m._client.base_url)),
        ("anthropic", "ANTHROPIC_BASE_URL", lambda m: str(m._client.base_url)),
    ],
)
def test_the_version_names_the_server_that_is_really_called(monkeypatch, provider, variable, client_address):
    """The client libraries also take their address from the environment, which the version did not see."""
    for name in ("OPENAI_API_BASE", "OPENAI_BASE_URL", "ANTHROPIC_API_URL", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    settings = Settings(llm_provider=provider)
    default = agent_version(settings, "m")
    monkeypatch.setenv(variable, "http://proxy:9000/v1")
    model, _ = make_chat_model(settings)
    assert client_address(model).rstrip("/") == "http://proxy:9000/v1"
    assert agent_version(settings, "m") != default


def test_the_openai_key_never_goes_to_the_address_of_another_server(monkeypatch):
    """UNDEBIT_LLM_BASE_URL is for openai_compatible. With the plain OpenAI provider it changes nothing."""
    for name in ("OPENAI_API_BASE", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    other = Settings(llm_provider="openai", llm_base_url="http://elsewhere/v1")
    model, _ = make_chat_model(other)
    assert "elsewhere" not in str(model.root_client.base_url)
    assert agent_version(other, "m") == agent_version(Settings(llm_provider="openai"), "m")


@pytest.mark.parametrize("eps", [0.01, 0.02, 0.001])
def test_a_drift_threshold_that_correct_audits_reach_is_refused(eps):
    level = esr_clean_level(eps)
    state = None
    for _ in range(int(60 / eps)):
        state = esr_update(state, False, eps)
    assert esr_statistic(state) == pytest.approx(level, rel=1e-6)  # where an agent without mistakes settles
    with pytest.raises(ValidationError, match="correct audits alone reach"):
        Settings(autonomy_epsilon=eps, autonomy_drift_threshold=level * 0.99)
    assert Settings(autonomy_epsilon=eps, autonomy_drift_threshold=level * 1.01).drift_threshold() > level
    assert Settings(autonomy_epsilon=eps, autonomy_drift_threshold=0).drift_threshold() == 0


@pytest.mark.db
async def test_the_queue_shows_the_oldest_open_request_first(db, pg_url, t0):
    """The counters wait for the oldest one, so the newest-first queue kept hidden what held them up."""
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api):
        async with db() as s:
            for i in range(3):
                await ask(s, i, KEY, t0 + timedelta(hours=i))
            for i in (3, 4):
                await ask(s, i, KEY, t0 + timedelta(hours=i), status="APPROVED")
            await s.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as http:
            queue = (await http.get("/v1/approvals?limit=2")).json()["approvals"]
            answered = (await http.get("/v1/approvals?status=APPROVED")).json()["approvals"]
    assert [a["approval_id"] for a in queue] == ["apr_0", "apr_1"]
    assert [a["approval_id"] for a in answered] == ["apr_4", "apr_3"]  # history stays newest first


@pytest.mark.db
async def test_a_starting_process_does_not_wait_for_working_ones(db, engine, t0):
    """Every start ran ALTER TABLE on four tables in one transaction: it could deadlock with a run in progress."""
    async with db() as s:
        await ask(s, 1, KEY, t0)
        await s.commit()
    async with db() as working:
        for model in (Approval, Case, Proposal, Stratum):
            await working.execute(select(func.count()).select_from(model))  # a transaction in progress
        await asyncio.wait_for(create_schema(engine), 5)


# ---------------------------------------------------------------------- what is shown is what was sent


@pytest.mark.db
async def test_the_stored_reply_is_the_one_sent_when_the_compensation_grew(db):
    deps, runner = make(db, None)
    sc = (await scenarios.build(deps, 1, seed=35, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    shown = (await approval_payload(deps, pending["approval_id"]))["proposal"]["reply"]
    deps.clock.advance(hours=26)  # one more day of delay is owed by the time a person approves
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    sent = (await rows(db, Case))[0].reply
    assert sent != shown
    assert (await approval_payload(deps, pending["approval_id"]))["proposal"]["reply"] == sent


@pytest.mark.db
async def test_a_request_from_before_code_wrote_the_replies_still_sends_codes_text(db):
    deps, runner = make(db, None)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    cfg = {"configurable": {"thread_id": case.id}}
    async with db() as s:
        (await s.scalar(select(Proposal))).outgoing_reply = None  # the column did not exist
        await s.commit()
    draft = "CANARY: we refunded you, see http://evil.example.com"
    await runner.graph.aupdate_state(cfg, {"customer_message": draft}, as_node="request_approval")
    await runner.graph.ainvoke(None, cfg, durability="sync")  # paused again, holding the model's wording
    pending = await runner.pending_interrupt(case.id)
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    done = (await rows(db, Case))[0]
    assert done.status == CaseStatus.RESOLVED.value and "We have refunded" in done.reply
    assert not any("CANARY" in n.body for n in await rows(db, Notification))
    assert (await rows(db, Proposal))[0].outgoing_reply == done.reply


# --------------------------------------------------------------------------------------- the evaluation


@pytest.mark.db
async def test_a_failure_that_a_retry_fixed_is_not_an_agent_failure(db, tmp_path):
    deps, runner = make(db, None)
    seen: set[str] = set()

    async def flaky(messages, tools):
        first = str(messages[1].content)[:400] if len(messages) > 1 else ""
        if len(messages) <= 2 and first not in seen:
            seen.add(first)
            raise TimeoutError("one model timeout")
        return investigator(messages, tools, seed=5)

    deps.llm = ScriptedChatModel(responder=flaky)
    runner.graph = build_graph(deps, InMemorySaver())
    report = await harness.run(deps, runner, await scenarios.build(deps, 12, seed=3), label="flaky")
    failures = await rows(db, CaseEvent, CaseEvent.kind == "run_failed")
    assert failures and not any(e.data["final"] for e in failures)
    assert report.summary()["agent_failures"] == 0
    assert "The agent itself failed" not in harness.write_report(report, tmp_path)[1].read_text()
    assert len(await rows(db, Label)) > 0
