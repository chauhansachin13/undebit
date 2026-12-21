"""The postmortem agent (Claude Agent SDK): turns yesterday's failures into tomorrow's regression tests.

It reads what went wrong (guardrail blocks, human rejections, wrong audits, revoked strata, stopped
executions), looks at the code and the case timelines to find the cause, writes a short report, and saves
each failure as a regression scenario that `undebit eval --regressions` replays.

Its powers are deliberately small: read-only access to the repository, writes only under reports/ and
evals/regressions/, and the only shell command it may run is the test suite. Settings from the user's
machine (CLAUDE.md, ~/.claude) are not loaded. It needs ANTHROPIC_API_KEY: products built on the Agent
SDK should use API-key auth, not a personal Claude login.
"""

from __future__ import annotations

import json
import os
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from undebit.config import Settings
from undebit.db.models import Approval, CaseEvent, Proposal, Stratum
from undebit.db.session import make_engine, make_sessionmaker
from undebit.evals.scenarios import WEIGHTS
from undebit.guardrails.pii import mask_text

REPO = Path(__file__).resolve().parents[4]
REPORTS = REPO / "reports"
REGRESSIONS = REPO / "evals" / "regressions"
# Only the test suite, only test paths, only a few plain flags (no -p plugins, -c configs or --rootdir).
TEST_COMMAND = re.compile(
    r"^(?:\.venv/bin/|\.\./\.venv/bin/)?python -m pytest"
    r"(?: (?:-[qxvs]{1,3}|--tb=(?:short|line|no)|--lf|(?:backend/)?tests(?:/[\w.-]+)*(?:\.py)?(?:::[\w\[\]-]+)?))*$"
)
WRITE_SUFFIX = {REPORTS: ".md", REGRESSIONS: ".json"}
SHELL_CONTROL = re.compile(r"[;&|`$<>()\\\n\r]")

SYSTEM = """You are Undebit's postmortem agent. Undebit is an open-source system that resolves failed digital payments in India under RBI turn-around-time rules: an LLM agent investigates and proposes, code guardrails check every amount, an autonomy gate decides whether a person must approve.

You get a list of failures from the last day. For each one:
1. Read the case timeline (get_case) and, if useful, the relevant code under backend/src/undebit/.
2. Decide the cause: agent mistake (which one), missing guardrail, policy-pack gap, intent-model misroute, data problem, or expected behaviour (the system worked as designed).
3. If a scenario kind fits, save it with save_regression_case so the eval suite replays it.

Then write one short Markdown report to reports/ with: what failed, the cause of each, what to change (file and function), and which regressions you saved. Plain English, no filler. Do not change source code. Do not run commands other than the test suite."""


async def collect_failures(settings: Settings, since_hours: float) -> list[dict[str, Any]]:
    engine = make_engine(settings.database_url)
    sessions = make_sessionmaker(engine)
    out: list[dict[str, Any]] = []
    try:
        async with sessions() as s:
            latest = await s.scalar(select(CaseEvent.at).order_by(CaseEvent.at.desc()).limit(1))
            if latest is None:
                return []
            since = latest - timedelta(hours=since_hours)
            for p in (
                await s.scalars(
                    select(Proposal).where(Proposal.guardrail_ok.is_(False), Proposal.created_at >= since)
                )
            ).all():
                out.append(
                    {
                        "type": "guardrail_block",
                        "case_id": p.case_id,
                        "proposal_id": p.id,
                        "findings": p.findings,
                        "actions": p.actions,
                    }
                )
            for a in (
                await s.scalars(
                    select(Approval).where(
                        Approval.status.in_(["REJECTED", "TAKEN_OVER"]), Approval.decided_at >= since
                    )
                )
            ).all():
                out.append(
                    {
                        "type": "audit_wrong" if a.audit else f"human_{a.status.lower()}",
                        "case_id": a.case_id,
                        "proposal_id": a.proposal_id,
                        "note": mask_text(a.decision_note or ""),
                    }
                )
            for e in (
                await s.scalars(
                    select(CaseEvent).where(
                        CaseEvent.kind.in_(["execution_stopped", "notify_failed"]), CaseEvent.at >= since
                    )
                )
            ).all():
                out.append({"type": e.kind, "case_id": e.case_id, "text": e.text})
            for st in (
                await s.scalars(select(Stratum).where(Stratum.revoked.is_(True), Stratum.revoked_at >= since))
            ).all():
                out.append({"type": "stratum_revoked", "stratum": st.key, "reason": st.revoke_reason})
    finally:
        await engine.dispose()
    return out[:60]


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


