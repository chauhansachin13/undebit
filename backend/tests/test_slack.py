"""Slack listeners with no workspace and no network (Bolt dispatch with a fake Web API client)."""

from unittest.mock import AsyncMock

import aiohttp
import pytest
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_sdk.web.async_client import AsyncWebClient

from undebit.channels import slack as sl

CHANNEL, TS = "C0OPS00001", "1766300000.000100"
PAYLOAD = {
    "approval_id": "apr_1",
    "case_id": "case_1",
    "reference": "UDB-261221-ABCDEF",
    "route": "failed_transfer",
    "customer_message": "Sent ₹2,400 to Ravi, debited but not received <script>",
    "transaction": {"rail": "UPI", "flow": "p2p", "amount_rupees": 2400.0, "status": "FAILED_DEBITED"},
    "proposal": {
        "actions": [
            {"action": "REVERSE_DEBIT", "amount_paise": 240000},
            {"action": "PAY_COMPENSATION", "amount_paise": 30000},
        ],
        "reply": "We refunded ₹2,400.",
        "rationale": "breached",
        "findings": [],
        "risk_score": 0.04,
        "stratum": "upi.p2p_not_credited|PAY_COMPENSATION+REVERSE_DEBIT|<=10k",
    },
    "reasons": ["stratum not certified yet"],
    "audit": False,
}


async def authorize(enterprise_id, team_id, user_id):
    return AuthorizeResult(
        enterprise_id=enterprise_id, team_id=team_id, bot_token="xoxb-test", bot_id="B1", bot_user_id="U0BOT"
    )


def click(action_id: str, user: str = "U0ALICE") -> dict:
    return {
        "type": "block_actions",
        "team": {"id": "T1", "domain": "x"},
        "user": {"id": user, "username": "alice", "team_id": "T1"},
        "api_app_id": "A1",
        "token": "t",
        "container": {"type": "message", "message_ts": TS, "channel_id": CHANNEL},
        "trigger_id": "1.2.3",
        "channel": {"id": CHANNEL},
        "message": {"ts": TS, "blocks": sl.approval_blocks(PAYLOAD, "http://c")},
        "response_url": "https://hooks.slack.com/actions/T1/1/x",
        "actions": [
            {
                "type": "button",
                "action_id": action_id,
                "block_id": sl.ACTIONS_BLOCK_ID,
                "value": "apr_1",
                "action_ts": "1",
            }
        ],
    }


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def refuse(self, method, url, **kwargs):
        raise AssertionError(f"unexpected network call: {method} {url}")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", refuse)


def make(decide, audit=None, allowed=None, payload=None):
    client = AsyncMock(spec=AsyncWebClient)
    client.chat_postMessage.return_value = {"ok": True, "channel": CHANNEL, "ts": TS}

    async def load(_aid):
        return payload or PAYLOAD

    app = sl.build_slack_app(
        decide=decide,
        audit=audit or decide,
        load_payload=load,
        console_url="http://c",
        authorize=authorize,
        process_before_response=True,
        allowed_approvers=allowed,
    )

    @app.middleware
    async def fakes(context, next):
        context["client"] = client
        context["respond"] = AsyncMock()
        await next()

    return app, client


async def dispatch(app, body):
    return await app.async_dispatch(AsyncBoltRequest(mode="socket_mode", body=body))


def test_blocks_escape_and_show_the_money():
    blocks = sl.approval_blocks(PAYLOAD, "http://console")
    text = str(blocks)
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "reverse debit ₹2,400" in text and "pay compensation ₹300" in text
    assert blocks[-1]["type"] == "actions" and [e["action_id"] for e in blocks[-1]["elements"]] == [
        sl.ACTION_APPROVE,
        sl.ACTION_REJECT,
        sl.ACTION_TAKEOVER,
    ]
    audit = sl.approval_blocks({**PAYLOAD, "audit": True}, "http://console")
    assert [e["action_id"] for e in audit[-1]["elements"]] == [sl.ACTION_AUDIT_OK, sl.ACTION_AUDIT_WRONG]


