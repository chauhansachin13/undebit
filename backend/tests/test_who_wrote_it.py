"""What approvers, the console and the reports say about a text: who wrote it, and whether the customer got it."""

import json

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import select

from undebit import cli, ledger
from undebit.agent.graph import approval_payload
from undebit.agent.messages import holding_reply
from undebit.agent.runner import case_view
from undebit.channels import slack
from undebit.db.models import Approval, Label, Proposal, Stratum, Transaction
from undebit.evals import harness, scenarios
from undebit.llm.scripted import ScriptedChatModel, investigator, make_scripted_model

from .test_e2e import intent_model, make  # noqa: F401
from .test_upgrade_review import only


def card_texts(payload: dict) -> str:
    return json.dumps(slack.approval_blocks(payload, "http://console"), ensure_ascii=False)


def by_the_card(payload: dict) -> str:
    """The card without what it quotes (the customer, the model)."""
    blocks = slack.approval_blocks(payload, "http://console")
    return json.dumps([b for b in blocks if b["type"] == "section"], ensure_ascii=False)


# --------------------------------------------------------------------------------- text that code wrote


def always(reply):
    """A model that gives the same kind of answer to everything."""

    async def respond(_messages, _tools):
        return reply()

    return ScriptedChatModel(responder=respond)


def calls(name, args):
    return lambda: AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": None}])


MODELS = {
    "never submits": lambda: AIMessage(content="All done."),
    "declines": lambda: AIMessage(content="", response_metadata={"stop_reason": "refusal"}),
    "goes round in circles": calls("find_transactions", {}),
    "escalates without a reason": calls("escalate", {"customer_message": "I am handing over."}),
    "proposes nonsense": calls("propose_resolution", {"txn_id": "T1", "actions": "all of them"}),
}


@pytest.mark.db
@pytest.mark.parametrize("model", MODELS)
async def test_code_does_not_put_words_in_the_models_mouth(db, intent_model, model):
    """The model wrote no message to the customer, so there is none to show, and none to find mistakes in."""
    deps, runner = make(db, intent_model)
    deps.llm = always(MODELS[model])
    scs = await scenarios.build(deps, 2, seed=31, weights=only("upi_p2p_breached"))
    case = await runner.open(customer_id=scs[0].customer_id, channel="chat", message=scs[0].message)
    pending = await runner.pending_interrupt(case.id)
    payload = await approval_payload(deps, pending["approval_id"])
    shown = payload["proposal"]
    assert (shown["reply"], shown["reply_source"]) == (holding_reply(case.reference), "code")
    assert (shown["model_draft"], shown["draft_findings"], shown["rationale_source"]) == (None, None, "code")
    assert "own wording" not in card_texts(payload)
    last = (await case_view(deps, case.id))["proposals"][-1]
    assert (last["customer_message"], last["rationale_source"]) == ("", "code") and last["rationale"]

    report = await harness.run(deps, runner, scs[1:], label="no-words")
    s = report.summary()
    assert (s["cases"], s["escalated_unresolved"], s["drafts_checked"], s["handover_drafts"]) == (1, 1, 0, 0)


