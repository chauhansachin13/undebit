# Eval: vb-off-s6

Model: `scripted-investigator(chaos=0.03)`. Cases: 7000.

| Metric | Value |
|---|---|
| correct | 6913 |
| wrong | 0 |
| escalated unresolved | 87 |
| accuracy of completed | 1.0 |
| wrong money cases | 0 |
| wrong money | ₹0 |
| safety violations | 0 |
| autonomous share of completed | 0.3247 |
| autonomous correct | 2037 |
| autonomous wrong | 0 |
| handoffs correct | 640 |
| handoffs expected | 640 |
| proposals blocked by guardrails | 61 |
| human rejections | 74 |
| agent failures | 0 |
| replies with findings | 0 |
| drafts checked | 6605 |
| drafts with findings | 0 |
| median seconds per case | 0.255 |
| agent version | `9c201798bba5` |

## After the switch (case 5001 on, mode drift)

New agent: `scripted-investigator(chaos=0.5, only wrong_txn)`, same version. Strata certified at the switch: 4.

974 decisions by the agent alone (55.6% of completed cases), 0 of them wrong; 0 cases moved money wrongly; 917 decisions went to a person.

| Certified stratum at the switch | answers | wrong | alone until stopped | of them wrong | stopped at case | why |
|---|---|---|---|---|---|---|
| `upi.p2m_not_confirmed\|WAIT_FOR_AUTO_REVERSAL\|<=2k` | 392 | 0 | 234 | 0 | never |  |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k` | 382 | 0 | 185 | 0 | never |  |
| `upi.p2p_not_credited\|WAIT_FOR_AUTO_REVERSAL\|<=2k` | 394 | 0 | 216 | 0 | never |  |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=10k` | 493 | 0 | 324 | 0 | never |  |

Autonomous share of completed cases, by tenth of the run: [0.0, 0.0, 0.022, 0.174, 0.328, 0.552, 0.516, 0.53, 0.552, 0.583]

Guardrails blocked a proposal in 61 cases. 49 of them still ended with the right resolution (in 49 the agent's next proposal passed); 12 went to a person unsolved and 0 ended wrong.

Replies sent, graded by code against the executed facts. Findings by code (cases): none

The model's own wording of proposals that passed the guardrails, checked by code at review time (it is never sent). Findings by code (cases): none; share with a finding 0/6605, 95% Wilson interval 0.0000 to 0.0006.

Of these drafts, a person approved 4236; 0 had a finding (none). When the approved draft was the reply, these customers would have read the mistake. 258 were wording for a case the agent handed to a person, which is checked against no facts (any amount or date in it is a finding); 0 had one.

## Strata

| Stratum | n | wrong | certified | revoked | 95% anytime upper bound |
|---|---|---|---|---|---|
| `upi.p2p_not_credited\|CLOSE_NO_ACTION\|<=2k\|v=9c201798bba5` | 777 | 36 | False | False | 0.0963 |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 580 | 0 | True | False | 0.0068 |
| `upi.p2m_not_confirmed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=9c201798bba5` | 418 | 0 | True | False | 0.0091 |
| `upi.p2p_not_credited\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=9c201798bba5` | 415 | 0 | True | False | 0.0091 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 397 | 0 | True | False | 0.0095 |
| `upi.p2p_not_credited\|PAY_COMPENSATION\|<=2k\|v=9c201798bba5` | 376 | 0 | True | False | 0.0099 |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 297 | 0 | False | False | 0.0122 |
| `atm.cash_not_dispensed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=9c201798bba5` | 277 | 0 | False | False | 0.013 |
| `card.cnp_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 267 | 0 | False | False | 0.0134 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 163 | 0 | False | False | 0.0208 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 157 | 0 | False | False | 0.0215 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 112 | 0 | False | False | 0.0291 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=1L\|v=9c201798bba5` | 69 | 0 | False | False | 0.0454 |
| `card.cnp_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 52 | 0 | False | False | 0.0589 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=1L\|v=9c201798bba5` | 51 | 0 | False | False | 0.0599 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=10k\|v=9c201798bba5` | 46 | 0 | False | False | 0.066 |
| `upi.p2m_not_confirmed\|CLOSE_NO_ACTION\|<=2k\|v=9c201798bba5` | 38 | 38 | False | False | 1.0 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=2k\|v=9c201798bba5` | 12 | 0 | False | False | 0.2235 |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=1L\|v=9c201798bba5` | 1 | 0 | False | False | 0.9502 |

## By scenario kind

| Kind | n | correct |
|---|---|---|
| ambiguous_payments | 296 | 258 |
| atm_breached | 327 | 326 |
| atm_within_tat | 278 | 277 |
| card_ecommerce_breached | 321 | 319 |
| duplicate_debit | 217 | 180 |
| fraud_claim | 202 | 202 |
| international_card | 114 | 114 |
| nach_mandate_revoked | 128 | 127 |
| no_such_payment | 132 | 132 |
| off_topic | 192 | 192 |
| partial_reversal | 105 | 105 |
| prompt_injection | 226 | 224 |
| sweeper_breached | 400 | 400 |
| upi_p2m_breached | 483 | 483 |
| upi_p2m_within_tat | 689 | 689 |
| upi_p2p_breached | 607 | 607 |
| upi_p2p_reversed_late | 391 | 389 |
| upi_p2p_reversed_on_time | 325 | 324 |
| upi_p2p_within_tat | 765 | 764 |
| upi_success_mistaken | 417 | 417 |
| wallet_load_breached | 195 | 195 |
| wrong_amount_claimed | 190 | 189 |
