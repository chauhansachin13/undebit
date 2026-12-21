"""The sweeper finds failed payments past their deadline without any complaint, and closes waiting cases."""

import pytest
from sqlalchemy import select

from undebit.db.models import Case
from undebit.evals import scenarios
from undebit.worker.sweeper import sweep_once

from .test_e2e import intent_model, make  # noqa: F401  (fixture re-export)

pytestmark = pytest.mark.db


async def test_sweeper_opens_cases_for_breached_payments_and_closes_waiting_ones(db, intent_model):  # noqa: F811
    deps, runner = make(db, intent_model)
    weights = dict.fromkeys(scenarios.WEIGHTS, 0)
    weights.update(upi_p2p_within_tat=1, upi_p2m_breached=1)
    scs = await scenarios.build(deps, 10, seed=4, weights=weights)

    # Complaints inside the TAT: the agent tells the customer to wait; a person approves.
    for sc in [x for x in scs if x.kind == "upi_p2p_within_tat"]:
        case = await runner.open(customer_id=sc.customer_id, channel="chat", message=sc.message)
        await runner.resume(case.id, verdict="approve", by="ops")

    first = await sweep_once(deps, runner)
    breached = sum(1 for x in scs if x.kind == "upi_p2m_breached")
    assert first["opened"] == breached  # no complaint was needed
    again = await sweep_once(deps, runner)
    assert again["opened"] == 0  # cases already open are not duplicated

    # Two days later the network has reversed the waiting payments (scripted at 40 h, inside T+1).
    deps.clock.advance(hours=48)
    later = await sweep_once(deps, runner)
    assert later["closed_waiting"] == sum(1 for x in scs if x.kind == "upi_p2p_within_tat")
    async with db() as s:
        sweeper_cases = (await s.scalars(select(Case).where(Case.channel == "sweeper"))).all()
    assert all(c.message is None for c in sweeper_cases)
