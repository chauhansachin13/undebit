"""Intent model: Banking77 (PolyAI, CC BY 4.0) -> Undebit routes, with abstention.

TF-IDF (word 1-2 grams + character 2-5 grams) into logistic regression. The 77 fine-grained intents
are mapped to a handful of routes; fraud-like intents ("I did not make this payment") are a route of
their own that always goes to a person. Predictions below a confidence threshold abstain ("unsure").
"""

from __future__ import annotations

import csv
import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import FeatureUnion, Pipeline

from undebit.domain import Route

ROUTE_OF_INTENT: dict[str, Route] = {
    **dict.fromkeys(
        [
            "failed_transfer",
            "pending_transfer",
            "transfer_not_received_by_recipient",
            "declined_transfer",
            "balance_not_updated_after_bank_transfer",
            "transfer_timing",
            "cancel_transfer",
        ],
        Route.FAILED_TRANSFER,
    ),
    **dict.fromkeys(
        [
            "pending_card_payment",
            "declined_card_payment",
            "reverted_card_payment?",
            "Refund_not_showing_up",
            "request_refund",
        ],
        Route.MERCHANT_PAYMENT,
    ),
    "transaction_charged_twice": Route.DUPLICATE_DEBIT,
    **dict.fromkeys(
        [
            "pending_cash_withdrawal",
            "declined_cash_withdrawal",
            "wrong_amount_of_cash_received",
            "card_swallowed",
        ],
        Route.ATM_CASH,
    ),
    **dict.fromkeys(["pending_top_up", "top_up_failed", "top_up_reverted"], Route.WALLET_LOAD),
    "direct_debit_payment_not_recognised": Route.MANDATE,
    # Indian-phrasing intents added by Undebit (data/intent_india.csv)
    "upi_transfer_debited_not_credited": Route.FAILED_TRANSFER,
    "payment_stuck_pending": Route.FAILED_TRANSFER,
    "compensation_for_delayed_reversal": Route.FAILED_TRANSFER,
    "merchant_payment_debited_not_confirmed": Route.MERCHANT_PAYMENT,
    "atm_cash_not_dispensed": Route.ATM_CASH,
    "wallet_load_debited_not_credited": Route.WALLET_LOAD,
    "mandate_debit_after_cancellation": Route.MANDATE,
    "unauthorised_debit": Route.FRAUD,
    **dict.fromkeys(
        [
            "card_payment_not_recognised",
            "cash_withdrawal_not_recognised",
            "compromised_card",
            "lost_or_stolen_card",
            "lost_or_stolen_phone",
        ],
        Route.FRAUD,
    ),
}


def route_for(intent: str) -> Route:
    return ROUTE_OF_INTENT.get(intent, Route.OTHER)


@dataclass(frozen=True)
class IntentPrediction:
    intent: str
    confidence: float  # probability of the chosen route (sum over its intents)
    route: Route
    top: list[tuple[str, float]]
    route_probs: dict[str, float]

    @property
    def fraud_probability(self) -> float:
        return self.route_probs.get(Route.FRAUD.value, 0.0)


FLOW_ROUTE = {
    ("UPI", "p2p"): Route.FAILED_TRANSFER,
    ("IMPS", "p2p"): Route.FAILED_TRANSFER,
    ("CARD", "card_to_card"): Route.FAILED_TRANSFER,
    ("UPI", "p2m"): Route.MERCHANT_PAYMENT,
    ("CARD", "pos"): Route.MERCHANT_PAYMENT,
    ("CARD", "ecommerce"): Route.MERCHANT_PAYMENT,
    ("AEPS", "merchant"): Route.MERCHANT_PAYMENT,
    ("ATM", "cash_withdrawal"): Route.ATM_CASH,
    ("PPI", "onus_p2p"): Route.WALLET_LOAD,
    ("PPI", "onus_p2m"): Route.WALLET_LOAD,
    ("PPI", "offus"): Route.WALLET_LOAD,
    ("NACH", "mandate_debit"): Route.MANDATE,
}


def route_from_transaction(rail: str, flow: str) -> Route:
    """When the text model is unsure, the transaction the agent found tells us what kind of case it is."""
    return FLOW_ROUTE.get((rail, flow), Route.UNSURE)


def _read(path: Path) -> tuple[list[str], list[str]]:
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return [r["text"] for r in rows], [r["category"] for r in rows]


EXTRA = "intent_india.csv"  # lives next to the banking77/ folder


def _data_hash(data_dir: Path) -> str:
    h = hashlib.sha256()
    for path in (data_dir / "train.csv", data_dir / "test.csv", data_dir.parent / EXTRA):
        if path.exists():
            h.update(path.read_bytes())
    return h.hexdigest()[:16]


def _split_extra(data_dir: Path) -> tuple[list[str], list[str], list[str], list[str]]:
    """Stratified 75/25 split of the Indian-phrasing rows (fixed seed), so they are also scored held-out."""
    path = data_dir.parent / EXTRA
    if not path.exists():
        return [], [], [], []
    texts, labels = _read(path)
    rng = np.random.default_rng(13)
    tr_x, tr_y, te_x, te_y = [], [], [], []
    for label in sorted(set(labels)):
        idx = [i for i, y in enumerate(labels) if y == label]
        rng.shuffle(idx)
        cut = max(1, round(len(idx) * 0.25))
        for j, i in enumerate(idx):
            (te_x if j < cut else tr_x).append(texts[i])
            (te_y if j < cut else tr_y).append(labels[i])
    return tr_x, tr_y, te_x, te_y


def build_pipeline() -> Pipeline:
    features = FeatureUnion(
        [
            ("word", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, lowercase=True)),
            ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), sublinear_tf=True, min_df=2)),
        ]
    )
    return Pipeline([("features", features), ("clf", LogisticRegression(alpha=0.05, max_iter=3000))])


