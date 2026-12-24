"""A process can die at any moment. These tests kill a run right before each of its writes in turn (a commit in the
database, or a write to LangGraph's checkpoint store), start again the way a restarted server does, and compare the
case with one that was never cut off: same status, same payments, same requests, same counters, and one reply."""

import re

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import event, select, text

from undebit import ledger
from undebit.agent.graph import build_graph
from undebit.agent.runner import CaseRunner
from undebit.db.models import (
    Approval,
    Base,
    Case,
    Execution,
    LedgerEntry,
    Notification,
    Proposal,
    Stratum,
    Transaction,
)
from undebit.evals import scenarios
from undebit.worker.sweeper import cut_off_cases, recover_cases

from .test_e2e import intent_model, make  # noqa: F401
from .test_upgrade_review import certify_on_sight, only

pytestmark = pytest.mark.db
WRITE = re.compile(r"\s*(INSERT INTO|UPDATE|DELETE FROM)\s", re.I)
SETTLED = ("RESOLVED", "WAITING_ON_RAIL", "ESCALATED")


class Killed(ConnectionError):
    """The process is gone: nothing it does after this reaches the database or the checkpoint store."""


class Kill:
    """Counts durable writes and stops the process right before number `at`."""

    def __init__(self) -> None:
        self.paused = False
        self.arm(None)

    def arm(self, at: int | None) -> None:
        self.at, self.count, self.dead, self.before = at, 0, False, None

    def write(self, name: str) -> None:
        self.count += 1
        if not self.dead and self.count == self.at:
            self.dead, self.before = True, name
        if self.dead:
            raise Killed(name)


@pytest.fixture
async def kill(engine):
    """Every commit that wrote something counts as a write. The checkpoint store counts its own (Store)."""
    kill, sync = Kill(), engine.sync_engine

    def statement(conn, _cursor, sql, _params, _context, _many):
        if kill.dead:
            raise Killed("statement")
        if WRITE.match(sql) and not kill.paused:
            conn.info["wrote"] = True

    def commit(conn):
        if conn.info.pop("wrote", False):
            try:
                kill.write("commit")
            except Killed:
                conn.connection.rollback()  # the server drops a transaction whose client is gone
                raise

    def rollback(conn):
        conn.info.pop("wrote", None)

    hooks = {"before_cursor_execute": statement, "commit": commit, "rollback": rollback}
    for name, hook in hooks.items():
        event.listen(sync, name, hook)
    yield kill
    kill.arm(None)
    for name, hook in hooks.items():
        event.remove(sync, name, hook)


class Store(InMemorySaver):
    """The checkpoint store. Like the PostgreSQL one it writes a step's output first and the next checkpoint after."""

    def __init__(self, kill: Kill) -> None:
        super().__init__()
        self.kill = kill

    async def aput(self, config, checkpoint, metadata, new_versions):
        self.kill.write(f"checkpoint after step {metadata.get('step')}")
        return await super().aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        self.kill.write(f"output of {', '.join(sorted({w[0] for w in writes}))}")
        return await super().aput_writes(config, writes, task_id, task_path)


async def outcome(db, case_id: str) -> dict:
    """Everything about a case that a customer, a person or a counter can see."""
    async with db() as s:
        case = await s.get(Case, case_id)
        requests = (await s.execute(select(Approval.status, Approval.audit).order_by(Approval.seq))).all()
        done = (
            await s.execute(select(Execution.action, Execution.amount_paise).order_by(Execution.id))
        ).all()
        paid = (
            await s.scalars(
                select(LedgerEntry.credit_paise)
                .where(LedgerEntry.account_id.startswith("cust:"), LedgerEntry.credit_paise > 0)
                .order_by(LedgerEntry.credit_paise)
            )
        ).all()
        strata = (await s.execute(select(Stratum.key, Stratum.n, Stratum.k).order_by(Stratum.key))).all()
        replies = (await s.scalars(select(Notification.body).where(Notification.case_id == case_id))).all()
        proposals = (await s.scalars(select(Proposal.source).where(Proposal.case_id == case_id))).all()
        cases = len((await s.scalars(select(Case.id))).all())
    without = re.compile(re.escape(case.reference))
    return {
        "status": case.status,
        "marked": case.run_started_at is not None,
        "requests": [tuple(r) for r in requests],
        "done": [tuple(r) for r in done],
        "paid": list(paid),
        "strata": [tuple(r) for r in strata],
        "replies": [without.sub("REF", r) for r in replies],
        "proposals": list(proposals),
        "cases": cases,
    }


