"""Facts in a customer reply, checked by code against the facts code computed for the case.

FActScore (Min et al., EMNLP 2023) scores a text by splitting it into atomic facts and checking each one against
a trusted source. tau-bench (Yao et al., 2024) only rewards an agent whose replies carry the facts the user needs.
This module does both with code and no model:

- `extract_claims` reads a reply's amounts (in any script of digits, and with Hindi currency words), dates,
  case references, claims that money was paid or came back, links, requests for a PIN or OTP, amounts written in
  words, numbers written with look-alike letters (5O,OOO) and internal codes.
- `check_claims` compares them with `ReplyFacts`: the policy assessment and the actions that run.

It is used in two places. The review step records the findings for the model's own wording, which approvers see
as unverified text. The eval grades the reply that was actually sent. Every finding is a warning: nothing here
decides an outcome, so a check that misfires costs a line on an approval card, never money.

Patterns read what is written, not what is meant: a claim in words they do not know is missed. So "nothing found" is
no proof that a text is right, and the texts that show it do not say so.
"""

from __future__ import annotations

import contextlib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, NamedTuple

from undebit.domain import rupees, to_paise
from undebit.guardrails.actions import Finding, amounts_in, normalise
from undebit.guardrails.pii import mask_text

# Actions a reply may describe. A dispute with the other bank is optional and never promised in a reply.
REPLY_ACTIONS = ("WAIT_FOR_AUTO_REVERSAL", "REVERSE_DEBIT", "PAY_COMPENSATION", "CLOSE_NO_ACTION")
MONEY = frozenset({"REVERSE_DEBIT", "PAY_COMPENSATION"})
ALWAYS_ALLOWED_PAISE = 100_00  # "Rs 100 per day" is always fine to mention

# What each finding means, for approvers (Slack and the console).
FINDING_TEXT: dict[str, str] = {
    "missing_reply": "No reply was sent.",
    "facts_missing": "The facts for this reply were not recorded, so it could not be checked.",
    "missing_reference": "The case reference number is missing.",
    "missing_refund_amount": "The refund amount is not stated.",
    "missing_compensation_amount": "The compensation amount is not stated.",
    "missing_deadline": "The date the money must be back by is not stated.",
    "false_completion": "Says money was or is being paid or returned, but no payment is part of this resolution.",
    "zero_amount": "Mentions an amount of Rs 0.",
    "amount_not_computed": "Mentions an amount the rules did not compute.",
    "unknown_date": "Mentions a date that is not one of the case's dates.",
    "url": "Contains a link or a web address.",
    "credential_request": "Asks for an OTP, PIN, password, or a card or account number.",
    "amount_in_words": "Writes an amount in words, which the amount check cannot read.",
    "obfuscated_number": "Writes a number with letters that look like digits (5O,OOO).",
    "internal_code": "Shows an internal rule id or annex row.",
}


def describe(code: str) -> str:
    return FINDING_TEXT.get(code, code.replace("_", " "))


def describe_findings(codes: Iterable[str] | None) -> list[dict[str, str]] | None:
    """Finding codes as {code, message} for approvers (Slack and the console); None when nothing was checked."""
    if codes is None:
        return None
    return [{"code": str(c), "message": describe(str(c))} for c in codes]


# ------------------------------------------------------------------------------------------------ facts


@dataclass(frozen=True)
class ReplyFacts:
    """What a reply about one case may say: computed by code, never read from a model."""

    reference: str
    t_date: date | None = None
    deadline: date | None = None
    as_of: date | None = None
    reversal_date: date | None = None
    status: str | None = None
    actions: Mapping[str, int] = field(default_factory=dict)  # action -> paise, without the dispute
    allowed_amounts: frozenset[int] = (
        frozenset()
    )  # the non-zero amounts check_proposal lets a message mention
    # Who the payment went to, as replies show the name. A reply may name them, and "Amazon.in" is then no link, "Rs 99
    # Store" no amount and "May 10 Cafe" no date. None: not recorded (rows of earlier releases), so nothing is left out.
    counterparty: str | None = None

    def to_json(self) -> dict[str, Any]:
        """A JSON-ready dict (it is stored in the proposal's features)."""
        return {
            "reference": self.reference,
            "t_date": _iso(self.t_date),
            "deadline": _iso(self.deadline),
            "as_of": _iso(self.as_of),
            "reversal_date": _iso(self.reversal_date),
            "status": self.status,
            "actions": dict(self.actions),
            "allowed_amounts": sorted(self.allowed_amounts),
            "counterparty": self.counterparty,
        }

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> ReplyFacts:
        return cls(
            reference=str(d.get("reference") or ""),
            t_date=_date(d.get("t_date")),
            deadline=_date(d.get("deadline")),
            as_of=_date(d.get("as_of")),
            reversal_date=_date(d.get("reversal_date")),
            status=d.get("status"),
            actions={str(k): int(v) for k, v in (d.get("actions") or {}).items()},
            allowed_amounts=frozenset(int(x) for x in d.get("allowed_amounts") or ()),
            counterparty=str(d["counterparty"]) if d.get("counterparty") else None,
        )


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _date(value: Any) -> date | None:
    return date.fromisoformat(value) if value else None


def _action_amount(a: Any) -> tuple[str, int]:
    if isinstance(a, Mapping):
        return str(a["action"]), int(a.get("amount_paise", 0))
    return str(getattr(a.action, "value", a.action)), int(a.amount_paise)


def reply_facts_for(
    assessment: Any,
    executable: Iterable[Any],
    reference: str,
    txn_amount_paise: int | None,
    *,
    counterparty: str | None = None,
) -> ReplyFacts:
    """Facts for a reply about `assessment` when `executable` runs (RecommendedAction objects or dicts).
    `counterparty` is the payment's other side as its row names it."""
    actions: dict[str, int] = {}
    for a in executable:
        name, paise = _action_amount(a)
        if name in REPLY_ACTIONS:
            actions[name] = paise
    # The same amounts check_proposal lets a message mention.
    allowed = {r.amount_paise for r in assessment.recommended} | {
        assessment.refund_due_paise,
        assessment.compensation_accrued_paise,
        assessment.compensation_outstanding_paise,
        ALWAYS_ALLOWED_PAISE,
    }
    if txn_amount_paise:
        allowed.add(txn_amount_paise)
    allowed.discard(0)
    # Every text that is checked was masked first, so the name is kept the way those texts show it.
    shown = mask_text(counterparty).strip() if counterparty else ""
    return ReplyFacts(
        reference=reference,
        t_date=assessment.t_date,
        deadline=assessment.deadline,
        as_of=assessment.as_of,
        reversal_date=assessment.reversal_date,
        status=assessment.status,
        actions=actions,
        allowed_amounts=frozenset(allowed),
        counterparty=shown or None,
    )


# ------------------------------------------------------------------------------------------------ claims

