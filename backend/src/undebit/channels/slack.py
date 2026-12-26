"""Slack: where people approve, reject or take over the agent's proposals, and audit autonomous decisions.

Socket Mode (no public URL needed). The database is the source of truth: the first decision wins, and the
Slack message is only a view of it. `ack()` is always the first await (Slack allows 3 seconds) and
`views_open` follows it at once (a trigger_id also lives 3 seconds).

Tokens: a bot token (xoxb-, scopes chat:write) and an app-level token (xapp-, connections:write).
The app manifest is in infra/slack/manifest.yaml.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.http_retry.builtin_async_handlers import (
    AsyncConnectionErrorRetryHandler,
    AsyncRateLimitErrorRetryHandler,
    AsyncServerErrorRetryHandler,
)
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.webhook.async_client import AsyncWebhookClient

from undebit.domain import rupees

log = logging.getLogger("undebit.slack")

ACTIONS_BLOCK_ID = "approval_actions"
ACTION_APPROVE = "approval_approve"
ACTION_REJECT = "approval_reject"
ACTION_TAKEOVER = "approval_takeover"
ACTION_AUDIT_OK = "audit_correct"
ACTION_AUDIT_WRONG = "audit_wrong"
REJECT_VIEW = "approval_reject_reason"
REASON_BLOCK = "reason_block"
REASON_INPUT = "reason_input"
MIN_REASON_CHARS = 10


@dataclass(frozen=True)
class DecisionResult:
    accepted: bool  # False when someone else decided first
    decision: str
    by: str


Decider = Callable[..., Awaitable[DecisionResult]]


def esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _actions_text(actions: list[dict[str, Any]]) -> str:
    parts = []
    for a in actions:
        amt = a.get("amount_paise", 0)
        parts.append(f"{a['action'].replace('_', ' ').lower()}" + (f" {rupees(amt)}" if amt else ""))
    return ", ".join(parts) or "none"


def hands_over(p: dict[str, Any]) -> bool:
    """Whether an approval of this request carries out nothing: the agent asked for a person, or its proposal was
    refused and the rule pack has no fix. Nothing is paid then and a person takes the case, whatever is clicked.
    A payload made before `executes` existed does not say, and is shown as it always was."""
    return not p.get("audit") and p["proposal"].get("executes") == []


def fallback_text(p: dict[str, Any]) -> str:
    kind = "Audit" if p.get("audit") else "Approval needed"
    return f"{kind}: case {p['reference']}: {_actions_text(p['proposal']['actions'])}"


DRAFT_CHARS = 300  # how much of the agent's own wording a card quotes
COMPLAINT_CHARS = 600  # and of what the customer wrote
_DOTS = ".\u3002\uff0e\uff61"  # browsers read the three other full stops as dots in an address too
# Anything Slack or a browser could turn into a link: a scheme, "www.", a dotted name in any script, an IPv4 address
# (only run on the short quoted draft).
_LINKISH = re.compile(
    rf"\S*(?:://|www\.|\S[{_DOTS}][^\W\d_][^\s\d_{_DOTS}]|(?<!\d)\d{{1,3}}(?:\.\d{{1,3}}){{3}}(?!\d))\S*",
    re.I,
)
_SCHEME = re.compile(r"\b(h)tt(ps?)\b", re.I)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def defang(text: str) -> str:
    """Text from outside shown to a person, with every link made unclickable (example[.]com, hxxps[://]): Slack turns
    a dotted name into a link, and an approver should see that there was a link, not be one click from it."""

    def cut(m: re.Match[str]) -> str:
        broken = re.sub(f"[{_DOTS}]", "[.]", m.group(0).replace("://", "[://]"))
        return _SCHEME.sub(r"\1xx\2", broken)

    return _LINKISH.sub(cut, text)


def quoted(text: str, limit: int = DRAFT_CHARS) -> dict[str, Any]:
    """Text that a model or a customer wrote, as one quoted paragraph of plain text: without line breaks, formatting
    or invisible characters it cannot pass for the card's own headings, and no link in it works."""
    visible = "".join(c for c in text if unicodedata.category(c) != "Cf")
    quote = defang(_clip(" ".join(visible.split()), limit))
    return {"type": "plain_text", "text": f"“{esc(quote)}”", "emoji": False}


def _said(heading: str, text: str) -> dict[str, Any]:
    """What code wrote to the customer."""
    return {"type": "section", "text": {"type": "mrkdwn", "text": f"{heading}\n{esc(_clip(text, 600))}"}}


def complaint_block(p: dict[str, Any]) -> dict[str, Any]:
    if p.get("customer_message_source") == "code":  # a note that there was no complaint
        elements = [{"type": "mrkdwn", "text": f"*No complaint*\n{esc(p['customer_message'])}"}]
    else:
        elements = [
            {"type": "mrkdwn", "text": "*Customer wrote*"},
            quoted(p["customer_message"], COMPLAINT_CHARS),
        ]
    return {"type": "context", "elements": elements}


def reply_blocks(p: dict[str, Any]) -> list[dict[str, Any]]:
    """The reply, labelled by who wrote it and by whether the customer gets it, got it or never will, and the agent's
    own wording apart from it, labelled as unverified model text with what code found in it. Payloads without
    reply_source come from rows made before replies were written by code: their text is shown as the agent's."""
    prop = p["proposal"]
    by_code = prop.get("reply_source") == "code"
    if not p.get("audit") and p.get("status", "PENDING") not in ("PENDING", "CLAIMED"):
        # Decided. What the customer was told depends on the answer and on what happened next, not on this proposal.
        got = p.get("customer_got")
        if not got:
            blocks = [_said("*Nothing sent to the customer yet*", "The case is still open.")]
        elif by_code:
            blocks = [_said("*Reply the customer got* (written by code)", got)]
        else:
            heading = "*Reply the customer got* (older record: it can be the agent's wording, unverified)"
            blocks = [{"type": "context", "elements": [{"type": "mrkdwn", "text": heading}, quoted(got)]}]
    elif not by_code:
        heading = "*Reply to the customer* (older record: the agent's wording, model text, unverified)"
        text = quoted(prop.get("reply") or "")
        return [{"type": "context", "elements": [{"type": "mrkdwn", "text": heading}, text]}]
    elif hands_over(p):
        # Nothing runs, so the customer gets this reply whatever the answer, and no amount stands behind it.
        blocks = [_said("*Reply the customer gets* (written by code)", prop.get("reply") or "")]
    else:
        money = any(a.get("amount_paise") for a in prop.get("actions", []))
        heading = "*Reply the customer got*" if p.get("audit") else "*Reply the customer gets if you approve*"
        # An audit shows what was sent, for amounts that can be a day later than those proposed.
        heading += (
            " (written by code from the amounts above)"
            if money and not p.get("audit")
            else " (written by code)"
        )
        blocks = [_said(heading, prop.get("reply") or "")]
    if prop.get("model_draft") and (by_code or prop["model_draft"] != p.get("customer_got")):
        label = {"type": "mrkdwn", "text": "*Agent's own wording* (model text, unverified, not sent)"}
        elements = [label, quoted(prop["model_draft"])]
        if notes := "\n".join(f"• {esc(f['message'])}" for f in prop.get("draft_findings") or []):
            elements.append({"type": "mrkdwn", "text": notes})
        blocks.append({"type": "context", "elements": elements})
    return blocks


def approve_confirm(p: dict[str, Any]) -> dict[str, Any]:
    """What Slack asks before a click on Approve counts: what the approval carries out, read from `executes`. A payload
    without it (an older one) lists the proposed actions, as before."""
    prop = p["proposal"]
    if hands_over(p):
        title, text = "Hand the case to a person?", "Nothing is paid. The case goes to a person"
        # A record from before replies were written by code shows the agent's wording, which is not what is sent.
        text += " and the customer gets the reply shown." if prop.get("reply_source") == "code" else "."
    else:
        runs = prop.get("executes")
        title, text = "Approve and execute?", _actions_text(prop["actions"] if runs is None else runs)[:300]
    return {
        "title": {"type": "plain_text", "text": title},
        "text": {"type": "plain_text", "text": text},
        "confirm": {"type": "plain_text", "text": "Approve"},
        "deny": {"type": "plain_text", "text": "Cancel"},
    }


def approval_blocks(p: dict[str, Any], console_url: str) -> list[dict[str, Any]]:
    prop = p["proposal"]
    txn = p.get("transaction") or {}
    link = f"{console_url.rstrip('/')}/cases/{p['case_id']}"
    fields = [
        {"type": "mrkdwn", "text": f"*Case*\n<{link}|{esc(p['reference'])}>"},
        {"type": "mrkdwn", "text": f"*Proposed*\n{esc(_actions_text(prop['actions']))}"},
    ]
    if txn:
        fields.append(
            {
                "type": "mrkdwn",
                "text": f"*Payment*\n{esc(txn.get('rail', ''))} {esc(txn.get('flow', ''))} · ₹{txn.get('amount_rupees')} · {esc(txn.get('status', ''))}",
            }
        )
    if prop.get("risk_score") is not None:
        fields.append({"type": "mrkdwn", "text": f"*Risk score*\n{prop['risk_score']:.2f}"})
    why = "\n".join(f"• {esc(r)}" for r in p.get("reasons", [])) or "_none_"
    findings = "\n".join(
        f"• {esc(f['message'])}" for f in prop.get("findings", []) if f.get("severity") == "block"
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "Audit an autonomous decision" if p.get("audit") else "Approval needed",
            },
        },
        {"type": "section", "fields": fields},
        complaint_block(p),
        *reply_blocks(p),
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Why a person is needed*\n{why}"}},
    ]
    if findings:
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*Guardrail findings*\n{findings}"}}
        )
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"`{esc(p['approval_id'])}` · stratum `{esc(prop.get('stratum') or '-')}` · the first click decides",
                }
            ],
        }
    )
    if p.get("audit"):
        buttons = [
            {
                "type": "button",
                "action_id": ACTION_AUDIT_OK,
                "style": "primary",
                "text": {"type": "plain_text", "text": "Correct"},
                "value": p["approval_id"],
            },
            {
                "type": "button",
                "action_id": ACTION_AUDIT_WRONG,
                "style": "danger",
                "text": {"type": "plain_text", "text": "Wrong"},
                "value": p["approval_id"],
            },
        ]
    else:
        buttons = [
            {
                "type": "button",
                "action_id": ACTION_APPROVE,
                "style": "primary",
                "text": {"type": "plain_text", "text": "Approve"},
                "value": p["approval_id"],
                "confirm": approve_confirm(p),
            },
            {
                "type": "button",
                "action_id": ACTION_REJECT,
                "style": "danger",
                "text": {"type": "plain_text", "text": "Reject"},
                "value": p["approval_id"],
            },
            {
                "type": "button",
                "action_id": ACTION_TAKEOVER,
                "text": {"type": "plain_text", "text": "Take over"},
                "value": p["approval_id"],
            },
        ]
    blocks.append({"type": "actions", "block_id": ACTIONS_BLOCK_ID, "elements": buttons})
    return blocks


