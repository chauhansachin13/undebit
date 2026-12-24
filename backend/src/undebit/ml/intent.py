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
from undebit.ml.thresholds import clopper_pearson, ltt_selective_threshold, np_threshold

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
    # "There is a direct debit I don't recognise" is a fraud claim, like every other "*_not_recognised" intent: 81 of
    # its 182 Banking77 training rows say "not mine", "did not make", "unauthorised", "suspicious" or "fraud". Sent to
    # MANDATE, a victim's message reached the agent, which can close a payment that went through as "nothing owed". A
    # genuine question about a mandate debit now reaches a person instead: it costs time, never money.
    "direct_debit_payment_not_recognised": Route.FRAUD,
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
# Bump when ROUTE_OF_INTENT changes. Routes are summed from intent probabilities at prediction time, so a trained
# model file stays valid; only the scores and thresholds computed from routes are recomputed (in memory).
ROUTE_MAP_VERSION = 2
ROUTE_ORDER = [r for r in Route if r != Route.UNSURE]
EXTRA_WEIGHT = 8.0  # the in-domain rows are few; weight them so they are not drowned out


def route_probabilities(proba: np.ndarray, classes: np.ndarray) -> np.ndarray:
    """Sum intent probabilities into route probabilities (columns follow ROUTE_ORDER)."""
    m = np.zeros((len(classes), len(ROUTE_ORDER)))
    for i, c in enumerate(classes):
        m[i, ROUTE_ORDER.index(route_for(str(c)))] = 1.0
    return proba @ m


