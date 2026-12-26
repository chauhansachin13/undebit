"""Trust over time: answers counted in decision order, the drift alarm, overdue answers, and certificates that belong
to one agent version."""

import asyncio
from dataclasses import replace as dataclass_replace
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from undebit.agent import prompts, tools, version
from undebit.agent.version import agent_version
from undebit.api.app import create_app
from undebit.autonomy import strata
from undebit.autonomy.certify import DRIFT_MULTIPLIERS, decisions_needed, esr_statistic, esr_update
from undebit.autonomy.gate import (
    GateInput,
    StratumState,
    decide,
    held_back,
    least_amount,
    split_version,
    stratum_key,
)
from undebit.config import Settings
from undebit.db.models import Approval, Case, Stratum
from undebit.domain import Decision, rupees
from undebit.evals import harness, scenarios
from undebit.llm.scripted import make_scripted_model
from undebit.policy import engine

from .decisions import ask
from .test_api import settings_for
from .test_e2e import intent_model, make  # noqa: F401

KEY = "upi.p2p_not_credited|CLOSE_NO_ACTION|<=2k"
RULES = {"eps": 0.01, "alpha": 0.05, "prior": (1.0, 300.0), "drift_threshold": 2000.0}


async def answer(db, i: int, status: str, at, *, key: str = KEY) -> dict:
    async with db() as s:
        (await s.get(Approval, f"apr_{i}")).status = status
        change = await strata.advance(s, key, at=at, **RULES)
        await s.commit()
    return change


async def stratum(db, key: str = KEY) -> Stratum:
    async with db() as s:
        return await s.get(Stratum, key)


# ------------------------------------------------------------------------------------------- decision order


@pytest.mark.db
async def test_answers_count_in_decision_order_whatever_order_they_come_in(db, t0):
    async with db() as s:
        for i in range(3):
            await ask(s, i, KEY, t0)
        await s.commit()
    change = await answer(db, 1, "APPROVED", t0)  # the second decision is answered first
    assert change["n"] == 0, "it waits for the first one"
    change = await answer(db, 0, "REJECTED", t0)
    assert (change["n"], change["k"]) == (2, 1)  # then both count, the wrong one included
    change = await answer(db, 2, "TAKEN_OVER", t0)
    assert (change["n"], change["k"]) == (
        3,
        2,
    )  # a proposal a person took over did not pass: it counts as wrong


@pytest.mark.db
async def test_a_reset_leaves_out_answers_to_earlier_decisions(db, t0):
    async with db() as s:
        s.add(Stratum(key=KEY, n=400, k=0, certified=True, revoked=False, certified_at=t0, last_seq=0))
        await s.flush()
        await ask(s, 0, KEY, t0, audit=True)  # an audit nobody has answered yet
        await ask(s, 1, KEY, t0, audit=True)
        await s.commit()
    async with db() as s:
        (await s.get(Approval, "apr_1")).status = "REJECTED"
        change = await strata.record_label(
            s,
            key=KEY,
            correct=False,
            money_moved=True,
            source="audit",
            case_id="case_1",
            proposal_id="prop_1",
            at=t0,
            **RULES,
        )
        await s.commit()
    assert change["revoked"] and change["reason"] == strata.WRONG_MONEY  # zero tolerance acts out of order
    change = await answer(db, 0, "REJECTED", t0)
    assert (change["n"], change["k"]) == (0, 0)  # the old audit belongs to the attempt that ended
    async with db() as s:
        await ask(s, 2, KEY, t0)
        await s.commit()
    assert (await answer(db, 2, "APPROVED", t0))["n"] == 1  # the new attempt counts new decisions only


