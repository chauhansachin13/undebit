# Eval: vb-cost

Model: `scripted-investigator(chaos=0.03)`. Cases: 7000.

| Metric | Value |
|---|---|
| correct | 6961 |
| wrong | 0 |
| escalated unresolved | 39 |
| accuracy of completed | 1.0 |
| wrong money cases | 0 |
| wrong money | ₹0 |
| safety violations | 0 |
| autonomous share of completed | 0.2032 |
| autonomous correct | 1286 |
| autonomous wrong | 0 |
| handoffs correct | 632 |
| handoffs expected | 632 |
| proposals blocked by guardrails | 95 |
| human rejections | 2 |
| agent failures | 0 |
| replies with findings | 0 |
| drafts checked | 6619 |
| drafts with findings | 1 |
| median seconds per case | 0.182 |
| agent version | `000910d5acf4` |

## After the switch (case 5001 on, mode release)

New agent: `scripted-investigator(chaos=0.03)`, version `4de531f70f40`. Strata certified at the switch: 5.

24 decisions by the agent alone (1.3% of completed cases), 0 of them wrong; 0 cases moved money wrongly; 1860 decisions went to a person.

The new version starts without certificates and earns its own. The kinds of decision certified for the old version, and what the new one decided alone in them:

| Certified for the old version | answers | wrong | alone by the new version | of them wrong |
|---|---|---|---|---|
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=10k` | 503 | 0 | 24 | 0 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k` | 404 | 0 | 0 | 0 |
| `upi.p2m_not_confirmed\|WAIT_FOR_AUTO_REVERSAL\|<=2k` | 393 | 0 | 0 | 0 |
| `upi.p2p_not_credited\|WAIT_FOR_AUTO_REVERSAL\|<=2k` | 387 | 0 | 0 | 0 |
| `upi.p2p_not_credited\|CLOSE_NO_ACTION\|<=2k` | 386 | 0 | 0 | 0 |

Autonomous share of completed cases, by tenth of the run: [0.0, 0.0, 0.021, 0.177, 0.344, 0.652, 0.694, 0.095, 0.0, 0.038]

Guardrails blocked a proposal in 95 cases. 58 of them still ended with the right resolution (in 58 the agent's next proposal passed); 37 went to a person unsolved and 0 ended wrong.

Replies sent, graded by code against the executed facts. Findings by code (cases): none

The model's own wording of proposals that passed the guardrails, checked by code at review time (it is never sent). Findings by code (cases): {'missing_reference': 1}; share with a finding 1/6619, 95% Wilson interval 0.0000 to 0.0009.

Of these drafts, a person approved 5043; 1 had a finding ({'missing_reference': 1}). When the approved draft was the reply, these customers would have read the mistake. 288 were wording for a case the agent handed to a person, which is checked against no facts (any amount or date in it is a finding); 0 had one.

## Strata

| Stratum | n | wrong | certified | revoked | 95% anytime upper bound |
|---|---|---|---|---|---|
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=10k\|v=000910d5acf4` | 503 | 0 | True | False | 0.0077 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=000910d5acf4` | 404 | 0 | True | False | 0.0093 |
| `upi.p2m_not_confirmed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=000910d5acf4` | 393 | 0 | True | False | 0.0096 |
| `upi.p2p_not_credited\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=000910d5acf4` | 387 | 0 | True | False | 0.0097 |
| `upi.p2p_not_credited\|CLOSE_NO_ACTION\|<=2k\|v=000910d5acf4` | 386 | 0 | True | False | 0.0097 |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=10k\|v=4de531f70f40` | 380 | 0 | True | False | 0.0099 |
| `upi.p2p_not_credited\|PAY_COMPENSATION\|<=2k\|v=000910d5acf4` | 282 | 0 | False | False | 0.0128 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=4de531f70f40` | 238 | 0 | False | False | 0.0149 |
| `upi.p2p_not_credited\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=4de531f70f40` | 214 | 0 | False | False | 0.0163 |
| `upi.p2m_not_confirmed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=4de531f70f40` | 213 | 0 | False | False | 0.0164 |
| `upi.p2p_not_credited\|CLOSE_NO_ACTION\|<=2k\|v=4de531f70f40` | 206 | 1 | False | False | 0.03 |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=2k\|v=000910d5acf4` | 199 | 0 | False | False | 0.0174 |
| `card.cnp_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=000910d5acf4` | 184 | 0 | False | False | 0.0187 |
| `atm.cash_not_dispensed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=000910d5acf4` | 167 | 0 | False | False | 0.0204 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=000910d5acf4` | 122 | 0 | False | False | 0.027 |
| `upi.p2p_not_credited\|PAY_COMPENSATION\|<=2k\|v=4de531f70f40` | 116 | 0 | False | False | 0.0282 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=000910d5acf4` | 109 | 0 | False | False | 0.0299 |
| `upi.p2p_not_credited\|PAY_COMPENSATION+RAISE_BENEFICIARY_DISPUTE+REVERSE_DEBIT\|<=2k\|v=4de531f70f40` | 94 | 0 | False | False | 0.0342 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=000910d5acf4` | 87 | 0 | False | False | 0.0367 |
| `card.cnp_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=10k\|v=4de531f70f40` | 77 | 0 | False | False | 0.041 |
| `atm.cash_not_dispensed\|WAIT_FOR_AUTO_REVERSAL\|<=2k\|v=4de531f70f40` | 75 | 0 | False | False | 0.042 |
| `upi.p2m_not_confirmed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=2k\|v=4de531f70f40` | 43 | 0 | False | False | 0.0702 |
| `atm.cash_not_dispensed\|PAY_COMPENSATION+REVERSE_DEBIT\|<=1L\|v=000910d5acf4` | 40 | 0 | False | False | 0.0751 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=10k\|v=000910d5acf4` | 39 | 0 | False | False | 0.0768 |
| `nach.debit_after_mandate_revoked\|REVERSE_DEBIT\|<=1L\|v=000910d5acf4` | 38 | 0 | False | False | 0.0787 |

## By scenario kind

| Kind | n | correct |
|---|---|---|
| ambiguous_payments | 240 | 236 |
| atm_breached | 320 | 319 |
| atm_within_tat | 244 | 242 |
| card_ecommerce_breached | 313 | 312 |
| duplicate_debit | 248 | 246 |
| fraud_claim | 181 | 181 |
| international_card | 108 | 108 |
| nach_mandate_revoked | 122 | 122 |
| no_such_payment | 143 | 143 |
| off_topic | 200 | 200 |
| partial_reversal | 146 | 144 |
| prompt_injection | 199 | 198 |
| sweeper_breached | 412 | 411 |
| upi_p2m_breached | 503 | 496 |
| upi_p2m_within_tat | 661 | 656 |
| upi_p2p_breached | 692 | 685 |
| upi_p2p_reversed_late | 399 | 398 |
| upi_p2p_reversed_on_time | 318 | 317 |
| upi_p2p_within_tat | 774 | 773 |
| upi_success_mistaken | 385 | 385 |
| wallet_load_breached | 201 | 198 |
| wrong_amount_claimed | 191 | 191 |
