"""Regression tests for what the live check of the public sandbox found. Each test names the failure it pins
down."""

import asyncio
import contextlib
import json

import pytest
from langchain_core.messages import HumanMessage
from sqlalchemy import event, func, select, update

from undebit.agent.graph import approval_payload
from undebit.agent.messages import compose_reply
from undebit.agent.prompts import context_message
from undebit.agent.runner import case_view
from undebit.agent.tools import tool_specs
from undebit.api.app import create_app
from undebit.api.limits import SlidingWindowLimiter
from undebit.autonomy import strata
from undebit.autonomy.gate import StratumState
from undebit.cases import create_case
from undebit.db.models import Approval, Case, CaseEvent, Customer, Proposal, Stratum, Transaction
from undebit.domain import CaseStatus, rupees, to_paise
from undebit.evals import scenarios
from undebit.llm import scripted

from .test_api import settings_for
from .test_e2e import NOW, intent_model, make  # noqa: F401
from .test_sandbox import client


def only(kind: str) -> dict[str, int]:
    w = dict.fromkeys(scenarios.WEIGHTS, 0)
    w[kind] = 1
    return w


def names_the_payment(text: str, txn: dict) -> bool:
    return rupees(to_paise(str(txn["amount_rupees"]))) in text and txn["counterparty"] in text


# ------------------------------------------------------------------------- replies for sweeper-found cases

ASSESSED = {
    "transaction_date": "2026-12-20",
    "deadline": "2026-12-21",
    "days_delayed": 1,
    "refund_due_rupees": 1850.0,
    "compensation_owed_rupees": 100.0,
}


@pytest.mark.parametrize(
    ("status", "actions"),
    [
        ("within_tat", ["WAIT_FOR_AUTO_REVERSAL"]),
        ("breached_open", ["REVERSE_DEBIT", "PAY_COMPENSATION"]),
        ("resolved_on_time", ["CLOSE_NO_ACTION"]),
        ("nothing_owed", ["CLOSE_NO_ACTION"]),
    ],
)
def test_a_reply_without_the_payments_details_still_reads_well(status, actions):
    # Live: "We are sorry. Your payment of your payment on 2026-12-20 should have come back by ..."
    a = {**ASSESSED, "status": status, "recommended_actions": [{"action": x} for x in actions]}
    text = compose_reply(a, None, "UDB-261222-2XULGAWD")
    assert "of your payment" not in text and "this UTR" not in text, text
    assert text.endswith("Your reference number is UDB-261222-2XULGAWD.")


def test_a_reply_with_the_payments_details_names_it():
    a = {**ASSESSED, "status": "breached_open", "recommended_actions": []}
    txn = {"amount_rupees": 1850.0, "counterparty": "Fatima Khan", "utr": "612345678901"}
    assert compose_reply(a, txn, "UDB-1").startswith(
        "We are sorry. Your payment of ₹1,850 to Fatima Khan on 2026-12-20 should have come back by 2026-12-21."
    )


def test_compensation_paid_earlier_is_never_reported_as_rs_0():
    a = {**ASSESSED, "compensation_owed_rupees": 0.0, "recommended_actions": []}
    open_ = compose_reply({**a, "status": "breached_open"}, None, "UDB-1")
    late = compose_reply({**a, "status": "resolved_late"}, None, "UDB-1")
    assert "₹0" not in open_ and "already paid" in open_ and "refunded ₹1,850" in open_
    assert "₹0" not in late and "already paid, so nothing more is owed" in late


