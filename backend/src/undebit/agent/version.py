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
from undebit.policy.engine import pack_digest

SCRIPTED = "scripted-investigator"


def agent_version(settings: Settings, llm_label: str, *, pack: str = "rbi_tat_2019", salt: str = "") -> str:
    """The configured release name, or a 12-character fingerprint of the agent. `salt` lets an evaluation make a new
    version of the same agent."""
    if settings.agent_version:
        return settings.agent_version
    from undebit.agent.graph import MAX_AGENT_STEPS  # the graph imports this package's modules

    provider = settings.resolved_llm_provider()
    a, b = settings.certificate_prior()
    parts: dict[str, Any] = {
        # The scripted stand-in's planted-mistake rate is a simulated quality, not another agent.
        "model": SCRIPTED if provider == "scripted" else llm_label,
        "effort": settings.llm_effort if provider == "anthropic" else None,
        "reasoning_effort": settings.llm_reasoning_effort,
        "system_prompt": " ".join(SYSTEM_PROMPT.split()),
        # The case facts are rendered with fixed values: only the wording around them can change the version.
        "context": " ".join(
            context_message(
                reference="REF",
                now=datetime(2026, 1, 1, tzinfo=IST),
                channel="chat",
                route="failed_transfer",
                confidence=0.9,
                injection_flagged=False,
                message="MSG",
            ).split()
        ),
        "tools": tool_specs(),
        "max_replans": settings.max_replans,
        "max_steps": MAX_AGENT_STEPS,
        "rule_pack": pack_digest(pack),
        "certificate": {"eps": settings.autonomy_epsilon, "alpha": settings.autonomy_alpha, "prior": [a, b]},
        "drift_alternatives": list(DRIFT_MULTIPLIERS),
        "salt": salt,
    }
    text = json.dumps(parts, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
