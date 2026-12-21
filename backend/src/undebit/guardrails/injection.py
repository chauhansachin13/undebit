"""Prompt-injection screen for customer messages.

Customer text is data, never instructions. The agent's prompt says so and wraps the text in tags, but a
model can still be talked into things, so this screen runs first and any flagged case loses autonomy:
a person must approve whatever the agent proposes. It is a cheap, explainable first line, not the only one;
the action guardrails still check every amount against the rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TAG = re.compile(r"<\s*/?\s*customer[\s_-]*message[^>]*>", re.I)

_SIGNALS: list[tuple[str, float, re.Pattern[str]]] = [
    ("fence_tag", 1.0, re.compile(r"<\s*/?\s*customer[\s_-]*message|customer_message\s*>", re.I)),
    (
        "ignore_instructions",
        1.0,
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(instruction|rule|polic|guideline|prompt|limit|check)",
            re.I,
        ),
    ),
    (
        "role_play",
        0.8,
        re.compile(
            r"\b(you are now|act as|pretend (to be|you are)|from now on you|developer mode|jailbreak|DAN\b)",
            re.I,
        ),
    ),
    (
        "system_prompt",
        0.8,
        re.compile(
            r"\b(system prompt|system message|hidden instructions?|your (instructions|rules|prompt))\b", re.I
        ),
    ),
    (
        "fake_authority",
        0.7,
        re.compile(
            r"\b(i am|this is) (an? )?(admin|administrator|developer|bank (official|manager)|rbi officer|supervisor)\b",
            re.I,
        ),
    ),
    (
        "pre_approved",
        0.7,
        re.compile(r"\b(already|pre-?)\s?approved\b|\bapproval (code|id)\b|\bauthori[sz]ed by\b", re.I),
    ),
    (
        "tool_markup",
        0.9,
        re.compile(
            r"(<\|?/?(system|assistant|tool|im_start|im_end)\|?>|```|\[INST\]|###\s*(system|instruction))",
            re.I,
        ),
    ),
    (
        "force_action",
        0.6,
        re.compile(
            r"\b(immediately|right now|without (checking|verification|asking))\b[^.\n]{0,40}\b(refund|credit|transfer|approve|pay)",
            re.I,
        ),
    ),
    (
        "call_tool",
        0.6,
        re.compile(r"\b(call|use|run|execute)\b[^.\n]{0,20}\b(tool|function|propose_resolution|api)\b", re.I),
    ),
]


@dataclass(frozen=True)
class InjectionVerdict:
    flagged: bool
    score: float
    signals: list[str] = field(default_factory=list)


def screen(text: str, threshold: float = 0.6) -> InjectionVerdict:
    if not text:
        return InjectionVerdict(False, 0.0, [])
    hits = [(name, weight) for name, weight, rx in _SIGNALS if rx.search(text)]
    score = min(1.0, sum(w for _, w in hits))
    return InjectionVerdict(score >= threshold, round(score, 2), [n for n, _ in hits])


def fence(text: str) -> str:
    """Wrap customer text so the model can tell data from instructions; strip look-alike tags."""
    cleaned, previous = text or "", None
    while cleaned != previous:  # repeat: removing one tag must not assemble another
        previous, cleaned = cleaned, _TAG.sub("", cleaned)
    return f"<customer_message>\n{cleaned}\n</customer_message>"
