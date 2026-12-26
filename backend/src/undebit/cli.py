"""Command line: `undebit serve | worker | eval | seed | advance | train-intent | train-risk | postmortem`."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

from undebit.config import Settings, get_settings
from undebit.domain import IST

ROOT = Path(__file__).resolve().parents[3]


def _admin_url(database_url: str) -> tuple[str, str]:
    """(libpq admin url on the same server, database name)."""
    base, name = database_url.replace("postgresql+psycopg://", "postgresql://", 1).rsplit("/", 1)
    return f"{base}/postgres", name.split("?")[0]


def _fresh_database(database_url: str, name: str) -> str:
    import psycopg

    admin, _ = _admin_url(database_url)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{name}"')
    base = database_url.rsplit("/", 1)[0]
    return f"{base}/{name}"


async def _eval(args: argparse.Namespace) -> int:
    from langgraph.checkpoint.memory import InMemorySaver

    from undebit.agent.graph import build_graph
    from undebit.agent.runner import CaseRunner
    from undebit.agent.version import agent_version
    from undebit.clock import SimClock
    from undebit.db.session import create_schema, make_engine, make_sessionmaker
    from undebit.deps import Deps
    from undebit.evals import harness, scenarios
    from undebit.llm.providers import make_chat_model
    from undebit.ml.intent import load_or_train
    from undebit.ml.risk import RiskModel
    from undebit.observability.tracing import Tracing, setup_logging
    from undebit.policy import PolicyEngine
    from undebit.rails.sim import SimRail

    setup_logging("WARNING")
    base = get_settings()
    overrides = {
        "chaos_rate": args.chaos,
        "reply_chaos_rate": args.reply_chaos,
        "audit_rate": args.audit_rate,
        "autonomy_epsilon": args.eps,
        "sim_clock": True,
        "require_risk_model": bool(args.use_risk),  # without --use-risk the run measures the gate without one
    }
    if args.provider:
        overrides["llm_provider"] = args.provider
    if args.model:
        overrides["llm_model"] = args.model
    settings = Settings(**overrides)
    risk = RiskModel.load_latest(settings.model_dir) if args.use_risk else None
    if args.use_risk and risk is None:
        print(
            f"--use-risk: no risk model in {settings.model_dir} that this version can read, so every case would go to a "
            "person. Train one first (undebit eval --train-risk)."
        )
        return 2
    url = _fresh_database(
        args.database_url or base.database_url, f"undebit_eval_{args.label.replace('-', '_')}"
    )
    engine = make_engine(url)
    await create_schema(engine)
    sessions = make_sessionmaker(engine)
    clock = SimClock(datetime(2026, 12, 21, 14, 0, tzinfo=IST))
    llm, label = make_chat_model(settings)
    intent = load_or_train(
        settings.data_dir / "banking77",
        settings.model_dir,
        settings.intent_min_confidence,
        fraud_miss_target=settings.fraud_miss_target,
        abstain_error_target=settings.intent_abstain_error_target,
        delta=settings.threshold_delta,
    )
    deps = Deps(
        settings=settings,
        sessions=sessions,
        clock=clock,
        rail=SimRail(clock),
        policy=PolicyEngine(),
        intent=intent,
        llm=llm,
        llm_label=label,
        risk=risk,
        agent_version=agent_version(settings, label),
    )
    tracing = Tracing(release="eval", environment="eval")
    runner = CaseRunner(deps, build_graph(deps, InMemorySaver()), callbacks=tracing.callbacks)
    if args.regressions:
        specs = scenarios.load_regressions(ROOT / "evals" / "regressions")
        print(f"Replaying {len(specs)} regression scenario(s) ...", flush=True)
        scs = await scenarios.build(
            deps,
            0,
            seed=args.seed,
            kinds=[x["kind"] for x in specs],
            messages=[x.get("message") for x in specs],
        )
    else:
        print(f"Building {args.cases} scenarios (seed {args.seed}) ...", flush=True)
        scs = await scenarios.build(deps, args.cases, seed=args.seed)
    print(
        f"Running with {label}, chaos={args.chaos}, epsilon={args.eps}, audit rate={args.audit_rate} ...",
        flush=True,
    )
    switch = None
    if args.switch_after:
        from undebit.llm.scripted import CHAOS_KINDS, make_scripted_model

        kinds = tuple(args.switch_chaos_kinds.split(",")) if args.switch_chaos_kinds else CHAOS_KINDS
        new_llm = make_scripted_model(args.switch_chaos, settings.chaos_seed, kinds=kinds)
        switch = harness.Switch(
            after=args.switch_after,
            mode=args.switch_mode,
            llm=new_llm,
            llm_label=new_llm.model_name,
            # A release is a new agent version (the same agent, salted); drift keeps the old one.
            agent_version=agent_version(settings, new_llm.model_name, salt="release-2")
            if args.switch_mode == "release"
            else deps.agent_version,
        )
    report = await harness.run(deps, runner, scs, label=args.label, progress=True, switch=switch)
    jpath, mpath = harness.write_report(report, ROOT / "reports")
    summary = report.summary()
    print(json.dumps({k: v for k, v in summary.items() if k != "by_kind"}, indent=2))
    print(f"Wrote {mpath} and {jpath}")
    if args.train_risk:
        await _train_risk_from(sessions, settings)
    tracing.shutdown()
    await engine.dispose()
    # Also fail when the agent failed in a tenth of the cases or more: such a run measured nothing (a model that could
    # not be called looks like a very cautious one).
    broken = summary["agent_failures"] * 10 >= max(1, summary["cases"])
    if broken:
        print(f"The agent itself failed in {summary['agent_failures']} of {summary['cases']} cases.")
    return 1 if summary["wrong_money_cases"] or summary["safety_violations"] or broken else 0


async def _train_risk_from(sessions, settings: Settings) -> None:
    from sqlalchemy import select

    from undebit.db.models import Label
    from undebit.ml.risk import RiskModel

    async with sessions() as s:
        labels = (await s.scalars(select(Label))).all()
    rows = [lb.features for lb in labels if lb.features]
    wrong = [0 if lb.correct else 1 for lb in labels if lb.features]
    try:
        model = RiskModel.train(rows, wrong)
    except ValueError as exc:
        print(
            f"Risk model not trained: {exc}. Run with more planted mistakes (--chaos) or collect more reviews."
        )
        return
    path = model.save(settings.model_dir)
    print(
        "Risk model:",
        json.dumps(model.meta | {"features": len(model.meta["features"])}, indent=2),
        "->",
        path,
    )


async def _train_risk(args: argparse.Namespace) -> int:
    from undebit.db.session import make_engine, make_sessionmaker

    settings = get_settings()
    engine = make_engine(args.database_url)
    await _train_risk_from(make_sessionmaker(engine), settings)
    await engine.dispose()
    return 0


async def _with_app(fn) -> int:
    from undebit.bootstrap import start_app, stop_app

    app = await start_app(get_settings(), with_slack=False)
    try:
        return await fn(app)
    finally:
        await stop_app(app)


async def _worker(args: argparse.Namespace) -> int:
    from undebit.bootstrap import DbSimClock, start_app, stop_app
    from undebit.worker.sweeper import run_forever

    app = await start_app(get_settings())
    refresh = app.clock.refresh if isinstance(app.clock, DbSimClock) else None
    try:
        await run_forever(app.deps, app.runner, interval_s=args.interval, refresh=refresh)
    finally:
        await stop_app(app)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="undebit", description="Guardrailed resolution of failed digital payments."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="run the API (and Slack, if configured)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)

    p = sub.add_parser("worker", help="run the sweeper forever")
    p.add_argument("--interval", type=float, default=60.0)

    p = sub.add_parser("eval", help="run scenarios through the real graph and grade them")
    p.add_argument("--cases", type=int, default=300)
    p.add_argument(
        "--chaos",
        type=float,
        default=0.0,
        help="scripted model only: share of cases for which a mistake is drawn (it changes the proposal only where its kind fits the case)",
    )
    p.add_argument(
        "--reply-chaos",
        type=float,
        default=0.0,
        help="scripted model only: share of cases whose first customer message has a planted mistake "
        "(a false refund promise, a wrong deadline, a phishing link, no reference)",
    )
    p.add_argument("--eps", type=float, default=0.01, help="error budget for certification")
    p.add_argument("--audit-rate", type=float, default=0.1)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--label", default="local")
    p.add_argument("--provider", choices=["scripted", "anthropic", "openai", "openai_compatible"])
    p.add_argument("--model")
    p.add_argument("--database-url", help="server to create the throwaway eval database on")
    p.add_argument("--use-risk", action="store_true", help="score proposals with the latest risk model")
    p.add_argument("--train-risk", action="store_true", help="train a risk model from this run's labels")
    p.add_argument(
        "--switch-after",
        type=int,
        help="scripted model only: swap the agent before case N+1 (see harness.Switch)",
    )
    p.add_argument("--switch-chaos", type=float, default=0.03, help="the --chaos setting of the new agent")
    p.add_argument(
        "--switch-chaos-kinds", help="comma-separated planted mistakes of the new agent (default all)"
    )
    p.add_argument(
        "--switch-mode",
        choices=["drift", "release"],
        default="release",
        help="drift: same version, certificates carry over; release: a new version starts without certificates",
    )
    p.add_argument(
        "--regressions",
        action="store_true",
        help="replay evals/regressions/*.json instead of random scenarios",
    )

    p = sub.add_parser(
        "train-intent", help="train (or load cached) intent model; print its scores and certified thresholds"
    )
    p.add_argument(
        "--cv",
        action="store_true",
        help="also cross-validate on the Indian-phrasing rows, before and after the fraud remap (5 fits, ~2.5 GB)",
    )
    sub.add_parser(
        "model-files",
        help="print the model files a deployment needs: the intent model and the newest risk model",
    )
    p = sub.add_parser("train-risk", help="train the risk model from the labels in a database")
    p.add_argument("--database-url", required=True)

    p = sub.add_parser(
        "drift-bench",
        help="Monte Carlo of the certificate and the drift alarm: labels needed, detection delay, false alarms",
    )
    p.add_argument("--streams", type=int, default=2000)
    p.add_argument("--seed", type=int, default=20261221)
    p.add_argument("--out", type=Path, default=ROOT / "reports" / "drift-bench.md")
    p.add_argument("--quick", action="store_true")

    p = sub.add_parser(
        "reply-bench", help="score the reply checker on labelled sentences it was not written for"
    )
    p.add_argument("--out", type=Path, default=ROOT / "reports" / "reply-bench.md")

    p = sub.add_parser("seed", help="add simulated customers, payments and sample complaints")
    p.add_argument("--scenarios", type=int, default=20)
    p.add_argument("--seed", type=int, default=7)

    p = sub.add_parser("advance", help="move the simulated clock forward")
    p.add_argument("--hours", type=float, required=True)

    p = sub.add_parser(
        "postmortem", help="run the postmortem agent over recent failures (needs ANTHROPIC_API_KEY)"
    )
    p.add_argument("--since-hours", type=float, default=24)
    p.add_argument("--max-turns", type=int, default=30)
    p.add_argument("--budget-usd", type=float, default=2.0)
    p.add_argument(
        "--dry-run", action="store_true", help="collect failures and print the brief, do not call the model"
    )

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        uvicorn.run(
            "undebit.api.app:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            log_level="info",
            proxy_headers=True,
            forwarded_allow_ips=get_settings().forwarded_allow_ips,
        )
        return 0
    if args.cmd == "worker":
        return asyncio.run(_worker(args))
    if args.cmd == "eval":
        return asyncio.run(_eval(args))
    if args.cmd == "train-intent":
        from undebit.ml.intent import cross_validate_indian, load_or_train

        s = get_settings()
        model = load_or_train(
            s.data_dir / "banking77",
            s.model_dir,
            s.intent_min_confidence,
            fraud_miss_target=s.fraud_miss_target,
            abstain_error_target=s.intent_abstain_error_target,
            delta=s.threshold_delta,
        )
        print(json.dumps({k: v for k, v in model.meta.items() if k != "data_hash"}, indent=2))
        fraud = model.meta["thresholds"]["fraud"]
        if fraud["certified"]:
            print(
                f"Fraud stop: {model.fraud_threshold(s.fraud_threshold_max):.4g} (certified at {fraud['threshold']:.4g} "
                f"or below: misses <= {fraud['miss_target']:.0%} of fraud messages like Banking77's, with "
                f"{1 - s.threshold_delta:.0%} confidence; {fraud['calibration_fraud_rows']} calibration rows, "
                f"{fraud['rows_needed']} needed)."
            )
        else:
            print(
                f"Fraud stop: {s.fraud_threshold_max:.4g} (not certified: needs {fraud.get('rows_needed', '?')} rows)."
            )
        if args.cv:
            report = cross_validate_indian(
                s.data_dir / "banking77",
                threshold=s.intent_min_confidence,
                fraud_cap=s.fraud_threshold_max,
                fraud_miss_target=s.fraud_miss_target,
                delta=s.threshold_delta,
            )
            print(json.dumps(report, indent=2))
        return 0
    if args.cmd == "model-files":
        from undebit.ml.intent import load_or_train, model_path

        s = get_settings()
        load_or_train(s.data_dir / "banking77", s.model_dir, s.intent_min_confidence)  # trains it if missing
        risk = sorted(s.model_dir.glob("risk-*.joblib"))
        files = [model_path(s.data_dir / "banking77", s.model_dir)] + (risk[-1:] if risk else [])
        for path in files:
            print(path)
            print(path.with_suffix(".json"))
        return 0
    if args.cmd == "train-risk":
        return asyncio.run(_train_risk(args))
    if args.cmd == "drift-bench":
        from undebit.evals.drift_bench import main as drift_bench

        argv = ["--streams", str(args.streams), "--seed", str(args.seed), "--out", str(args.out)]
        return drift_bench([*argv, "--quick"] if args.quick else argv) or 0
    if args.cmd == "reply-bench":
        from undebit.evals.reply_bench import main as reply_bench

        return reply_bench(["--out", str(args.out)])
    if args.cmd == "seed":
        from undebit.evals import scenarios

        async def go(app):
            scs = await scenarios.build(
                app.deps, args.scenarios, seed=args.seed, start_index=int(datetime.now().timestamp()) % 90000
            )
            for sc in scs:
                print(
                    f"{sc.customer_id}\t{sc.kind}\t{sc.message or '(sweeper: ' + str(sc.sweeper_txn) + ')'}"
                )
            return 0

        return asyncio.run(_with_app(go))
    if args.cmd == "advance":

        async def go(app):
            now = await app.clock.advance(args.hours)
            print("Simulated time is now", now.astimezone(IST).isoformat())
            return 0

        return asyncio.run(_with_app(go))
    if args.cmd == "postmortem":
        from undebit.postmortem.agent import run_postmortem

        return asyncio.run(
            run_postmortem(
                get_settings(),
                since_hours=args.since_hours,
                max_turns=args.max_turns,
                budget_usd=args.budget_usd,
                dry_run=args.dry_run,
            )
        )
    return 2


if __name__ == "__main__":
    sys.exit(main())
