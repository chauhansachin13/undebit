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


def make(decide, audit=None, allowed=None):
    client = AsyncMock(spec=AsyncWebClient)
    client.chat_postMessage.return_value = {"ok": True, "channel": CHANNEL, "ts": TS}

    async def load(_aid):
        return PAYLOAD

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


async def test_approve_click_decides_and_removes_the_buttons():
    decide = AsyncMock(return_value=sl.DecisionResult(True, "APPROVE", "alice"))
    app, client = make(decide)
    resp = await dispatch(app, click(sl.ACTION_APPROVE))
    assert resp.status == 200
    decide.assert_awaited_once()
    assert decide.await_args.args == ("apr_1", "approve")
    update = client.chat_update.await_args.kwargs
    assert all(b["type"] != "actions" for b in update["blocks"]) and update["text"] == "Approved by alice"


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