@pytest.mark.db
async def test_requests_are_numbered_in_the_order_they_become_visible(db, t0):
    first_inserted, second_started = asyncio.Event(), asyncio.Event()

    async def first():
        async with db() as s:
            await strata.number_in_order(s)
            await ask(s, 1, KEY, t0)
            first_inserted.set()
            await second_started.wait()
            await asyncio.sleep(0.2)  # the second one is waiting for this transaction now
            await s.commit()

    async def second():
        await first_inserted.wait()
        async with db() as s:
            second_started.set()
            await strata.number_in_order(s)
            async with db() as other:  # the first request is visible before this one gets a number
                assert await other.get(Approval, "apr_1") is not None
            await ask(s, 2, KEY, t0)
            await s.commit()

    await asyncio.wait_for(asyncio.gather(first(), second()), 10)
    async with db() as s:
        seqs = dict((await s.execute(select(Approval.id, Approval.seq))).all())
    assert seqs["apr_1"] < seqs["apr_2"]


# ----------------------------------------------------------------------------------------------- drift alarm


async def certified_with_history(db, t0, *, n: int = 2000) -> None:
    async with db() as s:
        s.add(
            Stratum(
                key=KEY,
                n=n,
                k=0,
                certified=True,
                revoked=False,
                certified_at=t0,
                last_seq=0,
                esr=[0.0] * len(DRIFT_MULTIPLIERS),
                esr_value=0.0,
                esr_last_seq=0,
            )
        )
        await s.commit()


@pytest.mark.db
async def test_the_drift_alarm_stops_a_long_certified_stratum_after_a_run_of_wrong_audits(db, t0):
    await certified_with_history(db, t0)
    outcome = [False] * 60 + [True] * 3
    state: list[float] | None = None
    for i, wrong in enumerate(outcome):
        async with db() as s:
            await ask(s, i, KEY, t0, audit=True)
            await s.commit()
        change = await answer(db, i, "REJECTED" if wrong else "APPROVED", t0)
        state = esr_update(state, wrong, 0.01)
        if i < len(outcome) - 1:
            assert "revoked" not in change and change["detector"] == round(esr_statistic(state), 1)
    # 60 correct audits settle the statistic near 45; two wrong in a row reach about 645, three about 4,095.
    assert change["revoked"] and change["reason"] == strata.DRIFT and change["detector"] > 2000
    row = await stratum(db)
    assert (row.n, row.k, row.certified, row.esr) == (0, 0, False, None)


@pytest.mark.db
async def test_the_drift_alarm_reads_only_audits_and_only_in_order(db, t0):
    await certified_with_history(db, t0)
    async with db() as s:
        await ask(s, 0, KEY, t0)  # a decision a person made (a risky one, say): not a random sample
        await ask(s, 1, KEY, t0, audit=True)
        await ask(s, 2, KEY, t0, audit=True)
        await s.commit()
    assert (await answer(db, 2, "APPROVED", t0)).get("detector") == 0.0  # audit 1 is still open: it waits
    await answer(db, 0, "REJECTED", t0)
    change = await answer(db, 1, "APPROVED", t0)
    expected = esr_update(esr_update(None, False, 0.01), False, 0.01)
    assert change["detector"] == round(
        esr_statistic(expected), 1
    )  # two correct audits; the rejection never fed it
    assert (change["n"], change["k"]) == (2003, 1)  # the certificate counts every decision, as before


@pytest.mark.db
async def test_the_drift_alarm_starts_with_the_first_audit_after_certification(db, t0):
    async with db() as s:
        s.add(Stratum(key=KEY, n=373, k=0, certified=False, revoked=False, last_seq=0))
        await s.flush()
        await ask(s, 0, KEY, t0, audit=True)
        await ask(s, 1, KEY, t0)
        await s.commit()
    assert (await answer(db, 1, "APPROVED", t0))["n"] == 373  # audit 0 is open
    change = await answer(db, 0, "APPROVED", t0)
    assert change["certified"] and change["n"] == 375  # 374 clean answers are enough with the tuned prior
    row = await stratum(db)
    assert row.esr == [0.0] * 4 and row.esr_last_seq == row.last_seq  # earlier audits never reach the alarm


# ------------------------------------------------------------------------------------------ overdue answers


