"""Risk model: how likely is it that a person would reject this proposal?

Gradient boosting over features of the proposal and of how the agent reached it (how many payments
matched, whether it picked a successful payment for a "failed payment" complaint, how many steps and
retries it took, the money involved, the policy status). Trained from labelled decisions (human reviews
and audits). It adds a second, learned line of defence for the errors guardrails cannot see, such as
choosing the wrong one of two similar payments.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.model_selection import train_test_split

ACTIONS = [
    "WAIT_FOR_AUTO_REVERSAL",
    "REVERSE_DEBIT",
    "PAY_COMPENSATION",
    "RAISE_BENEFICIARY_DISPUTE",
    "CLOSE_NO_ACTION",
]
STATUSES = ["within_tat", "breached_open", "resolved_late", "resolved_on_time", "nothing_owed"]
PICKED = ["SUCCESS", "FAILED_DEBITED", "PENDING", "REVERSED"]

FEATURE_NAMES = (
    [
        "candidates",
        "steps",
        "tool_calls",
        "attempt",
        "route_from_evidence",
        "intent_confidence",
        "no_intent",
        "injection_score",
        "log_money_rupees",
        "days_delayed",
    ]
    + [f"action_{a}" for a in ACTIONS]
    + [f"status_{s}" for s in STATUSES]
    + [f"picked_{p}" for p in PICKED]
)


def featurize(f: dict[str, Any]) -> list[float]:
    actions = set(f.get("actions") or [])
    conf = f.get("intent_confidence")
    return [
        float(f.get("candidates") or 0),
        float(f.get("steps") or 0),
        float(f.get("tool_calls") or 0),
        float(f.get("attempt") or 1),
        1.0 if f.get("route_source") == "evidence" else 0.0,
        float(conf or 0.0),
        1.0 if conf is None else 0.0,
        float(f.get("injection_score") or 0.0),
        math.log1p((f.get("money_total_paise") or 0) / 100),
        float(f.get("days_delayed") or 0),
        *[1.0 if a in actions else 0.0 for a in ACTIONS],
        *[1.0 if f.get("policy_status") == s else 0.0 for s in STATUSES],
        *[1.0 if f.get("picked_status") == p else 0.0 for p in PICKED],
    ]


class RiskModel:
    def __init__(self, model: Any, meta: dict[str, Any]) -> None:
        self.model = model
        self.meta = meta

    def score(self, features: dict[str, Any]) -> float:
        return float(self.model.predict_proba(np.array([featurize(features)]))[0, 1])

    @classmethod
    def train(cls, rows: list[dict[str, Any]], wrong: list[int], *, seed: int = 0) -> RiskModel:
        x = np.array([featurize(r) for r in rows])
        y = np.array(wrong)
        if y.sum() < 5 or (1 - y).sum() < 5:
            raise ValueError(
                f"need at least 5 right and 5 wrong labels, got {int((1 - y).sum())} and {int(y.sum())}"
            )
        x_tr, x_te, y_tr, y_te = train_test_split(x, y, test_size=0.25, random_state=seed, stratify=y)
        clf = HistGradientBoostingClassifier(
            max_iter=200, learning_rate=0.08, max_leaf_nodes=15, l2_regularization=1.0, random_state=seed
        )
        started = time.perf_counter()
        clf.fit(x_tr, y_tr)
        p = clf.predict_proba(x_te)[:, 1]
        meta = {
            "rows": len(rows),
            "wrong_rate": round(float(y.mean()), 4),
            "heldout_rows": len(y_te),
            "heldout_auc": round(float(roc_auc_score(y_te, p)), 4),
            "heldout_average_precision": round(float(average_precision_score(y_te, p)), 4),
            "fit_seconds": round(time.perf_counter() - started, 2),
            "features": FEATURE_NAMES,
            # Whose proposals it learned from (agent/version.py): a different agent is reported at start.
            "agent_versions": dict(Counter(r.get("agent_version") or "unversioned" for r in rows)),
            "sklearn": sklearn.__version__,
            "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        clf.fit(x, y)  # final model on all labels
        return cls(clf, meta)

    def save(self, model_dir: Path) -> Path:
        model_dir.mkdir(parents=True, exist_ok=True)
        path = model_dir / f"risk-{int(time.time())}.joblib"
        joblib.dump({"model": self.model, "meta": self.meta}, path)
        path.with_suffix(".json").write_text(json.dumps(self.meta, indent=2))
        return path

    @classmethod
    def load_latest(cls, model_dir: Path) -> RiskModel | None:
        paths = sorted(model_dir.glob("risk-*.joblib")) if model_dir.exists() else []
        if not paths:
            return None
        blob = joblib.load(paths[-1])  # only files this program wrote
        if blob["meta"].get("sklearn") != sklearn.__version__:
            return None
        return cls(blob["model"], blob["meta"])
