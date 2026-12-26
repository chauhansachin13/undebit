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
import math
import re
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sse_starlette.sse import EventSourceResponse

from undebit import __version__
from undebit.agent.graph import approval_view
from undebit.agent.runner import CaseNotWaiting, case_view
from undebit.agent.tools import txn_summary
from undebit.api.limits import SlidingWindowLimiter
from undebit.autonomy import strata
from undebit.autonomy.audits import decide_audit
from undebit.autonomy.certify import decisions_needed
from undebit.autonomy.gate import answers_still_needed, held_back, split_version
from undebit.bootstrap import App, DbSimClock, start_app, stop_app
from undebit.cases import add_event
from undebit.config import Settings, get_settings
from undebit.db.models import (
    Approval,
    Case,
    CaseEvent,
    Customer,
    Journal,
    LedgerEntry,
    Proposal,
    Stratum,
    Transaction,
)
from undebit.domain import IST, CaseStatus, rupees
from undebit.evals import scenarios as scenario_gen
from undebit.guardrails.pii import mask_text
from undebit.observability.tracing import log
from undebit.worker.sweeper import cut_off_cases, recover_cases, run_forever, sweep_with_lock

SHUTDOWN_GRACE_S = 20  # ECS waits 30 s after SIGTERM before it kills the task
IDEM_MEMORY_KEYS = 20_000  # without Redis, idempotency keys are remembered for the latest 20,000 requests
# Every real request is small (the largest is a 4,000-character complaint). FastAPI reads and parses the whole
# body before any check runs, so a bigger one gets 413 before it is read into memory.
MAX_BODY_BYTES = 64 * 1024
MAX_OFFSET = 1_000_000  # deeper pages help nobody, and a huge offset overflows PostgreSQL's bigint (a 500)
LIST_MESSAGE_CHARS = 160  # how much of each complaint the case list shows
SEED_LOCK_KEY = 0x75646273  # PostgreSQL advisory-lock key for seeding ("udbs")
# A case whose run was cut off by this many restarts goes to a person instead of being re-driven again: a run
# that kills the process (out of memory, say) would otherwise restart it in a loop.
MAX_STARTUP_RECOVERIES = 3


def _trim(d: dict[str, Any]) -> None:
    """Bound an in-memory fallback map. Dicts keep insertion order, so the oldest keys go first."""
    while len(d) > IDEM_MEMORY_KEYS:
        d.pop(next(iter(d)))


# Text-direction overrides and isolates can make text in the shared console read unlike what was typed.
_BIDI_CONTROLS = re.compile("[\u202a-\u202e\u2066-\u2069]")
_INVISIBLE = frozenset({"Cc", "Cf", "Zs", "Zl", "Zp"})  # controls, format characters (zero-width), spaces


