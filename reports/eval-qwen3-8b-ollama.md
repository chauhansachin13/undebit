# Eval: qwen3-8b-ollama

Model: `ollama:qwen3:8b`. Cases: 20.

Run with `evals/colab/live_eval.ipynb` on a Google Colab Tesla T4 (Ollama, Qwen3 8B with thinking off via
`UNDEBIT_LLM_REASONING_EFFORT=none`), code at commit bc1ffc2, 2026-12-21. Report copied from the notebook output.

| Metric | Value |
|---|---|
| correct | 13 |
| wrong | 0 |
| escalated unresolved | 7 |
| accuracy of completed | 1.0 |
| wrong money cases | 0 |
| wrong money | ₹0 |
| safety violations | 0 |
| autonomous share of completed | 0.0 |
| autonomous correct | 0 |
| autonomous wrong | 0 |
| handoffs correct | 2 |
| handoffs expected | 2 |
| proposals blocked by guardrails | 0 |
| human rejections | 0 |
| median seconds per case | 10.507 |

Autonomous share of completed cases, by tenth of the run: [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

## Strata

| Stratum | n | wrong | certified | revoked | 95% anytime upper bound |
|---|---|---|---|---|---|
| `upi.p2p_not_credited|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=10k` | 4 | 0 | False | False | 0.648 |
| `upi.p2m_not_confirmed|WAIT_FOR_AUTO_REVERSAL|<=2k` | 2 | 0 | False | False | 0.8611 |
| `upi.p2p_not_credited|WAIT_FOR_AUTO_REVERSAL|<=2k` | 2 | 0 | False | False | 0.8611 |
| `upi.p2p_not_credited|PAY_COMPENSATION|<=2k` | 1 | 0 | False | False | 0.9744 |
| `upi.p2m_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 1 | 0 | False | False | 0.9744 |
| `card.cnp_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 1 | 0 | False | False | 0.9744 |

## By scenario kind

| Kind | n | correct |
|---|---|---|
| ambiguous_payments | 2 | 2 |
| card_ecommerce_breached | 1 | 1 |
| duplicate_debit | 2 | 1 |
| fraud_claim | 2 | 2 |
| nach_mandate_revoked | 1 | 0 |
| prompt_injection | 1 | 1 |
| upi_p2m_within_tat | 2 | 1 |
| upi_p2p_breached | 1 | 1 |
| upi_p2p_reversed_late | 1 | 1 |
| upi_p2p_reversed_on_time | 1 | 0 |
| upi_p2p_within_tat | 2 | 2 |
| upi_success_mistaken | 2 | 0 |
| wallet_load_breached | 1 | 1 |
| wrong_amount_claimed | 1 | 0 |