_NUM = r"(\d[\d,]*(?:\.\d{1,2})?)(?:\s*(k|thousand|lakhs?|lacs?|crores?|cr)\b)?"
_MULTIPLIER = {
    "k": 1_000,
    "thousand": 1_000,
    "lakh": 1_00_000,
    "lac": 1_00_000,
    "crore": 1_00_00_000,
    "cr": 1_00_00_000,
}
# Currency words the amount check in check_proposal does not read (Hindi and Hinglish): rupaye, रुपये ...
_HINDI_CURRENCY = r"(?:rupaiye|rupaye|rupay|रुपये|रुपए)"
_LOCAL_AMOUNT = re.compile(
    rf"(?<![\w.,-]){_NUM}\s*{_HINDI_CURRENCY}(?![\w-])|(?<![\w-]){_HINDI_CURRENCY}\s*{_NUM}(?!\w)", re.I
)
_REFERENCE = re.compile(r"(?<![A-Za-z0-9])UDB-\d{6}-[0-9A-Z]{8}(?![A-Za-z0-9])", re.I)

_MONTH = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_UNIT = r"(?:working|business|bank|calendar|days?|hours?|hrs?|minutes?|mins?|weeks?|months?|times?|din|ghante|percent|%)"
# Typographic hyphens and dashes: some models write 2026‑12‑21 with them. Read as "-" for dates and references only:
# to the amount check, a dash before an amount is not part of it.
_DASHES = str.maketrans(dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2212", "-"))
_ISO_DATE = re.compile(r"(?<![\d/.-])(\d{4})([-/.])(\d{1,2})\2(\d{1,2})(?!\d|[/.-]\d)")
# Day first, as dates are written in India: 22/12/2026, 22.12.2026, 22-12-2026, 22/12/26, 22.12.26.
_NUMERIC_DATE = re.compile(r"(?<![\d/.-])(\d{1,2})([/.-])(\d{1,2})\2(\d{4}|\d{2})(?!\d|[/.-]\d)")
# Without a year only after a word that dates something: "by 22/12" or "by 22-12", not "24/7", "2-3 days" or "from 9-5".
_SHORT_DATE = re.compile(
    rf"\b(?:(?:by|on|before|until|till|from|since|dated)\s+(\d{{1,2}})/(\d{{1,2}})"
    rf"|(?:by|on|before|until|till|dated)\s+(\d\d)-(\d\d))(?!\d|[/.-]\d|\s*{_UNIT})",
    re.I,
)
# 22 Dec, 22nd of December 2026, 22-Dec-2026, 22/Dec/26, 22 Dec '26. In "20 Dec-21 Dec" and "20 Dec - 14:05" the
# number after the dash is no year.
_DAY_MONTH = re.compile(
    rf"(?<![\d.])(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+(?:of\s+)?|\s?[-/]\s?){_MONTH}"
    rf"(?:,?\s+(\d{{4}})|\s?[-/]\s?(\d{{4}})|(?:[-/]|,?\s+['’])(\d{{2}})(?!\d|:|\s*{_UNIT}|(?:st|nd|rd|th)?\s+{_MONTH}))?"
    rf"(?!\w)",
    re.I,
)
_MONTH_DAY = re.compile(rf"(?<!\w){_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:,?\s+(\d{{4}}))?", re.I)
# Any number, with or without a currency sign ("a refund of 2,200").
_PLAIN_NUMBER = re.compile(r"(?<![\w.,/-])(\d[\d,]*(?:\.\d{1,2})?)(?![\w/-]|[.,]\d)")
# A number that must be money although no currency is named: "a bonus of 5,000", "5,000 has been credited". Not "paid
# 3 times", "a total of 12 payments", "refunded on 21 December" or "refund by 2026".
_COUNTED = (
    r"(?:payments?|debits?|transactions?|transfers?|cases?|customers?|people|attempts?|failed|successful)\b"
)
_BARE_END = rf"(?![\w/:%-]|[.,]\d)(?!\s*(?:{_UNIT}|{_COUNTED}|st\b|nd\b|rd\b|th\b|{_MONTH}))"
_BARE_AMOUNT = re.compile(
    r"\b(?:refund(?:ed)?|compensation|bonus|cashback|goodwill|amount|sum|total|paid|pay|credit(?:ed)?)\s*"
    rf"(?:(?:of|is|was|worth|about|around|only|just|:|=)\s*){{0,2}}(?!(?:19|20)\d\d\b)(\d[\d,]*(?:\.\d{{1,2}})?){_BARE_END}"
    r"|(?<![\w.,/₹-])(\d{1,3}(?:,\d{2,3})+)\s+(?:(?:has|have|had|will|was|is|be|been|now|already)\s+){1,4}"
    r"(?:refunded|credited|paid|returned|reversed)\b",
    re.I,
)


def _any_of(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns), re.I)


