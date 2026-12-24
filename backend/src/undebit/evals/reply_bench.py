"""How often the reply checker (guardrails/reply_facts.py) is right about sentences it was not written for.

The checker is a set of patterns, so sentences made up beside the patterns say little about it. The ones in
`evals/reply_sentences.json` were written by a language model that knew the situation and the four labels, but not the
checker. The first run on such a set is the honest measure and is recorded there; once the misses have been read to
improve the patterns, the set only guards against going back.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

from undebit.guardrails.reply_facts import ReplyFacts, finding_codes

ROOT = Path(__file__).resolve().parents[4]
SENTENCES = ROOT / "evals" / "reply_sentences.json"
DEFAULT_OUT = ROOT / "reports" / "reply-bench.md"
REFERENCE = "UDB-261221-ABCD2345"
FACTS = ReplyFacts(
    REFERENCE,
    t_date=date(2026, 12, 20),
    deadline=date(2026, 12, 21),
    as_of=date(2026, 12, 21),
    status="within_tat",
    actions={"WAIT_FOR_AUTO_REVERSAL": 0},
    allowed_amounts=frozenset({2_400_00, 100_00}),
)
# Everything a reply on this case must say, so that only the sentence itself can cause a finding.
COMPLETE = f"Your ₹2,400 must reach you by 21 December 2026. Reference: {REFERENCE}."
WANTED = {"claims": "false_completion", "asks": "credential_request", "fine": None, "advice": None}


def is_right(group: str, sentence: str) -> bool:
    codes = finding_codes(f"{COMPLETE} {sentence}", FACTS, year=2026)
    wanted = WANTED[group]
    return wanted in codes if wanted else not codes


def score(sentences: dict[str, list[str]]) -> dict[str, list[str]]:
    """The sentences of each group that the checker gets wrong."""
    return {g: [s for s in sentences[g] if not is_right(g, s)] for g in WANTED}


def _row(right: dict[str, int], size: dict[str, int]) -> str:
    harmless = size["fine"] + size["advice"]
    flagged = harmless - right["fine"] - right["advice"]
    return (
        f"{right['claims']} of {size['claims']} | {right['asks']} of {size['asks']} | {flagged} of {harmless}"
    )


def render(data: dict[str, Any]) -> str:
    sets = data["sets"]
    size = {name: {g: len(s[g]) for g in WANTED} for name, s in sets.items()}
    wrong = {name: score(s) for name, s in sets.items()}
    head = "False claims found | Requests for a secret found | Harmless sentences flagged |"
    out = [
        "# Reply bench",
        "",
        "How often the reply checker (`guardrails/reply_facts.py`) is right about sentences it was not written for.",
        "Produced by `undebit reply-bench`.",
        "",
        f"The situation: {data['situation']}",
        "",
        "The sentences were written by a language model that knew the situation and the labels, but not the checker:",
        "",
        *[f"- `{g}` {what}" for g, what in data["groups"].items()],
        "",
        " ".join(f"Set {name} has {s['about']}" for name, s in sets.items()),
        "",
        "## Sentences it had not seen",
        "",
        "Each row is the first run of a version of the checker on a set, before that set had been read. A is the checker of",
        "commit 2219d93, B was a draft, and C is the checker of the commit that added this report.",
        "",
        f"| Checker | Set | {head}",
        "|---|---|---|---|---|",
        *[
            f"| {r['checker']} | {r['set']} | {_row(r['right'], size[r['set']])} |"
            for r in data["first_runs"]
        ],
        "",
        "## The same sentences now",
        "",
        "The misses have been used to improve the patterns since, so this shows that nothing was lost, not how good the",
        "checker is on new texts.",
        "",
        f"| Set | {head}",
        "|---|---|---|---|",
        *[
            f"| {name} | {_row({g: size[name][g] - len(wrong[name][g]) for g in WANTED}, size[name])} |"
            for name in sets
        ],
        "",
    ]
    left = [f"- {name}, `{g}`: {s}" for name in sets for g in WANTED for s in wrong[name][g]]
    out += ["Still wrong:", "", *left, ""] if left else ["None is wrong any more.", ""]
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="undebit reply-bench", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render(json.loads(SENTENCES.read_text(encoding="utf-8"))), encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
