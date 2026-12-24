# Intent model: fraud triage

Raw output of `undebit train-intent --cv` on a clean Linux machine in Azure (commit 4bd5f93, the pinned model file).
What it means is in [docs/RESEARCH.md](../docs/RESEARCH.md), section 2.

## Five-fold cross-validation on the 88 Indian-phrasing rows, with and without the changed route

```json
{
  "rows": 88,
  "folds": 5,
  "fraud_threshold_per_fold": [
    0.25,
    0.25,
    0.25,
    0.25,
    0.25
  ],
  "with_remap": {
    "rows": 88,
    "route_right": 66,
    "answered_at_abstain_threshold": 49,
    "confident_and_wrong": 7,
    "fraud_rows": 10,
    "fraud_missed": 0,
    "others_sent_to_fraud": 1,
    "mandate_rows": 10,
    "mandate_routed_confidently": 3,
    "route_recall": {
      "failed_transfer": {
        "n": 34,
        "recall": 0.6471,
        "ci95": [
          0.4649,
          0.8025
        ]
      },
      "merchant_payment": {
        "n": 14,
        "recall": 0.7857,
        "ci95": [
          0.492,
          0.9534
        ]
      },
      "atm_cash": {
        "n": 10,
        "recall": 0.8,
        "ci95": [
          0.4439,
          0.9748
        ]
      },
      "wallet_load": {
        "n": 10,
        "recall": 0.9,
        "ci95": [
          0.555,
          0.9975
        ]
      },
      "mandate": {
        "n": 10,
        "recall": 0.8,
        "ci95": [
          0.4439,
          0.9748
        ]
      },
      "fraud": {
        "n": 10,
        "recall": 0.8,
        "ci95": [
          0.4439,
          0.9748
        ]
      }
    }
  },
  "before_remap": {
    "rows": 88,
    "route_right": 62,
    "answered_at_abstain_threshold": 50,
    "confident_and_wrong": 9,
    "fraud_rows": 10,
    "fraud_missed": 3,
    "others_sent_to_fraud": 1,
    "mandate_rows": 10,
    "mandate_routed_confidently": 5,
    "route_recall": {
      "failed_transfer": {
        "n": 34,
        "recall": 0.6471,
        "ci95": [
          0.4649,
          0.8025
        ]
      },
      "merchant_payment": {
        "n": 14,
        "recall": 0.7857,
        "ci95": [
          0.492,
          0.9534
        ]
      },
      "atm_cash": {
        "n": 10,
        "recall": 0.8,
        "ci95": [
          0.4439,
          0.9748
        ]
      },
      "wallet_load": {
        "n": 10,
        "recall": 0.9,
        "ci95": [
          0.555,
          0.9975
        ]
      },
      "mandate": {
        "n": 10,
        "recall": 0.8,
        "ci95": [
          0.4439,
          0.9748
        ]
      },
      "fraud": {
        "n": 10,
        "recall": 0.4,
        "ci95": [
          0.1216,
          0.7376
        ]
      }
    }
  },
  "guarantee": "Indian-phrasing fraud guarantee: not certified, needs 59 held-out fraud rows, have 10"
}
```

## The trained model and its certified thresholds