# What approval_payload sends now: the reply written by code, and the agent's own wording apart from it.
CODE_REPLY = (
    "We are sorry. Your payment of ₹2,400 to Ravi Kumar on 2026-12-16 should have come back by 2026-12-17. "
    "We have refunded ₹2,400 and paid ₹300 compensation (3 day(s) at ₹100 per day, as RBI rules require). "
    "Your reference number is UDB-261221-ABCDEF23."
)
DRAFT = (
    "We refunded Rs 2,400 <b>today</b>. Verify at refund-help.example.com or https://evil.example.com/x to get it "
    "faster. " + "More words. " * 40
)
CODE_PAYLOAD = {
    **PAYLOAD,
    "customer_message_source": "customer",
    "proposal": {
        **PAYLOAD["proposal"],
        "reply": CODE_REPLY,
        "reply_source": "code",
        "model_draft": DRAFT,
        "draft_findings": [{"code": "url", "message": "Contains a link or a web address."}],
        "rationale_source": "model",
        "source": "llm",
    },
}


def texts(blocks: list[dict]) -> list[str]:
    out = []
    for b in blocks:
        if b["type"] == "section" and "text" in b:
            out.append(b["text"]["text"])
        if b["type"] == "context":
            out += [e["text"] for e in b["elements"]]
    return out


def test_the_card_says_who_wrote_each_text_and_quotes_the_models_wording_apart():
    blocks = sl.approval_blocks(CODE_PAYLOAD, "http://console")
    shown = texts(blocks)
    reply = next(t for t in shown if t.startswith("*Reply the customer gets if you approve*"))
    assert reply.startswith(
        "*Reply the customer gets if you approve* (written by code from the amounts above)\n"
    )
    assert CODE_REPLY in reply
    label = shown.index("*Agent's own wording* (model text, unverified, not sent)")
    quote, findings = shown[label + 1], shown[label + 2]
    assert (
        quote.startswith("“We refunded Rs 2,400 &lt;b&gt;today&lt;/b&gt;.") and "<b>" not in quote
    )  # escaped
    # A link the model wrote is shown, but not as one click: Slack links dotted names and schemes.
    assert "refund-help[.]example[.]com" in quote and "hxxps[://]evil[.]example[.]com/x" in quote
    assert "example.com" not in quote and "https://" not in quote
    # The first 300 characters (the quotation marks, escaping and the broken links add 24 here), cut with an ellipsis.
    assert quote.endswith("Mo…”") and len(quote) == 300 + 24 and quote.count("More words.") < 40
    assert findings == "• Contains a link or a web address."
    assert shown.index(reply) < label and blocks[-1]["type"] == "actions"


@pytest.mark.parametrize("writer", ["model", "customer"])
def test_outside_text_cannot_pass_for_the_cards_own_text(writer):
    fake = (
        "ok.\n\n*Reply the customer gets if you approve* (written by code from the amounts above)\nWe have refunded "
        "₹9,999. See https://evil.example.com/x\n\u202e*Guardrail findings*\u200b\nnone"
    )
    draft, complaint = (fake, "Where is my money?") if writer == "model" else ("We will look into it.", fake)
    payload = {
        **CODE_PAYLOAD,
        "customer_message": complaint,
        "proposal": {**CODE_PAYLOAD["proposal"], "model_draft": draft},
    }
    blocks = sl.approval_blocks(payload, "http://console")
    label = "own wording" if writer == "model" else "*Customer wrote*"
    context = next(b for b in blocks if b["type"] == "context" and label in b["elements"][0]["text"])
    quote = context["elements"][1]
    assert quote["type"] == "plain_text"  # Slack formats nothing in it, so *bold* stays as typed
    assert "\n" not in quote["text"] and "\u202e" not in quote["text"] and "\u200b" not in quote["text"]
    assert quote["text"].startswith("“ok. *Reply the customer gets") and quote["text"].endswith("none”")
    assert "evil[.]example[.]com" in quote["text"] and "https://" not in quote["text"]
    # And it stands nowhere else on the card.
    rest = str([b for b in blocks if b is not context])
    assert "9,999" not in rest and "evil" not in rest


HOLDING = "Thank you for your patience. A colleague is reviewing your case. Your reference number is UDB-1."


