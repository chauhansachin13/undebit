"""Check an agent's proposal against facts computed by code.

The agent may propose; it may not decide amounts. Every money action must match the policy engine's
figure to the paisa, everything the rules say is owed must be included, the transaction must belong to
the customer, and the message to the customer may not promise any other amount. Execution later uses
the policy amounts, never the proposal's.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from undebit.domain import MONEY_ACTIONS, ActionType, rupees, to_paise
from undebit.guardrails.pii import mask_text
from undebit.policy import Assessment, RecommendedAction

HARD_CEILING_PAISE = 1_00_000_00  # no automated money movement above Rs 1 lakh, ever

# A number, optionally followed by a multiplier word: 2,400 / 2400.50 / 50 thousand / 1.5 lakh / 2 crore / 50k
_NUM = r"(\d[\d,]*(?:\.\d{1,2})?)(?:\s*(k|thousand|lakhs?|lacs?|crores?|cr)\b)?"
# An amount is never glued to letters, digits or hyphens: identifiers such as the case reference
# UDB-261221-RS9LH8JZ or a UTR must not read as "Rs 9".
_AMOUNT = re.compile(
    rf"(?<![\w-])(?:₹|rs\.?|inr|rupees?)\s*{_NUM}(?!\w)"  # ₹2,400 / Rs. 2400 / INR 2400 / rupees 50 thousand
    rf"|(?<![\w.,-]){_NUM}\s*(?:rupees?|rs|inr|/-)(?![\w-])",  # 2400 rupees / 1.5 lakh rupees / 2400 Rs / 2400/-
    re.I,
)
_MULTIPLIER = {
    "k": 1_000,
    "thousand": 1_000,
    "lakh": 1_00_000,
    "lac": 1_00_000,
    "crore": 1_00_00_000,
    "cr": 1_00_00_000,
}
_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")


def normalise(text: str) -> str:
    """Fold look-alike characters and remove invisible ones, so amounts cannot hide from the check."""
    return re.sub(r"\s+", " ", _INVISIBLE.sub("", unicodedata.normalize("NFKC", text or "")))


@dataclass(frozen=True)
class ProposedAction:
    action: ActionType
    amount_paise: int = 0


@dataclass(frozen=True)
class ProposalIn:
    txn_id: str | None
    actions: tuple[ProposedAction, ...]
    customer_message: str
    rationale: str = ""


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # block | warn
    message: str


@dataclass(frozen=True)
class GuardrailResult:
    ok: bool
    findings: tuple[Finding, ...] = ()
    executable: tuple[RecommendedAction, ...] = ()
    safe_message: str = ""

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "block"]

    def feedback(self) -> str:
        return "\n".join(f"- [{f.code}] {f.message}" for f in self.findings)


def amounts_in(text: str) -> list[int]:
    found = []
    for m in _AMOUNT.finditer(normalise(text)):
        raw, word = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        try:
            paise = to_paise(raw)
        except ValueError:
            continue
        if word:
            paise *= _MULTIPLIER[word.lower().rstrip("s")]
        found.append(paise)
    return found


def check_proposal(
    proposal: ProposalIn,
    assessment: Assessment | None,
    *,
    txn_owned_by_customer: bool,
    txn_amount_paise: int | None = None,
    ceiling_paise: int = HARD_CEILING_PAISE,
) -> GuardrailResult:
    findings: list[Finding] = []

    def block(code: str, message: str) -> None:
        findings.append(Finding(code, "block", message))

    types = [a.action for a in proposal.actions]
    if not types:
        block("empty_proposal", "The proposal has no actions.")
    if len(types) != len(set(types)):
        block("duplicate_action", "The same action appears twice.")

    safe_message = mask_text(proposal.customer_message or "")
    if safe_message != (proposal.customer_message or ""):
        findings.append(
            Finding("message_personal_data", "warn", "Personal data in the customer message was masked.")
        )

    if set(types) == {ActionType.ESCALATE_TO_HUMAN}:
        return GuardrailResult(
            ok=not findings or all(f.severity == "warn" for f in findings),
            findings=tuple(findings),
            executable=(RecommendedAction(ActionType.ESCALATE_TO_HUMAN, 0, "Agent asked for a person."),),
            safe_message=safe_message,
        )
    if ActionType.ESCALATE_TO_HUMAN in types:
        block("mixed_escalation", "Either escalate to a person or act; not both in one proposal.")

    if proposal.txn_id is None or assessment is None:
        block("no_transaction", "Actions need a transaction that was looked up and assessed.")
        return GuardrailResult(False, tuple(findings), (), safe_message)
    if assessment.txn_id != proposal.txn_id:
        block(
            "assessment_mismatch",
            f"The proposal is for {proposal.txn_id} but the assessment is for {assessment.txn_id}.",
        )
    if not txn_owned_by_customer:
        block("not_customers_transaction", "This transaction does not belong to the customer on the case.")

    recommended = {a.action: a for a in assessment.recommended}
    allowed_names = ", ".join(sorted(a.value for a in recommended)) or "none"
    for a in proposal.actions:
        if a.action == ActionType.ESCALATE_TO_HUMAN:
            continue
        if a.action not in recommended:
            block(
                "action_not_allowed",
                f"{a.action.value} is not allowed here; the policy ({assessment.rule_id}, status {assessment.status}) allows: {allowed_names}.",
            )
            continue
        expected = recommended[a.action].amount_paise
        if a.action in MONEY_ACTIONS:
            if a.amount_paise != expected:
                block(
                    "amount_mismatch",
                    f"{a.action.value} proposes {rupees(a.amount_paise)} but the policy computes {rupees(expected)}.",
                )
            if expected > ceiling_paise:
                block(
                    "over_ceiling",
                    f"{rupees(expected)} is above the automation ceiling of {rupees(ceiling_paise)}.",
                )
        elif a.amount_paise not in (0, expected):
            block("amount_on_non_money_action", f"{a.action.value} must not carry an amount.")

    money_total = sum(a.amount_paise for a in proposal.actions if a.action in MONEY_ACTIONS)
    if money_total > ceiling_paise:
        block(
            "over_ceiling",
            f"{rupees(money_total)} in total is above the automation ceiling of {rupees(ceiling_paise)}.",
        )

    for rec in assessment.recommended:
        if rec.action in MONEY_ACTIONS and rec.action not in types:
            block(
                f"missing_{rec.action.value.lower()}",
                f"The policy says {rec.action.value} of {rupees(rec.amount_paise)} is owed ({rec.reason}); it must be included.",
            )

    allowed_amounts = {a.amount_paise for a in assessment.recommended} | {
        assessment.refund_due_paise,
        assessment.compensation_accrued_paise,
        assessment.compensation_outstanding_paise,
        100_00,  # "Rs 100 per day" is always fine to mention
    }
    if txn_amount_paise:
        allowed_amounts.add(txn_amount_paise)
    promised = [amt for amt in amounts_in(proposal.customer_message) if amt and amt not in allowed_amounts]
    if promised:
        block(
            "message_amount_mismatch",
            "The customer message mentions "
            + ", ".join(rupees(p) for p in promised)
            + ", which matches no computed amount.",
        )

    ok = not any(f.severity == "block" for f in findings)
    executable = tuple(recommended[t] for t in types if t in recommended) if ok else ()
    return GuardrailResult(ok, tuple(findings), executable, safe_message)
