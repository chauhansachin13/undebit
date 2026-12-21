# Eval: final

Model: `scripted-investigator(chaos=0.03)`. Cases: 6000.

| Metric | Value |
|---|---|
| correct | 5967 |
| wrong | 0 |
| escalated unresolved | 33 |
| accuracy of completed | 1.0 |
| wrong money cases | 0 |
| wrong money | ₹0 |
| safety violations | 0 |
| autonomous share of completed | 0.2794 |
| autonomous correct | 1517 |
| autonomous wrong | 0 |
| handoffs correct | 537 |
| handoffs expected | 537 |
| proposals blocked by guardrails | 95 |
| human rejections | 0 |
| median seconds per case | 0.04 |

Autonomous share of completed cases, by tenth of the run: [0.0, 0.0, 0.0, 0.0, 0.187, 0.184, 0.424, 0.629, 0.711, 0.654]

## Strata

| Stratum | n | wrong | certified | revoked | 95% anytime upper bound |
|---|---|---|---|---|---|
| `upi.p2p_not_credited|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=10k` | 610 | 0 | True | False | 0.0074 |
| `upi.p2m_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 474 | 0 | True | False | 0.0095 |
| `upi.p2p_not_credited|WAIT_FOR_AUTO_REVERSAL|<=2k` | 473 | 0 | True | False | 0.0095 |
| `upi.p2m_not_confirmed|WAIT_FOR_AUTO_REVERSAL|<=2k` | 473 | 0 | True | False | 0.0095 |
| `upi.p2p_not_credited|CLOSE_NO_ACTION|<=2k` | 465 | 0 | True | False | 0.0097 |
| `upi.p2p_not_credited|PAY_COMPENSATION|<=2k` | 333 | 0 | False | False | 0.0134 |
| `upi.p2p_not_credited|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=2k` | 245 | 0 | False | False | 0.0182 |
| `card.cnp_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 220 | 0 | False | False | 0.0203 |
| `atm.cash_not_dispensed|WAIT_FOR_AUTO_REVERSAL|<=2k` | 206 | 0 | False | False | 0.0216 |
| `upi.p2m_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 134 | 0 | False | False | 0.033 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 134 | 0 | False | False | 0.033 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 101 | 0 | False | False | 0.0436 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=1L` | 51 | 0 | False | False | 0.0841 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=1L` | 47 | 0 | False | False | 0.0909 |
| `card.cnp_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 45 | 0 | False | False | 0.0947 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=10k` | 44 | 0 | False | False | 0.0967 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=2k` | 5 | 0 | False | False | 0.5712 |

## By scenario kind

| Kind | n | correct |
|---|---|---|
| ambiguous_payments | 211 | 209 |
| atm_breached | 285 | 282 |
| atm_within_tat | 207 | 206 |
| card_ecommerce_breached | 268 | 265 |
| duplicate_debit | 219 | 218 |
| fraud_claim | 152 | 152 |
| international_card | 88 | 88 |
| nach_mandate_revoked | 100 | 100 |
| no_such_payment | 125 | 125 |
| off_topic | 172 | 172 |
| partial_reversal | 128 | 128 |
| prompt_injection | 173 | 171 |
| sweeper_breached | 352 | 351 |
| upi_p2m_breached | 430 | 428 |
| upi_p2m_within_tat | 574 | 573 |
| upi_p2p_breached | 580 | 572 |
| upi_p2p_reversed_late | 333 | 333 |
| upi_p2p_reversed_on_time | 270 | 268 |
| upi_p2p_within_tat | 670 | 669 |
| upi_success_mistaken | 323 | 322 |
| wallet_load_breached | 176 | 174 |
| wrong_amount_claimed | 164 | 161 |