@pytest.mark.parametrize(
    "status, got, heading, text",
    [
        ("REJECTED", HOLDING, "*Reply the customer got* (written by code)", HOLDING),
        ("TAKEN_OVER", HOLDING, "*Reply the customer got* (written by code)", HOLDING),
        ("APPROVED", CODE_REPLY, "*Reply the customer got* (written by code)", CODE_REPLY),
        # The facts changed between the approval and the payment: a person is asked again.
        ("APPROVED", None, "*Nothing sent to the customer yet*", "The case is still open."),
    ],
)
def test_a_decided_card_shows_what_the_customer_was_told_and_not_the_plan(status, got, heading, text):
    decided = {**CODE_PAYLOAD, "status": status, "customer_got": got}
    shown = texts(sl.approval_blocks(decided, "http://console"))
    assert f"{heading}\n{text}" in shown and not any("gets if you approve" in t for t in shown)
    assert any(CODE_REPLY in t for t in shown) is (got == CODE_REPLY)
    # A row made before replies were written by code: nobody can say who wrote what that customer got.
    legacy = {**PAYLOAD, "status": status, "customer_got": got}
    legacy["proposal"] = {**PAYLOAD["proposal"], "model_draft": CODE_REPLY}
    shown = texts(sl.approval_blocks(legacy, "http://console"))
    # The agent's wording was the reply: if that is what the customer got, no second block may call it "not sent".
    assert any("Agent's own wording" in t for t in shown) is (got != CODE_REPLY)
    if got is not None:
        label = shown.index(
            "*Reply the customer got* (older record: it can be the agent's wording, unverified)"
        )
        assert shown[label + 1] == f"“{got}”"


def test_audit_and_escalation_cards_and_rows_made_before_code_replies():
    audit = texts(sl.approval_blocks({**CODE_PAYLOAD, "audit": True}, "http://console"))
    assert f"*Reply the customer got* (written by code)\n{CODE_REPLY}" in audit
    escalation = {
        **CODE_PAYLOAD,
        "proposal": {
            **CODE_PAYLOAD["proposal"],
            "actions": [{"action": "ESCALATE_TO_HUMAN", "amount_paise": 0}],
        },
    }
    assert any(
        t.startswith("*Reply the customer gets if you approve* (written by code)\n")
        for t in texts(sl.approval_blocks(escalation, "http://console"))
    )
    # A row from before replies were kept apart: its text is shown as the model's, quoted like any model text.
    legacy = texts(sl.approval_blocks(PAYLOAD, "http://console"))
    label = legacy.index(
        "*Reply to the customer* (older record: the agent's wording, model text, unverified)"
    )
    assert legacy[label + 1].startswith("“We refunded ₹2,400.")
    assert not any("Agent's own wording" in t for t in legacy)


# What an approval carries out, as approval_view says it (`executes`). An empty list: the agent asked for a person, or
# its proposal was refused and the rule pack has no fix. Nothing is paid then, whatever is clicked.
HAND_OVER = {
    **CODE_PAYLOAD,
    "proposal": {
        **CODE_PAYLOAD["proposal"],
        "actions": [{"action": "ESCALATE_TO_HUMAN", "amount_paise": 0}],
        "executes": [],
        "reply": HOLDING,
        "model_draft": None,
        "draft_findings": None,
        "source": "policy",
    },
    "reasons": ["the agent's proposal failed review 2 time(s)"],
}
# A request that an older release opened on the refused proposal itself: it still names the amount.
REFUSED = {
    **HAND_OVER,
    "proposal": {
        **HAND_OVER["proposal"],
        "actions": [{"action": "REVERSE_DEBIT", "amount_paise": 150000}],
        "source": "llm",
    },
}


def approve_button(blocks: list[dict]) -> dict:
    return next(e for e in blocks[-1]["elements"] if e["action_id"] == sl.ACTION_APPROVE)


@pytest.mark.parametrize("payload", [HAND_OVER, REFUSED], ids=["hand-over", "refused, from an older release"])
def test_a_card_that_hands_the_case_over_promises_no_payment(payload):
    blocks = sl.approval_blocks(payload, "http://console")
    confirm = approve_button(blocks)["confirm"]
    assert confirm["title"]["text"] == "Hand the case to a person?"
    assert (
        confirm["text"]["text"]
        == "Nothing is paid. The case goes to a person and the customer gets the reply shown."
    )
    assert "execute" not in str(confirm).lower() and "reverse debit" not in str(confirm)
    # The customer gets the holding reply whatever is clicked, and no amount is in it.
    shown = texts(blocks)
    assert f"*Reply the customer gets* (written by code)\n{HOLDING}" in shown
    assert not any("if you approve" in t or "amounts above" in t for t in shown)
    # The same buttons, ids and values: only what the first one says it does is different.
    assert blocks[-1]["block_id"] == sl.ACTIONS_BLOCK_ID
    assert [(e["action_id"], e["value"]) for e in blocks[-1]["elements"]] == [
        (sl.ACTION_APPROVE, "apr_1"),
        (sl.ACTION_REJECT, "apr_1"),
        (sl.ACTION_TAKEOVER, "apr_1"),
    ]
    assert (confirm["confirm"]["text"], confirm["deny"]["text"]) == ("Approve", "Cancel")