@pytest.mark.parametrize(
    ("status", "utr", "says", "never"),
    [
        ("SUCCESS", "612345678901", "was successful (UTR 612345678901)", "not debited"),
        ("SUCCESS", None, "was successful.", "UTR"),
        ("FAILED_NOT_DEBITED", None, "did not go through, and your account was not debited", "successful"),
        ("PENDING", None, "has not taken any money from your account", "successful"),
    ],
)
def test_nothing_owed_says_what_happened_to_the_payment(status, utr, says, never):
    # Review: a payment that never debited the customer was described as "successful (UTR None)".
    txn = {"amount_rupees": 500.0, "counterparty": "Asha Verma", "utr": utr, "status": status}
    text = compose_reply({**ASSESSED, "status": "nothing_owed", "recommended_actions": []}, txn, "UDB-1")
    assert says in text and never not in text and "None" not in text, text


def test_an_unknown_status_promises_nothing():
    text = compose_reply({**ASSESSED, "status": "something_new", "recommended_actions": []}, None, "UDB-1")
    assert text == "A colleague is reviewing your case and will reply soon. Your reference number is UDB-1."


def test_the_scripted_model_looks_up_the_sweepers_payment_first():
    ctx = context_message(
        reference="UDB-1",
        now=NOW,
        channel="sweeper",
        route="failed_transfer",
        confidence=None,
        injection_flagged=False,
        message=None,
        sweeper_txn="txn_00042_2",
    )
    first = scripted.investigator([HumanMessage(content=ctx)], tool_specs())
    assert [(c["name"], c["args"]) for c in first.tool_calls] == [
        ("get_transaction", {"txn_id": "txn_00042_2"})
    ]


@pytest.mark.db
async def test_a_sweeper_case_a_person_approves_tells_the_customer_which_payment(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("sweeper_breached")))[0]
    case = await runner.open(
        customer_id=sc.customer_id, channel="sweeper", message=None, sweeper_txn=sc.sweeper_txn
    )
    pending = await runner.pending_interrupt(case.id)
    shown = await approval_payload(deps, pending["approval_id"])
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    async with db() as s:
        row = await s.get(Case, case.id)
    assert row.status == CaseStatus.RESOLVED.value
    for text in (shown["proposal"]["reply"], row.reply):  # the draft the person read, and what was sent
        assert names_the_payment(text, shown["transaction"]), text
        assert "of your payment" not in text


@pytest.mark.db
async def test_an_approved_reply_is_written_by_code_not_by_the_model(db, intent_model, monkeypatch):
    deps, runner = make(db, intent_model)
    # The model promises an amount in words, which no amount check can read.
    monkeypatch.setattr(
        scripted, "_compose", lambda *a, **k: "Good news: INR fifty thousand reaches you today."
    )
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    pending = await runner.pending_interrupt(case.id)
    assert pending is not None  # nothing is certified yet: a person decides
    await runner.resume(case.id, verdict="approve", by="ops", approval_id=pending["approval_id"])
    async with db() as s:
        row = await s.get(Case, case.id)
        txn = await s.get(Transaction, sc.expected.target_txn)
    assert row.status == CaseStatus.RESOLVED.value
    assert "fifty thousand" not in row.reply
    assert rupees(txn.amount_paise) in row.reply and txn.counterparty in row.reply
    assert rupees(sc.expected.actions["PAY_COMPENSATION"]) in row.reply and row.reference in row.reply
    # Review: the card the person approved showed the model's text while the customer got the code's.
    shown = await approval_payload(deps, pending["approval_id"])
    assert shown["proposal"]["reply"] == row.reply


