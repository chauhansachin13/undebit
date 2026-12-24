"""Build and tear down a running Undebit process (API server, worker, CLI)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from undebit import __version__, ledger
from undebit.agent.graph import approval_payload, build_graph
from undebit.agent.runner import CaseNotWaiting, CaseRunner
from undebit.agent.version import agent_version
from undebit.autonomy.audits import decide_audit
from undebit.channels.slack import (
    DecisionResult,
    SlackNotifier,
    SlackSocketRunner,
    build_slack_app,
    build_web_client,
)
from undebit.clock import SystemClock
from undebit.config import Settings
from undebit.db.models import Approval, SimState
from undebit.db.session import create_schema, libpq_url, make_engine, make_sessionmaker
from undebit.deps import Deps
from undebit.llm.providers import make_chat_model
from undebit.ml.intent import load_or_train
from undebit.ml.risk import RiskModel
from undebit.observability.tracing import Tracing, log, setup_logging
from undebit.policy import PolicyEngine
from undebit.rails.sim import SimRail

CHECKPOINT_CONN = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
CHECKPOINT_LOCK_KEY = 0x75646370  # PostgreSQL advisory-lock key for creating the checkpoint tables ("udcp")


async def open_checkpoints(database_url: str) -> tuple[AsyncConnectionPool, AsyncPostgresSaver]:
    """LangGraph's checkpoint store, with its tables: created by one process at a time, like our own (create_schema).

    The lock is asked for until it is free, never waited for inside a statement: LangGraph builds its indexes
    CONCURRENTLY, which waits for every statement that is running, so it would wait for the one waiting for the lock."""
    pool = AsyncConnectionPool(
        libpq_url(database_url), min_size=1, max_size=10, kwargs=CHECKPOINT_CONN, open=False
    )
    await pool.open()
    saver = AsyncPostgresSaver(pool)
    key = (CHECKPOINT_LOCK_KEY,)
    async with pool.connection() as conn:
        while True:
            row = await (await conn.execute("SELECT pg_try_advisory_lock(%s) AS mine", key)).fetchone()
            if row["mine"]:
                break
            await asyncio.sleep(0.05)
        try:
            await saver.setup()
        finally:
            await conn.execute("SELECT pg_advisory_unlock(%s)", key)
    return pool, saver


class DbSimClock:
    """Simulated clock stored in the database, so the API, the worker and the CLI agree on "now"."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions
        self._now = datetime.now().astimezone()

    def now(self) -> datetime:
        return self._now

    async def refresh(self) -> datetime:
        async with self.sessions() as s:
            row = await s.get(SimState, 1)
            if (
                row is None
            ):  # the first start; another process may be starting too, and then the first one's time counts
                now = datetime.now().astimezone().replace(microsecond=0)
                await s.execute(insert(SimState).values(id=1, now=now).on_conflict_do_nothing())
                await s.commit()
                row = await s.get(SimState, 1)
            self._now = row.now
        return self._now

    async def advance(self, hours: float) -> datetime:
        async with self.sessions() as s:
            row = await s.get(SimState, 1, with_for_update=True)
            row.now = row.now + timedelta(hours=hours)
            await s.commit()
            self._now = row.now
        return self._now


class EventBroker:
    """Live case events for the console. Local queues always; Redis pub/sub across processes if available."""

    CHANNEL = "undebit:events"

    def __init__(self, redis: Any = None) -> None:
        self.redis = redis
        self.origin = secrets.token_hex(4)
        self._queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self._task: asyncio.Task[None] | None = None

    async def publish(self, case_id: str, event: dict[str, Any]) -> None:
        msg = {"case_id": case_id, **event, "origin": self.origin}
        self._fan_out(msg)
        if self.redis is not None:
            with contextlib.suppress(Exception):
                await self.redis.publish(self.CHANNEL, json.dumps(msg, default=str))

    def _fan_out(self, msg: dict[str, Any]) -> None:
        for q in list(self._queues):
            if q.qsize() < 500:
                q.put_nowait(msg)

    async def start(self) -> None:
        if self.redis is None:
            return

        async def listen() -> None:
            pubsub = self.redis.pubsub()
            await pubsub.subscribe(self.CHANNEL)
            async for item in pubsub.listen():
                if item.get("type") != "message":
                    continue
                with contextlib.suppress(ValueError):
                    msg = json.loads(item["data"])
                    if msg.get("origin") != self.origin:
                        self._fan_out(msg)

        self._task = asyncio.create_task(listen(), name="event-listener")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._queues.add(q)
        try:
            yield q
        finally:
            self._queues.discard(q)


@dataclass
class App:
    settings: Settings
    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]
    deps: Deps
    graph: Any
    runner: CaseRunner
    tracing: Tracing
    events: EventBroker
    clock: Any
    redis: Any = None
    pool: AsyncConnectionPool | None = None
    slack: SlackSocketRunner | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now().astimezone())

    async def decide(
        self, approval_id: str, verdict: str, *, user_id: str, user_name: str, reason: str | None
    ) -> DecisionResult:
        async with self.sessions() as s:
            approval = await s.get(Approval, approval_id)
        if approval is None:
            return DecisionResult(False, "MISSING", "-")
        if approval.status != "PENDING":
            return DecisionResult(False, approval.status, approval.decided_by or "someone")
        try:
            await self.runner.resume(
                approval.case_id,
                verdict=verdict,
                by=f"slack:{user_name}:{user_id}",
                note=reason,
                channel="slack",
                approval_id=approval_id,
            )
        except CaseNotWaiting:
            async with self.sessions() as s:
                approval = await s.get(Approval, approval_id)
            return DecisionResult(False, approval.status, approval.decided_by or "someone")
        return DecisionResult(True, verdict.upper(), user_name)

    async def audit(
        self, approval_id: str, verdict: str, *, user_id: str, user_name: str, reason: str | None
    ) -> DecisionResult:
        change = await decide_audit(
            self.deps,
            approval_id,
            correct=verdict == "correct",
            by=f"slack:{user_name}:{user_id}",
            note=reason,
        )
        if "already" in change:
            return DecisionResult(False, change["already"], "someone")
        return DecisionResult(True, verdict.upper(), user_name)