class NewCase(BaseModel):
    customer_id: str = Field(min_length=1, max_length=40, pattern=r"^[\w.-]+$")
    message: str = Field(min_length=3, max_length=4000, pattern=r"^[^\x00]*$")
    channel: Literal["chat", "email", "api"] = "chat"

    @field_validator("message")
    @classmethod
    def _readable(cls, value: str) -> str:
        # Removed, not refused: phones and right-to-left editors add these to ordinary text, and without them
        # the stored message reads as it was typed.
        value = _BIDI_CONTROLS.sub("", value)
        if sum(unicodedata.category(ch) not in _INVISIBLE for ch in value) < 3:
            raise ValueError("the message needs at least 3 visible characters")
        return value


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
    limiter = SlidingWindowLimiter()
    seed_lock = asyncio.Lock()
    open_streams: dict[str, int] = {}  # live event streams per client address (one process)
    memory_idem: dict[str, str] = {}
    memory_idem_owner: dict[str, int] = {}

    if settings.env != "dev" and not settings.channel_token and not settings.sandbox:
        raise RuntimeError(
            "UNDEBIT_CHANNEL_TOKEN must be set outside dev: the customer endpoint would be open to anyone"
        )

    async def finish_cut_off_runs(app: App, cases: dict[str, datetime | None]) -> None:
        retry, give_up = {}, set()
        async with app.sessions() as s:
            for case_id, marker in sorted(cases.items()):
                tries = await s.scalar(
                    select(func.count())
                    .select_from(CaseEvent)
                    .where(CaseEvent.case_id == case_id, CaseEvent.kind == "startup_recovery")
                )
                if (tries or 0) >= MAX_STARTUP_RECOVERIES:
                    give_up.add(case_id)
                    continue
                await add_event(
                    s, case_id, "startup_recovery", "system", app.deps.now(), text=f"restart {tries + 1}"
                )
                retry[case_id] = marker
            await s.commit()
        for case_id in give_up:
            try:
                await app.runner.give_up(case_id, f"its run was cut off by {MAX_STARTUP_RECOVERIES} restarts")
            except Exception as exc:  # one broken case must not stop the others
                log.warning("sandbox.give_up_failed", case_id=case_id, error=str(exc))
        recovered = await recover_cases(app.runner, retry)
        log.info("sandbox.startup_recovery", cases=len(retry), recovered=recovered, gave_up=len(give_up))

    @asynccontextmanager
    async def lifespan(api: FastAPI):
        app = api.state.core = await start_app(settings, checkpointer=checkpointer, with_slack=with_slack)
        cut_off: dict[str, datetime | None] = {}
        if settings.sandbox:
            # The sandbox runs everything in this one process and nothing has started yet, so an unfinished
            # case, a run marker or a claimed decision can only be what a restart cut off. The sweeper would
            # wait until someone moves the simulated clock 30 minutes; finish them now instead. The list is
            # taken before the sweeper and the first request, so no case is picked up twice.
            try:
                cut_off = await cut_off_cases(app.deps)
            except Exception as exc:  # the sweeper still finds them later
                log.warning("sandbox.startup_recovery_failed", error=str(exc))
        if cut_off:
            spawn(finish_cut_off_runs(app, cut_off))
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
            # Let runs in flight finish first. One still cut off keeps its run marker, and the sweeper (in the
            # sandbox, the next startup) finishes it from its last checkpoint.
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
        max_body_size=MAX_BODY_BYTES,
        # The interactive docs load their scripts from a CDN onto the console's own origin; a public sandbox
        # keeps only the machine-readable /openapi.json.
        docs_url=None if settings.sandbox else "/docs",
        redoc_url=None if settings.sandbox else "/redoc",
    )
    api.state.open_streams = open_streams  # live streams per client address (read by tests)
    api.add_middleware(
        CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"]
    )

    @api.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
        # Say what is wrong, not what was sent. FastAPI's own handler echoes each invalid input: a large body
        # came back in full, and a lone UTF-16 surrogate in it could not be encoded, so a 422 became a 500.
        errors = [{k: v for k, v in e.items() if k != "input"} for e in exc.errors()]
        body = json.dumps({"detail": errors}, ensure_ascii=True, default=str)
        return Response(body, status_code=422, media_type="application/json")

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

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    async def rate_limited(app: App, customer_id: str, client: str) -> bool:
        # In the public sandbox every visitor shares the same simulated customers, so one visitor's complaints
        # must not use up a customer's hour for everybody else.
        who = f"{client}:{customer_id}" if settings.sandbox else customer_id
        return await limited(app, f"undebit:rl:{who}", settings.customer_rate_limit_per_hour)

    async def full_case(app: App, case_id: str) -> dict[str, Any] | None:
        """A case as the console shows it (GET and the decision's answer): with its payment, and in the public
        sandbox with personal data masked in what the customer wrote (anyone can read it there)."""
        view = await case_view(app.deps, case_id)
        if view is None:
            return None
        if view["txn_id"]:
            async with app.sessions() as s:
                txn = await s.get(Transaction, view["txn_id"])
            if txn is not None:
                view["transaction"] = txn_summary(txn)
        if settings.sandbox and view["message"]:
            view["message"] = mask_text(view["message"])
        return view

    def list_message(message: str | None) -> str:
        # Mask a little more than is shown, so a phone number at the cut is still caught, without running the
        # masks over every 4,000-character message of a 500-row page.
        text = (message or "")[: 3 * LIST_MESSAGE_CHARS]
        return (mask_text(text) if settings.sandbox else text)[:LIST_MESSAGE_CHARS]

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

    async def limited(app: App, bucket: str, per_hour: int, cost: int = 1) -> bool:
        """True if `cost` more would go over the budget for the last hour (and then nothing is counted)."""
        return not await limiter.take(app.redis, bucket, per_hour, cost)

    async def sandbox_budget(request: Request, app: App = Depends(core)) -> None:
        """Public sandbox: every visitor (client IP) gets a budget of state-changing actions per hour."""
        if not settings.sandbox:
            return
        if await limited(app, f"undebit:sandbox:{client_ip(request)}", settings.sandbox_actions_per_hour):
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
        request: Request,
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
            if await rate_limited(app, body.customer_id, client_ip(request)):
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
        if await limited(app, f"undebit:track:{client_ip(request)}", settings.track_rate_limit_per_hour):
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
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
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
                    "message": list_message(c.message),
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
        view = await full_case(app, case_id)
        if view is None:
            raise HTTPException(404, "no such case")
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
        return await full_case(app, case_id)

    @api.get("/v1/approvals", dependencies=[Depends(ops)])
    async def list_approvals(
        app: App = Depends(core),
        status: str = "PENDING",
        audit: bool | None = None,
        limit: int = Query(200, ge=1, le=500),
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ) -> dict[str, Any]:
        # One query for the whole page: each request with its proposal, case and payment (not four per row). Open
        # requests come oldest first: the certificate counters read answers in that order and wait for the oldest.
        order = Approval.seq.asc() if status == "PENDING" else Approval.requested_at.desc()
        q = (
            select(Approval, Proposal, Case, Transaction)
            .join(Proposal, Proposal.id == Approval.proposal_id)
            .join(Case, Case.id == Approval.case_id)
            .outerjoin(Transaction, Transaction.id == func.coalesce(Proposal.txn_id, Case.txn_id))
            .where(Approval.status == status)
            .order_by(order, Approval.id)
            .limit(limit)
            .offset(offset)
        )
        if audit is not None:
            q = q.where(Approval.audit.is_(audit))
        async with app.sessions() as s:
            rows = (await s.execute(q)).all()
        return {
            "approvals": [
                approval_view(a, proposal, case, txn) | {"requested_at": a.requested_at.isoformat()}
                for a, proposal, case, txn in rows
            ]
        }

    @api.post("/v1/approvals/{approval_id}/audit", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def audit(approval_id: str, body: AuditIn, app: App = Depends(core)) -> dict[str, Any]:
        try:
            return await decide_audit(app.deps, approval_id, correct=body.correct, by=body.by, note=body.note)
        except KeyError as exc:
            raise HTTPException(404, "no such audit") from exc

    @api.get("/v1/strata", dependencies=[Depends(ops)])
    async def list_strata(app: App = Depends(core), all_versions: bool = False) -> dict[str, Any]:
        """Certificates of the running agent version (all_versions: of every version, for history)."""
        eps, alpha, prior = settings.autonomy_epsilon, settings.autonomy_alpha, settings.certificate_prior()
        current, now = app.deps.agent_version, app.deps.now()
        async with app.sessions() as s:
            rows = (await s.scalars(select(Stratum).order_by(Stratum.n.desc(), Stratum.key))).all()
            waiting = await strata.waiting(s)
        out = []
        for r in rows:
            base, version = split_version(r.key)
            if not all_versions and version != current:
                continue
            state = strata.state_of(r.key, r, waiting.get(r.key))
            out.append(
                {
                    "stratum": r.key,
                    "kind": base,
                    "version": version,
                    "n": r.n,
                    "wrong": r.k,
                    "certified": r.certified,
                    "revoked": r.revoked,
                    "revoke_reason": r.revoke_reason,
                    "upper_bound": r.upper_bound,
                    "needs_more": None if r.certified else answers_still_needed(state, eps, alpha, prior),
                    # Rows written before strata.py cleared it can still hold the date of a lost certificate.
                    "certified_at": r.certified_at.isoformat() if r.certified and r.certified_at else None,
                    # The drift alarm: it stops the stratum when this reaches drift_threshold.
                    "drift": round(r.esr_value, 1) if r.certified and r.esr_value is not None else None,
                    "pending_audits": state.pending_audits,
                    # Certified, but the gate sends every case of this kind to people at the moment, and why.
                    "paused": held_back(
                        state,
                        now,
                        kill_switch=settings.kill_switch,
                        risk_model_missing=settings.require_risk_model and app.deps.risk is None,
                        max_amount_paise=settings.autonomy_max_amount_paise,
                        max_pending_audits=settings.autonomy_max_pending_audits,
                        max_answer_age_hours=settings.autonomy_max_answer_age_hours,
                        compensation_per_day_paise=app.deps.policy.pack.compensation_per_day_paise,
                    )
                    if r.certified
                    else None,
                }
            )
        return {
            "agent_version": current,
            "epsilon": eps,
            "alpha": alpha,
            "prior": list(prior),
            "drift_threshold": settings.drift_threshold(),
            "clean_answers_needed": decisions_needed(0, eps, alpha, *prior),
            "strata": out,
        }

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
        who = client_ip(request)
        if settings.sandbox and open_streams.get(who, 0) >= settings.sandbox_streams_per_visitor:
            raise HTTPException(429, "too many live streams are open from this address; close a tab")

        async def gen():
            # Counted only while the stream really runs, so a client that leaves before it starts costs nothing.
            open_streams[who] = open_streams.get(who, 0) + 1
            try:
                async with app.events.subscribe() as q:
                    while not await request.is_disconnected():
                        with contextlib.suppress(TimeoutError):
                            event = await asyncio.wait_for(q.get(), timeout=15)
                            yield {
                                "event": event.get("kind", "message"),
                                "data": json.dumps(event, default=str),
                            }
                            continue
                        yield {"event": "ping", "data": "{}"}
            finally:
                left = open_streams.get(who, 1) - 1
                if left > 0:
                    open_streams[who] = left
                else:
                    open_streams.pop(who, None)

        return EventSourceResponse(gen())

    # ------------------------------------------------------------------------------ demo controls
    @api.post("/v1/sim/seed", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def seed(body: SeedIn, request: Request, app: App = Depends(core)) -> dict[str, Any]:
        if not settings.sim_clock:
            raise HTTPException(400, "seeding is only for the simulated network")
        if settings.sandbox and body.scenarios > settings.sandbox_max_seed:
            raise HTTPException(422, f"the public sandbox adds at most {settings.sandbox_max_seed} at a time")
        # New customers are numbered from the count of customers, so two seeds at once would pick the same
        # ids: one seed at a time in this process (waiters hold no connection), and across processes the
        # advisory lock, held until this session's transaction ends.
        async with seed_lock, app.sessions() as s:
            await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SEED_LOCK_KEY})
            start = await s.scalar(select(func.count()).select_from(Customer)) or 0
            if settings.sandbox and start + body.scenarios > settings.sandbox_max_customers:
                raise HTTPException(409, "the public sandbox is full until its nightly reset")
            if settings.sandbox and await limited(
                app,
                f"undebit:sandbox:customers:{client_ip(request)}",
                settings.sandbox_customers_per_hour,
                cost=body.scenarios,
            ):
                raise HTTPException(
                    429,
                    f"each visitor may add {settings.sandbox_customers_per_hour} customers an hour; try later",
                )
            try:
                scs = await scenario_gen.build(
                    app.deps, body.scenarios, seed=body.seed + start, start_index=start
                )
            except IntegrityError as exc:  # customers added by another way at the same moment
                raise HTTPException(409, "someone else is adding customers right now; try again") from exc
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
    async def advance(body: AdvanceIn, request: Request, app: App = Depends(core)) -> dict[str, Any]:
        if not isinstance(app.clock, DbSimClock):
            raise HTTPException(400, "the clock is not simulated")
        if settings.sandbox and body.hours > settings.sandbox_max_advance_hours:
            # Everybody shares one clock: one visitor must not move it years ahead in a few clicks.
            raise HTTPException(
                422,
                f"the public sandbox moves the clock at most {settings.sandbox_max_advance_hours:g} hours at a time",
            )
        if settings.sandbox and await limited(
            app,
            f"undebit:sandbox:clock:{client_ip(request)}",
            settings.sandbox_clock_hours_per_hour,
            cost=max(1, math.ceil(body.hours)),
        ):
            raise HTTPException(
                429,
                f"each visitor may move the shared clock {settings.sandbox_clock_hours_per_hour} hours an hour; "
                "try later",
            )
        now = await app.clock.advance(body.hours)
        return {"now": now.astimezone(IST).isoformat()}

    @api.post("/v1/sweeper/run", dependencies=[Depends(ops), Depends(sandbox_budget)])
    async def sweeper(request: Request, app: App = Depends(core)) -> dict[str, Any]:
        # A sweep re-checks every waiting case and unsettled payment (seconds of CPU on the sandbox's small
        # machine), so it has a smaller share than other actions.
        if settings.sandbox and await limited(
            app, f"undebit:sandbox:sweeps:{client_ip(request)}", settings.sandbox_sweeps_per_hour
        ):
            raise HTTPException(
                429,
                f"each visitor may run the sweeper {settings.sandbox_sweeps_per_hour} times an hour; try later",
            )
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