async def one_case(
    db, model, kill: Kill, kind: str, at: int | None, *, verdict: str | None, money_returns=False, **settings
) -> tuple:
    """One case from complaint to end, killed before write number `at`. Returns what was about to be written, how many
    writes there were, and how the case ended. With `money_returns` the network reverses the debit while the first
    request waits, so the approved payment is stopped and a person is asked again."""
    async with db() as s:
        for table in reversed(Base.metadata.sorted_tables):
            await s.execute(text(f'TRUNCATE "{table.name}" RESTART IDENTITY CASCADE'))
        await s.commit()
    deps, _ = make(db, model, **settings)
    deps.agent_version = "v1"
    store = Store(kill)
    runner = CaseRunner(deps, build_graph(deps, store))
    sc = (await scenarios.build(deps, 1, seed=31, weights=only(kind)))[0]

    async def answers(runner) -> None:
        """A person answers what the queue shows, until it is empty."""
        while verdict:
            async with db() as s:
                request = await s.scalar(
                    select(Approval).where(Approval.status == "PENDING", Approval.audit.is_(False))
                )
                if request is None:
                    return
                if money_returns:  # the first time; after that the ledger knows this event already
                    kill.paused = True  # written by the network, not by the process under test
                    txn = await s.get(Transaction, sc.expected.target_txn)
                    await ledger.apply_rail_reversal(s, txn, txn.amount_paise, "late", deps.now())
                    await s.commit()
                    kill.paused = False
            await runner.resume(request.case_id, verdict=verdict, by="ops", approval_id=request.id)

    kill.arm(at)
    try:
        await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
        await answers(runner)
    except Killed:
        pass
    before, count = kill.before, kill.count
    kill.arm(None)
    async with (
        db() as s
    ):  # whatever happens later: a case is settled if and only if its customer has been told
        for status, reply in (await s.execute(select(Case.status, Case.reply))).all():
            assert (status in SETTLED) == (reply is not None), (at, before, status, reply)
    if before is not None:
        runner = CaseRunner(deps, build_graph(deps, store))  # the server starts again
        await recover_cases(runner, await cut_off_cases(deps))
        await answers(runner)
    async with db() as s:
        case_id = await s.scalar(select(Case.id))
    return before, count, await outcome(db, case_id) if case_id else None


@pytest.mark.parametrize(
    "kind, verdict, how",
    [
        ("upi_p2p_breached", "approve", {}),
        ("upi_p2p_breached", "reject", {}),
        ("upi_p2p_within_tat", "take_over", {}),
        ("upi_p2p_breached", "approve", {"money_returns": True}),
        ("upi_p2p_breached", None, {"audit_rate": 1.0}),  # decided by the agent alone, and audited
        ("fraud_claim", None, {}),  # handed over without the agent
    ],
    ids=["approved", "rejected", "taken over", "asked again", "autonomous", "fraud"],
)
async def test_a_run_cut_off_before_any_write_ends_like_one_that_was_not(
    db, kill, monkeypatch, intent_model, kind, verdict, how
):
    if "audit_rate" in how:
        certify_on_sight(monkeypatch, make(db, None)[0])
    _, writes, expected = await one_case(db, intent_model, kill, kind, None, verdict=verdict, **how)
    assert expected["cases"] == 1 and len(expected["replies"]) == 1 and not expected["marked"]
    assert len(expected["requests"]) == (0 if kind == "fraud_claim" else 2 if "money_returns" in how else 1)
    wrong = []
    for at in range(1, writes + 1):
        before, _, got = await one_case(db, intent_model, kill, kind, at, verdict=verdict, **how)
        assert before is not None
        if got is None:
            assert at == 1  # the case itself was never stored: the customer got an error and asks again
        elif got != expected:
            wrong.append((at, before, {k: (got[k], expected[k]) for k in expected if got[k] != expected[k]}))
    assert not wrong, "\n".join(f"killed before write {at} ({before}): {diff}" for at, before, diff in wrong)