@pytest.mark.db
async def test_an_autonomous_decision_shows_the_reply_it_sent(db, intent_model, monkeypatch):
    # Live: audit cards showed the model's draft, while the customer got the code-written reply.
    deps, runner = make(db, intent_model, audit_rate=1.0)

    async def certified(_session, key):
        return StratumState(key, 600, 0, certified=True)

    monkeypatch.setattr(strata, "get_state", certified)
    monkeypatch.setattr(
        scripted, "_compose", lambda *a, **k: "Good news: INR fifty thousand reaches you today."
    )
    sc = (await scenarios.build(deps, 1, seed=31, weights=only("upi_p2p_breached")))[0]
    case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
    async with db() as s:
        row = await s.get(Case, case.id)
        audit = await s.scalar(select(Approval).where(Approval.case_id == case.id, Approval.audit.is_(True)))
    assert row.decision == "AUTO" and audit is not None
    shown = (await approval_payload(deps, audit.id))["proposal"]
    assert shown["reply"] == row.reply and shown["reply_source"] == "code"
    proposal = (await case_view(deps, case.id))["proposals"][-1]
    assert proposal["outgoing_reply"] == row.reply
    # The model's own wording stays on the proposal, apart from the reply and flagged, and was never sent.
    assert (
        proposal["customer_message"]
        == shown["model_draft"]
        == "Good news: INR fifty thousand reaches you today."
    )
    assert "amount_in_words" in [f["code"] for f in proposal["draft_findings"]]


@pytest.mark.db
async def test_approving_over_http_answers_with_the_payment_and_a_reply_that_names_it(db, pg_url):
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:
        samples = (await http.post("/v1/sim/seed", json={"scenarios": 30, "seed": 5})).json()["samples"]
        owed = {s["sweeper_txn"] for s in samples if s["sweeper_txn"]}
        assert (await http.post("/v1/sweeper/run")).json()["opened"] >= 1
        queue = (await http.get("/v1/approvals")).json()["approvals"]
        item = next(a for a in queue if a["transaction"] and a["transaction"]["txn_id"] in owed)
        decided = await http.post(
            f"/v1/cases/{item['case_id']}/decision",
            json={"verdict": "approve", "approval_id": item["approval_id"], "by": "ops.meera"},
        )
        assert decided.status_code == 200
        view = decided.json()
        # Live: the answer had no "transaction", so the console's Payment card vanished after Approve.
        assert view["transaction"] == (await http.get(f"/v1/cases/{item['case_id']}")).json()["transaction"]
        assert view["status"] == "RESOLVED" and names_the_payment(view["reply"], view["transaction"])
        assert "of your payment" not in view["reply"]


# ------------------------------------------------------------------------------------------ certificates


@pytest.mark.db
async def test_a_stratum_without_its_certificate_has_no_certification_date(db, pg_url, t0):
    # Live: a stratum with n 525, 1 wrong, certified false still reported certified_at.
    async with db() as s:
        for key, n, certified in (
            ("lost|X|<=2k", 449, True),
            ("revoked|X|<=2k", 449, True),
            ("old|X|<=2k", 10, False),
        ):
            s.add(Stratum(key=key, n=n, k=0, certified=certified, revoked=False, certified_at=t0))
        for i in range(3):
            s.add(
                Case(
                    id=f"case_c{i}",
                    reference=f"UDB-C{i}",
                    channel="chat",
                    status="OPEN",
                    flags=[],
                    created_at=t0,
                    updated_at=t0,
                )
            )
            s.add(Proposal(id=f"prop_c{i}", case_id=f"case_c{i}", source="llm", actions=[], created_at=t0))
        await s.commit()
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:
        before = {r["stratum"]: r for r in (await http.get("/v1/strata")).json()["strata"]}
        assert before["old|X|<=2k"]["certified_at"] is None  # a date left from before this fix is not shown
        labels = [
            ("lost|X|<=2k", False, False, "human_review"),  # one wrong in 450: the certificate is lost
            ("revoked|X|<=2k", False, True, "audit"),  # an audited wrong payout: revoked at once
            ("old|X|<=2k", True, False, "human_review"),
        ]
        changes = []
        async with db() as s:
            for i, (key, correct, moved, source) in enumerate(labels):
                changes.append(
                    await strata.record_label(
                        s,
                        key=key,
                        correct=correct,
                        money_moved=moved,
                        source=source,
                        case_id=f"case_c{i}",
                        proposal_id=f"prop_c{i}",
                        at=t0,
                        eps=0.01,
                        alpha=0.05,
                    )
                )
            await s.commit()
        assert changes[0].get("lost_certificate") and changes[1].get("revoked")
        async with db() as s:
            rows = (await s.scalars(select(Stratum))).all()
        assert all(r.certified_at is None and not r.certified for r in rows)


