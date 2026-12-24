"""Everything a running Undebit process shares: settings, database, clock, rail, models, channels."""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from langchain_core.language_models import BaseChatModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from undebit.clock import Clock
from undebit.config import Settings
from undebit.ml.intent import IntentModel
from undebit.policy import PolicyEngine
from undebit.rails.base import RailAdapter

EventSink = Callable[[str, dict[str, Any]], Awaitable[None]]
ApprovalNotifier = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


async def _no_events(_case_id: str, _event: dict[str, Any]) -> None:
    return None


@dataclass
class Deps:
    settings: Settings
    sessions: async_sessionmaker[AsyncSession]
    clock: Clock
    rail: RailAdapter
    policy: PolicyEngine
    intent: IntentModel | None
    llm: BaseChatModel
    llm_label: str
    risk: Any = None  # undebit.ml.risk.RiskModel | None
    agent_version: str | None = (
        None  # certificates belong to it (agent/version.py); None leaves keys unversioned
    )
    publish: EventSink = _no_events
    notify_approval: ApprovalNotifier | None = None
    rng: random.Random = field(default_factory=lambda: random.Random(1234))
    callbacks: list[Any] = field(default_factory=list)

    def now(self) -> datetime:
        return self.clock.now()