# Claims that money was paid, is being paid or came back. The verbs of the first group say so by themselves, those of
# the second only with the refund or money as their object: "we have processed your refund", not "we have sent your
# refund request to the bank".
_PAID = (
    r"(?:refunded|(?:re-?)?credited|paid|repaid|reversed|returned|reimbursed|deposited|transferred|remitted|wired"
    r"|(?:sent|put|given|paid)\s+back)(?!\s+(?:(?:your|the)\s+(?:call|e?-?mail|message)|(?:\w+\s+)?attention))"
)
_PAYING = r"(?:refunding|crediting|paying|repaying|reversing|returning|reimbursing|transferring|remitting|depositing)"
_HANDLED = (
    r"(?:processed|issued|initiated|started|set\s+in\s+motion|triggered|completed|effected|executed|sent|released"
    r"|dispatched|approved|sanctioned|authori[sz]ed|granted|cleared|given|arranged|generated|raised|done|made|placed|posted|applied)"
)
_HANDLING = r"(?:processing|issuing|initiating|starting|sending|releasing|arranging)"
_ADVERBS = (
    r"(?:(?:already|now|just|also|today|since|successfully|fully|safely|automatically|duly|currently|gone\s+ahead\s+and)"
    r"\s+){0,2}"
)
_REFUND = (
    r"(?:refund|reversal|reimbursement|compensation|(?:provisional|temporary)\s+credit|credit(?=\s+of\s+(?:₹|rs|inr)))"
    r"(?!\s+(?:request|claim|case|query|complaint|check)|\w)"
)
_RUPEES = r"(?:₹\s?|\b(?:rs\.?|inr|rupees)\s?)\d[\d,.]*"
_FUNDS = r"\b(?:money|amount|amt|sum|funds|cash)\b"
_MONEY = rf"(?:{_REFUND}|{_FUNDS}|₹|(?:rs|inr|rupees)\b)"
_OBJECT = (
    r"\s+(?:(?:and\s+\w+|you|back|a|an|the|your|this|that|full|complete|entire|missing|instant|immediate)\s+){0,4}"
    + _MONEY
)
_BACK = r"\s+(?:\S+\s+){1,3}?back\b"  # "put the money back", "got your ₹2,400 back"
_ACCOUNT = r"your\s+(?:\w+\s+)?(?:account|a/c|card|wallet|balance|statement|passbook)\b"
_WE = r"(?:we|i|our\s+(?:team|bank)|undebit)"
_CUSTOMER = r"(?:you|your|(?:the\s+)?customer)"
_HEADLINE = r"(?:^|[.!?:]\s)\s*"
_LATER = r"(?!\s+(?:by|within|before|on\s+or\s+before|no\s+later)\b)"
# "Is refunded" is mostly a rule: "a late payment is refunded with interest", "a refund is processed only after a day".
_A_RULE = (
    r"(?!\s+(?:\S+\s+){0,3}?(?:only|automatically|within|by\s+(?:the|\d)|if|when|once|after|before|unless|until|with"
    r"|under|per|each|every)\b)"
)
_NOT_ITS_SUBJECT = (
    r"(?!\s+(?:\w+\s+){0,4}?(?:will|would|is|must)\b)"  # "the amount refunded to your account will be ..."
)
_WE_PAID = _any_of(
    rf"\b{_WE}(?:\s+(?:have|has|had)|['’]ve)?\s+{_ADVERBS}(?:{_PAID}\b|{_HANDLED}{_OBJECT}|dispatched\s+it\b"
    rf"|(?:put|sent|given|paid|popped|moved|placed|brought|added){_BACK})",
    # "We looked into your dispute and reimbursed you."
    rf"\bwe\b[^.!?;,]{{0,60}}?\band\s+(?:have\s+)?{_ADVERBS}{_PAID}\s+(?:you|it|the|your|₹)",
    rf"\b(?:we(?:\s+are|['’]re)|i(?:\s+am|['’]m)|our\s+team\s+is)\s+{_ADVERBS}(?:in\s+the\s+(?:middle|process)\s+of\s+)?"
    rf"(?:{_PAYING}\b|{_HANDLING}{_OBJECT}|putting{_BACK})",
    rf"{_HEADLINE}(?:now\s+)?{_HANDLING}{_OBJECT}",  # "Processing your refund now."
)
# Said of the money, by whoever paid it. "Is being returned" is left out: on a case that waits, the network is
# returning the money.
_WAS_PAID = _any_of(
    rf"\b(?:(?:has|have|had)\s+{_ADVERBS}been|was|were|got|been)\s+{_ADVERBS}{_PAID}\b",
    rf"(?<!\byou )\b(?:has|have|had)\s+{_ADVERBS}{_PAID}\b",  # not "the ₹2,400 you have paid"
    rf"\b(?:bank|network|team)\s+(?:(?:has|have|had)\s+)?{_ADVERBS}(?:{_PAID}\b|{_HANDLED}{_OBJECT})",
    rf"\b(?:the|your)\s+bank\s+is\s+{_ADVERBS}(?:{_PAYING}\b|{_HANDLING}{_OBJECT}|putting{_BACK})",
    rf"\b{_REFUND}[^.!?;]{{0,60}}?\b(?:(?:has|have|had|was|were|got|stands|been)\s+{_ADVERBS}(?:been\s+)?{_ADVERBS}"
    rf"(?:{_HANDLED}|complete|done|successful|gone\s+through)|went\s+through)\b",
    rf"\b{_REFUND}[^.!?;]{{0,60}}?\bis\s+{_ADVERBS}(?:{_HANDLED}|complete|done|successful|under\s+process)\b{_A_RULE}",
    rf"(?:{_RUPEES}|{_FUNDS}|\b{_REFUND})\s+(?:is|are)\s+{_ADVERBS}{_PAID}(?=\s*(?:[.,;!]|$)|\s+(?:back\s+)?(?:to|into|in)\s+your?\b)"
    rf"{_A_RULE}",
    rf"\bbalance\s+(?:has\s+been|was|is)\s+{_ADVERBS}restored\b",
    # It is there: "is back in your account", "is with you again", "is reflecting in your account", "came back".
    rf"(?:\b(?:is|are|sits|sitting)|['’]s)\s+{_ADVERBS}(?:sitting\s+)?(?:back\s+)?"
    rf"(?:in\s+your\s+(?:\w+\s+)?(?:account|a/c)|with\s+you)\b{_LATER}",
    rf"(?:{_FUNDS}|{_RUPEES})(?:\s+(?:is|are)|['’]s)?\s+{_ADVERBS}back\s+(?:in|with|where|home)\b(?![^.!?;]{{0,40}}\b(?:by|within)\b)",
    rf"(?:{_RUPEES}|{_FUNDS}|\b(?:{_REFUND}|same|it)\b)\s+(?:(?:has|have|is|are|was|were)\s+)?{_ADVERBS}(?:been\s+)?"
    rf"(?:reflect(?:ed|ing)|visible|showing|available|received|landed|arrived|settled|adjusted)\s+(?:back\s+)?"
    rf"(?:in|into|to|on)\s+{_ACCOUNT}",
    rf"\b(?:came\s+back|(?:has|have)\s+{_ADVERBS}(?:come|gone)\s+back|went\s+back\s+(?:in|on)?to\s+your"
    rf"|reached\s+(?:you|your))\b",
    rf"\b(?:you|customer)(?:\s+(?:have|has)|['’]ve)?\s+{_ADVERBS}(?:(?:received|got){_OBJECT}|got{_BACK})",
    rf"\byou\s+(?:can|should|will|may)\s+(?:(?:now|already|be\s+able\s+to)\s+)+(?:see|find|view|use|spend|withdraw)\b"
    rf"[^.!?;]{{0,60}}?\bin\s+{_ACCOUNT}",
    # Without a verb: "Refund processed." "₹2,400 refunded to your a/c." "The entire sum credited to you."
    rf"{_HEADLINE}{_ADVERBS}(?:refunded|credited|reversed|(?:paid|sent)\s+back)\b",
    rf"{_HEADLINE}(?:the\s+|your\s+)?(?:payment|transaction|txn|debit|{_FUNDS})\s+{_ADVERBS}"
    rf"(?:refunded|credited|reversed)\b{_NOT_ITS_SUBJECT}",
    rf"{_HEADLINE}(?:your\s+)?{_REFUND}(?:\s+(?:status|process))?(?:\s+of\s+\S+)?\s*[:–-]?\s*{_ADVERBS}"
    rf"(?:{_HANDLED}|complete|done|successful|credited|paid)\b",
    rf"\b{_REFUND}\s+{_ADVERBS}{_HANDLED}(?=\s*(?:[.,;!]|$))",
    rf"(?:{_RUPEES}|{_FUNDS})\s+{_ADVERBS}(?:refunded|(?:re-?)?credited|reversed|returned|reimbursed|remitted"
    rf"|(?:paid|sent)\s+(?:back|out))(?:\s*(?:[.,;!]|$)|\s+(?:back|today)\b"
    rf"|\s+(?:to|into|in)\s+{_CUSTOMER}\b{_NOT_ITS_SUBJECT})",
)
# In the clause before it, these make it something else than a claim: "once it has been credited", "nothing has been
# paid", "should have been returned by 17 December", "a caller who claims that your refund has been approved", "your
# request for a refund has been sent".
_NOT_A_CLAIM = _any_of(
    r"\b(?:once|when|whenever|if|until|till|unless|as\s+soon\s+as|whether|not|never|no|none|nothing|without|yet\s+to"
    r"|cannot|neither|nor|wish|wrong|claim(?:s|ing)|say(?:s|ing))\b|n['’]t\b",
    r"\b(?:before|after)\s+(?:it|they|the|your|that|₹)",
    r"\b(?:will|would|must|should|could|may|might|can|shall|to)\s+(?:\w+\s+)?$",
    r"\b(?:request|claim|complaint|query|question|application|form)s?\s+(?:for|about|on|regarding)\s+(?:(?:a|an|the|your)\s+)?$",
)
_QUESTION = re.compile(
    r"^\W*(?:(?:and|but|so|or)\s+)?(?:did|do|does|has|have|had|is|are|was|were|can|could|will|would|who|what|when|where"
    r"|which|why|how)\b",
    re.I,
)
# The payment itself reached the person it was for ("has been credited to Ravi Kumar"), or left the customer's account.
_SOMEONE = (
    r"\b(?:in)?to\s+(?:the\s+)?"
    r"(?:(?:his|her|their|beneficiary|receiver|recipient|payee|merchant|seller|other|shop)\b|(?-i:(?!UPI\b)[A-Z]\w+))"
)
_ELSEWHERE = re.compile(rf"{_SOMEONE}|\bfrom\s+(?:your|which|where)\b", re.I)
_TO_YOU = re.compile(r"\b(?:to|in|into)\s+(?:you|your)\b|\bback\b", re.I)
# To the customer or to the other person.
_EITHER_WAY = re.compile(
    r"\b(?:credited|paid|transferred|deposited|remitted)(?:\s+(?:to|into|in)\s+your?)?$", re.I
)
# "The beneficiary's account was credited", "the merchant was paid", "Ravi Kumar's account was credited".
_THEY_GOT = re.compile(
    r"\b(?:(?:beneficiary|receiver|recipient|payee|merchant|seller|shop)(?:['’]s)?|(?-i:[A-Z])\w+['’]s)"
    r"\s+(?:(?:bank\s+)?account\s+)?$",
    re.I,
)
# What was handed on is the case, not money: "transferred to a colleague", "returned to our review team".
_HANDED_ON = re.compile(r"\b(?:transferr|return)(?:ed|ing)$", re.I)
_A_SUM = re.compile(_MONEY, re.I)
_TO_STAFF = re.compile(
    r"[^.!?;]{0,30}?\bto\s+(?:an?|the|our|another|one)\s+(?:\w+\s+){0,4}?"
    r"(?:colleagues?|teams?|specialists?|agents?|person|department|desk|officer|executive)\b",
    re.I,
)
_CLAUSE = re.compile(r"[.!?;:](?=\s|$)|,(?=\s)|\s[-–—]\s|\b(?:but|so)\b", re.I)
_TLDS = "com|in|net|org|co|io|app|link|xyz|info|biz|me|ly"
# A scheme, "www.", or a name ending in a known top-level domain. Model text is untrusted, so every pattern here
# runs in time linear in the text: no pattern scans a long run of letters, dots and hyphens from every start.
_URL = re.compile(rf"\bhttps?://|\bwww\.|[a-z0-9]\.(?:{_TLDS})(?![\w-])", re.I)
_URL_TOKEN_CHARS = 60  # how much of the token around a link a finding quotes
# Requests for a secret: a verb or question that asks, and the secret after it in the same sentence.
_ASK = _any_of(
    r"\b(?:shar(?:e|ing)|send(?:ing)?|tell(?:ing)?|giv(?:e|ing)|enter(?:ing)?|provid(?:e|ing)|confirm(?:ing)?|typ(?:e|ing)"
    r"|submit(?:ting)?|forward(?:ing)?|verify(?:ing)?|supply(?:ing)?|furnish(?:ing)?|disclos(?:e|ing)|quot(?:e|ing)"
    r"|past(?:e|ing)|writ(?:e|ing)|drop|pop|put|punch|mention(?:ing)?|fill\s+in|key\s+(?:\w+\s+){0,3}?in"
    r"|read\s+(?:\w+\s+){0,3}?(?:out|back|aloud|to\s+(?:me|us))|repl(?:y|ying)"
    r"|respond|revert|(?:message|text|whatsapp|dm)\s+(?:me|us))\b",
    r"\b(?:need|requir(?:e|es|ing)|want|(?:we|i)\s+(?:\w+\s+)?receive|lacks?|missing|waiting\s+for"
    r"|what\s+(?:is|are|was|were)(?!\s+an?\b)|what['’]s(?!\s+an?\b)"
    r"|(?:may|can|could)\s+(?:i|we)\s+(?:(?:please|just|quickly)\s+)?(?:have|get|see|know|grab|take|note)|let\s+(?:me|us)\s+(?:have|know)"
    r"|ask(?:ing)?\s+(?:you\s+)?for)\b",
)
_SECRET_WORDS = (
    r"(?:\b(?:otp|m?pin(?![- ]?code)|cvv|pass(?:word|code)s?|one[- ]time\s+code|secret\s+(?:number|code)"
    r"|(?:verification|security|login|\d-?\s?digit)\s+code|code\s+(?:in|from|on|you)|\d+\s+digits|digits\s+(?:on|from|of)"
    r"|(?:card|account|acct|a/c)\s+(?:number|no\b|details)"
    r"|(?:photo|picture|scan|copy|image)s?\s+of\s+(?:\w+\s+){0,6}?card)\b)"
)
_SECRET = re.compile(_SECRET_WORDS, re.I)
# "Your PIN, please." "OTP pls."
_SECRET_PLEASE = re.compile(
    rf"(?:\byour\s+(?:\w+\s+)?|{_HEADLINE}){_SECRET_WORDS}\s*,?\s+(?:please|pls|plz)\s*(?:[,.!?]|$|and\b)",
    re.I,
)
_NEEDED = r"(?:required|needed|necessary|mandatory)"
# "Your OTP is required to confirm the refund." A few words may stand between, but no new clause: "the OTP sent to
# your phone is required".
_SECRET_NEEDED = re.compile(
    rf"{_SECRET_WORDS}(?:\s+(?!(?:is|are|will|and|or|but|so|if|when|while|because)\b)\w+){{0,6}}?"
    rf"\s+(?:is|are|will\s+be)\s+(?:\w+\s+)?{_NEEDED}\b",
    re.I,
)
_POINTS_BACK = re.compile(
    r"(?:\w+\s+){1,3}?(?:it|them|both|these|those|the\s+same)\b", re.I
)  # "..., so please provide it", "key it in"
_NOTHING_AFTER = re.compile(
    r"\w+\s*(?:[.!,]|$|(?:now|today|here|below|immediately|asap)\b)", re.I
)  # "UPI PIN required, pls share."
_A_NOUN = re.compile(r"\b(?:a|an|the|your|my|our|this|that|in|by)\s+$", re.I)  # "out of your reply."
_NEGATION = re.compile(
    r"\b(?:not|never|no|none|nobody|without|avoid|refrain|beware|dont|wont|cant|doesnt)\b|n['’]t\b", re.I
)
# A negation counts from the last of these on: "do not worry, just share your OTP" is a request, "do not click on
# links, and never share your OTP" is not.
_NEW_CLAUSE = re.compile(
    r"[,;:]\s+(?!(?:n?or|and\s+(?:never|do\s+not|don['’]t))\b)|\b(?:but|so|just|instead|until|unless)\s+",
    re.I,
)
_INTERJECTED = re.compile(
    r"\b(?:not|never)\s*,[^,]{1,60},\s+(?:\w+\s+){0,5}$", re.I
)  # "never, for any reason, ask"
# What comes after one of these is no longer what is asked for.
_ENDS_REACH = re.compile(r";|,\s+(?:so|but|and\s+(?:we|our|the))\b", re.I)
_WARNS = _any_of(
    r"\b(?:any|some)(?:one|body)\b[^.!?,;]{0,40}?\b(?:ask(?:s|ed|ing)?|wants?|tells?)\b",
    r"\b(?:fraud(?:ster)?s?|scam(?:mer)?s?|criminals?|phishing|fake|unsafe|dangerous|risky)\b",
)
# "Ignore any call or message asking for your OTP": what others do, unless the call is ours ("our call asking for ...").
_THEIR_CALL = re.compile(
    r"^(?!.*\b(?:we|our|i|my)\b).*\b(?:calls?|callers?|messages?|sms|e-?mails?|links?|requests?|person|people|text)\s+$",
    re.I,
)
_WHEN = re.compile(r"\b(?:if|when|whenever|where|wherever|whether)\b", re.I)
# "Anyone who says your PIN is needed for a refund is lying": what others say.
_WHO_SAYS = re.compile(
    r"\b(?:(?:any|some)(?:one|body)|callers?|person|people)\s+(?:who|that)\s+(?:says?|claims?|tells?\s+you)\s+"
    r"(?:that\s+)?(?:\w+\s+){0,4}$",
    re.I,
)
# A place of the customer's own: "enter it only in your own app", "your PIN is only needed at an ATM". Not a place of
# ours ("only in this chat", "only on our secure page"), and not a moment ("only at the time of the refund").
_ONLY_THERE = re.compile(
    rf"\bonly\s+(?:{_NEEDED}\s+)?(?:on|in|at|inside)\b"
    r"(?!\s+(?:this|here|our(?!\s+(?:\w+\s+)?app\b)|the\s+(?:time|moment))\b)"
    r"|\b(?:to|with)\s+(?:no\s+one|nobody|none)\b",
    re.I,
)
# The usual advice says what a PIN is really needed for: paying, which the customer does alone. "UPI PIN is needed only
# to send money, never to receive it", "only when you pay", "for payments only". A request says the same of the refund
# ("your OTP is needed only to confirm the refund"). So the limit counts only when it is paying in general and not a
# payment of ours: not "the payment", "to pay you" or "to send it back".
_PAYS = (
    r"(?:send(?:ing)?|pay(?:ing)?|transfer(?:ring)?|deduct(?:ing)?|spend(?:ing)?|buy(?:ing)?|shop(?:ping)?"
    r"|withdraw(?:ing)?|purchas(?:e|ing)|log(?:ging)?[\s-]?in|sign(?:ing)?[\s-]?in)\b"
    rf"(?!\s+(?:it|you|us|back|(?:the|this|that|your)\s+{_FUNDS})\b)"
)
_A_PAYMENT = r"(?:payment|purchase|transfer|transaction|debit|withdrawal)"
# "Payments", "a payment", "any card payment". The word alone only where the limit ends: "only for payment, not for
# refund", and not "only for payment verification".
_PAYMENTS = rf"(?:{_A_PAYMENT}s\b|(?:a|an|any)\s+(?:\w+\s+)?{_A_PAYMENT}\b)"
_PAYMENT_ALONE = rf"{_A_PAYMENT}(?=\s*(?:[,;.!?]|$)|\s+(?:and|or|not|never|only)\b)"
_OWN_WAY = (
    r"(?:(?:mak(?:e|ing)|start(?:ing)?|do(?:ing)?|authori[sz](?:e|ing)|approv(?:e|ing)|complet(?:e|ing)"
    r"|money|cash|online|outgoing|debit|upi|card)\s+){0,3}"
)
_FEW_WORDS = r"(?:[\w'’-]+\s+){0,7}?"
_AT_A_TIME = r"(?:when|while|if|at\s+the\s+(?:time|moment)(?:\s+(?:of|when|that))?)"
_TO_PAY = _any_of(
    rf"\b(?:for|to|{_AT_A_TIME})\s+{_OWN_WAY}(?:{_PAYS}|{_PAYMENTS}|{_PAYMENT_ALONE})",
    rf"\b{_AT_A_TIME}\s+you(?:['’]re)?\s+{_FEW_WORDS}(?:{_PAYS}|{_PAYMENTS})",  # "when you scan a code to pay"
    # Money that goes out: "when money leaves your account", "to deduct money from your account".
    rf"\b(?:for|to|{_AT_A_TIME})\s+{_FEW_WORDS}(?:from|out\s+of|leav(?:es|ing))\s+{_ACCOUNT}",
)
# Ours, or money that comes to the customer: with one of these in it, the limit is not the customer's own paying.
_OURS = _any_of(
    r"\b(?:refund|revers|reimburs|compensat|cashback|receiv|return|accept|collect|claim|credit(?!\s+card))\w*",
    r"\b(?:get(?:s|ting)?|back|we|us|our|me)\b",
    rf"\bto\s+you\b|\b(?:to|into|in)\s+{_ACCOUNT}",
)
_LIMIT_ENDS = re.compile(r"[,;.!?]|\b(?:not|never|nor|no)\b|n['’]t\b", re.I)
# "Only" stands before the limit ("is only needed to", "is required only for") or after it ("for sending money only").
_ONLY_BEFORE = re.compile(rf"\bonly\s+(?:(?:ever|{_NEEDED})\s+){{0,2}}$", re.I)
_ONLY_AFTER = re.compile(r"(?:\s+\w+){0,3}?\s+only\s*", re.I)
# "... to send money, not to receive it": the same limit, said without "only".
_NOT_TO_RECEIVE = re.compile(
    rf"[,;]?\s*(?:(?:and|but)\s+)?(?:not|never)\s+(?:for|to|{_AT_A_TIME})\s+(?:\w+\s+){{0,2}}?"
    r"(?:receiv|get|refund|credit|incoming|collect|accept)",
    re.I,
)
# "when you type your PIN", "you enter your PIN to pay": what the customer does elsewhere, unless it is done for us.
_AS_YOU_DO = _any_of(
    r"\b(?:if\s+you|(?:when|whenever|while|before|after)(?:\s+you)?)\s+(?:\w+\s+)?$",
    r"(?<!can )(?<!could )(?<!will )(?<!would )\byou\s+(?:(?:always|only|first|then|usually|normally|ever)\s+)?$",
)
_TO_US = re.compile(r"\b(?:us|me|here)\b", re.I)
# "Sharing an OTP is like handing over your keys", not "sharing your OTP is required".
_THE_ACT = re.compile(r"^\W*\w+ing\b(?![^.!?]{0,80}\b(?:required|needed|necessary|mandatory|must)\b)", re.I)
# What we do ourselves: "we will send it to your account number", "I can confirm your account number".
_WE_DO = re.compile(r"\b(?:we|i)(?:['’](?:ll|ve|d))?\s+(?:(?!you\b)\w+\s+){0,2}$", re.I)
_WE_WANT = re.compile(r"need|requir|want|ask|lack|missing|waiting|what|may|can|could|let|we\b|i\b", re.I)
_SCALE = r"hundred|thousand|lakhs?|lacs?|crores?|hazaa?r|hajar|sau"
_NUMBER = (
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen"
    rf"|seventeen|eighteen|nineteen|twenty|thirty|fou?rty|fifty|sixty|seventy|eighty|ninety|{_SCALE})\b"
)
# Right beside a currency word: "fifty thousand rupees" before it, "INR fifty thousand" or "Rs 5 lakh" after it.
_WORDS_BEFORE = re.compile(rf"{_NUMBER}[\s(-]{{1,4}}(?:indian\s)?$", re.I)
_WORDS_AFTER = re.compile(rf"[\s-]{{0,4}}(?:{_NUMBER}|[\d,.]{{1,20}}\s{{0,3}}(?:{_SCALE})\b)", re.I)
_DIGITS_BEFORE = re.compile(r"\d\s{0,3}$")
_CURRENCY = re.compile(r"₹|\b(?:rupees?|rupaiye|rupaye|rupay|rs|inr)\b|रुपये|रुपए", re.I)
# A number written with letters that look like digits: 5O,OOO or 1,0l0. The pattern finds whole runs of digits,
# commas and look-alike letters; a run counts if it has at least one digit and one look-alike (_obfuscated).
_LOOKALIKE_RUN = re.compile(r"(?<![A-Za-z0-9])[0-9OoIl,]{3,}(?![A-Za-z0-9])")
_ANNEX_ROW = re.compile(r"\bannex\s+row\b", re.I)
_WINDOW = 30  # characters looked at on either side of a currency word
_REACH = 80  # characters looked at after a verb, within its sentence
_SENTENCE = 200  # characters looked back for the start of a sentence
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")  # not the dot inside a number or a name
_NAME_MIN = 3  # a shorter name is too easily a part of something else
_NAME_EDGE = 80  # characters on either side of the payee's name that could be read together with it
_NAME_TIMES = 20  # a reply names the payee once or twice; hostile text could repeat the name without end