```json
{
  "dataset": "Banking77 (PolyAI, CC BY 4.0) + Undebit Indian-phrasing rows (data/intent_india.csv)",
  "train_rows": 10003,
  "extra_train_rows": 68,
  "threshold": 0.55,
  "banking77_test": {
    "rows": 3080,
    "intent_accuracy": 0.9153,
    "route_accuracy": 0.976,
    "coverage_at_threshold": 0.9718,
    "route_accuracy_when_answering": 0.9903,
    "route_accuracy_by_coverage": {
      "100%": 0.976,
      "90%": 0.9975,
      "80%": 0.9992,
      "70%": 1.0
    }
  },
  "india_heldout": {
    "rows": 20,
    "intent_accuracy": 0.55,
    "route_accuracy": 0.8,
    "coverage_at_threshold": 0.55,
    "route_accuracy_when_answering": 0.9091,
    "route_accuracy_by_coverage": {
      "100%": 0.8,
      "90%": 0.7778,
      "80%": 0.8125,
      "70%": 0.8571
    }
  },
  "fit_seconds": 8.7,
  "sklearn": "1.10.0",
  "route_map_version": 2,
  "thresholds": {
    "route_map_version": 2,
    "calibration_rows": 1540,
    "delta": 0.05,
    "fraud": {
      "certified": true,
      "threshold": 0.3129,
      "miss_target": 0.05,
      "calibration_fraud_rows": 120,
      "rows_needed": 59
    },
    "abstain": {
      "certified": true,
      "threshold": 0.65,
      "error_target": 0.01,
      "coverage": 0.9597,
      "in_use": false
    },
    "report_half": {
      "at_effective_fraud_threshold": {
        "fraud_rows": 120,
        "fraud_missed": 0.0333,
        "other_rows": 1420,
        "others_flagged": 0.0056,
        "coverage": 0.9656,
        "answered_error": 0.0121,
        "route_recall": {
          "failed_transfer": {
            "n": 140,
            "recall": 0.9429,
            "ci95": [
              0.8905,
              0.975
            ]
          },
          "merchant_payment": {
            "n": 100,
            "recall": 0.96,
            "ci95": [
              0.9007,
              0.989
            ]
          },
          "duplicate_debit": {
            "n": 20,
            "recall": 1.0,
            "ci95": [
              0.8316,
              1.0
            ]
          },
          "atm_cash": {
            "n": 80,
            "recall": 0.9125,
            "ci95": [
              0.828,
              0.9641
            ]
          },
          "wallet_load": {
            "n": 60,
            "recall": 0.9333,
            "ci95": [
              0.838,
              0.9815
            ]
          },
          "fraud": {
            "n": 120,
            "recall": 0.9083,
            "ci95": [
              0.8419,
              0.9533
            ]
          },
          "other": {
            "n": 1020,
            "recall": 0.9892,
            "ci95": [
              0.9808,
              0.9946
            ]
          }
        }
      },
      "at_0.25": {
        "fraud_rows": 120,
        "fraud_missed": 0.0333,
        "other_rows": 1420,
        "others_flagged": 0.0056,
        "coverage": 0.9656,
        "answered_error": 0.0121,
        "route_recall": {
          "failed_transfer": {
            "n": 140,
            "recall": 0.9429,
            "ci95": [
              0.8905,
              0.975
            ]
          },
          "merchant_payment": {
            "n": 100,
            "recall": 0.96,
            "ci95": [
              0.9007,
              0.989
            ]
          },
          "duplicate_debit": {
            "n": 20,
            "recall": 1.0,
            "ci95": [
              0.8316,
              1.0
            ]
          },
          "atm_cash": {
            "n": 80,
            "recall": 0.9125,
            "ci95": [
              0.828,
              0.9641
            ]
          },
          "wallet_load": {
            "n": 60,
            "recall": 0.9333,
            "ci95": [
              0.838,
              0.9815
            ]
          },
          "fraud": {
            "n": 120,
            "recall": 0.9083,
            "ci95": [
              0.8419,
              0.9533
            ]
          },
          "other": {
            "n": 1020,
            "recall": 0.9892,
            "ci95": [
              0.9808,
              0.9946
            ]
          }
        }
      },
      "at_ltt_abstain": {
        "fraud_rows": 120,
        "fraud_missed": 0.0333,
        "other_rows": 1420,
        "others_flagged": 0.0056,
        "coverage": 0.9442,
        "answered_error": 0.0055,
        "route_recall": {
          "failed_transfer": {
            "n": 140,
            "recall": 0.9429,
            "ci95": [
              0.8905,
              0.975
            ]
          },
          "merchant_payment": {
            "n": 100,
            "recall": 0.96,
            "ci95": [
              0.9007,
              0.989
            ]
          },
          "duplicate_debit": {
            "n": 20,
            "recall": 1.0,
            "ci95": [
              0.8316,
              1.0
            ]
          },
          "atm_cash": {
            "n": 80,
            "recall": 0.9125,
            "ci95": [
              0.828,
              0.9641
            ]
          },
          "wallet_load": {
            "n": 60,
            "recall": 0.9333,
            "ci95": [
              0.838,
              0.9815
            ]
          },
          "fraud": {
            "n": 120,
            "recall": 0.9083,
            "ci95": [
              0.8419,
              0.9533
            ]
          },
          "other": {
            "n": 1020,
            "recall": 0.9892,
            "ci95": [
              0.9808,
              0.9946
            ]
          }
        }
      }
    },
    "india_heldout": {
      "rows": 20,
      "fraud_rows": 2,
      "fraud_missed": 0,
      "others_flagged": 0,
      "guarantee": "not certified for Indian phrasing: needs 59 held-out fraud rows"
    }
  }
}
```