def gate_input(state: StratumState) -> GateInput:
    return GateInput(
        guardrail_ok=True,
        escalate_only=False,
        route="failed_transfer",
        injection_flagged=False,
        money_total_paise=0,
        stratum=state,
        risk_score=0.01,
    )


def gate_result(state: StratumState, now, **limits):
    rules = {"eps": 0.01, "alpha": 0.05, "prior": (1.0, 300.0)}
    return decide(
        gate_input(state),
        max_amount_paise=10**9,
        risk_threshold=0.25,
        audit_rate=0.0,
        now=now,
        **{**rules, "max_pending_audits": 25, "max_answer_age_hours": 72.0, **limits},
    )


def test_overdue_answers_pause_a_certified_stratum(t0):
    ok = StratumState(KEY + "|v=abc", 500, 0, certified=True, pending_audits=25, oldest_pending_at=t0)
    assert gate_result(ok, t0 + timedelta(hours=72)).decision == Decision.AUTO  # at the limits
    late = gate_result(ok, t0 + timedelta(hours=73))
    assert late.decision == Decision.HUMAN and "overdue" in late.reasons[0]
    assert "v=abc" not in late.reasons[0]  # people read the kind of case, not the version
    crowded = StratumState(KEY, 500, 0, certified=True, pending_audits=26, oldest_pending_at=t0)
    assert gate_result(crowded, t0).decision == Decision.HUMAN
    assert (
        gate_result(crowded, t0 + timedelta(days=90), max_pending_audits=0, max_answer_age_hours=0).decision
        == Decision.AUTO
    )


@pytest.mark.db
@pytest.mark.parametrize(
    "limit, kind, paused",
    [
        (0, "CLOSE_NO_ACTION|<=2k", False),  # pays nothing, so no limit is too low for it
        (0, "REVERSE_DEBIT|<=2k", True),  # a refund is never ₹0
        (1, "REVERSE_DEBIT|<=2k", False),
        (100_00, "PAY_COMPENSATION|<=2k", False),  # one day's compensation is ₹100
        (99_99, "PAY_COMPENSATION|<=2k", True),
        (100_00, "PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=2k", True),  # ₹100 and a refund
        (100_01, "PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=2k", False),
        (2_000_00, "PAY_COMPENSATION+REVERSE_DEBIT|<=10k", True),
        (2_000_01, "PAY_COMPENSATION+REVERSE_DEBIT|<=10k", False),
        (
            2_050_00,
            "PAY_COMPENSATION|<=10k",
            True,
        ),  # compensation alone is whole days: ₹2,100 is the least here
        (2_100_00, "PAY_COMPENSATION|<=10k", False),
        (10_099_99, "PAY_COMPENSATION|<=1L", True),
        (10_100_00, "PAY_COMPENSATION|<=1L", False),
    ],
)
def test_a_kind_whose_least_payment_is_above_the_limit_is_shown_as_paused(t0, limit, kind, paused):
    """With a limit of ₹0 or ₹50 the Autonomy page called kinds of case "Autonomous" of which the gate sent every single
    case to a person: the lowest amount band starts at nothing, but a kind that pays cannot pay nothing."""
    state = StratumState(f"upi.p2p_not_credited|{kind}|v=abc", 500, 0, certified=True)
    limits = {"max_amount_paise": limit, "max_pending_audits": 25, "max_answer_age_hours": 72.0}
    why = held_back(
        state, t0, kill_switch=False, risk_model_missing=False, compensation_per_day_paise=100_00, **limits
    )
    expected = f"every amount of this kind is above the autonomy limit of {rupees(limit)}" if paused else None
    assert why == expected
    # And the gate says the same of the least amount that such a case can pay.
    least = dataclass_replace(gate_input(state), money_total_paise=least_amount(state.key, 100_00))
    rules = {"eps": 0.01, "alpha": 0.05, "prior": (1.0, 300.0), "risk_threshold": 0.25, "audit_rate": 0.0}
    alone = decide(least, now=t0, **rules, **limits).decision == Decision.AUTO
    assert alone is not paused


