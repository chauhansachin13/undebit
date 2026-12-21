"""HTTP API.

Customer side: open a case, track it by reference number (the RBI ODR rules ask for both).
Operations side (bearer token if UNDEBIT_API_TOKEN is set): cases, approvals, audits, certificates,
metrics, a live event stream, and demo controls for the simulated clock and network.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import re
import time
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sse_starlette.sse import EventSourceResponse

from undebit import __version__
from undebit.agent.graph import approval_payload
from undebit.agent.runner import CaseNotWaiting, case_view
from undebit.agent.tools import txn_summary
from undebit.autonomy.audits import decide_audit
from undebit.autonomy.certify import decisions_needed
from undebit.bootstrap import App, DbSimClock, start_app, stop_app
from undebit.config import Settings, get_settings
from undebit.db.models import Approval, Case, Customer, Journal, LedgerEntry, Stratum, Transaction
from undebit.domain import IST, CaseStatus, rupees
from undebit.evals import scenarios as scenario_gen
from undebit.worker.sweeper import run_forever, sweep_with_lock

SHUTDOWN_GRACE_S = 20  # ECS waits 30 s after SIGTERM before it kills the task
IDEM_MEMORY_KEYS = 20_000  # without Redis, idempotency keys are remembered for the latest 20,000 requests


def _trim(d: dict[str, Any]) -> None:
    """Bound an in-memory fallback map. Dicts keep insertion order, so the oldest keys go first."""
    while len(d) > IDEM_MEMORY_KEYS:
        d.pop(next(iter(d)))


class NewCase(BaseModel):
    customer_id: str = Field(min_length=1, max_length=40, pattern=r"^[\w.-]+$")
    message: str = Field(min_length=3, max_length=4000, pattern=r"^[^\x00]*$")
    channel: Literal["chat", "email", "api"] = "chat"


class DecisionIn(BaseModel):
    verdict: Literal["approve", "reject", "take_over"]
    # Required: a decision counts only for the request the person looked at, never for a newer one.
    approval_id: str = Field(
        min_length=1, max_length=40, pattern=r"^[\w-]+$", description="The request the person looked at"
    )
    by: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00]*$")
    note: str | None = Field(None, max_length=2000, pattern=r"^[^\x00]*$")


class AuditIn(BaseModel):
    correct: bool
    by: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00]*$")
    note: str | None = Field(None, max_length=2000, pattern=r"^[^\x00]*$")


class AdvanceIn(BaseModel):
    hours: float = Field(gt=0, le=24 * 30)


class SeedIn(BaseModel):
    scenarios: int = Field(12, ge=1, le=500)
    seed: int = 7


def _same(given: str | None, expected: str) -> bool:
    return hmac.compare_digest((given or "").encode(), expected.encode())


def create_app(
    settings: Settings | None = None, *, checkpointer: str = "postgres", with_slack: bool = True
) -> FastAPI:
    settings = settings or get_settings()
    background: set[asyncio.Task[Any]] = set()
    memory_limits: dict[str, int] = {}
    memory_idem: dict[str, str] = {}
    memory_idem_owner: dict[str, int] = {}

    if settings.env != "dev" and not settings.channel_token and not settings.sandbox:
        raise RuntimeError(
            "UNDEBIT_CHANNEL_TOKEN must be set outside dev: the customer endpoint would be open to anyone"
        )

    @asynccontextmanager
    async def lifespan(api: FastAPI):
        app = api.state.core = await start_app(settings, checkpointer=checkpointer, with_slack=with_slack)
        stop_sweeping = asyncio.Event()
        sweeper_task = None
        if settings.sweeper_interval_s > 0:
            sweeper_task = asyncio.create_task(
                run_forever(
                    app.deps,
                    app.runner,
                    interval_s=settings.sweeper_interval_s,
                    refresh=app.clock.refresh if isinstance(app.clock, DbSimClock) else None,
                    stop=stop_sweeping,
                )
            )
        yield
        if sweeper_task is not None:
            # Let the sweep in progress finish; a run it started and could not finish keeps its run marker.
            stop_sweeping.set()
            await asyncio.wait([sweeper_task], timeout=SHUTDOWN_GRACE_S)
            sweeper_task.cancel()
            await asyncio.gather(sweeper_task, return_exceptions=True)
        if background:
            # Let runs in flight finish first. One still cut off keeps its run marker, and the sweeper
            # finishes it from its last checkpoint.
            await asyncio.wait(list(background), timeout=SHUTDOWN_GRACE_S)
        for task in list(background):
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await stop_app(api.state.core)

    api = FastAPI(
        title="Undebit",
        version=__version__,
        lifespan=lifespan,
        description="Guardrailed resolution of failed and stuck digital payments.",
    )
    api.add_middleware(
        CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"]
    )

    @api.middleware("http")
    async def refuse_nul(request: Request, call_next):
        # PostgreSQL text cannot hold a NUL character: refuse it at the door, not with a 500 from a query.
        if "\x00" in request.scope.get("path", "") or any(
            "\x00" in k or "\x00" in v for k, v in request.query_params.multi_items()
        ):
            return JSONResponse({"detail": "the request contains a NUL character"}, status_code=422)
        return await call_next(request)

    @api.middleware("http")
    async def refresh_clock(request: Request, call_next):
        core: App | None = getattr(request.app.state, "core", None)
        if core is not None and isinstance(core.clock, DbSimClock):
            await core.clock.refresh()
        return await call_next(request)

    def core(request: Request) -> App:
        return request.app.state.core

    async def ops(authorization: str | None = Header(None)) -> None:
        if settings.api_token and not _same(authorization, f"Bearer {settings.api_token}"):
            raise HTTPException(401, "operations endpoints need a bearer token")

    async def rate_limited(app: App, customer_id: str) -> bool:
        return await limited(app, f"undebit:rl:{customer_id}", settings.customer_rate_limit_per_hour)

    def customer_view(case: Case) -> dict[str, Any]:
        """What the customer channel gets back: status and our reply, nothing internal."""
        return {
            "id": case.id,
            "reference": case.reference,
            "status": case.status,
            "reply": case.reply,
            "opened": case.created_at.isoformat(),
            "updated": case.updated_at.isoformat(),
        }

    async def channel_auth(x_channel_token: str | None = Header(None)) -> None:
        # The customer channel is the bank's app backend, which has already authenticated the customer.
        if settings.channel_token and not _same(x_channel_token, settings.channel_token):
            raise HTTPException(401, "the customer channel needs X-Channel-Token")

    async def reserve_idempotency(app: App, key: str) -> str | None:
        """Atomically reserve key. Returns the existing case id if another request already holds it."""
        if app.redis is not None:
            if await app.redis.set(key, "pending", nx=True, ex=86400):
                return None
            for _ in range(50):  # the first request may still be creating its case
                value = await app.redis.get(key)
                if value and value != "pending":
                    return value
                await asyncio.sleep(0.1)
            raise HTTPException(409, "the same request is still being processed")
        existing = memory_idem.setdefault(key, "pending")
        _trim(memory_idem)
        owner = memory_idem_owner.setdefault(key, id(asyncio.current_task()))
        _trim(memory_idem_owner)
        if existing == "pending" and owner == id(asyncio.current_task()):
            return None
        for _ in range(50):
            value = memory_idem.get(key)
            if value and value != "pending":
                return value
            await asyncio.sleep(0.1)
        raise HTTPException(409, "the same request is still being processed")

    async def limited(app: App, bucket: str, per_hour: int) -> bool:
        bucket = f"{bucket}:{int(time.time() // 3600)}"
        if app.redis is not None:
            count = await app.redis.incr(bucket)
            if count == 1:
                await app.redis.expire(bucket, 3600)
        else:
            if len(memory_limits) > 100_000:
                memory_limits.clear()  # crude bound for the in-memory fallback
            memory_limits[bucket] = count = memory_limits.get(bucket, 0) + 1
        return count > per_hour

    async def sandbox_budget(request: Request, app: App = Depends(core)) -> None:
        """Public sandbox: every visitor (client IP) gets a budget of state-changing actions per hour."""
        if not settings.sandbox:
            return
        client = request.client.host if request.client else "unknown"
        if await limited(app, f"undebit:sandbox:{client}", settings.sandbox_actions_per_hour):
            raise HTTPException(
                429, "this public sandbox allows a limited number of actions an hour; try later"
            )

    def spawn(coro) -> None:
        task = asyncio.create_task(coro)
        background.add(task)
        task.add_done_callback(background.discard)

    # ------------------------------------------------------------------------------ health
    @api.get("/health")
    async def health(app: App = Depends(core), authorization: str | None = Header(None)) -> dict[str, Any]:
        async with app.sessions() as s:
            await s.execute(select(1))
        if settings.api_token and not _same(authorization, f"Bearer {settings.api_token}"):
            # Details are for operators; a public sandbox says so, the console shows a notice.
            return {"ok": True, "sandbox": True} if settings.sandbox else {"ok": True}
        return {
            "ok": True,
            "sandbox": settings.sandbox,
            "version": __version__,
            "llm": app.deps.llm_label,
            "now": app.deps.now().astimezone(IST).isoformat(),
            "sim_clock": settings.sim_clock,
            "redis": app.redis is not None,
            "slack": app.slack is not None,
            "tracing": app.tracing.enabled,
            "intent_model": {k: app.deps.intent.meta.get(k) for k in ("banking77_test", "india_heldout")}
            if app.deps.intent
            else None,
            "risk_model": app.deps.risk.meta if app.deps.risk else None,
        }

    # ------------------------------------------------------------------------------ customer side
    @api.post("/v1/cases", status_code=202, dependencies=[Depends(channel_auth), Depends(sandbox_budget)])
    async def open_case(
        body: NewCase,
        app: App = Depends(core),
        wait: bool = False,
        idempotency_key: str | None = Header(None),
    ) -> dict[str, Any]:
        key = f"undebit:idem:{body.customer_id}:{idempotency_key[:100]}" if idempotency_key else None
        if key:
            existing = await reserve_idempotency(app, key)
            if existing:
                async with app.sessions() as s:
                    return customer_view(await s.get(Case, existing))
        try:
            async with app.sessions() as s:
                if await s.get(Customer, body.customer_id) is None:
                    raise HTTPException(404, "unknown customer")
            if await rate_limited(app, body.customer_id):
                raise HTTPException(429, "too many complaints from this customer in the last hour")
            from undebit.cases import create_case

            async with app.sessions() as s:
                case = await create_case(
                    s,
                    customer_id=body.customer_id,
                    channel=body.channel,
                    message=body.message,
                    at=app.deps.now(),
                )
                await s.commit()
        except BaseException:
            if key:  # release the reservation so a corrected retry can go through
                if app.redis is not None:
                    await app.redis.delete(key)
                else:
                    memory_idem.pop(key, None)
                    memory_idem_owner.pop(key, None)
            raise
        if key:
            if app.redis is not None:
                await app.redis.set(key, case.id, ex=86400)
            else:
                memory_idem[key] = case.id
        if wait:
            await app.runner.run(case)
        else:
            spawn(app.runner.run(case))
        async with app.sessions() as s:
            return customer_view(await s.get(Case, case.id))

    @api.get("/v1/track/{reference}")
    async def track(reference: str, request: Request, app: App = Depends(core)) -> dict[str, Any]:
        """What a customer sees: status and our latest reply, nothing internal. Rate-limited per client."""
        if not re.fullmatch(r"[A-Za-z0-9-]{6,40}", reference or ""):
            raise HTTPException(404, "no case with this reference")
        client = request.client.host if request.client else "unknown"
        if await limited(app, f"undebit:track:{client}", settings.track_rate_limit_per_hour):
            raise HTTPException(429, "too many lookups; try again later")
        async with app.sessions() as s:
            case = await s.scalar(select(Case).where(Case.reference == reference.strip().upper()))
        if case is None:
            raise HTTPException(404, "no case with this reference")
        return {
            "reference": case.reference,
            "status": case.status,
            "reply": case.reply,
            "opened": case.created_at.isoformat(),
            "updated": case.updated_at.isoformat(),
        }

    # ------------------------------------------------------------------------------ operations
    @api.get("/v1/cases", dependencies=[Depends(ops)])
    async def list_cases(
        app: App = Depends(core),
        status: str | None = None,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        async with app.sessions() as s:
            q = select(Case).order_by(Case.created_at.desc(), Case.id).limit(limit).offset(offset)
            if status:
                q = q.where(Case.status == status)
            rows = (await s.scalars(q)).all()
            total = await s.scalar(
                select(func.count()).select_from(Case).where(Case.status == status)
                if status
                else select(func.count()).select_from(Case)
            )
        return {
            "total": total,
            "cases": [
                {
                    "id": c.id,
                    "reference": c.reference,
                    "status": c.status,
                    "route": c.route,
                    "decision": c.decision,
                    "channel": c.channel,
                    "customer_id": c.customer_id,
                    "txn_id": c.txn_id,
                    "message": (c.message or "")[:160],
                    "stratum": c.stratum,
                    "flags": c.flags,
                    "created_at": c.created_at.isoformat(),
                    "updated_at": c.updated_at.isoformat(),
                }
                for c in rows
            ],
        }

    @api.get("/v1/cases/{case_id}", dependencies=[Depends(ops)])
    async def get_case(case_id: str, app: App = Depends(core)) -> dict[str, Any]:
        view = await case_view(app.deps, case_id)
        if view is None:
            raise HTTPException(404, "no such case")
        if view["txn_id"]:
            async with app.sessions() as s:
                txn = await s.get(Transaction, view["txn_id"])
            view["transaction"] = txn_summary(txn)
        return view

    @api.post("/v1/cases/{case_id}/decision", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def decide(case_id: str, body: DecisionIn, app: App = Depends(core)) -> dict[str, Any]:
        try:
            await app.runner.resume(
                case_id,
                verdict=body.verdict,
                by=body.by,
                note=body.note,
                channel="console",
                approval_id=body.approval_id,
            )
        except KeyError as exc:
            raise HTTPException(404, "no such case") from exc
        except CaseNotWaiting as exc:
            raise HTTPException(
                409, "this case is not waiting for a decision (someone may have decided already)"
            ) from exc
        return await case_view(app.deps, case_id)

    @api.get("/v1/approvals", dependencies=[Depends(ops)])
    async def list_approvals(
        app: App = Depends(core), status: str = "PENDING", audit: bool | None = None
    ) -> dict[str, Any]:
        async with app.sessions() as s:
            q = (
                select(Approval)
                .where(Approval.status == status)
                .order_by(Approval.requested_at.desc())
                .limit(200)
            )
            if audit is not None:
                q = q.where(Approval.audit.is_(audit))
            rows = (await s.scalars(q)).all()
        return {
            "approvals": [
                await approval_payload(app.deps, a.id)
                | {"status": a.status, "requested_at": a.requested_at.isoformat()}
                for a in rows
            ]
        }

    @api.post("/v1/approvals/{approval_id}/audit", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def audit(approval_id: str, body: AuditIn, app: App = Depends(core)) -> dict[str, Any]:
        try:
            return await decide_audit(app.deps, approval_id, correct=body.correct, by=body.by, note=body.note)
        except KeyError as exc:
            raise HTTPException(404, "no such audit") from exc

    @api.get("/v1/strata", dependencies=[Depends(ops)])
    async def list_strata(app: App = Depends(core)) -> dict[str, Any]:
        eps, alpha = settings.autonomy_epsilon, settings.autonomy_alpha
        async with app.sessions() as s:
            rows = (await s.scalars(select(Stratum).order_by(Stratum.n.desc()))).all()
        out = []
        for r in rows:
            need = decisions_needed(r.k, eps, alpha)
            out.append(
                {
                    "stratum": r.key,
                    "n": r.n,
                    "wrong": r.k,
                    "certified": r.certified,
                    "revoked": r.revoked,
                    "revoke_reason": r.revoke_reason,
                    "upper_bound": r.upper_bound,
                    "needs_more": None if r.certified or need is None else max(0, need - r.n),
                    "certified_at": r.certified_at.isoformat() if r.certified_at else None,
                }
            )
        return {"epsilon": eps, "alpha": alpha, "strata": out}

    @api.get("/v1/metrics", dependencies=[Depends(ops)])
    async def metrics(app: App = Depends(core)) -> dict[str, Any]:
        async with app.sessions() as s:
            by_status = dict((await s.execute(select(Case.status, func.count()).group_by(Case.status))).all())
            by_decision = dict(
                (
                    await s.execute(
                        select(Case.decision, func.count())
                        .where(Case.decision.is_not(None))
                        .group_by(Case.decision)
                    )
                ).all()
            )
            money = dict(
                (
                    await s.execute(
                        select(Journal.kind, func.coalesce(func.sum(LedgerEntry.credit_paise), 0))
                        .join(LedgerEntry, LedgerEntry.journal_id == Journal.id)
                        .where(
                            Journal.kind.in_(["REFUND", "COMPENSATION"]),
                            LedgerEntry.account_id.like("cust:%"),
                        )
                        .group_by(Journal.kind)
                    )
                ).all()
            )
            pending = await s.scalar(
                select(func.count())
                .select_from(Approval)
                .where(Approval.status == "PENDING", Approval.audit.is_(False))
            )
            audits = await s.scalar(
                select(func.count())
                .select_from(Approval)
                .where(Approval.status == "PENDING", Approval.audit.is_(True))
            )
        executed = by_decision.get("AUTO", 0) + by_decision.get("HUMAN", 0)
        return {
            "cases_by_status": by_status,
            "decisions": by_decision,
            "pending_approvals": pending,
            "pending_audits": audits,
            "refunded": rupees(int(money.get("REFUND", 0))),
            "compensation_paid": rupees(int(money.get("COMPENSATION", 0))),
            "autonomous_share": round(by_decision.get("AUTO", 0) / executed, 4) if executed else 0.0,
        }

    @api.get("/v1/customers", dependencies=[Depends(ops)])
    async def customers(app: App = Depends(core), limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
        async with app.sessions() as s:
            rows = (await s.scalars(select(Customer).order_by(Customer.id).limit(limit))).all()
        return {"customers": [{"id": c.id, "name": c.name} for c in rows]}

    @api.get("/v1/customers/{customer_id}/transactions", dependencies=[Depends(ops)])
    async def customer_txns(customer_id: str, app: App = Depends(core)) -> dict[str, Any]:
        async with app.sessions() as s:
            rows = (
                await s.scalars(
                    select(Transaction)
                    .where(Transaction.customer_id == customer_id)
                    .order_by(Transaction.initiated_at.desc())
                    .limit(50)
                )
            ).all()
        return {"transactions": [txn_summary(t) for t in rows]}

    @api.get("/v1/policy")
    async def policy(app: App = Depends(core)) -> dict[str, Any]:
        pack = app.deps.policy.pack
        return {
            "pack": pack.pack,
            "title": pack.title,
            "citation": pack.citation,
            "source_url": pack.source_url,
            "compensation_per_day": rupees(pack.compensation_per_day_paise),
            "general_instructions": list(pack.general_instructions),
            "interpretations": [{"id": i, "text": t} for i, t in pack.interpretations],
            "rules": [
                {
                    "id": r.id,
                    "annex_row": r.annex_row,
                    "rail": r.rail,
                    "flow": r.flow,
                    "incident": r.incident,
                    "remedy": r.remedy,
                    "tat_days": r.tat_days,
                    "compensation": r.compensation_text,
                }
                for r in pack.rules
            ],
        }

    @api.get("/v1/stream", dependencies=[Depends(ops)])
    async def stream(request: Request, app: App = Depends(core)):
        async def gen():
            async with app.events.subscribe() as q:
                while not await request.is_disconnected():
                    with contextlib.suppress(TimeoutError):
                        event = await asyncio.wait_for(q.get(), timeout=15)
                        yield {"event": event.get("kind", "message"), "data": json.dumps(event, default=str)}
                        continue
                    yield {"event": "ping", "data": "{}"}

        return EventSourceResponse(gen())

    # ------------------------------------------------------------------------------ demo controls
    @api.post("/v1/sim/seed", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def seed(body: SeedIn, app: App = Depends(core)) -> dict[str, Any]:
        if not settings.sim_clock:
            raise HTTPException(400, "seeding is only for the simulated network")
        if settings.sandbox and body.scenarios > settings.sandbox_max_seed:
            raise HTTPException(422, f"the public sandbox adds at most {settings.sandbox_max_seed} at a time")
        async with app.sessions() as s:
            start = await s.scalar(select(func.count()).select_from(Customer)) or 0
        if settings.sandbox and start + body.scenarios > settings.sandbox_max_customers:
            raise HTTPException(409, "the public sandbox is full until its nightly reset")
        scs = await scenario_gen.build(app.deps, body.scenarios, seed=body.seed + start, start_index=start)
        return {
            "samples": [
                {
                    "customer_id": sc.customer_id,
                    "kind": sc.kind,
                    "message": sc.message,
                    "sweeper_txn": sc.sweeper_txn,
                }
                for sc in scs
            ]
        }

    @api.post("/v1/sim/advance", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def advance(body: AdvanceIn, app: App = Depends(core)) -> dict[str, Any]:
        if not isinstance(app.clock, DbSimClock):
            raise HTTPException(400, "the clock is not simulated")
        now = await app.clock.advance(body.hours)
        return {"now": now.astimezone(IST).isoformat()}

    @api.post("/v1/sweeper/run", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def sweeper(app: App = Depends(core)) -> dict[str, Any]:
        result = await sweep_with_lock(app.deps, app.runner)
        if result is None:
            raise HTTPException(409, "another sweeper is running")
        return result

    @api.get("/v1/cases-waiting", dependencies=[Depends(ops)])
    async def waiting(app: App = Depends(core)) -> dict[str, Any]:
        async with app.sessions() as s:
            n = await s.scalar(
                select(func.count())
                .select_from(Case)
                .where(Case.status == CaseStatus.AWAITING_APPROVAL.value)
            )
        return {"awaiting_approval": n}

    return api