def outcome_blocks(blocks: list[dict[str, Any]], outcome: str) -> list[dict[str, Any]]:
    return [b for b in blocks if b.get("type") != "actions"] + [
        {"type": "context", "elements": [{"type": "mrkdwn", "text": outcome}]}
    ]


def reject_modal(approval_id: str, channel: str, ts: str) -> dict[str, Any]:
    return {
        "type": "modal",
        "callback_id": REJECT_VIEW,
        "private_metadata": json.dumps({"approval_id": approval_id, "channel": channel, "ts": ts}),
        "title": {"type": "plain_text", "text": "Reject proposal"},
        "submit": {"type": "plain_text", "text": "Reject"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": REASON_BLOCK,
                "label": {"type": "plain_text", "text": "What is wrong with it?"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": REASON_INPUT,
                    "multiline": True,
                    "max_length": 500,
                },
            }
        ],
    }


def build_web_client(bot_token: str) -> AsyncWebClient:
    return AsyncWebClient(
        token=bot_token,
        timeout=10,
        retry_handlers=[
            AsyncConnectionErrorRetryHandler(max_retry_count=2),
            AsyncRateLimitErrorRetryHandler(max_retry_count=2),
            AsyncServerErrorRetryHandler(max_retry_count=1),
        ],
    )


