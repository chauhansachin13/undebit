"""API: the whole customer -> agent -> approver loop over HTTP, plus the safety rails of the API itself."""

import httpx
import pytest

from undebit.api.app import create_app
from undebit.config import Settings

pytestmark = pytest.mark.db


def settings_for(pg_url: str, **kw) -> Settings:
    return Settings(
        database_url=pg_url.replace("postgresql://", "postgresql+psycopg://", 1),
        redis_url=None,
        llm_provider="scripted",
        require_risk_model=False,
        sim_clock=True,
        **kw,
    )


async def client_for(api):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test")


async def test_full_loop_over_http(db, pg_url):
    api = create_app(
        settings_for(pg_url, customer_rate_limit_per_hour=50), checkpointer="memory", with_slack=False
    )
    async with api.router.lifespan_context(api), await client_for(api) as http:
        health = (await http.get("/health")).json()
        assert health["ok"] and health["llm"].startswith("scripted")

        samples = (await http.post("/v1/sim/seed", json={"scenarios": 30, "seed": 5})).json()["samples"]
        complaint = next(x for x in samples if x["kind"] == "upi_p2p_breached")
        r = await http.post(
            "/v1/cases?wait=true",
            json={"customer_id": complaint["customer_id"], "message": complaint["message"]},
            headers={"Idempotency-Key": "k-1"},
        )
        assert r.status_code == 202
        case = r.json()
        assert case["status"] == "AWAITING_APPROVAL", case["events"]

        again = await http.post(
            "/v1/cases?wait=true",
            json={"customer_id": complaint["customer_id"], "message": complaint["message"]},
            headers={"Idempotency-Key": "k-1"},
        )
        assert again.json()["id"] == case["id"]  # same key, same case

        pending = (await http.get("/v1/approvals")).json()["approvals"]
        mine = [p for p in pending if p["case_id"] == case["id"]]
        assert mine
        approval_id = mine[0]["approval_id"]

        unnamed = await http.post(
            f"/v1/cases/{case['id']}/decision", json={"verdict": "approve", "by": "ops.meera"}
        )
        assert unnamed.status_code == 422  # a decision must name the request the person looked at

        decided = await http.post(
            f"/v1/cases/{case['id']}/decision",
            json={"verdict": "approve", "approval_id": approval_id, "by": "ops.meera"},
        )
        assert decided.status_code == 200 and decided.json()["status"] == "RESOLVED"
        twice = await http.post(
            f"/v1/cases/{case['id']}/decision",
            json={"verdict": "approve", "approval_id": approval_id, "by": "ops.karan"},
        )
        assert twice.status_code == 409  # the first decision wins

        tracked = (await http.get(f"/v1/track/{case['reference']}")).json()
        assert tracked["status"] == "RESOLVED" and case["reference"] in tracked["reply"]
        assert "events" not in tracked  # customers see no internals

        metrics = (await http.get("/v1/metrics")).json()
        assert metrics["decisions"]["HUMAN"] >= 1 and metrics["refunded"] != "₹0"
        strata = (await http.get("/v1/strata")).json()
        assert strata["strata"] and strata["strata"][0]["needs_more"] > 0
        assert len((await http.get("/v1/policy")).json()["rules"]) == 15

        before = (await http.get("/health")).json()["now"]
        await http.post("/v1/sim/advance", json={"hours": 48})
        assert (await http.get("/health")).json()["now"] > before
        swept = (await http.post("/v1/sweeper/run")).json()
        assert swept["opened"] >= 1  # failed payments past their deadline get a case with no complaint


async def test_rate_limit_auth_and_validation(db, pg_url):
    api = create_app(
        settings_for(pg_url, customer_rate_limit_per_hour=2, api_token="s3cret"),
        checkpointer="memory",
        with_slack=False,
    )
    async with api.router.lifespan_context(api), await client_for(api) as http:
        auth = {"Authorization": "Bearer s3cret"}
        assert (await http.get("/v1/cases")).status_code == 401
        assert (await http.get("/v1/cases", headers=auth)).status_code == 200
        samples = (await http.post("/v1/sim/seed", json={"scenarios": 3, "seed": 2}, headers=auth)).json()[
            "samples"
        ]
        cid = samples[0]["customer_id"]
        codes = [
            (
                await http.post(
                    "/v1/cases", json={"customer_id": cid, "message": "money debited but payment failed"}
                )
            ).status_code
            for _ in range(3)
        ]
        assert codes == [202, 202, 429]
        assert (
            await http.post("/v1/cases", json={"customer_id": "nobody", "message": "hello there"})
        ).status_code == 404
        assert (await http.post("/v1/cases", json={"customer_id": cid, "message": "x"})).status_code == 422
        assert (await http.get("/v1/track/UDB-000000-NOPE00")).status_code == 404
