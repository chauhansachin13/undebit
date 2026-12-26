"""Mask personal data before text leaves the process (LLM prompts, traces, logs, Slack).

Kept: transaction ids, 12-digit UTR / RRN numbers (the agent needs them) and amounts.
Masked: phone numbers, email addresses, UPI IDs, card numbers (Luhn-valid), Aadhaar numbers
(written in 4-4-4 groups or next to the word "Aadhaar"), PAN.
"""

from __future__ import annotations

import re
from typing import Any

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# A UPI ID ends at the handle; a sentence's full stop may follow it (but not another domain label).
_VPA = re.compile(r"\b[A-Za-z0-9._-]{2,}@[A-Za-z][A-Za-z0-9]{1,30}\b(?!\.[A-Za-z])")
# +91 / 0091 / 0 prefixes; 5-5, 3-3-4 or unbroken 10-digit mobile numbers.
_PHONE = re.compile(
    r"(?<![\d₹A-Za-z])(?:(?:\+|00)91[\s-]?|0)?(?:[6-9]\d{4}[\s-]?\d{5}|[6-9]\d{2}[\s-]\d{3}[\s-]\d{4})(?!\d)"
)
# Card-like runs of 13-19 digits that are not glued to letters (so "N1234..." references survive).
_CARD = re.compile(r"(?<![\dA-Za-z])(?:\d[ -]?){12,18}\d(?![\dA-Za-z])")
_AADHAAR_GROUPED = re.compile(r"(?<!\d)[2-9]\d{3}[\s-]\d{4}[\s-]\d{4}(?!\d)")
_AADHAAR_LABELLED = re.compile(
    r"(?i)(aadhaa?r\s*(?:card\s*)?(?:no\.?|number|num|#)?\s*[:\-]?\s*)([2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4})(?!\d)"
)
_PAN = re.compile(r"(?i)\b[A-Z]{5}\d{4}[A-Z]\b")
# References customers quote: kept as they are (the agent needs them), even when they look like other numbers.
_REFERENCE = re.compile(
    r"(?i)\b(?:utr|rrn|ref(?:erence)?(?:\s*no\.?)?|txn\s*id)\s*[:#\-]?\s*"
    r"([A-Z]{0,4}\d[\dA-Z]{3,21}(?:[ -]\d{4}){0,3})(?![\dA-Z])"
)
# Our own case references (cases.new_reference): never personal data, whatever their digits look like. One made before
# references started with a letter can be fourteen digits around a hyphen.
_CASE_REFERENCE = re.compile(r"(?<![A-Za-z0-9])UDB-\d{6}-[0-9A-Z]{8}(?![A-Za-z0-9])")


def luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = ord(ch) - 48
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _mask_card(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    if 13 <= len(digits) <= 19 and luhn_ok(digits):
        return f"[CARD ****{digits[-4:]}]"
    return raw


def mask_text(text: str) -> str:
    if not text:
        return text
    # The parking below marks its places with NUL characters. A text that brings its own (only a model's could: the
    # database stores none) would be read as such a mark, so they are taken out first.
    text = text.replace("\x00", "")
    # Park quoted payment references so no pattern below can touch them, then put them back.
    parked: list[str] = []

    def park(m: re.Match[str]) -> str:
        parked.append(m.group(0))
        return f"\x00{len(parked) - 1}\x00"

    out = _CASE_REFERENCE.sub(park, text)
    out = _REFERENCE.sub(park, out)
    out = _EMAIL.sub("[EMAIL]", out)
    out = _VPA.sub("[UPI-ID]", out)
    out = _AADHAAR_LABELLED.sub(lambda m: m.group(1) + "[AADHAAR]", out)
    out = _CARD.sub(
        _mask_card, out
    )  # before grouped Aadhaar: a 16-digit card starts with 12 digits in 4-4-4 groups
    out = _AADHAAR_GROUPED.sub("[AADHAAR]", out)
    out = _PHONE.sub("[PHONE]", out)
    out = _PAN.sub("[PAN]", out)
    out = re.sub("\x00(\\d+)\x00", lambda m: parked[int(m.group(1))], out)
    return out


def mask_any(value: Any, _depth: int = 0) -> Any:
    """Recursively mask strings inside dicts / lists (for trace payloads)."""
    if _depth > 8:
        return value
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {k: mask_any(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(mask_any(v, _depth + 1) for v in value)
    return value