MODEL_VERSION = 3  # bump when features, weights or labels change so cached models are retrained
ROUTE_ORDER = [r for r in Route if r != Route.UNSURE]
EXTRA_WEIGHT = 8.0  # the in-domain rows are few; weight them so they are not drowned out


def route_probabilities(proba: np.ndarray, classes: np.ndarray) -> np.ndarray:
    """Sum intent probabilities into route probabilities (columns follow ROUTE_ORDER)."""
    m = np.zeros((len(classes), len(ROUTE_ORDER)))
    for i, c in enumerate(classes):
        m[i, ROUTE_ORDER.index(route_for(str(c)))] = 1.0
    return proba @ m


class IntentModel:
    def __init__(self, pipeline: Pipeline, threshold: float, meta: dict) -> None:
        self.pipeline = pipeline
        self.threshold = threshold
        self.meta = meta

    @classmethod
    def train(cls, data_dir: Path, threshold: float = 0.55) -> IntentModel:
        x_train, y_train = _read(data_dir / "train.csv")
        x_test, y_test = _read(data_dir / "test.csv")
        extra_x, extra_y, extra_test_x, extra_test_y = _split_extra(data_dir)
        pipe = build_pipeline()
        weights = np.array([1.0] * len(x_train) + [EXTRA_WEIGHT] * len(extra_x))
        started = time.perf_counter()
        pipe.fit(x_train + extra_x, y_train + extra_y, clf__sample_weight=weights)
        fit_s = time.perf_counter() - started
        classes = pipe.classes_

        def score(texts: list[str], labels: list[str]) -> dict:
            proba = pipe.predict_proba(texts)
            intent_pred = classes[proba.argmax(axis=1)]
            rp = route_probabilities(proba, classes)
            route_pred = np.array([ROUTE_ORDER[i].value for i in rp.argmax(axis=1)])
            route_conf = rp.max(axis=1)
            y = np.array(labels)
            route_true = np.array([route_for(t).value for t in y])
            keep = route_conf >= threshold
            out = {
                "rows": len(texts),
                "intent_accuracy": round(float((intent_pred == y).mean()), 4),
                "route_accuracy": round(float((route_pred == route_true).mean()), 4),
                "coverage_at_threshold": round(float(keep.mean()), 4),
                "route_accuracy_when_answering": round(
                    float((route_pred[keep] == route_true[keep]).mean()), 4
                )
                if keep.any()
                else None,
            }
            curve = {}
            for target in (1.0, 0.9, 0.8, 0.7):
                cut = np.quantile(route_conf, 1 - target) if target < 1 else -1.0
                k = route_conf >= cut
                curve[f"{int(target * 100)}%"] = round(float((route_pred[k] == route_true[k]).mean()), 4)
            out["route_accuracy_by_coverage"] = curve
            return out

        meta = {
            "dataset": "Banking77 (PolyAI, CC BY 4.0) + Undebit Indian-phrasing rows (data/intent_india.csv)",
            "train_rows": len(x_train),
            "extra_train_rows": len(extra_x),
            "threshold": threshold,
            "banking77_test": score(x_test, y_test),
            "india_heldout": score(extra_test_x, extra_test_y) if extra_test_x else None,
            "fit_seconds": round(fit_s, 1),
            "sklearn": sklearn.__version__,
            "data_hash": _data_hash(data_dir),
        }
        return cls(pipe, threshold, meta)

    def predict(self, text: str) -> IntentPrediction:
        proba = self.pipeline.predict_proba([text or ""])[0]
        classes = self.pipeline.classes_
        order = np.argsort(proba)[::-1][:3]
        top = [(str(classes[i]), round(float(proba[i]), 4)) for i in order]
        rp = route_probabilities(proba[None, :], classes)[0]
        best = int(rp.argmax())
        route_conf = float(rp[best])
        route = ROUTE_ORDER[best] if route_conf >= self.threshold else Route.UNSURE
        probs = {r.value: round(float(v), 4) for r, v in zip(ROUTE_ORDER, rp, strict=True)}
        return IntentPrediction(
            intent=top[0][0], confidence=round(route_conf, 4), route=route, top=top, route_probs=probs
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump({"pipeline": self.pipeline, "threshold": self.threshold, "meta": self.meta}, path)
        path.with_suffix(".json").write_text(json.dumps(self.meta, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> IntentModel:
        blob = joblib.load(path)  # only load files this program wrote (joblib uses pickle)
        return cls(blob["pipeline"], blob["threshold"], blob["meta"])


def model_path(data_dir: Path, model_dir: Path) -> Path:
    """Where the model for this data and this scikit-learn version lives (a pickle only loads on the same one)."""
    return model_dir / f"intent-v{MODEL_VERSION}-{_data_hash(data_dir)}-skl{sklearn.__version__}.joblib"


def load_or_train(
    data_dir: Path, model_dir: Path, threshold: float = 0.55, *, train_if_missing: bool = True
) -> IntentModel:
    """Use the cached model if it was trained on the same data with the same scikit-learn version.

    Training needs about 2.5 GB of memory (the solver's history for 77 classes over the character n-grams), so
    small machines are given a trained file and set train_if_missing=False: a missing file then fails fast.
    """
    path = model_path(data_dir, model_dir)
    key = path.name
    if path.exists():
        model = IntentModel.load(path)
        model.threshold = threshold
        return model
    if not train_if_missing:
        raise FileNotFoundError(f"intent model {key} is not in {model_dir} and training here is switched off")
    model = IntentModel.train(data_dir, threshold)
    model.save(path)
    return model
