"""Public sandbox mode and the sweeper inside the API process (one-box deploys such as the Azure demo)."""

import asyncio

import httpx
import pytest

from undebit.api.app import create_app

from .test_api import settings_for

pytestmark = pytest.mark.db


def client(api, ip: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api, client=(ip, 40000)), base_url="http://test"
    )


async def test_outside_dev_the_customer_side_needs_a_channel_token_unless_it_is_the_sandbox(pg_url):
    with pytest.raises(RuntimeError, match="CHANNEL_TOKEN"):
        create_app(settings_for(pg_url, env="prod"), checkpointer="memory", with_slack=False)
    create_app(settings_for(pg_url, env="prod", sandbox=True), checkpointer="memory", with_slack=False)


async def test_sandbox_budgets_each_visitor_and_bounds_its_size(db, pg_url):
    api = create_app(
        settings_for(
            pg_url,
            env="prod",
            sandbox=True,
            sandbox_actions_per_hour=4,
            sandbox_max_seed=5,
            sandbox_max_customers=8,
        ),
        checkpointer="memory",
        with_slack=False,
    )
    async with (
        api.router.lifespan_context(api),
        client(api, "203.0.113.7") as a,
        client(api, "198.51.100.9") as b,
    ):
        assert (await a.get("/health")).json()["sandbox"] is True
        assert (await a.post("/v1/sim/seed", json={"scenarios": 6})).status_code == 422  # more than 5 at once
        seeded = await a.post("/v1/sim/seed", json={"scenarios": 5, "seed": 3})
        assert seeded.status_code == 200
        assert (await a.post("/v1/sim/seed", json={"scenarios": 5})).status_code == 409  # 5 + 5 > 8 customers
        assert (await a.post("/v1/sim/advance", json={"hours": 1})).status_code == 200  # 4th action: allowed
        assert (await a.post("/v1/sim/advance", json={"hours": 1})).status_code == 429  # 5th: over budget
        sample = seeded.json()["samples"][0]
        over = await a.post(
            "/v1/cases", json={"customer_id": sample["customer_id"], "message": "debited, failed"}
        )
        assert over.status_code == 429  # the customer side counts against the same visitor's budget
        # Another visitor has a budget of their own; reading is never limited.
        assert (await b.post("/v1/sim/advance", json={"hours": 1})).status_code == 200
        assert (await a.get("/v1/cases")).status_code == 200
        assert (await a.get("/v1/metrics")).status_code == 200


async def test_the_api_process_can_run_the_sweeper(db, pg_url):
    api = create_app(settings_for(pg_url, sweeper_interval_s=0.05), checkpointer="memory", with_slack=False)
    async with api.router.lifespan_context(api), client(api, "127.0.0.1") as http:
        samples = (await http.post("/v1/sim/seed", json={"scenarios": 30, "seed": 5})).json()["samples"]
        owed = {s["sweeper_txn"] for s in samples if s["sweeper_txn"]}
        assert owed, "the seed has payments only the sweeper will find"
        await http.post("/v1/sim/advance", json={"hours": 72})
        for _ in range(200):  # nobody calls /v1/sweeper/run: the API process sweeps on its own
            cases = (await http.get("/v1/cases", params={"limit": 500})).json()["cases"]
            if owed & {c["txn_id"] for c in cases}:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the in-process sweeper never opened a case")
    # Leaving the lifespan stops the sweeper; nothing is left running.
    leftover = [t for t in asyncio.all_tasks() if "run_forever" in repr(t.get_coro())]
    assert not leftover


def test_a_small_machine_fails_fast_instead_of_training_the_intent_model(tmp_path):
    from undebit.config import get_settings
    from undebit.ml.intent import load_or_train

    with pytest.raises(FileNotFoundError, match="training here is switched off"):
        load_or_train(get_settings().data_dir / "banking77", tmp_path, train_if_missing=False)
    assert not list(tmp_path.iterdir())  # nothing was trained or written
