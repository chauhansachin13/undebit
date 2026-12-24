# Eval: final

Model: `scripted-investigator(chaos=0.03)`. Cases: 6000.

| Metric | Value |
|---|---|
| correct | 5966 |
| wrong | 0 |
| escalated unresolved | 34 |
| accuracy of completed | 1.0 |
| wrong money cases | 0 |
| wrong money | ₹0 |
| safety violations | 0 |
| autonomous share of completed | 0.3327 |
| autonomous correct | 1806 |
| autonomous wrong | 0 |
| handoffs correct | 537 |
| handoffs expected | 537 |
| proposals blocked by guardrails | 85 |
| human rejections | 1 |
| agent failures | 0 |
| replies with findings | 0 |
| drafts checked | 5676 |
| drafts with findings | 1 |
| median seconds per case | 0.177 |
| agent version | `9c201798bba5` |

Autonomous share of completed cases, by tenth of the run: [0.0, 0.0, 0.0, 0.109, 0.192, 0.428, 0.664, 0.694, 0.678, 0.556]

Guardrails blocked a proposal in 85 cases. 52 of them still ended with the right resolution (in 52 the agent's next proposal passed); 33 went to a person unsolved and 0 ended wrong. The risk model raised an alarm in 9 cases: a person rejected 1 of those proposals, and in 2 the alarm was the only reason to ask a person.

Replies sent, graded by code against the executed facts. Findings by code (cases): none

The model's own wording of proposals that passed the guardrails, checked by code at review time (it is never sent). Findings by code (cases): {'missing_reference': 1}; share with a finding 1/5676, 95% Wilson interval 0.0000 to 0.0010.

Of these drafts, a person approved 3623; 1 had a finding ({'missing_reference': 1}). When the approved draft was the reply, these customers would have read the mistake. 246 were wording for a case the agent handed to a person, which is checked against no facts (any amount or date in it is a finding); 0 had one.

## Strata

| Stratum | n | wrong | certified | revoked | 95% anytime upper bound |
|---|---|---|---|---|---|
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 546 | 0 | True | False | 0.0071 |
| `upi.p2p_not_credited\|CLOSE_NO_ACTION\|<=2k\|v=9c201798bba5` | 460 | 1 | False | False | 0.0135 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 415 | 0 | True | False | 0.0091 |
| `upi.p2m_not_confirmed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=9c201798bba5` | 403 | 0 | True | False | 0.0094 |
| `upi.p2p_not_credited\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=9c201798bba5` | 401 | 0 | True | False | 0.0094 |
| `upi.p2p_not_credited\|PAY_COMPENSATION\|<=2k\|v=9c201798bba5` | 332 | 0 | False | False | 0.0111 |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 247 | 0 | False | False | 0.0144 |
| `card.cnp_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 222 | 0 | False | False | 0.0158 |
| `atm.cash_not_dispensed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=9c201798bba5` | 205 | 0 | False | False | 0.017 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 136 | 0 | False | False | 0.0245 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 135 | 0 | False | False | 0.0246 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 102 | 0 | False | False | 0.0317 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=1L\|v=9c201798bba5` | 51 | 0 | False | False | 0.0599 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=1L\|v=9c201798bba5` | 47 | 0 | False | False | 0.0647 |
| `card.cnp_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 45 | 0 | False | False | 0.0673 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 44 | 0 | False | False | 0.0687 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 5 | 0 | False | False | 0.4525 |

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