async def test_the_state_knows_its_open_audits_and_longest_wait(db, t0):
    async with db() as s:
        await ask(s, 0, KEY, t0, audit=True)
        await ask(s, 1, KEY, t0 - timedelta(hours=5))
        await ask(s, 2, KEY, t0, status="APPROVED", audit=True)
        await s.commit()
    async with db() as s:
        state = await strata.get_state(s, KEY)
    assert state.pending_audits == 1 and state.oldest_pending_at == t0 - timedelta(hours=5)


# ------------------------------------------------------------------------------------------- agent versions


def test_the_version_follows_what_the_agent_is_not_how_it_is_simulated(monkeypatch):
    base = Settings(llm_provider="scripted")
    v = agent_version(base, "scripted-investigator(chaos=0.0)")
    assert v == agent_version(base, "scripted-investigator(chaos=0.0)") and len(v) == 12
    assert v == agent_version(
        Settings(llm_provider="scripted", chaos_rate=0.5), "scripted-investigator(chaos=0.5)"
    )
    assert v != agent_version(base, "scripted-investigator(chaos=0.0)", salt="release-2")
    for other in (
        {"max_replans": 2},
        {"autonomy_epsilon": 0.02},
        {"autonomy_alpha": 0.01},
        {"autonomy_prior_b": 1},
    ):
        assert v != agent_version(Settings(llm_provider="scripted", **other), "x"), other
    real = Settings(llm_provider="openai_compatible", llm_base_url="http://x", llm_model="m")
    assert agent_version(real, "openai_compatible:a") != agent_version(real, "openai_compatible:b")
    monkeypatch.setattr(version, "SYSTEM_PROMPT", prompts.SYSTEM_PROMPT + " Be brief.")
    assert v != agent_version(base, "x")
    monkeypatch.undo()
    monkeypatch.setattr(version, "tool_specs", lambda: tools.tool_specs()[:-1])
    assert v != agent_version(base, "x")
    monkeypatch.undo()
    monkeypatch.setattr(version, "pack_digest", lambda name: engine.pack_digest(name) + "x")
    assert v != agent_version(base, "x")


def test_stratum_keys_carry_the_version():
    base = stratum_key("r", ["B", "A"], 0)
    keyed = stratum_key("r", ["B", "A"], 0, "abc123")
    assert (
        keyed == base + "|v=abc123"
        and split_version(keyed) == (base, "abc123")
        and split_version(base) == (base, None)
    )


@pytest.mark.db
async def test_a_new_agent_version_starts_without_certificates(db, intent_model, monkeypatch):
    real_state = strata.get_state

    async def certified_for_a(session, key):  # version A has earned everything
        if split_version(key)[1] == "A":
            return StratumState(key, 2000, 0, certified=True)
        return await real_state(session, key)

    monkeypatch.setattr(strata, "get_state", certified_for_a)
    only = {k: int(k == "upi_p2p_breached") for k in scenarios.WEIGHTS}
    for ver, expected in (("A", "AUTO"), ("B", "HUMAN")):
        deps, runner = make(db, intent_model)
        deps.agent_version = ver
        sc = (
            await scenarios.build(
                deps, 1, seed=31 + (ver == "B"), weights=only, start_index=500 * (ver == "B")
            )
        )[0]
        case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
        async with db() as s:
            view = await s.get(Case, case.id)
        assert view.decision == expected, ver
        if ver == "B":
            pending = await runner.pending_interrupt(case.id)
            async with db() as s:
                approval = await s.get(Approval, pending["approval_id"])
            assert any("not certified yet" in r for r in approval.reasons)