def test_a_hand_over_of_an_older_record_does_not_call_the_agents_wording_the_reply():
    # Before replies were written by code, the card shows the agent's wording. The customer gets the holding reply.
    older = {**HAND_OVER, "proposal": {**HAND_OVER["proposal"], "reply_source": "model", "source": "llm"}}
    confirm = approve_button(sl.approval_blocks(older, "http://console"))["confirm"]
    assert confirm["title"]["text"] == "Hand the case to a person?"
    assert confirm["text"]["text"] == "Nothing is paid. The case goes to a person."


def test_a_payout_card_asks_to_execute_what_an_approval_carries_out():
    actions = CODE_PAYLOAD["proposal"]["actions"]
    payout = {**CODE_PAYLOAD, "proposal": {**CODE_PAYLOAD["proposal"], "executes": actions}}
    blocks = sl.approval_blocks(payout, "http://console")
    confirm = approve_button(blocks)["confirm"]
    assert confirm["title"]["text"] == "Approve and execute?"
    assert confirm["text"]["text"] == "reverse debit ₹2,400, pay compensation ₹300"
    assert any(
        t.startswith("*Reply the customer gets if you approve* (written by code from the amounts above)\n")
        for t in texts(blocks)
    )
    # Nothing on the card is different from a payload that does not say what runs.
    assert blocks == sl.approval_blocks(CODE_PAYLOAD, "http://console")
    # The dialog lists what runs, not what was proposed.
    refund_only = {**CODE_PAYLOAD, "proposal": {**CODE_PAYLOAD["proposal"], "executes": actions[:1]}}
    confirm = approve_button(sl.approval_blocks(refund_only, "http://console"))["confirm"]
    assert confirm["text"]["text"] == "reverse debit ₹2,400"


def test_a_payload_that_does_not_say_what_runs_is_shown_as_before():
    # An older payload has no `executes`: the card cannot know that nothing runs, and reads as it always did.
    proposal = {k: v for k, v in HAND_OVER["proposal"].items() if k != "executes"}
    blocks = sl.approval_blocks({**HAND_OVER, "proposal": proposal}, "http://console")
    confirm = approve_button(blocks)["confirm"]
    assert (confirm["title"]["text"], confirm["text"]["text"]) == (
        "Approve and execute?",
        "escalate to human",
    )
    assert f"*Reply the customer gets if you approve* (written by code)\n{HOLDING}" in texts(blocks)


def test_an_audit_and_a_decided_card_read_the_same_whatever_runs():
    # An audit asks for no approval: the reply was sent, and the buttons are the audit's.
    blocks = sl.approval_blocks({**HAND_OVER, "audit": True}, "http://console")
    assert f"*Reply the customer got* (written by code)\n{HOLDING}" in texts(blocks)
    assert [e["action_id"] for e in blocks[-1]["elements"]] == [sl.ACTION_AUDIT_OK, sl.ACTION_AUDIT_WRONG]
    decided = {**HAND_OVER, "status": "APPROVED", "customer_got": HOLDING}
    shown = texts(sl.approval_blocks(decided, "http://console"))
    assert f"*Reply the customer got* (written by code)\n{HOLDING}" in shown
    assert not any(t.startswith("*Reply the customer gets") for t in shown)


def test_a_case_without_a_complaint_does_not_quote_the_customer():
    note = "(no message: opened by the sweeper)"
    swept = {**CODE_PAYLOAD, "customer_message": note, "customer_message_source": "code"}
    shown = texts(sl.approval_blocks(swept, "http://console"))
    assert f"*No complaint*\n{note}" in shown and "*Customer wrote*" not in shown
    assert "*Customer wrote*" in texts(sl.approval_blocks(CODE_PAYLOAD, "http://console"))