class SlackNotifier:
    """Posts approval requests, audits and fraud alerts. With only a webhook URL it posts a link (no buttons)."""

    def __init__(
        self,
        *,
        console_url: str,
        client: AsyncWebClient | None = None,
        channel: str | None = None,
        webhook_url: str | None = None,
    ) -> None:
        self.console_url, self.client, self.channel, self.webhook_url = (
            console_url,
            client,
            channel,
            webhook_url,
        )

    async def __call__(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("kind") == "case_alert":
            text = (
                f"Case {payload['reference']} needs a person: {payload.get('reason', '')} "
                f"{self.console_url.rstrip('/')}/cases/{payload['case_id']}"
            )
            return await self._post(text, None)
        if payload.get("kind") == "fraud_alert":
            text = f"Possible fraud reported on case {payload['reference']}: {self.console_url.rstrip('/')}/cases/{payload['case_id']}"
            return await self._post(text, None)
        return await self._post(fallback_text(payload), approval_blocks(payload, self.console_url))

    async def _post(self, text: str, blocks: list[dict[str, Any]] | None) -> dict[str, Any] | None:
        if self.client is not None and self.channel:
            resp = await self.client.chat_postMessage(
                channel=self.channel, text=text, blocks=blocks, unfurl_links=False, unfurl_media=False
            )
            return {"channel": resp["channel"], "ts": resp["ts"]}
        if self.webhook_url:
            plain = [b for b in (blocks or []) if b.get("type") != "actions"]
            plain.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"<{self.console_url}|Open the Undebit console> to decide.",
                    },
                }
            )
            resp = await AsyncWebhookClient(self.webhook_url, timeout=10).send(text=text, blocks=plain)
            if resp.status_code != 200:
                raise RuntimeError(f"Slack webhook failed: HTTP {resp.status_code}")
        return None