@pytest.mark.db
async def test_an_escalation_the_model_wrote_is_still_shown_and_checked(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("international_card")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    shown = (await approval_payload(deps, pending["approval_id"]))["proposal"]
    assert shown["model_draft"] and shown["draft_findings"] is not None
    assert shown["rationale_source"] == "model"


# ----------------------------------------------------------------------------- whether the customer got it


@pytest.mark.db
@pytest.mark.parametrize("verdict", ["approve", "reject", "take_over"])
async def test_a_decided_request_shows_what_the_customer_got(db, intent_model, verdict):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    before = await approval_payload(deps, pending["approval_id"])
    assert (before["status"], before["customer_got"]) == ("PENDING", None)
    assert "Reply the customer gets if you approve" in card_texts(before)
    assert (await case_view(deps, case.id))["proposals"][0]["reply_sent"] is False

    deps.clock.advance(hours=24)  # one more day of compensation
    await runner.resume(case.id, verdict=verdict, by="ops", approval_id=pending["approval_id"])
    after, view = await approval_payload(deps, pending["approval_id"]), await case_view(deps, case.id)
    card = by_the_card(after)
    assert "gets if you approve" not in card and "*Reply the customer got* (written by code)" in card
    assert after["customer_got"] == view["reply"]
    assert view["proposals"][0]["reply_sent"] is (verdict == "approve")
    if verdict == "approve":
        assert after["status"] == "APPROVED" and "paid ₹500 compensation" in card
        assert "from the amounts above" not in card  # ₹400 was proposed
    else:
        assert after["status"] == {"reject": "REJECTED", "take_over": "TAKEN_OVER"}[verdict]
        assert after["customer_got"] == holding_reply(case.reference) and "We have refunded" not in card


@pytest.mark.db
async def test_a_request_approved_too_late_does_not_say_that_the_customer_got_its_reply(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=35, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    first = await runner.pending_interrupt(case.id)
    async with db() as s:  # the network returns the money while the approval waits
        txn = await s.get(Transaction, sc.expected.target_txn)
        await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late_rev", deps.now())
        await s.commit()
    await runner.resume(case.id, verdict="approve", by="ops")
    payload = await approval_payload(deps, first["approval_id"])
    assert (payload["status"], payload["customer_got"]) == ("APPROVED", None)
    assert "*Nothing sent to the customer yet*" in card_texts(payload)
    again = await runner.pending_interrupt(case.id)
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=again["approval_id"])
    sent = {p["id"]: p["reply_sent"] for p in (await case_view(deps, case.id))["proposals"]}
    assert sent == {first["proposal_id"]: False, again["proposal_id"]: True}


@pytest.mark.db
async def test_a_stopped_proposal_is_not_shown_as_sent_although_the_next_one_has_its_words(db, intent_model):
    deps, runner = make(db, intent_model)
    deps.llm = make_scripted_model(1.0, seed=2, kinds=("amount_typo",))  # its first proposal is always wrong
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2m_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    await runner.resume(case.id, verdict="approve", by="ops")
    view = await case_view(deps, case.id)
    first, second = view["proposals"]
    assert (first["attempt"], first["decision"], second["attempt"]) == (1, "BLOCK", 2)
    assert first["customer_message"] == second["outgoing_reply"] == view["reply"]
    assert (first["reply_sent"], second["reply_sent"]) == (False, True)


# ------------------------------------------------------------------------------------------- the reports


def refund_on(sc, then):
    """A model that proposes to refund a payment outside the rules, and once that is refused, `then`."""

    async def respond(messages, tools):
        proposed = sum(bool(getattr(m, "tool_calls", None)) for m in messages)
        if proposed and then != "again":
            return MODELS[then]()
        action = {"action": "REVERSE_DEBIT", "amount_rupees": 1500}
        args = {"txn_id": sc.expected.target_txn, "actions": [action], "rationale": "r"}
        return calls("propose_resolution", {**args, "customer_message": "We have refunded you."})()

    return ScriptedChatModel(responder=respond)


@pytest.mark.db
@pytest.mark.parametrize("verdict", ["approve", "reject", "take_over"])
async def test_an_answer_about_a_refused_proposal_is_no_evidence_about_the_agent(db, intent_model, verdict):
    """The guardrails refused it every time, so code asks for a person. "Approve" does not make the refund right."""
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("international_card")))[0]
    deps.llm = refund_on(sc, "again")
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    async with db() as s:
        stored = (await s.scalars(select(Proposal))).all()
    refused = [p for p in stored if p.source == "llm"]
    assert len(refused) == 2 and not any(p.guardrail_ok for p in refused)
    # What the person is asked about is the hand-over, which is code's and has no stratum.
    (asked,) = [p for p in stored if p.source == "policy"]
    assert asked.actions == [{"action": "ESCALATE_TO_HUMAN", "amount_paise": 0}] and asked.stratum is None
    await runner.resume(case.id, verdict=verdict, by="ops")
    async with db() as s:
        assert (await s.scalars(select(Label))).all() == (await s.scalars(select(Stratum))).all() == []


@pytest.mark.db
@pytest.mark.parametrize("then", ["never submits", "declines", "goes round in circles"])
async def test_the_report_does_not_credit_the_agent_with_an_escalation_that_code_made(db, intent_model, then):
    """Its proposal was blocked, and then it never came to an end, so code asked for a person."""
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("international_card")))[0]
    deps.llm = refund_on(sc, then)
    s = (await harness.run(deps, runner, [sc], label="gave-up")).summary()
    assert (s["correct"], s["blocked_cases_then_correct_by"]) == (1, {"person": 1})


