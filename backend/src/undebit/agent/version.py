"""Which agent is this? A short fingerprint of everything that shapes its decisions.

A certificate says "this agent's decisions of this kind are wrong less than 1% of the time". It says nothing about
another agent, so stratum keys end in the version (gate.stratum_key): after a change of model, prompt, tools or rules,
the new agent starts with no certificates and earns its own (shadow mode). The certificate's own settings (budget, risk
and prior) are part of it as well, because re-testing the same counts with another rule would break the guarantee.

Not covered, on purpose: a provider changing the model behind the same name (no fingerprint can see it; the audits and
the drift alarm are there for that), and the intent and risk models, which choose which cases the agent decides alone
but do not write its proposals.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from undebit.agent.prompts import SYSTEM_PROMPT, context_message
from undebit.agent.tools import tool_specs
from undebit.autonomy.certify import DRIFT_MULTIPLIERS
from undebit.config import Settings
from undebit.domain import IST
from undebit.llm.providers import server_address
from undebit.policy.engine import pack_digest

SCRIPTED = "scripted-investigator"


def _digest(parts: dict[str, Any], length: int) -> str:
    text = json.dumps(parts, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _context_wording() -> str:
    """The case facts as the model reads them, rendered with fixed values, so that only the wording around them can
    change the version. Two renderings cover every branch: a plain complaint, and a flagged one from the sweeper."""
    fixed: dict[str, Any] = {
        "reference": "REF",
        "now": datetime(2026, 1, 1, tzinfo=IST),
        "channel": "chat",
        "route": "failed_transfer",
        "message": "MSG",
    }
    plain = context_message(**fixed, confidence=0.9, injection_flagged=False)
    flagged = context_message(**fixed, confidence=None, injection_flagged=True, sweeper_txn="TXN")
    return " ".join(f"{plain}\n{flagged}".split())


def agent_version(settings: Settings, llm_label: str, *, pack: str = "rbi_tat_2019", salt: str = "") -> str:
    """A 12-character fingerprint of the agent, or the configured release name followed by the fingerprint of the
    certificate settings: a name says nothing about them, and counts collected under one rule must not be tested with
    another. `salt` lets an evaluation make a new version of the same agent."""
    a, b = settings.certificate_prior()
    certificate = {
        "certificate": {"eps": settings.autonomy_epsilon, "alpha": settings.autonomy_alpha, "prior": [a, b]},
        "drift_alternatives": list(DRIFT_MULTIPLIERS),
        "salt": salt,
    }
    if settings.agent_version:
        return f"{settings.agent_version}-{_digest(certificate, 6)}"
    from undebit.agent.graph import MAX_AGENT_STEPS  # the graph imports this package's modules

    provider = settings.resolved_llm_provider()
    parts: dict[str, Any] = {
        **certificate,
        # The scripted stand-in's planted-mistake rate is a simulated quality, not another agent.
        "model": SCRIPTED if provider == "scripted" else llm_label,
        # The same model name on another server can be another model (or the same one, compressed).
        "server": (server_address(settings) or "").rstrip("/") or None,
        "effort": settings.llm_effort if provider == "anthropic" else None,
        "reasoning_effort": settings.llm_reasoning_effort,
        "system_prompt": " ".join(SYSTEM_PROMPT.split()),
        "context": _context_wording(),
        "tools": tool_specs(),
        "max_replans": settings.max_replans,
        "max_steps": MAX_AGENT_STEPS,
        "rule_pack": pack_digest(pack),
    }
    return _digest(parts, 12)