@pytest.mark.db
async def test_strata_are_listed_for_the_running_version(db, pg_url, t0):
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api):
        v = api.state.core.deps.agent_version
        async with db() as s:
            for key in (KEY, f"{KEY}|v=old", f"{KEY}|v={v}"):
                s.add(Stratum(key=key, n=10, k=0, certified=False, revoked=False))
            await s.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as http:
            body = (await http.get("/v1/strata")).json()
            everything = (await http.get("/v1/strata?all_versions=true")).json()
    assert body["agent_version"] == v and [r["stratum"] for r in body["strata"]] == [f"{KEY}|v={v}"]
    assert body["strata"][0]["kind"] == KEY and body["drift_threshold"] == 2000
    assert body["clean_answers_needed"] == decisions_needed(0, 0.01, 0.05, 1.0, 300.0) == 374
    assert len(everything["strata"]) == 3


# ---------------------------------------------------------------------------------- the evaluation's switch


@pytest.mark.db
async def test_an_evaluation_can_swap_the_agent_part_way(db, intent_model, monkeypatch, tmp_path):
    real_state = strata.get_state

    async def certified_for_first_agent(session, key):
        if split_version(key)[1] == "first":
            return StratumState(key, 2000, 0, certified=True)
        return await real_state(session, key)

    monkeypatch.setattr(strata, "get_state", certified_for_first_agent)
    runs = {}
    for mode, new_version in (("drift", "first"), ("release", "second")):
        deps, runner = make(db, intent_model)
        deps.agent_version = "first"
        start = 1000 * (mode == "release")
        scs = await scenarios.build(deps, 30, seed=5, start_index=start)
        new = make_scripted_model(0.0, kinds=("wrong_txn",))
        switch = harness.Switch(15, mode, new, new.model_name, new_version)
        runs[mode] = await harness.run(deps, runner, scs, label=f"switch-{mode}", switch=switch)
    drift, release = runs["drift"].after_switch, runs["release"].after_switch
    assert drift["cases"] == release["cases"] == 15
    assert drift["autonomous"] > 0  # a silent change keeps the old certificates
    assert release["autonomous"] == 0  # a release has to earn its own
    assert "After the switch" in harness.write_report(runs["release"], tmp_path)[1].read_text()


def test_unknown_planted_mistakes_are_refused():
    with pytest.raises(ValueError, match="unknown planted mistakes"):
        make_scripted_model(0.1, kinds=("typo",))


@pytest.mark.db
async def test_a_model_that_cannot_be_called_is_not_reported_as_a_careful_one(db, intent_model, tmp_path):
    # Seen live: every call to a hosted model failed with 401 and the report read "0 wrong", as if the model were
    # merely cautious.
    class Unreachable:
        def bind_tools(self, *_args, **_kwargs):
            return self

        async def ainvoke(self, *_args, **_kwargs):
            raise RuntimeError("401 Access denied")

    deps, runner = make(db, intent_model)
    deps.llm = Unreachable()
    scs = await scenarios.build(deps, 12, seed=8)
    report = await harness.run(deps, runner, scs, label="unreachable")
    failed = [r for r in report.results if r.agent_failed]
    assert failed and all(r.status == "ESCALATED" for r in failed)
    assert report.summary()["agent_failures"] == len(failed)
    assert "The agent itself failed" in harness.write_report(report, tmp_path)[1].read_text()


@pytest.mark.db
async def test_a_wrong_payout_does_not_wipe_the_record_of_a_stratum_without_autonomy(db, t0):
    """The stratum lost its certificate, then an audit of an earlier payout comes back wrong: it already has no
    autonomy to take away, and starting it afresh would forget its mistakes."""
    async with db() as s:
        s.add(Stratum(key=KEY, n=500, k=2, certified=False, revoked=False, last_seq=0))
        await s.flush()
        await ask(s, 0, KEY, t0, audit=True)
        await s.commit()
    async with db() as s:
        (await s.get(Approval, "apr_0")).status = "REJECTED"
        change = await strata.record_label(
            s,
            key=KEY,
            correct=False,
            money_moved=True,
            source="audit",
            case_id="case_0",
            proposal_id="prop_0",
            at=t0,
            **RULES,
        )
        await s.commit()
    assert "revoked" not in change and (change["n"], change["k"]) == (501, 3)
    row = await stratum(db)
    assert (row.n, row.k, row.certified) == (501, 3, False)