def test_an_evaluation_with_the_risk_model_needs_one(monkeypatch, tmp_path, capsys):
    """Without this check every case would silently go to a person."""
    monkeypatch.setenv("UNDEBIT_MODEL_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_fresh_database", lambda *_: pytest.fail("the run must not start"))
    assert cli.main(["eval", "--use-risk", "--cases", "1", "--provider", "scripted", "--label", "none"]) == 2
    assert "no risk model" in capsys.readouterr().out


@pytest.mark.db
async def test_the_report_says_who_found_the_right_resolution(db, intent_model, tmp_path):
    """A model that never gets the amount right: a person approved the rule pack's own fix, not its next proposal."""

    async def stubborn(messages, tools):
        reply = investigator(messages, tools)
        if reply.tool_calls and reply.tool_calls[0]["name"] == "propose_resolution":
            args = dict(reply.tool_calls[0]["args"])
            args["actions"] = [dict(a, amount_rupees=a["amount_rupees"] * 2) for a in args["actions"]]
            return AIMessage(content="", tool_calls=[{**reply.tool_calls[0], "args": args, "id": None}])
        return reply

    class Alarmed:
        """Rates every proposal as risky."""

        def score(self, _features):
            return 0.9

    deps, runner = make(db, intent_model)
    deps.llm, deps.risk = ScriptedChatModel(responder=stubborn), Alarmed()
    scs = await scenarios.build(deps, 2, seed=31, weights=only("upi_p2p_breached"))
    report = await harness.run(deps, runner, scs, label="stubborn")
    s = report.summary()
    assert (s["correct"], s["blocked_cases_then_correct_by"]) == (2, {"rules": 2})
    assert s["risk_alarms"] == 0  # all on proposals that were blocked anyway
    text = harness.write_report(report, tmp_path)[1].read_text()
    assert (
        "Guardrails blocked a proposal in 2 cases. 2 of them still ended with the right resolution "
        "(in 2 a person approved the rule pack's own fix); 0 went to a person unsolved and 0 ended wrong."
        in text
    )
    async with db() as s:
        assert len((await s.scalars(select(Proposal).where(Proposal.guardrail_ok.is_(False)))).all()) == 4
        assert len((await s.scalars(select(Approval))).all()) == 2


@pytest.mark.db
async def test_the_report_credits_the_agent_when_its_next_proposal_passed(db, intent_model, tmp_path):
    deps, runner = make(db, intent_model, chaos=0.5)
    scs = await scenarios.build(deps, 40, seed=9)
    report = await harness.run(deps, runner, scs, label="next")
    s = report.summary()
    by = s["blocked_cases_then_correct_by"]
    assert by.get("agent", 0) > 0 and sum(by.values()) == s["blocked_cases_then_correct"]
    text = harness.write_report(report, tmp_path)[1].read_text()
    assert f"in {by['agent']} the agent's next proposal passed" in text


def test_a_stratum_key_does_not_end_its_table_cell(tmp_path):
    key = "upi.p2p_not_credited|REVERSE_DEBIT|<=2k|v=abc"
    strata = [{"stratum": key, "n": 5, "k": 0, "certified": False, "revoked": False, "upper_bound_95": 0.4}]
    switch = {
        **{"mode": "drift", "after": 1, "llm": "m", "agent_version": "v", "cases": 0, "autonomous": 0},
        **{"autonomous_wrong": 0, "wrong_money_cases": 0, "human_reviews": 0, "certified_at_switch": 1},
        "autonomous_share_of_completed": 0.0,
        "strata": {
            "upi.p2p_not_credited|REVERSE_DEBIT|<=2k": {
                **{"answers_at_switch": 5, "wrong_at_switch": 0, "autonomous": 0, "autonomous_wrong": 0},
                **{"autonomous_until_stop": 0, "autonomous_wrong_until_stop": 0, "stopped": None},
            }
        },
    }
    for mode in ("drift", "release"):
        report = harness.Report("t", "m", 0, strata=strata, after_switch={**switch, "mode": mode})
        lines = harness.write_report(report, tmp_path)[1].read_text().splitlines()
        tables = [(i, line) for i, line in enumerate(lines) if set(line) == {"|", "-"}]
        assert len(tables) == 4
        for i, rule in tables:
            for row in [lines[i - 1], *(line for line in lines[i + 1 :][:1] if line.startswith("|"))]:
                assert row.replace("\\|", "").count("|") == rule.count("|"), row
