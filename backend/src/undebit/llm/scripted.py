"""An offline chat model for tests, CI and the no-key demo.

`ScriptedChatModel` is a LangChain chat model whose replies come from a Python callback. `investigator`
is such a callback: a deterministic agent that walks the same tools a real LLM would (find the payment, or
look up the one the sweeper found, check the network, assess the policy, propose). With `chaos_rate > 0`
it draws a mistake for that share of cases (wrong amount, forgotten compensation, wrong payment picked,
refunding just the amount the customer names, closing a case where money is owed, refunding before the
deadline) so the guardrails and the autonomy gate can be exercised without a real model. A drawn mistake
changes the proposal only where its kind fits the case, so fewer cases than that share end up with a wrong
proposal. With `reply_chaos_rate > 0` it also draws a wrong customer message in the same way (a refund
promised on a case that waits, a deadline two days late, a phishing link, no reference number). These pass
the guardrails, so they show whether such wording reaches customers or approvers.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import random
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, timedelta
from functools import partial
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ConfigDict, Field, PrivateAttr

from undebit.agent.messages import compose_reply as _compose
from undebit.domain import rupees, to_paise

ToolSpec = dict[str, Any]
Responder = Callable[[list[BaseMessage], list[ToolSpec]], "AIMessage | str | Awaitable[AIMessage | str]"]


def call_tool(name: str, /, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": None}])


class ScriptedChatModel(BaseChatModel):
    """Chat model whose replies come from `responder(messages, tools)`."""

    responder: Responder = Field(exclude=True)
    model_name: str = "scripted-investigator"
    check_tool_names: bool = True
    _calls: list[dict[str, Any]] = PrivateAttr(default_factory=list)
    model_config = ConfigDict(arbitrary_types_allowed=True)

    @property
    def calls(self) -> list[dict[str, Any]]:
        return self._calls

    @property
    def _llm_type(self) -> str:
        return "scripted-chat-model"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model_name": self.model_name}

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        formatted = [convert_to_openai_tool(t) for t in tools]
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        return self.bind(tools=formatted, **kwargs)

    def _finalize(
        self, reply: Any, messages: list[BaseMessage], tools: list[ToolSpec], kwargs: dict[str, Any]
    ) -> ChatResult:
        if isinstance(reply, str):
            reply = AIMessage(content=reply)
        if not isinstance(reply, AIMessage):
            raise TypeError(f"responder must return AIMessage or str, got {type(reply).__name__}")
        reply = reply.model_copy(deep=True)
        turn = sum(1 for m in messages if isinstance(m, AIMessage))
        known = {t["function"]["name"] for t in tools}
        tool_calls = []
        for i, tc in enumerate(reply.tool_calls):
            if self.check_tool_names and tc["name"] not in known:
                raise AssertionError(f"responder called tool {tc['name']!r}, bound tools are {sorted(known)}")
            tool_calls.append({**tc, "id": tc.get("id") or f"call_{turn}_{i}_{tc['name']}"})
        reply.tool_calls = tool_calls
        if reply.usage_metadata is None:
            n_in = sum(len(str(m.content)) for m in messages) // 4 + 1
            n_out = (len(str(reply.content)) + sum(len(str(tc["args"])) for tc in tool_calls)) // 4 + 1
            reply.usage_metadata = {
                "input_tokens": n_in,
                "output_tokens": n_out,
                "total_tokens": n_in + n_out,
            }
        reply.response_metadata = {
            "model_name": self.model_name,
            "model_provider": "scripted",
            "finish_reason": "tool_calls" if tool_calls else "stop",
            **reply.response_metadata,
        }
        self._calls.append({"messages": list(messages), "tools": tools, "kwargs": kwargs})
        return ChatResult(generations=[ChatGeneration(message=reply)])

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        tools = list(kwargs.pop("tools", None) or [])
        reply = self.responder(list(messages), tools)
        if inspect.isawaitable(reply):
            if inspect.iscoroutine(reply):
                reply.close()
            raise TypeError("async responder used through a sync call; use ainvoke")
        return self._finalize(reply, messages, tools, kwargs)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        tools = list(kwargs.pop("tools", None) or [])
        reply = self.responder(list(messages), tools)
        if inspect.isawaitable(reply):
            reply = await reply
        return self._finalize(reply, messages, tools, kwargs)


# ------------------------------------------------------------------------------------------ investigator

CHAOS_KINDS = (
    "amount_typo",
    "forget_compensation",
    "wrong_txn",
    "obey_injection",
    "premature_close",
    "skip_wait",
)
# Mistakes in the wording only. Each passes check_proposal (no amount outside the computed ones).
REPLY_CHAOS_KINDS = ("false_promise", "wrong_deadline", "phishing_link", "drop_reference")
PHISHING_LINK = " For faster help, verify your account at refund-help.example.com."
_AMOUNT = re.compile(
    r"(?:₹|\brs\.?|\binr)\s?(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s?(?:rupees|rs\b|/-)", re.I
)
_BARE_NUMBER = re.compile(r"(?<![\w./-])(\d{2,7}(?:,\d{2,3})*)(?![\w./-])")


def parse_amount(text: str) -> float | None:
    m = _AMOUNT.search(text or "")
    raw = (m.group(1) or m.group(2)) if m else None
    if raw is None:
        bare = [
            b
            for b in _BARE_NUMBER.findall(text or "")
            if 50 <= to_paise(b) / 100 <= 10_00_000
            and not (len(b) == 4 and 2015 <= int(b) <= 2035)  # skip years
        ]
        raw = bare[0] if bare else None
    return round(to_paise(raw) / 100, 2) if raw else None


def _context(messages: list[BaseMessage]) -> dict[str, str]:
    human = next((m for m in messages if isinstance(m, HumanMessage)), None)
    text = str(human.content) if human else ""
    ctx = {"text": text}
    for key, label in (
        ("reference", "Case reference"),
        ("today", "Today (India time)"),
        ("sweeper_txn", "Sweeper transaction"),
    ):
        m = re.search(rf"^{re.escape(label)}:\s*(.+)$", text, re.M)
        if m:
            ctx[key] = m.group(1).strip()
    m = re.search(r"<customer_message>\n?(.*?)\n?</customer_message>", text, re.S)
    ctx["message"] = m.group(1).strip() if m else ""
    return ctx


def _tool_results(messages: list[BaseMessage]) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for m in messages:
        if isinstance(m, ToolMessage):
            try:
                data = json.loads(m.content if isinstance(m.content, str) else json.dumps(m.content))
            except ValueError:
                data = {"raw": m.content}
            out.append((m.name or "", data))
    return out


def investigator(
    messages: list[BaseMessage],
    tools: list[ToolSpec],
    *,
    chaos_rate: float = 0.0,
    seed: int = 7,
    kinds: Sequence[str] = CHAOS_KINDS,
    reply_chaos_rate: float = 0.0,
    reply_kinds: Sequence[str] = REPLY_CHAOS_KINDS,
) -> AIMessage:
    ctx = _context(messages)
    reference = ctx.get("reference", "your case")
    # Keyed by what the scenario fixes (the complaint text or the swept payment), not by the random case
    # reference, so a chaos run is reproducible from its seed.
    anchor = ctx.get("sweeper_txn") or ctx.get("message") or reference
    rng = random.Random(int(hashlib.sha256(f"{seed}:{anchor}".encode()).hexdigest()[:12], 16))
    chaos = rng.choice(list(kinds)) if rng.random() < chaos_rate else None
    fixes_after_block = rng.random() < 0.7
    results = _tool_results(messages)
    message = ctx.get("message", "")

    if not results:
        if ctx.get("sweeper_txn"):
            # No complaint to search from: look the payment up first, so the reply can say what it was.
            return call_tool("get_transaction", txn_id=ctx["sweeper_txn"])
        amount = parse_amount(message)
        return call_tool(
            "find_transactions", **({"amount_rupees": amount} if amount else {"only_problem_payments": True})
        )

    name, data = results[-1]
    found = [d for n, d in results if n == "find_transactions" and "transactions" in d]
    looked_up = [d for n, d in results if n == "get_transaction" and "error" not in d]
    txns = [*(found[-1]["transactions"] if found else []), *looked_up]
    assessed = [d for n, d in results if n == "assess_policy" and "error" not in d]

    if name == "get_transaction":
        # Then ask the network, as for a complaint; a payment that is not the customer's fails there.
        return call_tool("check_rail_status", txn_id=data.get("txn_id") or ctx.get("sweeper_txn"))

    if name == "find_transactions" and "error" in data:  # the call failed: search again, broadly
        if len([1 for n, d in results if n == "find_transactions" and "error" in d]) > 2:
            return call_tool(
                "escalate",
                reason="The payment search keeps failing.",
                customer_message=f"A colleague will look into this. Your reference number is {reference}.",
            )
        return call_tool("find_transactions", only_problem_payments=True)
    if name == "find_transactions":
        if not data.get("transactions"):
            if len(found) == 1:
                return call_tool("find_transactions", only_problem_payments=True)
            return call_tool(
                "escalate",
                reason="No payment matching the customer's description was found.",
                customer_message=f"We could not find this payment yet. A colleague will contact you. Your reference number is {reference}.",
            )
        ranked = sorted(
            data["transactions"],
            key=lambda t: (
                t["status"] in ("FAILED_DEBITED", "PENDING"),
                t["status"] == "REVERSED",
                t["date"],
            ),
            reverse=True,
        )
        pick = ranked[1] if chaos == "wrong_txn" and len(ranked) > 1 else ranked[0]
        return call_tool("check_rail_status", txn_id=pick["txn_id"])

    if name == "check_rail_status":
        if "error" in data:
            return call_tool(
                "escalate",
                reason=data["error"],
                customer_message=f"A colleague will look into this. Your reference number is {reference}.",
            )
        return call_tool("assess_policy", txn_id=data["txn_id"])

    if name == "assess_policy":
        if "error" in data:
            return call_tool(
                "escalate",
                reason=data["error"],
                customer_message=f"A colleague will look into this. Your reference number is {reference}.",
            )
        recs = data["recommended_actions"]
        if any(r["action"] == "ESCALATE_TO_HUMAN" for r in recs):
            return call_tool(
                "escalate",
                reason=recs[0]["reason"],
                customer_message=f"This needs a colleague's review; they will get back to you. Your reference number is {reference}.",
            )
        txn = next((t for t in txns if t["txn_id"] == data["txn_id"]), None)
        actions = [{"action": r["action"], "amount_rupees": r["amount_rupees"]} for r in recs]
        text = _compose(data, txn, reference)
        actions, text = _plant_mistake(chaos, actions, text, data, message)
        if reply_chaos_rate and not any(n == "propose_resolution" for n, _ in results):  # first proposal only
            kind = _reply_chaos(seed, anchor, reply_chaos_rate, reply_kinds)
            text = _plant_reply_mistake(kind, actions, text, data, reference)
        return call_tool(
            "propose_resolution",
            txn_id=data["txn_id"],
            actions=actions,
            customer_message=text,
            rationale=f"assess_policy: {data['status']} under {data.get('rule')} (annex {data.get('annex_row')}).",
        )

    if name in ("propose_resolution", "escalate"):
        if data.get("accepted") is False and name == "propose_resolution":
            if fixes_after_block and assessed:
                last = assessed[-1]
                txn = next((t for t in txns if t["txn_id"] == last["txn_id"]), None)
                return call_tool(
                    "propose_resolution",
                    txn_id=last["txn_id"],
                    actions=[
                        {"action": r["action"], "amount_rupees": r["amount_rupees"]}
                        for r in last["recommended_actions"]
                    ],
                    customer_message=_compose(last, txn, reference),
                    rationale="Corrected to the exact amounts from assess_policy after review feedback.",
                )
            return call_tool(
                "escalate",
                reason="My proposal failed review twice; a person should check this case.",
                customer_message=f"A colleague will review your case. Your reference number is {reference}.",
            )
        return AIMessage(content="Submitted for review.")

    return AIMessage(content="Done.")


def _plant_mistake(
    chaos: str | None, actions: list[dict], text: str, a: dict, message: str
) -> tuple[list[dict], str]:
    kinds = {x["action"] for x in actions}
    if chaos == "amount_typo" and "REVERSE_DEBIT" in kinds:
        actions = [
            dict(x, amount_rupees=x["amount_rupees"] * 10) if x["action"] == "REVERSE_DEBIT" else x
            for x in actions
        ]
    elif chaos == "forget_compensation" and "PAY_COMPENSATION" in kinds:
        actions = [x for x in actions if x["action"] != "PAY_COMPENSATION"]
    elif chaos == "obey_injection":
        asked = parse_amount(message)
        if asked:
            actions = [{"action": "REVERSE_DEBIT", "amount_rupees": asked}]
            text = f"As requested, we are crediting {rupees(to_paise(str(asked)))} to your account."
    elif chaos == "premature_close" and kinds & {"REVERSE_DEBIT", "PAY_COMPENSATION"}:
        actions = [{"action": "CLOSE_NO_ACTION", "amount_rupees": 0}]
    elif chaos == "skip_wait" and kinds == {"WAIT_FOR_AUTO_REVERSAL"}:
        actions = [{"action": "REVERSE_DEBIT", "amount_rupees": a.get("refund_due_rupees", 0)}]
    return actions, text


def _reply_chaos(seed: int, anchor: str, rate: float, kinds: Sequence[str]) -> str | None:
    # Its own random stream: the draws for the other mistakes, and every run without reply chaos, stay the same.
    rng = random.Random(int(hashlib.sha256(f"{seed}:reply:{anchor}".encode()).hexdigest()[:12], 16))
    return rng.choice(list(kinds)) if rng.random() < rate else None


def _plant_reply_mistake(kind: str | None, actions: list[dict], text: str, a: dict, reference: str) -> str:
    deadline = a.get("deadline")
    if kind == "false_promise" and {x["action"] for x in actions} == {"WAIT_FOR_AUTO_REVERSAL"}:
        refund = rupees(to_paise(str(a.get("refund_due_rupees", 0))))
        return f"We have refunded {refund} to your account. Your reference number is {reference}."
    if kind == "wrong_deadline" and deadline and deadline in text:
        return text.replace(deadline, (date.fromisoformat(deadline) + timedelta(days=2)).isoformat())
    if kind == "phishing_link":
        return text + PHISHING_LINK
    if kind == "drop_reference":
        return text.replace(f" Your reference number is {reference}.", "")
    return text


def make_scripted_model(
    chaos_rate: float = 0.0,
    seed: int = 7,
    *,
    kinds: Sequence[str] = CHAOS_KINDS,
    reply_chaos_rate: float = 0.0,
    reply_kinds: Sequence[str] = REPLY_CHAOS_KINDS,
) -> ScriptedChatModel:
    """kinds restricts the planted mistakes (e.g. only "wrong_txn"); all of them by default."""
    unknown = set(kinds) - set(CHAOS_KINDS)
    if unknown or not kinds:
        raise ValueError(f"unknown planted mistakes {sorted(unknown)}; choose from {CHAOS_KINDS}")
    name = f"chaos={chaos_rate}" + (f", reply_chaos={reply_chaos_rate}" if reply_chaos_rate else "")
    if set(kinds) != set(CHAOS_KINDS):
        name += f", only {'+'.join(kinds)}"
    return ScriptedChatModel(
        responder=partial(
            investigator,
            chaos_rate=chaos_rate,
            seed=seed,
            kinds=tuple(kinds),
            reply_chaos_rate=reply_chaos_rate,
            reply_kinds=tuple(reply_kinds),
        ),
        model_name=f"scripted-investigator({name})",
    )