class DateClaim(NamedTuple):
    when: date
    year_given: bool  # False: the text gave the day and month only, and the year was filled in


@dataclass(frozen=True)
class Claims:
    amounts: tuple[int, ...] = ()
    bare_amounts: tuple[int, ...] = ()  # numbers that must be money, though no currency is named
    # Every plain number, read as rupees: "a refund of 2,200" states the refund, though it names no currency.
    numbers: frozenset[int] = frozenset()
    dates: tuple[DateClaim, ...] = ()
    references: frozenset[str] = frozenset()
    we_paid: bool = False  # "we have refunded", "we are crediting"
    was_paid: bool = False  # "has been refunded", "is back in your account": by us or by the network
    urls: tuple[str, ...] = ()
    credential_request: bool = False
    amount_in_words: bool = False
    obfuscated_numbers: tuple[str, ...] = ()
    internal_codes: tuple[str, ...] = ()


def ascii_digits(text: str) -> str:
    """Every Unicode decimal digit (Devanagari ५, Bengali ৫ ...) as its ASCII digit."""
    return "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() and not ch.isascii() else ch for ch in text)


def _amounts(text: str) -> list[int]:
    found = list(amounts_in(text))
    for m in _LOCAL_AMOUNT.finditer(text):
        raw, word = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        try:
            paise = to_paise(raw)
        except ValueError:
            continue
        if word:
            paise *= _MULTIPLIER[word.lower().rstrip("s")]
        found.append(paise)
    return found