async def _connect_redis(url: str | None) -> Any:
    if not url:
        return None
    from redis.asyncio import Redis

    client = Redis.from_url(url, decode_responses=True)
    try:
        await asyncio.wait_for(client.ping(), timeout=2)
        return client
    except Exception as exc:
        log.warning("redis.unavailable", url=url, error=str(exc))
        with contextlib.suppress(Exception):
            await client.aclose()
        return None


async def open_database(settings: Settings) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession], Any]:
    """Connect, create what is missing, and return the clock too. Several processes may start at the same moment."""
    engine = make_engine(settings.database_url)
    sessions = make_sessionmaker(engine)
    await create_schema(engine)
    async with sessions() as s:
        await ledger.ensure_system_accounts(s)
        await s.commit()
    if not settings.sim_clock:
        return engine, sessions, SystemClock()
    clock = DbSimClock(sessions)
    await clock.refresh()
    return engine, sessions, clock


async def start_app(settings: Settings, *, checkpointer: str = "postgres", with_slack: bool = True) -> App:
    setup_logging()
    engine, sessions, clock = await open_database(settings)
    redis = await _connect_redis(settings.redis_url)
    events = EventBroker(redis)
    await events.start()
    tracing = Tracing(release=__version__, environment=settings.env)
    llm, llm_label = make_chat_model(settings)
    version = agent_version(settings, llm_label)
    intent = await asyncio.to_thread(
        load_or_train,
        settings.data_dir / "banking77",
        settings.model_dir,
        settings.intent_min_confidence,
        train_if_missing=settings.intent_train_if_missing,
        fraud_miss_target=settings.fraud_miss_target,
        abstain_error_target=settings.intent_abstain_error_target,
        delta=settings.threshold_delta,
    )
    risk = RiskModel.load_latest(settings.model_dir)
    seen = (risk.meta.get("agent_versions") or {}) if risk else {}
    if seen and version not in seen:
        # Not a reason to stop: a new agent has too few wrong answers to train a model of its own, and its fresh
        # certificates already make a person decide until it has earned them.
        log.warning("risk_model.other_agent_version", agent_version=version, trained_on=sorted(seen))
    if risk is None and settings.require_risk_model:
        log.warning(
            "risk_model.missing", effect="every decision needs a person until `undebit train-risk` has run"
        )

    notifier = None
    slack_client = build_web_client(settings.slack_bot_token) if settings.slack_bot_token else None
    if slack_client is not None or settings.slack_webhook_url:
        notifier = SlackNotifier(
            console_url=settings.console_url,
            client=slack_client,
            channel=settings.slack_channel,
            webhook_url=settings.slack_webhook_url,
        )

    deps = Deps(
        settings=settings,
        rng=random.SystemRandom(),  # which autonomous decisions get audited must not be predictable
        sessions=sessions,
        clock=clock,
        rail=SimRail(clock),
        policy=PolicyEngine(),
        intent=intent,
        llm=llm,
        llm_label=llm_label,
        risk=risk,
        agent_version=version,
        publish=events.publish,
        notify_approval=notifier,
    )

    pool = None
    if checkpointer == "postgres":
        pool, saver = await open_checkpoints(settings.database_url)
    else:
        saver = InMemorySaver()
    graph = build_graph(deps, saver)
    runner = CaseRunner(deps, graph, redis=redis, callbacks=tracing.callbacks)
    app = App(
        settings=settings,
        engine=engine,
        sessions=sessions,
        deps=deps,
        graph=graph,
        runner=runner,
        tracing=tracing,
        events=events,
        clock=clock,
        redis=redis,
        pool=pool,
    )

    if with_slack and slack_client is not None and settings.slack_app_token and not settings.slack_approvers:
        log.error(
            "slack.no_approvers",
            hint="set UNDEBIT_SLACK_APPROVERS to Slack user IDs; buttons stay off until then",
        )
    if with_slack and slack_client is not None and settings.slack_app_token and settings.slack_approvers:
        bolt = build_slack_app(
            decide=app.decide,
            allowed_approvers=frozenset(settings.slack_approvers),
            audit=app.audit,
            load_payload=lambda aid: approval_payload(deps, aid),
            console_url=settings.console_url,
            client=slack_client,
        )
        app.slack = SlackSocketRunner(bolt, settings.slack_app_token)
        await app.slack.start()
    log.info(
        "undebit.started",
        llm=llm_label,
        agent_version=version,
        sim_clock=settings.sim_clock,
        redis=redis is not None,
        slack=app.slack is not None,
        tracing=tracing.enabled,
        risk_model=risk is not None,
    )
    return app


async def stop_app(app: App) -> None:
    if app.slack is not None:
        await app.slack.stop()
    await app.events.stop()
    if app.pool is not None:
        await app.pool.close()
    if app.redis is not None:
        with contextlib.suppress(Exception):
            await app.redis.aclose()
    app.tracing.shutdown()
    await app.engine.dispose()
