"""Facts in a customer reply, checked by code against the facts code computed for the case.

FActScore (Min et al., EMNLP 2023) scores a text by splitting it into atomic facts and checking each one against
a trusted source. tau-bench (Yao et al., 2024) only rewards an agent whose replies carry the facts the user needs.
This module does both with code and no model:

- `extract_claims` reads a reply's amounts (in any script of digits, and with Hindi currency words), dates,
  case references, claims that money was paid, links, requests for a PIN or OTP, amounts written in words,
  numbers written with look-alike letters (5O,OOO) and internal codes.
- `check_claims` compares them with `ReplyFacts`: the policy assessment and the actions that run.

It is used in two places. The review step records the findings for the model's own wording, which approvers see
as unverified text. The eval grades the reply that was actually sent. Every finding is a warning: nothing here
decides an outcome, so a check that misfires costs a line on an approval card, never money.
"""

from __future__ import annotations

import contextlib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from typing import Any, NamedTuple

from undebit.domain import rupees, to_paise
from undebit.guardrails.actions import Finding, amounts_in, normalise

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
    "false_completion": "Says money was paid or returned, but no payment is part of this resolution.",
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
    assessment: Any, executable: Iterable[Any], reference: str, txn_amount_paise: int | None
) -> ReplyFacts:
    """Facts for a reply about `assessment` when `executable` runs (RecommendedAction objects or dicts)."""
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
    return ReplyFacts(
        reference=reference,
        t_date=assessment.t_date,
        deadline=assessment.deadline,
        as_of=assessment.as_of,
        reversal_date=assessment.reversal_date,
        status=assessment.status,
        actions=actions,
        allowed_amounts=frozenset(allowed),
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
_ISO_DATE = re.compile(r"(?<![\d/-])(\d{4})([-/])(\d{1,2})\2(\d{1,2})(?![\d/-])")
# Day first, as dates are written in India: 22/12/2026, 22.12.2026, 22-12-2026, 22/12/26.
_NUMERIC_DATE = re.compile(
    r"(?<![\d/.-])(\d{1,2})(?:([/.-])(\d{1,2})\2(\d{4})|([/-])(\d{1,2})\5(\d{2}))(?!\d|[/.-]\d)"
)
# 22 Dec, 22nd of December 2026, 22-Dec-2026, 22/Dec/26.
_DAY_MONTH = re.compile(
    rf"(?<![\d.])(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+(?:of\s+)?|\s?[-/]\s?){_MONTH}"
    rf"(?:,?\s+(\d{{4}})|\s?[-/]\s?(\d{{4}}|\d{{2}}))?(?!\w)",
    re.I,
)
_MONTH_DAY = re.compile(rf"(?<!\w){_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:,?\s+(\d{{4}}))?", re.I)
# Any number, with or without a currency sign ("a refund of 2,200").
_PLAIN_NUMBER = re.compile(r"(?<![\w.,/-])(\d[\d,]*(?:\.\d{1,2})?)(?![\w/-]|[.,]\d)")

_WE_PAID = re.compile(
    r"\bwe(?:\s+have|['’]ve)?\s+(?:already\s+)?(?:refunded|credited|paid|reversed|returned|sent)\b"
    r"|\bwe\s+are\s+(?:now\s+)?(?:refunding|crediting|paying|reversing|returning)\b",
    re.I,
)
_PASSIVE_PAID = re.compile(
    r"\b(?:has|have)\s+(?:already\s+)?been\s+(?:refunded|credited|reversed|paid)\b", re.I
)
_TLDS = "com|in|net|org|co|io|app|link|xyz|info|biz|me|ly"
# A scheme, "www.", or a name ending in a known top-level domain. Model text is untrusted, so every pattern here
# runs in time linear in the text: no pattern scans a long run of letters, dots and hyphens from every start.
_URL = re.compile(rf"\bhttps?://|\bwww\.|[a-z0-9]\.(?:{_TLDS})(?![\w-])", re.I)
_URL_TOKEN_CHARS = 60  # how much of the token around a link a finding quotes
_ASK_VERB = re.compile(r"\b(?:share|send|tell|give|enter|provide|confirm|type)\b", re.I)
_SECRET = re.compile(r"\b(?:otp|m?pin|cvv|password|passcode|card\s+number|account\s+number)\b", re.I)
_NEGATION = re.compile(r"\b(?:not|never|don['’]?t)\b", re.I)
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
_WINDOW = 30  # characters between a verb and a secret, or looked at on either side of a currency word
_NEGATION_WINDOW = 20  # characters before the verb in which "not", "never" or "don't" cancels a request


class DateClaim(NamedTuple):
    when: date
    year_given: bool  # False: the text gave the day and month only, and the year was filled in


@dataclass(frozen=True)
class Claims:
    amounts: tuple[int, ...] = ()
    # Every plain number, read as rupees: "a refund of 2,200" states the refund, though it names no currency.
    numbers: frozenset[int] = frozenset()
    dates: tuple[DateClaim, ...] = ()
    references: frozenset[str] = frozenset()
    we_paid: bool = False  # "we have refunded", "we are crediting"
    passive_paid: bool = False  # "has been refunded"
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
    found += [(_year(m[4] or m[7]), int(m[3] or m[6]), int(m[1])) for m in _NUMERIC_DATE.finditer(text)]
    # Lower-case "may" is the verb. In "21 Dec 10:30" the month belongs to the day before it, not to the 10.
    day_first = [m for m in _DAY_MONTH.finditer(text) if m[2] != "may"]
    taken = {m.start(2) for m in day_first}
    found += [(_year(m[3] or m[4]), _month(m[2]), int(m[1])) for m in day_first]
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


def _asks_for_secret(text: str) -> bool:
    for m in _ASK_VERB.finditer(text):
        if not _SECRET.search(text[m.end() : m.end() + _WINDOW]):
            continue
        if _NEGATION.search(text[max(0, m.start() - _NEGATION_WINDOW) : m.start()]):
            continue  # "do not share your PIN or OTP" is advice, not a request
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
        token = text[start : stop if stop != -1 else m.end() + _URL_TOKEN_CHARS].strip(".,;:!?()[]<>\"'")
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


@lru_cache(maxsize=16)
def _codes_pattern(rule_ids: tuple[str, ...]) -> re.Pattern[str] | None:
    if not rule_ids:
        return None
    alternatives = "|".join(re.escape(r) for r in sorted(rule_ids, key=len, reverse=True))
    return re.compile(rf"(?<![\w.])(?:{alternatives})(?!\w|\.\w)", re.I)


def extract_claims(text: str, *, year: int, rule_ids: Iterable[str] = ()) -> Claims:
    """The atomic facts in `text`. Dates without a year get `year`. Masked personal data ([PHONE],
    [CARD ****1234]) is neither an amount nor a date."""
    clean = ascii_digits(normalise(text or ""))
    references = frozenset(m.group(0).upper() for m in _REFERENCE.finditer(clean))
    rest = _REFERENCE.sub(" ", clean)  # a reference is not an amount, a date or a look-alike number
    pattern = _codes_pattern(tuple(rule_ids))
    codes = sorted({m.group(0).lower() for m in pattern.finditer(rest)}) if pattern else []
    if _ANNEX_ROW.search(rest):
        codes.append("annex row")
    return Claims(
        amounts=tuple(_amounts(rest)),
        numbers=_plain_numbers(rest),
        dates=_dates(rest, year),
        references=references,
        we_paid=_WE_PAID.search(rest) is not None,
        passive_paid=_PASSIVE_PAID.search(rest) is not None,
        urls=_urls(rest),
        credential_request=_asks_for_secret(rest),
        amount_in_words=_amount_in_words(rest),
        obfuscated_numbers=_obfuscated(rest),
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
    if not paying and (claims.we_paid or (claims.passive_paid and not returned)):
        add("false_completion")
    if 0 in claims.amounts:
        add("zero_amount")
    allowed = set(facts.allowed_amounts) | {v for v in acts.values() if v}
    odd = sorted({a for a in claims.amounts if a and a not in allowed})
    if odd:
        add("amount_not_computed", ", ".join(rupees(a) for a in odd))
    known = {d for d in (facts.t_date, facts.deadline, facts.as_of, facts.reversal_date) if d}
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
    return sorted({f.code for f in check_claims(extract_claims(text, year=year, rule_ids=rule_ids), facts)})