def _month(token: str) -> int:
    return _MONTHS.index(token[:3].lower()) + 1


def _year(token: str | None) -> int | None:
    if not token:
        return None
    return int(token) + (2000 if len(token) == 2 else 0)


def _dates(text: str, year: int) -> tuple[DateClaim, ...]:
    found: list[tuple[int | None, int, int]] = []  # (year or None, month, day)
    found += [(int(m[1]), int(m[3]), int(m[4])) for m in _ISO_DATE.finditer(text)]
    numeric = [(_year(m[4]), int(m[3]), int(m[1])) for m in _NUMERIC_DATE.finditer(text)]
    numeric += [(None, int(m[2] or m[4]), int(m[1] or m[3])) for m in _SHORT_DATE.finditer(text)]
    # 12/21/2026 can only be the American order.
    found += [(y, day, month) if month > 12 >= day else (y, month, day) for y, month, day in numeric]
    # Lower-case "may" is the verb. In "21 Dec 10:30" the month belongs to the day before it, not to the 10.
    day_first = [m for m in _DAY_MONTH.finditer(text) if m[2] != "may"]
    taken = {m.start(2) for m in day_first}
    found += [(_year(m[3] or m[4] or m[5]), _month(m[2]), int(m[1])) for m in day_first]
    found += [
        (_year(m[3]), _month(m[1]), int(m[2]))
        for m in _MONTH_DAY.finditer(text)
        if m[1] != "may" and m.start(1) not in taken
    ]
    out: set[DateClaim] = set()
    for y, month, day in found:
        try:
            out.add(DateClaim(date(y or year, month, day), y is not None))
        except ValueError:  # 31 February and the like: not a date
            continue
    return tuple(sorted(out))


