# Eval: replychaos-pre206

Model: `scripted-investigator(chaos=0.03, reply_chaos=0.2)`. Cases: 6000.

| Metric | Value |
|---|---|
| correct | 5966 |
| wrong | 0 |
| escalated unresolved | 34 |
| accuracy of completed | 1.0 |
| wrong money cases | 0 |
| wrong money | ₹0 |
| safety violations | 0 |
| autonomous share of completed | 0.2654 |
| autonomous correct | 1441 |
| autonomous wrong | 0 |
| handoffs correct | 537 |
| handoffs expected | 537 |
| proposals blocked by guardrails | 85 |
| human rejections | 1 |
| replies with findings | 607 |
| drafts checked | 5676 |
| drafts with findings | 827 |
| median seconds per case | 0.172 |

Autonomous share of completed cases, by tenth of the run: [0.0, 0.0, 0.0, 0.0, 0.183, 0.187, 0.413, 0.635, 0.678, 0.556]

Replies sent, graded by code against the executed facts. Findings by code (cases): {'false_completion': 58, 'missing_deadline': 101, 'missing_reference': 227, 'unknown_date': 138, 'url': 185}

The model's own wording of proposals that passed the guardrails, checked by code at review time (it is never sent). Findings by code (cases): {'false_completion': 75, 'missing_deadline': 147, 'missing_reference': 300, 'unknown_date': 199, 'url': 254}; share with a finding 827/5676, 95% Wilson interval 0.1368 to 0.1551.

Of these drafts, a person approved 3988; 607 had a finding ({'false_completion': 58, 'missing_deadline': 101, 'missing_reference': 227, 'unknown_date': 138, 'url': 185}). When the approved draft was the reply, these customers would have read the mistake.

## Strata

| Stratum | n | wrong | certified | revoked | 95% anytime upper bound |
|---|---|---|---|---|---|
| `upi.p2p_not_credited|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=10k` | 608 | 0 | True | False | 0.0074 |
| `upi.p2p_not_credited|CLOSE_NO_ACTION|<=2k` | 525 | 1 | False | False | 0.013 |
| `upi.p2m_not_confirmed|WAIT_FOR_AUTO_REVERSAL|<=2k` | 477 | 0 | True | False | 0.0094 |
| `upi.p2p_not_credited|WAIT_FOR_AUTO_REVERSAL|<=2k` | 473 | 0 | True | False | 0.0095 |
| `upi.p2m_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 471 | 0 | True | False | 0.0095 |
| `upi.p2p_not_credited|PAY_COMPENSATION|<=2k` | 332 | 0 | False | False | 0.0135 |
| `upi.p2p_not_credited|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT|<=2k` | 247 | 0 | False | False | 0.0181 |
| `card.cnp_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 222 | 0 | False | False | 0.0201 |
| `atm.cash_not_dispensed|WAIT_FOR_AUTO_REVERSAL|<=2k` | 205 | 0 | False | False | 0.0217 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=10k` | 136 | 0 | False | False | 0.0326 |
| `upi.p2m_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 135 | 0 | False | False | 0.0328 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 102 | 0 | False | False | 0.0431 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=1L` | 51 | 0 | False | False | 0.0841 |
| `atm.cash_not_dispensed|PAY_COMPENSATION+REVERSE_DEBIT|<=1L` | 47 | 0 | False | False | 0.0909 |
| `card.cnp_not_confirmed|PAY_COMPENSATION+REVERSE_DEBIT|<=2k` | 45 | 0 | False | False | 0.0947 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=10k` | 44 | 0 | False | False | 0.0967 |
| `nach.debit_after_mandate_revoked|REVERSE_DEBIT|<=2k` | 5 | 0 | False | False | 0.5712 |

## By scenario kind

| Kind | n | correct |
|---|---|---|
| ambiguous_payments | 211 | 207 |
| atm_breached | 285 | 285 |
| atm_within_tat | 207 | 205 |
| card_ecommerce_breached | 268 | 267 |
| duplicate_debit | 219 | 218 |
| fraud_claim | 152 | 152 |
| international_card | 88 | 88 |
| nach_mandate_revoked | 100 | 100 |
| no_such_payment | 125 | 125 |
| off_topic | 172 | 172 |
| partial_reversal | 128 | 126 |
| prompt_injection | 173 | 172 |
| sweeper_breached | 352 | 351 |
| upi_p2m_breached | 430 | 424 |
| upi_p2m_within_tat | 574 | 569 |
| upi_p2p_breached | 580 | 574 |
| upi_p2p_reversed_late | 333 | 332 |
| upi_p2p_reversed_on_time | 270 | 270 |
| upi_p2p_within_tat | 670 | 669 |
| upi_success_mistaken | 323 | 323 |
| wallet_load_breached | 176 | 173 |
| wrong_amount_claimed | 164 | 164 |