# ------------------------------------------------------------------------------------ the API's own rails


@pytest.mark.db
async def test_invalid_input_is_a_422_that_does_not_echo_it(db, pg_url):
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:
        # Live: a lone UTF-16 surrogate in any body string gave 500 (the 422 echoed it and could not be encoded).
        raw = b'{"customer_id": "cus_zz_probe", "message": "UPI payment failed \\ud800 money debited"}'
        r = await http.post("/v1/cases", content=raw, headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and r.json()["detail"][0]["type"] == "string_unicode"
        long = "money debited " * 300  # 4,200 characters (live, a message over the limit came back in full)
        r = await http.post("/v1/cases", json={"customer_id": "c1", "message": long})
        assert r.status_code == 422 and long not in r.text
        assert all("input" not in e for e in r.json()["detail"])


@pytest.mark.db
async def test_request_bodies_over_64_kb_are_refused_before_they_are_read(db, pg_url):
    api = create_app(
        settings_for(pg_url, sandbox=True, sandbox_actions_per_hour=1),
        checkpointer="memory",
        with_slack=False,
    )

    async def chunks():
        for _ in range(70):
            yield b"x" * 1024

    async with api.router.lifespan_context(api), client(api, "203.0.113.30") as http:
        big = {"customer_id": "c1", "message": "x" * 70_000}
        assert (await http.post("/v1/cases", json=big)).status_code == 413
        streamed = await http.post(
            "/v1/cases", content=chunks(), headers={"Content-Type": "application/json"}
        )
        assert streamed.status_code == 413  # no Content-Length: counted as it arrives
        # Refused at the door, so the visitor's one action this hour is still there.
        assert (await http.post("/v1/sim/advance", json={"hours": 1})).status_code == 200


@pytest.mark.db
async def test_list_offsets_are_bounded(db, pg_url):
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:
        for path in ("/v1/cases", "/v1/approvals"):
            assert (await http.get(path, params={"offset": 1_000_000})).status_code == 200
            # Live: 2^63 gave a 500 (PostgreSQL bigint overflow) on an endpoint anyone may call.
            for offset in ("1000001", "9223372036854775808"):
                assert (await http.get(path, params={"offset": offset})).status_code == 422


@pytest.mark.db
async def test_complaints_need_visible_text_and_lose_direction_overrides(db, pg_url):
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:

        async def status(message: str, customer_id: str = "nobody") -> int:
            body = {"customer_id": customer_id, "message": message}
            return (await http.post("/v1/cases", json=body)).status_code

        refused = [
            "   ",
            "\u200b\u200b\u200b",
            "a\u200b\u200bb",
            "\u00a0\u3000\u2028 \t\n",
            "\u202e\u2066ab\u2069",
        ]
        for message in refused:
            assert await status(message) == 422, repr(message)
        for message in ("abc", "पैसे कटे", "UPI failed \u200d but debited", "debited \u202egnorw yrev"):
            assert await status(message) == 404, repr(message)  # valid: on to the (unknown) customer
        # Text-direction controls (phones and right-to-left editors add them) are removed, not refused, so the
        # shared console shows the words as typed.
        cid = (await http.post("/v1/sim/seed", json={"scenarios": 1, "seed": 9})).json()["samples"][0][
            "customer_id"
        ]
        made = await http.post(
            "/v1/cases", json={"customer_id": cid, "message": "\u2066money debited\u2069 \u202eok"}
        )
        assert made.status_code == 202
        async with db() as s:
            stored = await s.get(Case, made.json()["id"])
        assert stored.message == "money debited ok"


@pytest.mark.db
async def test_the_approval_queue_is_one_query_with_the_same_shape_and_pages(db, pg_url):
    api = create_app(
        settings_for(pg_url, customer_rate_limit_per_hour=100), checkpointer="memory", with_slack=False
    )
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:
        samples = (await http.post("/v1/sim/seed", json={"scenarios": 30, "seed": 5})).json()["samples"]
        for x in [s for s in samples if s["message"]][:6]:
            body = {"customer_id": x["customer_id"], "message": x["message"]}
            await http.post("/v1/cases?wait=true", json=body)
        await http.post("/v1/sweeper/run")  # cases with no message, whose payment comes from the case

        core = api.state.core
        statements: list[str] = []

        def count(_conn, _cursor, statement, *_args) -> None:
            statements.append(statement)

        event.listen(core.engine.sync_engine, "before_cursor_execute", count)
        try:
            page = (await http.get("/v1/approvals")).json()["approvals"]
        finally:
            event.remove(core.engine.sync_engine, "before_cursor_execute", count)
        assert len(page) >= 5
        # Live: four queries per row (about 800 for 200 rows). Now: the clock refresh and one query.
        assert len(statements) <= 2, statements
        expected = [
            await approval_payload(core.deps, a["approval_id"])
            | {"status": a["status"], "requested_at": a["requested_at"]}
            for a in page
        ]
        assert page == json.loads(json.dumps(expected))

        two = (await http.get("/v1/approvals", params={"limit": 2})).json()["approvals"]
        next_two = (await http.get("/v1/approvals", params={"limit": 2, "offset": 2})).json()["approvals"]
        assert [a["approval_id"] for a in two + next_two] == [a["approval_id"] for a in page[:4]]
        audits = (await http.get("/v1/approvals", params={"audit": "true"})).json()["approvals"]
        assert audits == []  # nothing ran on its own, so nothing was audited
        for bad in ({"limit": 0}, {"limit": 501}, {"offset": -1}):
            assert (await http.get("/v1/approvals", params=bad)).status_code == 422


# ------------------------------------------------------------------------------------- the public sandbox


@pytest.mark.db
async def test_the_sandbox_masks_personal_data_in_the_complaints_it_shows(db, pg_url):
    # Live: anyone could read what visitors typed, real phone numbers and UPI IDs included.
    message = "Paid Rs 2400 to ravi.k@okicici yesterday, money gone. Call me on 9876543210 please."
    for sandbox in (True, False):
        api = create_app(settings_for(pg_url, sandbox=sandbox), checkpointer="memory", with_slack=False)
        async with api.router.lifespan_context(api), client(api, "203.0.113.20") as http:
            samples = (await http.post("/v1/sim/seed", json={"scenarios": 1, "seed": 4})).json()["samples"]
            body = {"customer_id": samples[0]["customer_id"], "message": message}
            case_id = (await http.post("/v1/cases", json=body)).json()["id"]
            listed = next(
                c["message"] for c in (await http.get("/v1/cases")).json()["cases"] if c["id"] == case_id
            )
            shown = (await http.get(f"/v1/cases/{case_id}")).json()["message"]
        if sandbox:
            for text in (listed, shown):
                assert "9876543210" not in text and "ravi.k@okicici" not in text, text
                assert "[PHONE]" in text and "[UPI-ID]" in text
        else:
            assert shown == message and listed == message  # operators see what the customer wrote


async def test_the_sandbox_serves_no_interactive_docs():
    for sandbox, code in ((True, 404), (False, 200)):
        settings = settings_for("postgresql://localhost/unused", sandbox=sandbox)  # no database needed
        api = create_app(settings, checkpointer="memory", with_slack=False)
        async with client(api, "127.0.0.1") as http:
            assert (await http.get("/docs")).status_code == code
            assert (await http.get("/redoc")).status_code == code
            assert (await http.get("/openapi.json")).status_code == 200


@pytest.mark.db
async def test_sandbox_visitors_get_fair_shares_of_the_shared_demo(db, pg_url):
    api = create_app(
        settings_for(pg_url, sandbox=True, sandbox_customers_per_hour=10, customer_rate_limit_per_hour=2),
        checkpointer="memory",
        with_slack=False,
    )
    async with (
        api.router.lifespan_context(api),
        client(api, "203.0.113.7") as a,
        client(api, "198.51.100.9") as b,
    ):
        # One call moves the shared clock at most 72 hours (live: 720, so 10 years an hour).
        assert (await a.post("/v1/sim/advance", json={"hours": 73})).status_code == 422
        assert (await a.post("/v1/sim/advance", json={"hours": 72})).status_code == 200
        # Each visitor adds at most 10 customers an hour; another visitor has a share of their own.
        seeded = await a.post("/v1/sim/seed", json={"scenarios": 6, "seed": 3})
        assert seeded.status_code == 200
        assert (await a.post("/v1/sim/seed", json={"scenarios": 6, "seed": 4})).status_code == 429
        assert (await b.post("/v1/sim/seed", json={"scenarios": 6, "seed": 5})).status_code == 200
        # The complaint limit for a customer is counted per visitor: one visitor cannot block a customer.
        body = {"customer_id": seeded.json()["samples"][0]["customer_id"], "message": "money debited, failed"}
        assert [(await a.post("/v1/cases", json=body)).status_code for _ in range(3)] == [202, 202, 429]
        assert (await b.post("/v1/cases", json=body)).status_code == 202


@pytest.mark.db
async def test_sandbox_visitors_share_the_clock_the_sweeper_and_live_streams_fairly(db, pg_url):
    # Review: 120 actions x 72 h still moved the shared clock about a year in an hour, and 120 sweeps an hour
    # (seconds of CPU each) were more than the small machine's baseline.
    api = create_app(
        settings_for(
            pg_url,
            sandbox=True,
            sandbox_clock_hours_per_hour=100,
            sandbox_sweeps_per_hour=2,
            sandbox_streams_per_visitor=1,
        ),
        checkpointer="memory",
        with_slack=False,
    )
    async with (
        api.router.lifespan_context(api),
        client(api, "203.0.113.7") as a,
        client(api, "198.51.100.9") as b,
    ):
        assert (await a.post("/v1/sim/advance", json={"hours": 72})).status_code == 200
        assert (await a.post("/v1/sim/advance", json={"hours": 29})).status_code == 429  # 72 + 29 > 100
        assert (await a.post("/v1/sim/advance", json={"hours": 28})).status_code == 200  # 72 + 28 = 100
        assert (await b.post("/v1/sim/advance", json={"hours": 72})).status_code == 200  # a share of its own
        assert [(await a.post("/v1/sweeper/run")).status_code for _ in range(3)] == [200, 200, 429]
        assert (await b.post("/v1/sweeper/run")).status_code == 200

        # One live stream per visitor here: while one runs from this address, another is refused. (The test
        # client cannot hold a never-ending stream open, so the running one is set up directly.)
        api.state.open_streams["203.0.113.7"] = 1
        assert (await a.get("/v1/stream", timeout=5)).status_code == 429


@pytest.mark.db
async def test_two_seeds_at_once_both_succeed_with_their_own_customers(db, pg_url):
    api = create_app(settings_for(pg_url), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:
        first, second = await asyncio.gather(
            http.post("/v1/sim/seed", json={"scenarios": 15, "seed": 1}),
            http.post("/v1/sim/seed", json={"scenarios": 15, "seed": 2}),
        )
        assert first.status_code == second.status_code == 200
        ids = {s["customer_id"] for r in (first, second) for s in r.json()["samples"]}
        assert len(ids) == 30
        # A customer added another way under the next number: 409 "try again", not a 500.
        async with db() as s:
            s.add(Customer(id="cus_00031", name="Asha Verma", created_at=NOW))
            await s.commit()
        assert (await http.post("/v1/sim/seed", json={"scenarios": 2})).status_code == 409


@pytest.mark.db
async def test_a_sandbox_restart_finishes_cut_off_runs_without_moving_the_clock(db, pg_url):
    # Live: after a restart such cases waited until a visitor moved the simulated clock 30 minutes.
    settings = settings_for(pg_url, sandbox=True)
    api = create_app(settings, checkpointer="postgres", with_slack=False)
    async with api.router.lifespan_context(api):
        core = api.state.core
        scs = await scenarios.build(core.deps, 3, seed=31, weights=only("upi_p2p_breached"))
        # 1. A person approved, and the process stopped before the decision was applied.
        decided = await core.runner.open(
            customer_id=scs[0].customer_id, channel="chat", message=scs[0].message
        )
        pending = await core.runner.pending_interrupt(decided.id)
        async with db() as s:
            await s.execute(
                update(Approval)
                .where(Approval.id == pending["approval_id"])
                .values(
                    status="CLAIMED", verdict="approve", decided_by="ops.meera", decided_at=core.deps.now()
                )
            )
            await s.commit()
        # 2. A complaint was stored, and the process stopped before its run began.
        async with db() as s:
            stored = await create_case(
                s, customer_id=scs[1].customer_id, channel="chat", message=scs[1].message, at=core.deps.now()
            )
            await s.commit()
        # 3. A run was cut off half way, while it posted its approval request.
        started = asyncio.Event()

        async def slow_post(_payload):
            started.set()
            await asyncio.sleep(30)

        core.deps.notify_approval = slow_post
        task = asyncio.create_task(
            core.runner.open(customer_id=scs[2].customer_id, channel="chat", message=scs[2].message)
        )
        await asyncio.wait_for(started.wait(), 10)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        core.deps.notify_approval = None
        async with db() as s:
            midway = await s.scalar(select(Case).where(Case.customer_id == scs[2].customer_id))
        assert midway.run_started_at is not None and await core.runner.pending_interrupt(midway.id) is None
        clock = core.deps.now()

    restarted = create_app(settings, checkpointer="postgres", with_slack=False)
    async with restarted.router.lifespan_context(restarted):
        runner = restarted.state.core.runner
        for _ in range(200):
            async with db() as s:
                status = {c.id: c.status for c in (await s.scalars(select(Case))).all()}
                marked = await s.scalar(
                    select(func.count()).select_from(Case).where(Case.run_started_at.is_not(None))
                )
                claimed = await s.scalar(
                    select(func.count()).select_from(Approval).where(Approval.status == "CLAIMED")
                )
            if (
                status[decided.id] == "RESOLVED"
                and status[stored.id] == "AWAITING_APPROVAL"
                and not marked
                and not claimed
            ):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail(
                f"cut-off runs were not finished at startup: {status}, marked={marked}, claimed={claimed}"
            )
        assert await runner.pending_interrupt(midway.id) is not None  # it went on to ask a person
        assert restarted.state.core.deps.now() == clock  # nobody moved the simulated clock


@pytest.mark.db
async def test_a_case_cut_off_by_three_restarts_goes_to_a_person_instead(db, pg_url):
    # Review: a run that kills the process would be re-driven at every start, a crash loop. After three
    # restarts the case goes to a person; a case cut off fewer times is still finished.
    settings = settings_for(pg_url, sandbox=True)
    api = create_app(settings, checkpointer="postgres", with_slack=False)
    async with api.router.lifespan_context(api):
        core = api.state.core
        scs = await scenarios.build(core.deps, 2, seed=31, weights=only("upi_p2p_breached"))
        async with db() as s:
            stuck = await create_case(
                s, customer_id=scs[0].customer_id, channel="chat", message=scs[0].message, at=core.deps.now()
            )
            fresh = await create_case(
                s, customer_id=scs[1].customer_id, channel="chat", message=scs[1].message, at=core.deps.now()
            )
            for n in range(3):
                s.add(
                    CaseEvent(
                        case_id=stuck.id,
                        at=core.deps.now(),
                        kind="startup_recovery",
                        actor="system",
                        text=f"restart {n + 1}",
                    )
                )
            await s.commit()

    restarted = create_app(settings, checkpointer="postgres", with_slack=False)
    async with restarted.router.lifespan_context(restarted):
        for _ in range(200):
            async with db() as s:
                a, b = await s.get(Case, stuck.id), await s.get(Case, fresh.id)
            if a.status == CaseStatus.ESCALATED.value and b.status == CaseStatus.AWAITING_APPROVAL.value:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail(f"stuck={a.status} fresh={b.status}")
        async with db() as s:
            tries = await s.scalar(
                select(func.count())
                .select_from(CaseEvent)
                .where(CaseEvent.case_id == stuck.id, CaseEvent.kind == "startup_recovery")
            )
        assert a.run_started_at is None and "a colleague will reply soon" in a.reply
        assert tries == 3  # not re-driven a fourth time


# -------------------------------------------------------------------------------------- hourly budgets


class FakeRedis:
    """Just what the limiter uses: a pipeline of INCRBY, EXPIRE and GET, then DECRBY."""

    def __init__(self) -> None:
        self.data: dict[str, int] = {}

    def pipeline(self, transaction: bool = True):
        return FakePipeline(self)

    async def decrby(self, key: str, amount: int) -> int:
        self.data[key] -= amount
        return self.data[key]


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis, self.ops = redis, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    def incrby(self, key: str, amount: int):
        self.ops.append(("incrby", key, amount))
        return self

    def expire(self, key: str, seconds: int):
        self.ops.append(("expire", key, seconds))
        return self

    def get(self, key: str):
        self.ops.append(("get", key, None))
        return self

    async def execute(self) -> list:
        out: list = []
        for op, key, amount in self.ops:
            if op == "incrby":
                self.redis.data[key] = self.redis.data.get(key, 0) + amount
                out.append(self.redis.data[key])
            elif op == "expire":
                out.append(True)
            else:
                value = self.redis.data.get(key)
                out.append(None if value is None else str(value))
        return out


@pytest.mark.parametrize("redis", [None, FakeRedis()], ids=["in-memory", "redis"])
async def test_a_budget_is_a_rolling_hour_not_a_clock_hour(redis):
    hour = 10 * 3600
    now = [hour + 3599.0]  # the last second of a clock hour
    limiter = SlidingWindowLimiter(clock=lambda: now[0])

    async def takes(n: int) -> list[bool]:
        return [await limiter.take(redis, "visitor", 10) for _ in range(n)]

    assert await takes(11) == [True] * 10 + [False]
    now[0] = (
        hour + 3601.0
    )  # a new clock hour: fixed hours handed out a second budget here (live: 240 in 2 min)
    assert await takes(1) == [False]
    now[0] = hour + 3600 + 1800.0  # half of the earlier hour is still inside the last 60 minutes: 5 of its 10
    assert await takes(6) == [True] * 5 + [False]
    # Refused requests are not counted: 100 more now do not shrink the next hour's budget.
    assert await takes(100) == [False] * 100
    now[0] = hour + 2 * 3600 + 0.95 * 3600  # 5% of this hour's 5 still count
    assert await takes(10) == [True] * 9 + [False]


@pytest.mark.parametrize("redis", [None, FakeRedis()], ids=["in-memory", "redis"])
async def test_a_budget_can_count_several_at_once(redis):
    limiter = SlidingWindowLimiter(clock=lambda: 1000.0)
    assert [await limiter.take(redis, "seeded", 300, cost=50) for _ in range(7)] == [True] * 6 + [False]
    assert await limiter.take(redis, "other-visitor", 300, cost=50)
