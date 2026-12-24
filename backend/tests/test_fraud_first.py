"""Fraud-first triage: the route remap, the certified fraud stop, and what the triage step records."""

import hashlib

import numpy as np
import pytest
from sqlalchemy import select

from undebit.config import get_settings
from undebit.db.models import Case, CaseEvent
from undebit.domain import CaseStatus, Route
from undebit.evals import scenarios
from undebit.ml import intent as intent_mod
from undebit.ml.intent import ROUTE_MAP_VERSION, load_or_train, route_for

from .test_e2e import intent_model, make  # noqa: F401


def test_a_debit_the_customer_does_not_recognise_is_a_fraud_claim():
    assert route_for("direct_debit_payment_not_recognised") == Route.FRAUD
    assert route_for("mandate_debit_after_cancellation") == Route.MANDATE  # a mandate they did set up


def test_an_older_model_file_gets_new_scores_and_thresholds_in_memory_only():
    s = get_settings()
    path = intent_mod.model_path(s.data_dir / "banking77", s.model_dir)
    load_or_train(s.data_dir / "banking77", s.model_dir)  # makes sure the file exists
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    model = load_or_train(s.data_dir / "banking77", s.model_dir)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before  # the trained file is never rewritten
    thresholds = model.meta["thresholds"]
    assert model.meta["route_map_version"] == thresholds["route_map_version"] == ROUTE_MAP_VERSION
    fraud = thresholds["fraud"]
    assert fraud["certified"] and fraud["calibration_fraud_rows"] >= fraud["rows_needed"] == 59
    # Never above the cap, and a lower cap wins: a lower cut-off only flags more.
    assert model.fraud_threshold(0.25) == min(0.25, fraud["threshold"]) <= 0.25
    assert model.fraud_threshold(0.1) == min(0.1, fraud["threshold"])
    model.meta["thresholds"] = {"fraud": {"certified": False}}
    assert model.fraud_threshold(0.25) == 0.25  # nothing certified: the hand-picked cap


def test_route_metrics_compare_the_old_and_new_map_on_the_same_predictions():
    classes = np.array(
        ["direct_debit_payment_not_recognised", "mandate_debit_after_cancellation", "unauthorised_debit"]
    )
    proba = np.array([[0.6, 0.1, 0.3], [0.1, 0.8, 0.1]])
    labels = ["unauthorised_debit", "mandate_debit_after_cancellation"]
    new = intent_mod._route_metrics(proba, classes, labels, 0.25, 0.55, old_map=False)
    old = intent_mod._route_metrics(proba, classes, labels, 0.25, 0.55, old_map=True)
    assert new["fraud_missed"] == 0 and old["fraud_missed"] == 0  # 0.3 is caught either way at 0.25
    assert new["route_right"] == 2 and old["route_right"] == 1  # before, the 0.6 went to MANDATE
    strict = intent_mod._route_metrics(proba, classes, labels, 0.5, 0.55, old_map=True)
    assert strict["fraud_missed"] == 1


@pytest.mark.db
async def test_a_debit_i_never_made_goes_to_the_fraud_team_and_records_the_cut_off(db, intent_model):
    deps, runner = make(db, intent_model)
    sc = (await scenarios.build(deps, 1, seed=3))[0]
    case = await runner.open(
        customer_id=sc.customer_id, channel="chat", message="there is a debit in my account that I never made"
    )
    async with db() as s:
        row = await s.get(Case, case.id)
        events = (
            await s.scalars(select(CaseEvent).where(CaseEvent.case_id == case.id, CaseEvent.kind == "triage"))
        ).all()
    assert row.route == Route.FRAUD.value and row.status == CaseStatus.ESCALATED.value
    data = events[0].data
    assert data["fraud_threshold"] == deps.intent.fraud_threshold(deps.settings.fraud_threshold_max)
    assert data["fraud_threshold_certified"] is True
    assert data["fraud_probability"] >= data["fraud_threshold"]
