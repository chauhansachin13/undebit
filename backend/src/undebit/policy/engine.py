"""Deterministic policy engine: what is owed to the customer, by when, and why.

The engine reads a rule pack (YAML) and turns the facts about one transaction into an `Assessment`:
the matching annex row, the TAT deadline, days of delay, the refund and compensation that are due, and
the recommended actions. Nothing here calls a model or the network; the same facts always give the
same answer, which is what lets guardrails check an LLM's proposal against it.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from functools import cache
from importlib import resources
from typing import Any

import yaml

from undebit.domain import ActionType, TxnStatus, ist_date, rupees


@dataclass(frozen=True)
class Rule:
    id: str
    annex_row: str
    rail: str
    flow: str
    incident: str
    remedy: str
    compensation_text: str
    tat_days: int
    compensation_to: str
    credit_push: bool
    applies_when_successful: bool = False
    mandate_revoked: bool | None = None
    delegate: bool = False


@dataclass(frozen=True)
class RulePack:
    pack: str
    title: str
    citation: str
    source_url: str
    compensation_per_day_paise: int
    rules: tuple[Rule, ...]
    general_instructions: tuple[str, ...]
    interpretations: tuple[tuple[str, str], ...]

    def match(self, rail: str | None, flow: str | None, *, mandate_revoked: bool = False) -> Rule | None:
        if not rail or not flow:
            return None
        candidates = [r for r in self.rules if r.rail == rail and r.flow == flow]
        for rule in candidates:
            if rule.mandate_revoked is None or rule.mandate_revoked == mandate_revoked:
                return rule
        return None

    def rule(self, rule_id: str) -> Rule:
        for r in self.rules:
            if r.id == rule_id:
                return r
        raise KeyError(rule_id)


# What this version reads of a pack, and the three settings that the code cannot change with a pack: replies to
# customers, the reply check and the ledger's notes say "₹100 per day", amounts are rupees, and days are counted in India.
_PACK_KEYS = {
    "pack",
    "title",
    "citation",
    "source_url",
    "effective_from",
    "currency",
    "compensation_per_day_paise",
    "timezone",
    "general_instructions",
    "interpretations",
    "rules",
}
_RULE_KEYS = {
    "id",
    "annex_row",
    "match",
    "incident",
    "remedy",
    "compensation",
    "tat_days",
    "compensation_to",
    "credit_push",
    "applies_when_successful",
    "delegate",
}
_MATCH_KEYS = {"rail", "flow", "mandate_revoked"}
_FIXED = {"compensation_per_day_paise": 100_00, "currency": "INR", "timezone": "Asia/Kolkata"}


def _only_known(where: str, given: Any, known: set[str]) -> None:
    """A key that this version does not read is refused: a misspelt `compensation_to` would be read as no key at all."""
    unknown = sorted(set(given) - known)
    if unknown:
        raise ValueError(f"{where}: {', '.join(map(repr, unknown))} is not read by this version of Undebit.")


def _parse_pack(raw: dict[str, Any]) -> RulePack:
    """A pack that says something the code does not do is refused, here, before any case runs. Read and then ignored,
    it would let the console show one rule while customers are paid, and told, by another."""
    _only_known("pack", raw, _PACK_KEYS)
    for key, fixed in _FIXED.items():
        if key in raw and raw[key] != fixed:
            raise ValueError(
                f"pack: {key} is {raw[key]!r}, but only {fixed!r} is built in. Replies to customers, the check of "
                "their wording and the ledger's notes name ₹100 per day in India; another value needs a change to "
                "the code, not only to the pack."
            )
    rules = []
    for r in raw["rules"]:
        _only_known(f"rule {r.get('id')}", r, _RULE_KEYS)
        match = r["match"]
        _only_known(f"rule {r.get('id')}, match", match, _MATCH_KEYS)
        # A pack that names another receiver would be read and then ignored: the sender would still be paid,
        # and told so. Refusing it here says so before any case runs.
        receiver = r.get("compensation_to", "remitter")
        if receiver != "remitter":
            raise ValueError(
                f"rule {r['id']}: compensation_to is {receiver!r}, but only 'remitter' can be paid. "
                "The ledger always credits the customer who was debited (ledger.pay_compensation); "
                "paying anyone else needs a change to the code, not only to the pack."
            )
        rules.append(
            Rule(
                id=r["id"],
                annex_row=str(r["annex_row"]),
                rail=match["rail"],
                flow=match["flow"],
                incident=r["incident"],
                remedy=r["remedy"],
                compensation_text=r.get("compensation", ""),
                tat_days=int(r.get("tat_days", 0)),
                compensation_to=receiver,
                credit_push=bool(r.get("credit_push", False)),
                applies_when_successful=bool(r.get("applies_when_successful", False)),
                mandate_revoked=match.get("mandate_revoked"),
                delegate=bool(r.get("delegate", False)),
            )
        )
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate rule ids in pack")
    return RulePack(
        pack=raw["pack"],
        title=raw["title"],
        citation=raw["citation"],
        source_url=raw["source_url"],
        compensation_per_day_paise=int(raw["compensation_per_day_paise"]),
        rules=tuple(rules),
        general_instructions=tuple(raw.get("general_instructions", [])),
        interpretations=tuple((i["id"], i["text"]) for i in raw.get("interpretations", [])),
    )


def _pack_text(name: str) -> str:
    return resources.files("undebit.policy.packs").joinpath(f"{name}.yaml").read_text(encoding="utf-8")


@cache
def load_pack(name: str = "rbi_tat_2019") -> RulePack:
    return _parse_pack(yaml.safe_load(_pack_text(name)))


@cache
def pack_digest(name: str = "rbi_tat_2019") -> str:
    """Fingerprint of a rule pack's text: any change to the rules makes a new agent version (agent/version.py)."""
    return hashlib.sha256(_pack_text(name).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TxnFacts:
    """What the ledger and the rail say about one transaction (all amounts in paise)."""

    txn_id: str
    rail: str
    flow: str
    status: TxnStatus
    amount_paise: int
    debited_paise: int
    reversed_paise: int
    compensation_paid_paise: int
    initiated_at: datetime
    reversal_completed_at: datetime | None = None
    domestic: bool = True
    mandate_revoked: bool = False
    underlying_rail: str | None = None
    underlying_flow: str | None = None

    def __post_init__(self) -> None:
        if self.initiated_at.tzinfo is None:
            raise ValueError("initiated_at must be timezone-aware")
        for name in ("amount_paise", "debited_paise", "reversed_paise", "compensation_paid_paise"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must not be negative")
        fully_back = self.debited_paise > 0 and self.reversed_paise >= self.debited_paise
        if fully_back and self.reversal_completed_at is None:
            raise ValueError("a fully reversed debit needs reversal_completed_at (R)")


@dataclass(frozen=True)
class RecommendedAction:
    action: ActionType
    amount_paise: int = 0
    reason: str = ""


@dataclass(frozen=True)
class Assessment:
    txn_id: str
    pack: str
    rule_id: str | None
    annex_row: str | None
    citation: str
    covered: bool
    status: str
    t_date: date
    deadline: date | None
    as_of: date
    days_delayed: int
    refund_due_paise: int
    compensation_accrued_paise: int
    compensation_outstanding_paise: int
    compensation_to: str | None
    recommended: tuple[RecommendedAction, ...]
    explanation: str
    incident: str | None = None
    remedy: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)
    # R: the day the money came back (resolved cases). The explanation quotes it, so a reply may cite it.
    reversal_date: date | None = None

    def amount_for(self, action: ActionType) -> int:
        return sum(a.amount_paise for a in self.recommended if a.action == action)

    @property
    def action_set(self) -> tuple[str, ...]:
        return tuple(sorted({a.action.value for a in self.recommended}))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["t_date"] = self.t_date.isoformat()
        d["deadline"] = self.deadline.isoformat() if self.deadline else None
        d["as_of"] = self.as_of.isoformat()
        d["reversal_date"] = self.reversal_date.isoformat() if self.reversal_date else None
        d["recommended"] = [
            {
                "action": a.action.value,
                "amount_paise": a.amount_paise,
                "amount": rupees(a.amount_paise),
                "reason": a.reason,
            }
            for a in self.recommended
        ]
        d["refund_due"] = rupees(self.refund_due_paise)
        d["compensation_outstanding"] = rupees(self.compensation_outstanding_paise)
        return d


class PolicyEngine:
    def __init__(self, pack: RulePack | None = None) -> None:
        self.pack = pack or load_pack()

    def resolve_rule(self, facts: TxnFacts) -> Rule | None:
        rule = self.pack.match(facts.rail, facts.flow, mandate_revoked=facts.mandate_revoked)
        if rule is not None and rule.delegate:
            rule = self.pack.match(
                facts.underlying_rail, facts.underlying_flow, mandate_revoked=facts.mandate_revoked
            )
        return rule

    def assess(self, facts: TxnFacts, now: datetime) -> Assessment:
        t_date = ist_date(facts.initiated_at)
        as_of = max(ist_date(now), t_date)
        per_day = self.pack.compensation_per_day_paise
        base: dict[str, Any] = {
            "txn_id": facts.txn_id,
            "pack": self.pack.pack,
            "citation": self.pack.citation,
            "t_date": t_date,
            "as_of": as_of,
        }

        if not facts.domestic:
            return Assessment(
                **base,
                rule_id=None,
                annex_row=None,
                covered=False,
                status="not_covered",
                deadline=None,
                days_delayed=0,
                refund_due_paise=max(0, facts.debited_paise - facts.reversed_paise),
                compensation_accrued_paise=0,
                compensation_outstanding_paise=0,
                compensation_to=None,
                recommended=(
                    RecommendedAction(
                        ActionType.ESCALATE_TO_HUMAN,
                        reason="International transaction: the RBI TAT framework covers domestic transactions only.",
                    ),
                ),
                explanation="This payment is not domestic, so the RBI failed-transaction rules do not apply. A person will review it.",
            )

        rule = self.resolve_rule(facts)
        if rule is None:
            return Assessment(
                **base,
                rule_id=None,
                annex_row=None,
                covered=False,
                status="not_covered",
                deadline=None,
                days_delayed=0,
                refund_due_paise=max(0, facts.debited_paise - facts.reversed_paise),
                compensation_accrued_paise=0,
                compensation_outstanding_paise=0,
                compensation_to=None,
                recommended=(
                    RecommendedAction(
                        ActionType.ESCALATE_TO_HUMAN,
                        reason=f"No rule in {self.pack.pack} for rail={facts.rail} flow={facts.flow}.",
                    ),
                ),
                explanation="No failed-transaction rule matches this payment type. A person will review it.",
            )

        rule_fields: dict[str, Any] = {
            "rule_id": rule.id,
            "annex_row": rule.annex_row,
            "incident": rule.incident,
            "remedy": rule.remedy,
            "compensation_to": rule.compensation_to,
        }
        deadline = t_date + timedelta(days=rule.tat_days)
        outstanding = max(0, facts.debited_paise - facts.reversed_paise)

        nothing_owed = facts.debited_paise == 0 or facts.status == TxnStatus.FAILED_NOT_DEBITED
        if facts.status == TxnStatus.SUCCESS and not rule.applies_when_successful:
            nothing_owed = True
        if nothing_owed:
            why = (
                "The payment was completed successfully."
                if facts.status == TxnStatus.SUCCESS
                else "The customer's account was not debited."
            )
            return Assessment(
                **base,
                **rule_fields,
                covered=True,
                status="nothing_owed",
                deadline=deadline,
                days_delayed=0,
                refund_due_paise=0,
                compensation_accrued_paise=0,
                compensation_outstanding_paise=0,
                recommended=(RecommendedAction(ActionType.CLOSE_NO_ACTION, reason=why),),
                explanation=f"{why} Nothing is owed under annex row {rule.annex_row}.",
            )

        if outstanding == 0:
            assert facts.reversal_completed_at is not None  # guaranteed by TxnFacts
            r_date = ist_date(facts.reversal_completed_at)
            days = max(0, (r_date - deadline).days)
            accrued = days * per_day
            comp_out = max(0, accrued - facts.compensation_paid_paise)
            if comp_out > 0:
                recommended: tuple[RecommendedAction, ...] = (
                    RecommendedAction(
                        ActionType.PAY_COMPENSATION,
                        comp_out,
                        f"Reversed on {r_date.isoformat()}, {days} day(s) after the T+{rule.tat_days} deadline "
                        f"({deadline.isoformat()}); {rupees(per_day)} per day is owed and {rupees(comp_out)} is still unpaid.",
                    ),
                )
            else:
                recommended = (
                    RecommendedAction(
                        ActionType.CLOSE_NO_ACTION,
                        reason=f"Reversed on {r_date.isoformat()}"
                        + (" within the TAT." if days == 0 else "; compensation already paid."),
                    ),
                )
            return Assessment(
                **base,
                **rule_fields,
                covered=True,
                status="resolved_late" if days > 0 else "resolved_on_time",
                deadline=deadline,
                days_delayed=days,
                refund_due_paise=0,
                compensation_accrued_paise=accrued,
                compensation_outstanding_paise=comp_out,
                recommended=recommended,
                explanation=(
                    f"The money came back on {r_date.isoformat()}. The deadline was {deadline.isoformat()} "
                    f"(T+{rule.tat_days}), so the delay was {days} day(s)."
                    + (f" Compensation owed: {rupees(accrued)}, unpaid: {rupees(comp_out)}." if days else "")
                ),
                reversal_date=r_date,
            )

        if as_of <= deadline:
            if rule.applies_when_successful:
                # The bank itself must resolve this (no rail reversal will come): refund now.
                recommended = (
                    RecommendedAction(
                        ActionType.REVERSE_DEBIT,
                        outstanding,
                        f"{rule.remedy} Deadline {deadline.isoformat()}.",
                    ),
                )
                status, explanation = (
                    "within_tat",
                    f"The bank must refund {rupees(outstanding)} by {deadline.isoformat()} (annex row {rule.annex_row}).",
                )
            else:
                recommended = (
                    RecommendedAction(
                        ActionType.WAIT_FOR_AUTO_REVERSAL,
                        0,
                        f"Inside the TAT: the rail must reverse {rupees(outstanding)} by {deadline.isoformat()} (T+{rule.tat_days}).",
                    ),
                )
                status, explanation = (
                    "within_tat",
                    f"{rupees(outstanding)} should come back automatically by {deadline.isoformat()}. "
                    f"If it does not, {rupees(per_day)} per day of delay is owed from the next day.",
                )
            return Assessment(
                **base,
                **rule_fields,
                covered=True,
                status=status,
                deadline=deadline,
                days_delayed=0,
                refund_due_paise=outstanding,
                compensation_accrued_paise=0,
                compensation_outstanding_paise=0,
                recommended=recommended,
                explanation=explanation,
            )

        days = (as_of - deadline).days
        accrued = days * per_day
        comp_out = max(0, accrued - facts.compensation_paid_paise)
        actions = [
            RecommendedAction(
                ActionType.REVERSE_DEBIT,
                outstanding,
                f"TAT breached: the deadline was {deadline.isoformat()} (T+{rule.tat_days}) and {rupees(outstanding)} is still outstanding.",
            )
        ]
        if comp_out > 0:
            actions.append(
                RecommendedAction(
                    ActionType.PAY_COMPENSATION,
                    comp_out,
                    f"{days} day(s) beyond the deadline at {rupees(per_day)} per day = {rupees(accrued)}; {rupees(comp_out)} unpaid.",
                )
            )
        if rule.credit_push or facts.status == TxnStatus.PENDING:
            actions.append(
                RecommendedAction(
                    ActionType.RAISE_BENEFICIARY_DISPUTE,
                    0,
                    "Recover the stuck funds from the counterparty bank through the network's dispute process.",
                )
            )
        return Assessment(
            **base,
            **rule_fields,
            covered=True,
            status="breached_open",
            deadline=deadline,
            days_delayed=days,
            refund_due_paise=outstanding,
            compensation_accrued_paise=accrued,
            compensation_outstanding_paise=comp_out,
            recommended=tuple(actions),
            explanation=(
                f"The deadline to return {rupees(outstanding)} was {deadline.isoformat()} and it has not come back. "
                f"Refund it now and pay {rupees(comp_out)} compensation ({days} day(s) x {rupees(per_day)})."
            ),
        )