async def guard_bash(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    cmd = str(input_data.get("tool_input", {}).get("command", "")).strip()
    if SHELL_CONTROL.search(cmd) or ".." in cmd or not TEST_COMMAND.match(cmd):
        return _deny("Only `python -m pytest [paths/options]` may run, with no shell operators.")
    return {}


def _inside(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == r or r in path.parents for r in roots)


async def guard_paths(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    tool = input_data.get("tool_name", "")
    ti = input_data.get("tool_input", {})
    raw = ti.get("file_path") or ti.get("path") or "."
    target = (REPO / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()  # noqa: ASYNC240 (no I/O wait)
    if tool in ("Write", "Edit", "MultiEdit"):
        # Only Markdown reports and JSON regressions: no .py file the test suite could import (conftest.py).
        if any(target.parent == root and target.suffix == suffix for root, suffix in WRITE_SUFFIX.items()):
            return {}
        return _deny("Writes are allowed only as reports/*.md and evals/regressions/*.json.")
    if ".env" in target.name or target.suffix in (".pem", ".key"):
        return _deny("Secrets are off limits.")
    return {} if _inside(target, (REPO,)) else _deny("Stay inside the repository.")


def build_options(settings: Settings, failures: list[dict[str, Any]], max_turns: int, budget_usd: float):
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, create_sdk_mcp_server, tool

    from undebit.agent.runner import case_view
    from undebit.clock import SystemClock
    from undebit.deps import Deps

    @tool("list_failures", "The failures to review, as JSON.", {})
    async def list_failures(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps(failures, default=str)}]}

    @tool(
        "get_case",
        "A case's full timeline, proposals, approvals and executions (personal data masked).",
        {"case_id": str},
    )
    async def get_case(args: dict[str, Any]) -> dict[str, Any]:
        engine = make_engine(settings.database_url)
        try:
            deps = Deps(
                settings=settings,
                sessions=make_sessionmaker(engine),
                clock=SystemClock(),
                rail=None,
                policy=None,  # type: ignore[arg-type]
                intent=None,
                llm=None,
                llm_label="postmortem",
            )  # type: ignore[arg-type]
            view = await case_view(deps, str(args.get("case_id", ""))[:40])
        finally:
            await engine.dispose()
        text = json.dumps(view, default=str) if view else "no such case"
        return {"content": [{"type": "text", "text": mask_text(text)}]}

    @tool(
        "save_regression_case",
        "Save a failure as a regression scenario that the eval suite replays. kind must be one of the scenario kinds.",
        {"case_id": str, "kind": str, "message": str, "why": str},
    )
    async def save_regression_case(args: dict[str, Any]) -> dict[str, Any]:
        kind = str(args.get("kind", ""))
        if kind not in WEIGHTS:
            return {
                "content": [{"type": "text", "text": f"unknown kind; use one of {sorted(WEIGHTS)}"}],
                "is_error": True,
            }
        REGRESSIONS.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^\w-]", "_", str(args.get("case_id", "case")))[:60]
        path = REGRESSIONS / f"{name}.json"
        path.write_text(
            json.dumps(
                {
                    "kind": kind,
                    "message": mask_text(str(args.get("message", "")))[:2000],
                    "why": str(args.get("why", ""))[:1000],
                    "source_case": name,
                },
                indent=2,
            )
        )
        return {"content": [{"type": "text", "text": f"saved {path.relative_to(REPO)}"}]}

    server = create_sdk_mcp_server(
        name="undebit", version="0.1.0", tools=[list_failures, get_case, save_regression_case]
    )
    return ClaudeAgentOptions(
        cwd=str(REPO),
        setting_sources=[],
        system_prompt=SYSTEM,
        model=os.environ.get("UNDEBIT_POSTMORTEM_MODEL", "claude-opus-5-5"),
        tools=["Read", "Grep", "Glob", "Write", "Bash"],
        allowed_tools=["Read", "Grep", "Glob", "Write", "Bash(python -m pytest *)", "mcp__undebit__*"],
        disallowed_tools=["WebFetch", "WebSearch", "Edit", "MultiEdit", "NotebookEdit"],
        permission_mode="dontAsk",
        mcp_servers={"undebit": server},
        max_turns=max_turns,
        max_budget_usd=budget_usd,
        output_format={
            "type": "json_schema",
            "schema": {
                "type": "object",
                "properties": {
                    "failures_reviewed": {"type": "integer"},
                    "causes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "case_id": {"type": "string"},
                                "category": {"type": "string"},
                                "explanation": {"type": "string"},
                                "fix": {"type": "string"},
                            },
                            "required": ["category", "explanation"],
                        },
                    },
                    "regressions_saved": {"type": "integer"},
                    "report_path": {"type": "string"},
                },
                "required": ["failures_reviewed", "causes", "regressions_saved", "report_path"],
            },
        },
        hooks={
            "PreToolUse": [
                HookMatcher(matcher="Bash", hooks=[guard_bash], timeout=10),
                HookMatcher(matcher="Read|Write|Edit|MultiEdit|Grep|Glob", hooks=[guard_paths], timeout=10),
            ]
        },
    )


async def run_postmortem(
    settings: Settings, *, since_hours: float, max_turns: int, budget_usd: float, dry_run: bool
) -> int:
    failures = await collect_failures(settings, since_hours)
    print(f"{len(failures)} failure(s) in the last {since_hours:g} hours of activity.")
    if dry_run or not failures:
        print(json.dumps(failures[:10], indent=2, default=str))
        return 0
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Set ANTHROPIC_API_KEY to run the postmortem agent (Agent SDK products use API-key auth).")
        return 2
    from claude_agent_sdk import ClaudeSDKClient, ResultMessage

    options = build_options(settings, failures, max_turns, budget_usd)
    async with ClaudeSDKClient(options=options) as client:
        await client.query(f"Review the {len(failures)} failures from list_failures and write the report.")
        async for message in client.receive_response():
            if isinstance(message, ResultMessage):
                print(
                    json.dumps(
                        {
                            "subtype": message.subtype,
                            "turns": message.num_turns,
                            "cost_usd": message.total_cost_usd,
                            "result": message.structured_output,
                        },
                        indent=2,
                        default=str,
                    )
                )
                return 0 if not message.is_error else 1
    return 1