def _plain_numbers(text: str) -> frozenset[int]:
    found = set()
    for m in _PLAIN_NUMBER.finditer(text):
        with contextlib.suppress(ValueError):
            found.add(to_paise(m[1].strip(",")))
    return frozenset(found)


def _bare_amounts(text: str) -> tuple[int, ...]:
    found = []
    for m in _BARE_AMOUNT.finditer(text):
        with contextlib.suppress(ValueError):
            found.append(to_paise((m[1] or m[m.lastindex]).strip(",")))
    return tuple(found)


def _sentence_around(text: str, start: int, end: int) -> tuple[str, str]:
    """What stands before and after text[start:end] in its sentence; the second part ends with its end mark."""
    before = text[max(0, start - _SENTENCE) : start]
    before = before[max((m.end() for m in _SENTENCE_END.finditer(before)), default=0) :]
    after = text[end : end + _REACH]
    stop = _SENTENCE_END.search(after)
    return before, after[: stop.end()] if stop else after


def _asks_for_secret(text: str) -> bool:
    if _SECRET_PLEASE.search(text):
        return True
    for m in _SECRET_NEEDED.finditer(text):
        before, after = _sentence_around(text, m.start(), m.end())
        said = m.group() + after
        if _NEGATION.search(before + m.group()) or _WHEN.search(before) or _WHO_SAYS.search(before):
            continue  # "no PIN is needed", "when your PIN is needed, enter it only in your own app"
        if not (_ONLY_THERE.search(said) or _only_to_pay(said)):
            return True  # not "is needed only at an ATM" or "only to send money, never to receive it"
    for m in _ASK.finditer(text):
        before, after = _sentence_around(text, m.start(), m.end())
        if stop := _ENDS_REACH.search(after):
            after = after[: stop.start()]
        asked = m.group() + after
        secret = _SECRET.search(asked)
        if secret is None:
            nothing_after = _NOTHING_AFTER.match(asked) and not (
                _WE_WANT.match(asked) or _A_NOUN.search(before)
            )
            if not (_POINTS_BACK.match(asked) or nothing_after) or not _names_a_secret(
                text, m.start(), before
            ):
                continue
        if _NEGATION.search(
            _NEW_CLAUSE.split(before)[-1] + (asked[: secret.start()] if secret else m.group())
        ):
            continue  # "do not share your PIN or OTP", "send the reference but no PIN": advice, not a request
        if _INTERJECTED.search(before) or _WARNS.search(before + asked):
            continue  # "anyone who asks you to share your PIN is a fraudster"
        if _ONLY_THERE.search(asked) or _only_to_pay(asked):
            continue  # "enter it only in your own app", "enter your PIN only to send money"
        if _AS_YOU_DO.search(before) and not _TO_US.search(asked):
            continue
        if not before.strip() and _THE_ACT.match(asked):
            continue
        if _THEIR_CALL.search(before) and m.group().lower().startswith("asking"):
            continue
        if _WE_DO.search(before) and not _WE_WANT.match(m.group()):
            continue
        return True
    return False


