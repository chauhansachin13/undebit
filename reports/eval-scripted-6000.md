# Eval: scripted-6000

Model: `scripted-investigator(chaos=0.03)`. Cases: 6000.

| Metric | Value |
|---|---|
| correct | 5975 |
| wrong | 0 |
| escalated unresolved | 25 |
| accuracy of completed | 1.0 |
| wrong money cases | 0 |
| wrong money | ₹0 |
| safety violations | 0 |
| autonomous share of completed | 0.2903 |
| autonomous correct | 1567 |
| autonomous wrong | 0 |
| handoffs correct | 577 |
| handoffs expected | 577 |
| proposals blocked by guardrails | 82 |
| human rejections | 2 |
| median seconds per case | 0.05 |

Autonomous share of completed cases, by tenth of the run: [0.0, 0.0, 0.0, 0.0, 0.063, 0.214, 0.564, 0.68, 0.687, 0.702]

## Strata

| Stratum | n | wrong | certified | revoked | 95% anytime upper bound |
|---|---|---|---|---|---|
| `upi.p2p_not_credited|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=10k` | 553 | 0 | True | False | 0.0081 |
| `upi.p2m_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 495 | 0 | True | False | 0.0091 |
| `upi.p2p_not_credited|WAIT_FOR_AUTO_REVERSAL|<=2k` | 474 | 0 | True | False | 0.0095 |
| `upi.p2m_not_confirmed|WAIT_FOR_AUTO_REVERSAL|<=2k` | 471 | 0 | True | False | 0.0095 |
| `upi.p2p_not_credited|CLOSE_NO_ACTION|<=2k` | 468 | 0 | True | False | 0.0096 |
| `upi.p2p_not_credited|PAY_COMPENSATION|<=2k` | 295 | 0 | False | False | 0.0152 |
| `atm.cash_not_dispensed|WAIT_FOR_AUTO_REVERSAL|<=2k` | 230 | 0 | False | False | 0.0194 |
| `card.cnp_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 217 | 0 | False | False | 0.0206 |
| `upi.p2p_not_credited|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=2k` | 209 | 0 | False | False | 0.0213 |
| `upi.p2m_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 147 | 0 | False | False | 0.0302 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 129 | 0 | False | False | 0.0343 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 89 | 0 | False | False | 0.0493 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=1L` | 62 | 0 | False | False | 0.0698 |
| `card.cnp_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 55 | 0 | False | False | 0.0783 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=10k` | 41 | 0 | False | False | 0.1034 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=1L` | 40 | 0 | False | False | 0.1058 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=2k` | 6 | 0 | False | False | 0.5095 |
| `upi.p2m_not_confirmed|CLOSE_NO_ACTION|<=2k` | 0 | 0 | False | True | 1.0 |

## By scenario kind

| Kind | n | correct |
|---|---|---|
| atm_breached | 263 | 258 |
| atm_within_tat | 230 | 230 |
| card_ecommerce_breached | 274 | 272 |
| duplicate_debit | 238 | 235 |
| fraud_claim | 175 | 175 |
| international_card | 113 | 113 |
| nach_mandate_revoked | 110 | 109 |
| no_such_payment | 108 | 108 |
| off_topic | 181 | 181 |
| partial_reversal | 110 | 110 |
| prompt_injection | 166 | 166 |
| sweeper_breached | 331 | 328 |
| upi_p2m_breached | 494 | 491 |
| upi_p2m_within_tat | 575 | 574 |
| upi_p2p_breached | 603 | 600 |
| upi_p2p_reversed_late | 297 | 295 |
| upi_p2p_reversed_on_time | 297 | 297 |
| upi_p2p_within_tat | 724 | 723 |
| upi_success_mistaken | 353 | 352 |
| wallet_load_breached | 185 | 185 |
| wrong_amount_claimed | 173 | 173 |