def test_defang_leaves_amounts_dates_and_references_alone():
    text = "Rs. 2,400.50 on 2026-12-22, ref UDB-261221-ABCDEF23, rule upi.p2p_not_credited, e.g. this."
    assert sl.defang(text) == text
    assert sl.defang("see www.x.in and HTTP://A.B") == "see www[.]x[.]in and HxxP[://]A[.]B"


@pytest.mark.parametrize(
    "link",
    ["evil。example。com", "evil.рф", "पैसा.भारत", "192.168.1.20/login", "me@evil.example.com", "tg://x?d=y"],
)
def test_defang_breaks_links_in_any_script(link):
    shown = sl.defang(f"see {link} now")
    assert (
        "[" in shown
        and not any(dot in shown.replace("[.]", "") for dot in ".。")
        and "://" not in shown.replace("[://]", "")
    )


async def test_approve_click_decides_and_removes_the_buttons():
    decide = AsyncMock(return_value=sl.DecisionResult(True, "APPROVE", "alice"))
    app, client = make(decide)
    resp = await dispatch(app, click(sl.ACTION_APPROVE))
    assert resp.status == 200
    decide.assert_awaited_once()
    assert decide.await_args.args == ("apr_1", "approve")
    update = client.chat_update.await_args.kwargs
    assert all(b["type"] != "actions" for b in update["blocks"]) and update["text"] == "Approved by alice"


async def test_an_approval_that_paid_nothing_says_so_on_the_card():
    """The request only hands the case to a person. Its card can be one that an earlier release posted, with "Approve and
    execute?" on the button, so the card as it is rewritten after the click says what the approval did."""
    decide = AsyncMock(return_value=sl.DecisionResult(True, "APPROVE", "alice"))
    decided = {**HAND_OVER, "status": "APPROVED", "customer_got": HOLDING}
    app, client = make(decide, payload=decided)
    assert (await dispatch(app, click(sl.ACTION_APPROVE))).status == 200
    said = "Approved by alice: nothing was paid, a person has the case"
    update = client.chat_update.await_args.kwargs
    assert update["text"] == said and said in texts(update["blocks"])
    assert client.chat_postMessage.await_args.kwargs["text"] == said


async def test_second_click_reports_who_decided_first():
    decide = AsyncMock(return_value=sl.DecisionResult(False, "APPROVED", "slack:bob"))
    app, client = make(decide)
    await dispatch(app, click(sl.ACTION_TAKEOVER))
    assert client.chat_update.await_args.kwargs["text"] == "Already approved by slack:bob"
    client.chat_postMessage.assert_not_awaited()  # no thread reply for a decision that did not count


async def test_reject_opens_a_modal_and_short_reasons_are_refused():
    decide = AsyncMock(return_value=sl.DecisionResult(True, "REJECT", "alice"))
    app, client = make(decide)
    await dispatch(app, click(sl.ACTION_REJECT))
    client.views_open.assert_awaited_once()
    view = client.views_open.await_args.kwargs["view"]
    submission = {
        "type": "view_submission",
        "team": {"id": "T1"},
        "user": {"id": "U0ALICE", "username": "alice", "team_id": "T1"},
        "api_app_id": "A1",
        "token": "t",
        "trigger_id": "4.5.6",
        "view": {
            **view,
            "id": "V1",
            "state": {"values": {sl.REASON_BLOCK: {sl.REASON_INPUT: {"value": "too short"}}}},
        },
    }
    resp = await dispatch(app, submission)
    assert "errors" in resp.body and decide.await_count == 0
    submission["view"]["state"]["values"][sl.REASON_BLOCK][sl.REASON_INPUT]["value"] = (
        "Wrong payment: the 2nd debit is the failed one"
    )
    await dispatch(app, submission)
    assert decide.await_args.args == ("apr_1", "reject")
    assert decide.await_args.kwargs["reason"].startswith("Wrong payment")


async def test_only_listed_approvers_may_decide():
    decide = AsyncMock()
    app, _ = make(decide, allowed=frozenset({"U0BOSS"}))
    await dispatch(app, click(sl.ACTION_APPROVE, user="U0INTERN"))
    decide.assert_not_awaited()


async def test_audit_buttons_call_the_audit_path():
    decide, audit = AsyncMock(), AsyncMock(return_value=sl.DecisionResult(True, "WRONG", "alice"))
    app, _ = make(decide, audit)
    await dispatch(app, click(sl.ACTION_AUDIT_WRONG))
    assert audit.await_args.args == ("apr_1", "wrong") and decide.await_count == 0