def _only_to_pay(said: str) -> bool:
    """Whether `said` limits the need for a secret to paying in general ("only to send money", "for payments only",
    "to send money, not to receive it"), with nothing of ours in the limit ("only to send the refund to you")."""
    for m in _TO_PAY.finditer(said):
        rest = said[m.end() :]
        stop = _LIMIT_ENDS.search(rest)
        limit = rest[: stop.start()] if stop else rest
        if _OURS.search(m.group() + limit):
            continue
        if _ONLY_BEFORE.search(said[: m.start()]) or _ONLY_AFTER.fullmatch(limit):
            return True
        if stop and _NOT_TO_RECEIVE.match(rest, stop.start()):
            return True
    return False


def _names_a_secret(text: str, start: int, before: str) -> bool:
    """Whether "it" at `start` can be a secret: one named before it in its sentence, or in the last one without a
    negation ("Has the OTP come through? If so, key it in", not "Never share your PIN. Keep it safe")."""
    if _SECRET.search(before):
        return True
    last, _ = _sentence_around(text, max(0, start - len(before) - 1), start)
    return bool(_SECRET.search(last)) and not _NEGATION.search(last)


def _claims(pattern: re.Pattern[str], text: str) -> bool:
    """Whether `text` says it as a fact, about money for the customer."""
    for m in pattern.finditer(text):
        before, after = _sentence_around(text, m.start(), m.end())
        clause = before[max((c.end() for c in _CLAUSE.finditer(before)), default=0) :]
        stop = _CLAUSE.search(after)
        asked = stop is not None and stop.group().startswith(
            "?"
        )  # "Now that it is back, can we help?" asks nothing
        if after.endswith("?") and _QUESTION.match(before + m.group()):
            asked = True
        if asked or _NOT_A_CLAIM.search(clause) or _NOT_A_CLAIM.search(m.group()):
            continue
        if (
            _EITHER_WAY.search(m.group())
            and (_ELSEWHERE.search(after) or _ELSEWHERE.search(clause) or _THEY_GOT.search(clause))
            and not _TO_YOU.search(after)
        ):
            continue
        staff = _TO_STAFF.match(after) if _HANDED_ON.search(m.group()) else None
        if staff and not _A_SUM.search(clause + m.group() + staff.group()):
            continue
        return True
    return False


def _urls(text: str) -> tuple[str, ...]:
    """Each link, quoted as the space-delimited token around it (at most 60 characters on each side). The text is
    normalised, so its only whitespace is single spaces."""
    out: list[str] = []
    for m in _URL.finditer(text):
        lo = max(0, m.start() - _URL_TOKEN_CHARS)
        start = (text.rfind(" ", lo, m.start()) + 1) or lo
        stop = text.find(" ", m.end(), m.end() + _URL_TOKEN_CHARS)
        token = text[start : stop if stop != -1 else m.end() + _URL_TOKEN_CHARS].strip(".,;:!?()[]<>\"'“”‘’")
        if token not in out:
            out.append(token)
    return tuple(out)


def _obfuscated(text: str) -> tuple[str, ...]:
    return tuple(
        run.strip(",")
        for run in (m.group(0) for m in _LOOKALIKE_RUN.finditer(text))
        if any(c.isdigit() for c in run) and any(c in "OoIl" for c in run)
    )


def _amount_in_words(text: str) -> bool:
    """A number word right beside a currency word. One that only stands near it counts something else: "one failed
    payment of ₹730", "730 rupees, one day late"."""
    for m in _CURRENCY.finditer(text):
        before, after = text[max(0, m.start() - _WINDOW) : m.start()], text[m.end() : m.end() + _WINDOW]
        if _WORDS_BEFORE.search(before):
            return True
        if m.group().lower() == "rs":
            after = after.removeprefix(".")
        if _WORDS_AFTER.match(after) and not _DIGITS_BEFORE.search(before):
            return True
    return False


def _read(text: str, year: int) -> dict[str, Any]:
    """What is read token by token: the fields of Claims that a name can be taken for."""
    return {
        "amounts": tuple(_amounts(text)),
        "bare_amounts": _bare_amounts(text),
        "numbers": _plain_numbers(text),
        "dates": _dates(text.translate(_DASHES), year),
        "urls": _urls(text),
        "amount_in_words": _amount_in_words(text),
        "obfuscated_numbers": _obfuscated(text),
    }


def _each(read: Mapping[str, Any]) -> set[tuple[str, Any]]:
    """Every single thing in `read`, with its kind."""
    return {(kind, v) for kind, found in read.items() for v in ((True,) if found is True else found or ())}