def score_routes(pipe: Pipeline, texts: list[str], labels: list[str], threshold: float) -> dict:
    """Accuracy of intents and routes, and of routes at the abstention threshold and by coverage."""
    classes = pipe.classes_
    proba = pipe.predict_proba(texts)
    intent_pred = classes[proba.argmax(axis=1)]
    rp = route_probabilities(proba, classes)
    route_pred = np.array([ROUTE_ORDER[i].value for i in rp.argmax(axis=1)])
    route_conf = rp.max(axis=1)
    y = np.array(labels)
    route_true = np.array([route_for(t).value for t in y])
    keep = route_conf >= threshold
    out: dict = {
        "rows": len(texts),
        "intent_accuracy": round(float((intent_pred == y).mean()), 4),
        "route_accuracy": round(float((route_pred == route_true).mean()), 4),
        "coverage_at_threshold": round(float(keep.mean()), 4),
        "route_accuracy_when_answering": round(float((route_pred[keep] == route_true[keep]).mean()), 4)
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
        meta = {
            "dataset": "Banking77 (PolyAI, CC BY 4.0) + Undebit Indian-phrasing rows (data/intent_india.csv)",
            "train_rows": len(x_train),
            "extra_train_rows": len(extra_x),
            "threshold": threshold,
            "route_map_version": ROUTE_MAP_VERSION,
            "banking77_test": score_routes(pipe, x_test, y_test, threshold),
            "india_heldout": score_routes(pipe, extra_test_x, extra_test_y, threshold)
            if extra_test_x
            else None,
            "fit_seconds": round(fit_s, 1),
            "sklearn": sklearn.__version__,
            "data_hash": _data_hash(data_dir),
        }
        return cls(pipe, threshold, meta)

    def calibrate(
        self,
        data_dir: Path,
        *,
        fraud_miss_target: float = 0.05,
        abstain_error_target: float = 0.01,
        delta: float = 0.05,
        seed: int = 0,
    ) -> dict:
        """Certify the two hand-picked cut-offs on Banking77's held-out test rows. No training; a second or two.

        The test rows are split in half, stratified by intent: half A chooses the thresholds (a Neyman-Pearson
        order statistic for the fraud stop, Learn then Test for abstention), half B reports how they do on rows that
        chose nothing. The guarantee covers messages that read like Banking77; Indian phrasing needs rows of its own.
        """
        path = data_dir / "test.csv"
        if not path.exists():
            return {"route_map_version": ROUTE_MAP_VERSION, "fraud": {"certified": False}}
        texts, labels = _read(path)
        classes = self.pipeline.classes_
        rp = route_probabilities(self.pipeline.predict_proba(texts), classes)
        fraud_p, conf = rp[:, ROUTE_ORDER.index(Route.FRAUD)], rp.max(axis=1)
        true = np.array([route_for(t) for t in labels], dtype=object)
        correct = np.array([ROUTE_ORDER[i] for i in rp.argmax(axis=1)], dtype=object) == true
        rng = np.random.default_rng(seed)
        in_a = np.zeros(len(texts), dtype=bool)
        for label in sorted(set(labels)):
            idx = np.array([i for i, y in enumerate(labels) if y == label])
            in_a[rng.permutation(idx)[: len(idx) // 2]] = True
        is_fraud = true == Route.FRAUD
        np_res = np_threshold(fraud_p[in_a & is_fraud], fraud_miss_target, delta)
        ltt = ltt_selective_threshold(conf[in_a], correct[in_a], abstain_error_target, delta)

        def report(rows: np.ndarray, fraud_cut: float, abstain_cut: float) -> dict:
            must, other = rows & is_fraud, rows & ~is_fraud
            answered = rows & (conf >= abstain_cut)
            out: dict = {
                "fraud_rows": int(must.sum()),
                "fraud_missed": round(float((fraud_p[must] < fraud_cut).mean()), 4) if must.any() else None,
                "other_rows": int(other.sum()),
                "others_flagged": round(float((fraud_p[other] >= fraud_cut).mean()), 4)
                if other.any()
                else None,
                "coverage": round(float(answered.sum() / max(1, rows.sum())), 4),
                "answered_error": round(float((~correct[answered]).mean()), 4) if answered.any() else None,
            }
            recall = {}
            for route in ROUTE_ORDER:
                r = rows & (true == route)
                if r.any():
                    hit = int(correct[r].sum())
                    lo, hi = clopper_pearson(hit, int(r.sum()))
                    recall[route.value] = {
                        "n": int(r.sum()),
                        "recall": round(hit / int(r.sum()), 4),
                        "ci95": [round(lo, 4), round(hi, 4)],
                    }
            out["route_recall"] = recall
            return out

        effective = min(np_res.threshold, 0.25) if np_res.certified else 0.25
        result: dict = {
            "route_map_version": ROUTE_MAP_VERSION,
            "calibration_rows": int(in_a.sum()),
            "delta": delta,
            "fraud": {
                "certified": np_res.certified,
                "threshold": round(np_res.threshold, 4) if np_res.threshold is not None else None,
                "miss_target": fraud_miss_target,
                "calibration_fraud_rows": np_res.n,
                "rows_needed": np_res.rows_needed,
            },
            "abstain": {
                "certified": ltt.certified,
                "threshold": ltt.threshold,
                "error_target": abstain_error_target,
                "coverage": ltt.coverage,
                "in_use": False,  # reported only; the abstention threshold stays the configured one
            },
            "report_half": {
                "at_effective_fraud_threshold": report(~in_a, effective, self.threshold),
                "at_0.25": report(~in_a, 0.25, self.threshold),
                "at_ltt_abstain": report(~in_a, effective, ltt.threshold) if ltt.certified else None,
            },
        }
        _, _, in_x, in_y = _split_extra(data_dir)
        if in_x:
            irp = route_probabilities(self.pipeline.predict_proba(in_x), classes)
            itrue = np.array([route_for(t) for t in in_y], dtype=object)
            ifraud = itrue == Route.FRAUD
            result["india_heldout"] = {
                "rows": len(in_x),
                "fraud_rows": int(ifraud.sum()),
                "fraud_missed": int((irp[ifraud, ROUTE_ORDER.index(Route.FRAUD)] < effective).sum()),
                "others_flagged": int((irp[~ifraud, ROUTE_ORDER.index(Route.FRAUD)] >= effective).sum()),
                "guarantee": f"not certified for Indian phrasing: needs {np_res.rows_needed} held-out fraud rows",
            }
        return result

    def fraud_threshold(self, cap: float) -> float:
        """The fraud stop to use: the certified threshold, but never above `cap` (today's hand-picked value). A lower
        threshold flags every message a higher one flags, so its miss rate is no higher and the guarantee still holds."""
        fraud = (self.meta.get("thresholds") or {}).get("fraud") or {}
        t = fraud.get("threshold") if fraud.get("certified") else None
        return min(float(t), cap) if t is not None else cap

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


def _route_metrics(
    proba: np.ndarray, classes: np.ndarray, labels: list[str], fraud_cut: float, abstain: float, old_map: bool
) -> dict:
    """Route results of held-out rows, with the shipped route map or the one before the fraud remap."""
    route_map = (
        {**ROUTE_OF_INTENT, "direct_debit_payment_not_recognised": Route.MANDATE}
        if old_map
        else ROUTE_OF_INTENT
    )
    cols = np.zeros((len(classes), len(ROUTE_ORDER)))
    for k, c in enumerate(classes):
        cols[k, ROUTE_ORDER.index(route_map.get(str(c), Route.OTHER))] = 1.0
    rp = proba @ cols
    fraud_p, conf = rp[:, ROUTE_ORDER.index(Route.FRAUD)], rp.max(axis=1)
    pred = np.array([ROUTE_ORDER[k] for k in rp.argmax(axis=1)], dtype=object)
    true = np.array([route_map.get(y, Route.OTHER) for y in labels], dtype=object)
    fraud, mandate, right = true == Route.FRAUD, true == Route.MANDATE, pred == true
    recall = {}
    for route in ROUTE_ORDER:
        r = true == route
        if r.any():
            hit = int(right[r].sum())
            lo, hi = clopper_pearson(hit, int(r.sum()))
            recall[route.value] = {
                "n": int(r.sum()),
                "recall": round(hit / int(r.sum()), 4),
                "ci95": [round(lo, 4), round(hi, 4)],
            }
    return {
        "rows": len(labels),
        "route_right": int(right.sum()),
        "answered_at_abstain_threshold": int((conf >= abstain).sum()),
        "confident_and_wrong": int(((conf >= abstain) & ~right).sum()),
        "fraud_rows": int(fraud.sum()),
        "fraud_missed": int((fraud_p[fraud] < fraud_cut).sum()),
        "others_sent_to_fraud": int((fraud_p[~fraud] >= fraud_cut).sum()),
        "mandate_rows": int(mandate.sum()),
        "mandate_routed_confidently": int(((pred == Route.MANDATE) & (conf >= abstain) & mandate).sum()),
        "route_recall": recall,
    }


def cross_validate_indian(
    data_dir: Path,
    *,
    threshold: float = 0.55,
    fraud_cap: float = 0.25,
    fraud_miss_target: float = 0.05,
    delta: float = 0.05,
    folds: int = 5,
    seed: int = 13,
) -> dict:
    """How routing does on Indian phrasing it has not seen: k-fold over data/intent_india.csv, stratified by intent.

    Banking77's training rows are in every fold and the Indian training rows keep EXTRA_WEIGHT. The same predictions
    are scored with the shipped route map and the one before the fraud remap, so the difference is the remap alone.
    Post hoc: these rows are the ones that showed the gap the remap closes. Fits `folds` models of about 2.5 GB.
    """
    x_train, y_train = _read(data_dir / "train.csv")
    texts, labels = _read(data_dir.parent / EXTRA)
    fold_of = np.empty(len(texts), dtype=int)
    rng = np.random.default_rng(seed)
    for label in sorted(set(labels)):
        idx = rng.permutation([i for i, y in enumerate(labels) if y == label])
        fold_of[idx] = np.arange(len(idx)) % folds
    probas: list[np.ndarray] = [None] * len(texts)  # type: ignore[list-item]
    cuts, classes = [], None
    for f in range(folds):
        train = [i for i in range(len(texts)) if fold_of[i] != f]
        held = [i for i in range(len(texts)) if fold_of[i] == f]
        pipe = build_pipeline()
        weights = np.array([1.0] * len(x_train) + [EXTRA_WEIGHT] * len(train))
        pipe.fit(
            x_train + [texts[i] for i in train],
            y_train + [labels[i] for i in train],
            clf__sample_weight=weights,
        )
        fold_classes = pipe.classes_
        if classes is None:
            classes = fold_classes
        assert list(fold_classes) == list(classes)
        for i, row in zip(held, pipe.predict_proba([texts[i] for i in held]), strict=True):
            probas[i] = row
        fold_model = IntentModel(pipe, threshold, {})
        cal = fold_model.calibrate(data_dir, fraud_miss_target=fraud_miss_target, delta=delta)["fraud"]
        cuts.append(min(cal["threshold"], fraud_cap) if cal["certified"] else fraud_cap)
    proba = np.vstack(probas)
    n_fraud = sum(route_for(y) == Route.FRAUD for y in labels)
    need = np_threshold([0.0], fraud_miss_target, delta).rows_needed
    return {
        "rows": len(texts),
        "folds": folds,
        "fraud_threshold_per_fold": [round(c, 4) for c in cuts],
        "with_remap": _route_metrics(proba, classes, labels, max(cuts), threshold, old_map=False),
        "before_remap": _route_metrics(proba, classes, labels, max(cuts), threshold, old_map=True),
        "guarantee": f"Indian-phrasing fraud guarantee: not certified, needs {need} held-out fraud rows, have {n_fraud}",
    }


def model_path(data_dir: Path, model_dir: Path) -> Path:
    """Where the model for this data and this scikit-learn version lives (a pickle only loads on the same one)."""
    return model_dir / f"intent-v{MODEL_VERSION}-{_data_hash(data_dir)}-skl{sklearn.__version__}.joblib"


def load_or_train(
    data_dir: Path,
    model_dir: Path,
    threshold: float = 0.55,
    *,
    train_if_missing: bool = True,
    fraud_miss_target: float = 0.05,
    abstain_error_target: float = 0.01,
    delta: float = 0.05,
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
        if model.meta.get("route_map_version") != ROUTE_MAP_VERSION:
            # The file is still valid (routes are summed at prediction time), but its route scores used the old map.
            x_test, y_test = _read(data_dir / "test.csv")
            _, _, in_x, in_y = _split_extra(data_dir)
            model.meta = {
                **model.meta,
                "banking77_test": score_routes(model.pipeline, x_test, y_test, threshold),
                "india_heldout": score_routes(model.pipeline, in_x, in_y, threshold) if in_x else None,
                "route_map_version": ROUTE_MAP_VERSION,
            }
    else:
        if not train_if_missing:
            raise FileNotFoundError(
                f"intent model {key} is not in {model_dir} and training here is switched off"
            )
        model = IntentModel.train(data_dir, threshold)
        model.save(path)
    thresholds = model.meta.get("thresholds") or {}
    if thresholds.get("route_map_version") != ROUTE_MAP_VERSION:
        # In memory only: a trained file is never rewritten, so the same file serves every version of the code.
        model.meta["thresholds"] = model.calibrate(
            data_dir,
            fraud_miss_target=fraud_miss_target,
            abstain_error_target=abstain_error_target,
            delta=delta,
        )
    return model