def build_slack_app(
    *,
    decide: Decider,
    audit: Decider,
    load_payload: Callable[[str], Awaitable[dict[str, Any]]],
    console_url: str,
    client: AsyncWebClient | None = None,
    authorize: Any = None,
    allowed_approvers: frozenset[str] | None = None,
    process_before_response: bool = False,
) -> AsyncApp:
    app = AsyncApp(
        name="undebit-approvals",
        client=client,
        authorize=authorize,
        process_before_response=process_before_response,
    )

    def user(body: dict[str, Any]) -> tuple[str, str]:
        u = body["user"]
        return u["id"], u.get("username") or u.get("name") or u["id"]

    async def refuse(respond) -> None:
        await respond(
            text="You are not on the approver list for Undebit.",
            response_type="ephemeral",
            replace_original=False,
        )

    async def finish(
        client,
        *,
        approval_id: str,
        channel: str,
        ts: str,
        result: DecisionResult,
        verb: str,
        reason: str | None = None,
    ) -> None:
        outcome = f"{verb} by {esc(result.by)}" + (f": {esc(reason)}" if reason and result.accepted else "")
        if not result.accepted:
            outcome = f"Already {result.decision.lower().replace('_', ' ')} by {esc(result.by)}"
        payload = await load_payload(approval_id)
        if result.accepted and result.decision == "APPROVE" and hands_over(payload):
            # The card may be one that an earlier release posted, with "Approve and execute?" on its button.
            outcome += ": nothing was paid, a person has the case"
        await client.chat_update(
            channel=channel,
            ts=ts,
            text=outcome,
            blocks=outcome_blocks(approval_blocks(payload, console_url), outcome),
        )
        if result.accepted:
            await client.chat_postMessage(channel=channel, thread_ts=ts, text=outcome)

    async def from_button(body, action, client, respond, fn: Decider, verdict: str, verb: str) -> None:
        uid, name = user(body)
        if allowed_approvers is not None and uid not in allowed_approvers:
            return await refuse(respond)
        result = await fn(action["value"], verdict, user_id=uid, user_name=name, reason=None)
        await finish(
            client,
            approval_id=action["value"],
            channel=body["container"]["channel_id"],
            ts=body["container"]["message_ts"],
            result=result,
            verb=verb,
        )

    @app.action(ACTION_APPROVE)
    async def on_approve(ack, body, action, client, respond):
        await ack()
        await from_button(body, action, client, respond, decide, "approve", "Approved")

    @app.action(ACTION_TAKEOVER)
    async def on_takeover(ack, body, action, client, respond):
        await ack()
        await from_button(body, action, client, respond, decide, "take_over", "Taken over")

    @app.action(ACTION_AUDIT_OK)
    async def on_audit_ok(ack, body, action, client, respond):
        await ack()
        await from_button(body, action, client, respond, audit, "correct", "Audited as correct")

    @app.action(ACTION_AUDIT_WRONG)
    async def on_audit_wrong(ack, body, action, client, respond):
        await ack()
        await from_button(body, action, client, respond, audit, "wrong", "Audited as wrong")

    @app.action(ACTION_REJECT)
    async def on_reject(ack, body, action, client, respond):
        await ack()
        if allowed_approvers is not None and user(body)[0] not in allowed_approvers:
            return await refuse(respond)
        await client.views_open(
            trigger_id=body["trigger_id"],
            view=reject_modal(
                action["value"], body["container"]["channel_id"], body["container"]["message_ts"]
            ),
        )

    @app.view(REJECT_VIEW)
    async def on_reject_submitted(ack, body, view, client):
        reason = (view["state"]["values"][REASON_BLOCK][REASON_INPUT]["value"] or "").strip()
        if len(reason) < MIN_REASON_CHARS:
            return await ack(
                response_action="errors",
                errors={REASON_BLOCK: f"Please write at least {MIN_REASON_CHARS} characters."},
            )
        await ack()
        meta = json.loads(view["private_metadata"])
        uid, name = user(body)
        if allowed_approvers is not None and uid not in allowed_approvers:
            return
        result = await decide(meta["approval_id"], "reject", user_id=uid, user_name=name, reason=reason)
        await finish(
            client,
            approval_id=meta["approval_id"],
            channel=meta["channel"],
            ts=meta["ts"],
            result=result,
            verb="Rejected",
            reason=reason,
        )

    @app.error
    async def on_error(error, body, logger):
        logger.exception("Slack listener failed: %s (payload type: %s)", error, body.get("type"))

    return app


class SlackSocketRunner:
    """Socket Mode connection inside a running event loop. start() returns at once; connecting retries in the background."""

    def __init__(self, app: AsyncApp, app_token: str) -> None:
        self._app, self._token = app, app_token
        self._handler: AsyncSocketModeHandler | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._handler = AsyncSocketModeHandler(self._app, self._token)
        self._task = asyncio.create_task(self._handler.connect_async(), name="slack-socket-connect")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._handler is not None:
            await self._handler.close_async()