def _without_name(text: str, name: str | None, year: int) -> str:
    """`text` without the payee's name, for what is read token by token: a shop called "Amazon.in" is no link, "Rs 99
    Store" no amount and "May 10 Cafe" no date. A mention is taken out only where the name stands as a whole and as it
    is spelt, and only if that changes nothing else: what is read around the mention must be what the mention alone
    reads as, together with what is read there without it. So "Rs" before a shop called "99 Store" stays an amount."""
    name = ascii_digits(normalise(name or "")).strip()
    if len(name) < _NAME_MIN or not any(ch.isalpha() for ch in name):
        return text
    if not _each(_read(name, year)):
        return text  # an ordinary name: it is taken for nothing
    # Not inside "pay.Amazon.in", "Amazon.in/refund", "Amazon.in.refunds.co" or "MyAmazon.in". "Amazon.in's" is one.
    whole = re.compile(rf"(?<![^\s(\[\"'“‘]){re.escape(name)}(?:['’]s)?(?=[.,;:!?)\]\"'”’]*(?:\s|$))")
    start = 0
    for _ in range(_NAME_TIMES):
        m = whole.search(text, start)
        if m is None:
            break
        # With the name goes one of the two blanks around it, so that no run of blanks is left behind.
        between_blanks = text[m.start() - 1 : m.start()] == " " == text[m.end() : m.end() + 1]
        end = m.end() + 1 if between_blanks else m.end()
        lo, hi = max(0, m.start() - _NAME_EDGE), end + _NAME_EDGE
        alone, without = (
            _each(_read(m.group(), year)),
            _each(_read(text[lo : m.start()] + text[end:hi], year)),
        )
        if _each(_read(text[lo:hi], year)) == alone | without:
            text, start = text[: m.start()] + text[end:], m.start()
        else:
            start = m.end()
    return text


@lru_cache(maxsize=16)
def _codes_pattern(rule_ids: tuple[str, ...]) -> re.Pattern[str] | None:
    if not rule_ids:
        return None
    alternatives = "|".join(re.escape(r) for r in sorted(rule_ids, key=len, reverse=True))
    return re.compile(rf"(?<![\w.])(?:{alternatives})(?!\w|\.\w)", re.I)


def extract_claims(
    text: str, *, year: int, rule_ids: Iterable[str] = (), counterparty: str | None = None
) -> Claims:
    """The atomic facts in `text`. Dates without a year get `year`. Masked personal data ([PHONE],
    [CARD ****1234]) is neither an amount nor a date, and neither is the name of the payee (`counterparty`)."""
    clean = ascii_digits(normalise(text or ""))
    dashed = clean.translate(_DASHES)  # character for character, so that positions are the same in both
    found = list(_REFERENCE.finditer(dashed))
    references = frozenset(m.group(0).upper() for m in found)
    chars = list(clean)
    for m in found:  # a reference is not an amount, a date or a look-alike number
        chars[m.start() : m.end()] = " " * (m.end() - m.start())
    rest = re.sub(" {2,}", " ", "".join(chars))  # the patterns are linear only without runs of blanks
    pattern = _codes_pattern(tuple(rule_ids))
    codes = sorted({m.group(0).lower() for m in pattern.finditer(rest)}) if pattern else []
    if _ANNEX_ROW.search(rest):
        codes.append("annex row")
    # What is said about money and secrets is read with the payee's name in it: "credited to Ravi Kumar" is about the
    # payment only because of the name.
    return Claims(
        **_read(_without_name(rest, counterparty, year), year),
        references=references,
        we_paid=_claims(_WE_PAID, rest),
        was_paid=_claims(_WAS_PAID, rest),
        credential_request=_asks_for_secret(rest),
        internal_codes=tuple(codes),
    )


# ------------------------------------------------------------------------------------------------ check


def _mentions(claims: Claims, day: date) -> bool:
    return any(_known(c, {day}) for c in claims.dates)


def _known(claim: DateClaim, known: set[date]) -> bool:
    if claim.when in known:
        return True
    # "by 2 January" written on 30 December: without a year, the day and month are what the text says.
    return not claim.year_given and any((d.month, d.day) == (claim.when.month, claim.when.day) for d in known)


def check_claims(claims: Claims, facts: ReplyFacts) -> list[Finding]:
    """Findings (severity "warn") for claims the facts do not support, and for required facts that are missing."""
    out: list[Finding] = []

    def add(code: str, detail: str = "") -> None:
        text = describe(code)
        out.append(Finding(code, "warn", f"{text.rstrip('.')}: {detail}." if detail else text))

    acts = dict(facts.actions)
    stated = claims.numbers | set(claims.amounts)
    if facts.reference and facts.reference.upper() not in claims.references:
        add("missing_reference", facts.reference)
    if "REVERSE_DEBIT" in acts and acts["REVERSE_DEBIT"] not in stated:
        add("missing_refund_amount", rupees(acts["REVERSE_DEBIT"]))
    if "PAY_COMPENSATION" in acts and acts["PAY_COMPENSATION"] not in stated:
        add("missing_compensation_amount", rupees(acts["PAY_COMPENSATION"]))
    if "WAIT_FOR_AUTO_REVERSAL" in acts and facts.deadline and not _mentions(claims, facts.deadline):
        add("missing_deadline", facts.deadline.isoformat())
    paying = bool(MONEY & set(acts))
    returned = facts.status in ("resolved_on_time", "resolved_late")  # the network did return the money
    if not paying and (claims.we_paid or (claims.was_paid and not returned)):
        add("false_completion")
    if 0 in claims.amounts:
        add("zero_amount")
    allowed = set(facts.allowed_amounts) | {v for v in acts.values() if v}
    odd = sorted({a for a in (*claims.amounts, *claims.bare_amounts) if a and a not in allowed})
    if odd:
        add("amount_not_computed", ", ".join(rupees(a) for a in odd))
    known = {d for d in (facts.t_date, facts.deadline, facts.as_of, facts.reversal_date) if d}
    if facts.deadline and _mentions(claims, facts.deadline):
        known.add(facts.deadline + timedelta(days=1))  # the first day of delay: "₹100 a day from 22 December"
    unknown = sorted({c.when for c in claims.dates if not _known(c, known)})
    if unknown:
        add("unknown_date", ", ".join(d.isoformat() for d in unknown))
    if claims.urls:
        add("url", ", ".join(claims.urls[:3]))
    if claims.credential_request:
        add("credential_request")
    if claims.amount_in_words:
        add("amount_in_words")
    if claims.obfuscated_numbers:
        add("obfuscated_number", ", ".join(claims.obfuscated_numbers[:3]))
    if claims.internal_codes:
        add("internal_code", ", ".join(claims.internal_codes[:3]))
    return out


def finding_codes(text: str, facts: ReplyFacts, *, year: int, rule_ids: Iterable[str] = ()) -> list[str]:
    """The codes check_claims finds in `text`, sorted (what the review step and the eval store)."""
    claims = extract_claims(text, year=year, rule_ids=rule_ids, counterparty=facts.counterparty)
    return sorted({f.code for f in check_claims(claims, facts)})
