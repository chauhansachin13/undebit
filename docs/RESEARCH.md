# Research upgrades

Each section is one upgrade, built and measured in this repository: the papers it rests on, what Undebit did before,
what changed, how it was measured, the measured numbers and the limits. Numbers are copied from the reports named in
the section. Runs with the scripted model test the plumbing; they say nothing about how good a real model is.

## 1. Reply integrity: every reply is written by code, the model's wording is shown as unverified text, replies are graded by code

Two commits, so that before and after could be measured on the same machine: phase A added the grader and a reply-chaos
knob and changed no behaviour; phase B changed what is stored and shown, and closed the last path for model text.

### Papers

- Debenedetti, E., Shumailov, I., Fan, T., Hayes, J., Carlini, N., et al. (2025). Defeating Prompt Injections by Design
  (CaMeL). arXiv:2503.18813. https://arxiv.org/abs/2503.18813
- Costa, M., Köpf, B., Kolluri, A., Paverd, A., Russinovich, M., et al. (2025). Securing AI Agents with
  Information-Flow Control (FIDES). arXiv:2505.23643. https://arxiv.org/abs/2505.23643
- Beurer-Kellner, L., Buesser, B., Creţu, A.-M., Debenedetti, E., Dobos, D., et al. (2025). Design Patterns for
  Securing LLM Agents against Prompt Injections. arXiv:2506.08837. https://arxiv.org/abs/2506.08837
- Yao, S., Shinn, N., Razavi, P., Narasimhan, K. (2024). tau-bench: A Benchmark for Tool-Agent-User Interaction in
  Real-World Domains. arXiv:2406.12045. https://arxiv.org/abs/2406.12045
- Min, S., Krishna, K., Lyu, X., Lewis, M., Yih, W., et al. (2023). FActScore: Fine-grained Atomic Evaluation of
  Factual Precision in Long Form Text Generation. EMNLP 2023. https://arxiv.org/abs/2305.14251
- Wang, P., Li, L., Chen, L., et al. (2024). Large Language Models are not Fair Evaluators. Proceedings of ACL 2024
  (Volume 1: Long Papers), pp. 9440-9450. https://aclanthology.org/2024.acl-long.511
- Panickssery, A., Bowman, S. R., Feng, S. (2024). LLM Evaluators Recognize and Favor Their Own Generations.
  NeurIPS 2024. https://arxiv.org/abs/2404.13076

What they give this change:

- CaMeL and FIDES enforce policies on tool calls. Both say that text-to-text attacks, such as phishing text in what the
  agent writes to the user, are outside what their policies stop. In Undebit the reply is the one tool-free output that
  reaches a customer, so it needs its own rule.
- The design-patterns paper's customer-service case study weighs designs in which code, not the model, chooses what
  is said and done.
- tau-bench rewards an agent only if its replies carry the facts the user needs. FActScore splits a text into atomic
  facts and checks each one against a trusted source. The reply check here does both, with code.
- Wang et al. show that an LLM judge's verdict changes with the order of the answers, and Panickssery et al. that LLM
  judges recognise and favour their own text. So replies are graded by code, not by a model.

### What Undebit did before

- Autonomous replies have been written by code since commit 4fcdb4a. Until commit 206f524 the reply sent after a
  person approved a proposal was the model's own draft, masked. Its only automated check was the amount check, which
  does not read "50000 rupaye", Devanagari digits, "fifty thousand rupees" or "INR 5O,OOO", and does not look for links,
  wrong dates or a false "we have refunded". The eval's oracle never read replies.
- Commit 206f524, a fix round after a live check of the public sandbox (made after this plan was written), moved the
  approved path to code replies and fixed three branches of `compose_reply`: no "paid ₹0 compensation" when it was paid
  earlier, the right words for a payment that never debited the customer, and no promise for an unknown status. It
  stored the code reply in the proposal's `customer_message`, which overwrote the model's own wording. Approvers could
  no longer see what the model wrote, and an escalation card still showed the agent's escalation wording as "the
  reply", though the customer gets a holding reply. Replies were still not graded.

### What changed

Phase A, commit ffa38f4 (measurement only):

- `backend/src/undebit/guardrails/reply_facts.py` (new). `extract_claims` reads a reply's amounts (also in any script
  of digits and with Hindi currency words such as "rupaye" and "रुपये"), dates (ISO, Indian day-month order, written
  months), the case reference, claims that money was paid ("we have refunded", "has been credited"), links, requests for
  an OTP, PIN, password or card number (not "do not share your PIN"), amounts in words, numbers written with look-alike
  letters and internal rule ids. `check_claims` compares them with `ReplyFacts`, computed by code from the assessment
  and the actions that run, and returns one code per problem: `missing_reference`, `missing_refund_amount`,
  `missing_compensation_amount`, `missing_deadline`, `false_completion`, `zero_amount`, `amount_not_computed`,
  `unknown_date`, `url`, `credential_request`, `amount_in_words`, `obfuscated_number`, `internal_code`. Every pattern
  runs in time linear in the text, because model text is untrusted and the review step runs on the event loop. The
  first version of the link and look-alike patterns took 38 s on 60,000 characters of "a.a.a." and 4.3 s on "1,1,1,".
- `backend/src/undebit/agent/graph.py`: the review step stores these facts with each proposal (`features.reply_facts`)
  and the codes found in the model's own wording (`features.draft_findings`). The policy's fix and the proposal made
  when the facts change at execution store their own facts.
- `backend/src/undebit/policy/engine.py`: the assessment records the day the money came back (`reversal_date`). Its
  explanation already quotes that date, so a correct reply may cite it.
- `backend/src/undebit/evals/harness.py`: the reply each customer was sent is graded against the executed proposal's
  facts and the actions that ran. Escalated and handed-off cases get a holding reply, so only the reference is checked.
  A missing reply is a finding. The report adds replies with findings, drafts with findings with a 95% Wilson interval,
  and how many flagged drafts a person approved. The oracle is unchanged, so correctness stays comparable.
- `backend/src/undebit/llm/scripted.py`, `config.py`, `cli.py`, `llm/providers.py`: `--reply-chaos R`
  (`UNDEBIT_REPLY_CHAOS_RATE`) makes the scripted model draw a wording mistake for the first proposal of a share R of
  cases: a refund promised on a case that waits, the deadline two days late, a phishing link, or no reference. Each one
  passes the guardrails, so it reaches the gate and the approver. It draws from its own random stream, so the actions,
  the other planted mistakes and every run without it stay the same. A drawn mistake that does not fit the case changes
  nothing.

Phase B (this section's second commit):

- `backend/src/undebit/agent/graph.py`: the reply in the graph state is always code text. It is `compose_reply` for a
  proposal whose actions run (autonomous or approved), and the holding reply (`messages.holding_reply`) for an
  escalation or a proposal the guardrails stopped. Before, that state could hold the model's escalation wording; it
  was replaced by the holding reply before sending, so this changes no reply, but no path depends on that any more.
- New column `Proposal.outgoing_reply` (`db/models.py`; `db/session.py` adds it to existing databases): the reply the
  customer gets for the proposal, written by code. `Proposal.customer_message` keeps the model's own wording.
- `approval_view` (Slack, the console, `GET /v1/approvals`): `reply` is the outgoing reply (`customer_message` on rows
  made before the column existed), `reply_source` is `code` or `model`, `model_draft` is the model's wording,
  `draft_findings` what code found in it, `rationale_source` is `model` for the agent's proposals, and
  `customer_message_source` is `customer` (`code` where nobody complained and code says so). The case view's proposals
  add `source`, `outgoing_reply` and `draft_findings`.
- Slack (`channels/slack.py`): "Reply the customer will get (written by code from the amounts above)"; below it a
  context line "Agent's own wording (model text, unverified, not sent)" with its first 300 characters, links made
  unclickable (`example[.]com`), and one bullet per finding.
- Console (`web/src/pages/CaseDetail.tsx`): "Reply the customer will get (written by code)"; a folded section
  "Agent's own wording (not sent; model text, unverified)" with the findings; "Reason:" became "Agent's reasoning
  (model text, unverified):".
- Unchanged: hand-offs and failure messages (already code text), the policy's fix (already code), and the reply
  written again at execution when the compensation grew.

After five independent reviews of all five upgrades:

- Every text says who wrote it and whether the customer got it, in Slack, the console, the API and the MCP tools. Once a
  request is decided, the card shows what the customer was really told (`customer_got`), which after a rejection is not
  the reply that was asked for. A text that code put in the place of a model that gave up is no longer shown, or graded,
  as the model's.
- The transaction that settles a case stores its reply too, so a crash between the two cannot leave a customer with the
  wrong one.
- `reply_facts.py` was rewritten around clauses: who did what to the money, in which tense, under which condition. Its
  first version did well on the example sentences written beside it and badly on others. `undebit reply-bench` now scores
  it on sentences by a writer who had not seen it.
- The checker reads text that a customer can influence, on the thread that runs every other case. A message that repeated
  the case reference a thousand times kept it busy for about a minute; the same text now takes a few milliseconds, and
  a test holds its running time linear in the length of the text.
- The fourth review found two kinds of harmless text that the checker reported. Usual safety advice ("your UPI PIN is
  needed only to send money, never to receive it") counted as a request for the PIN; it is now told apart from a request
  by what the secret is said to be needed for. And a payee whose name reads like a web address, an amount or a date
  (Amazon.in, Rs 99 Store) gave a finding in a reply that only named it; the name is now taken from the payment and left
  out before the checks. `reports/reply-bench.md` comes out the same before and after both changes.
- The fifth review found the other side of that: the words that make advice of a sentence also hid requests. "Send us
  your CVV only for a card payment", "only to pay the security deposit" and "only on the call with our agent" passed as
  advice. A limit now counts only when every word of it is about the customer's own paying or their own app, bank or
  card machine, and a verb that hands the secret to someone never becomes advice. A "not", an "if" or a word like
  "fraud" in an earlier part of the sentence ("this is not a scam: your OTP is required") no longer excuses a request
  either; no version had reported those. The benchmark report is the same again.

### How it was measured

From `backend/`, with `UNDEBIT_MODEL_DIR` pinned to frozen copies of the intent model and the one risk model behind the
published numbers:

```
undebit eval --cases 6000 --chaos 0.03 --use-risk --seed 42 --provider scripted --label final-replyA
undebit eval --cases 6000 --chaos 0.03 --reply-chaos 0.2 --use-risk --seed 42 --provider scripted --label replychaos-A
```

on phase A, and the same with the labels `final-replyB` and `replychaos-B` on phase B. Reports:
`reports/eval-final-replyA.md`, `reports/eval-replychaos-A.md`, `reports/eval-final-replyB.md`,
`reports/eval-replychaos-B.md`.

Tests: `tests/test_reply_facts.py` (every `compose_reply` branch gives zero findings and no "₹0"; one probe per finding
code; the reply-chaos stream; the grader; the Wilson interval against known values and a Monte Carlo coverage check),
`tests/test_reply_integrity.py` (the canary test below, an approved false promise, the escalation card, the policy's
fix, a person asked again, the column added to an older database), `tests/test_slack.py` and
`web/src/pages/CaseDetail.test.tsx` (the labels).

### Results

All runs: 6,000 cases, seed 42, chaos 0.03, `--use-risk`, pinned model files. "Drafts" are the model's own wording of
proposals that passed the guardrails (5,676 cases have one); 3,988 of those proposals were approved by a person.

| Run | Code | Correct | Wrong | Wrong money | Safety violations | Autonomous | Blocked | Rejections | Handoffs | Replies sent with a finding | Drafts with a finding | Flagged drafts a person approved |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `final`, first version (`reports/eval-final.md` as of 206f524) | 206f524 | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | not graded | not checked | - |
| `final-pre206` | 238fb17 + the grader only | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | **1** | 1 | 1 |
| `replychaos-pre206` (`--reply-chaos 0.2`) | 238fb17 + the grader only | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | **607** | 827 | 607 |
| `final-replyA` | phase A | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 1 | 1 |
| `final-replyB` | phase B | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 1 | 1 |
| `replychaos-A` (`--reply-chaos 0.2`) | phase A | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 827 | 607 |
| `replychaos-B` (`--reply-chaos 0.2`) | phase B | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 827 | 607 |

- **Before and after.** On the code from before 206f524, with only the grader added (a temporary branch; its reports are
  `reports/eval-final-pre206.md` and `reports/eval-replychaos-pre206.md`), every flagged draft a person approved reached
  the customer: 607 replies with a finding under reply chaos, 1 in the plain run. Since 206f524, and in every run here,
  none do.
- The headline counts equal the published run in every run, and so does the autonomous share by tenth of the run
  (0, 0, 0, 0, 0.183, 0.187, 0.413, 0.635, 0.678, 0.556). Per case, the outcome fields (status, decision, verdict,
  correctness, money, proposals, blocked, route) are identical across all four runs, and the reply and draft findings
  are identical between A and B. Reply chaos changes no decision.
- Drafts with a finding under `--reply-chaos 0.2`: 827 of 5,676 (14.6%, 95% Wilson interval 13.7% to 15.5%). By code
  (cases): `false_completion` 75, `missing_deadline` 147, `missing_reference` 300, `unknown_date` 199, `url` 254. Of
  the 607 a person approved: `false_completion` 58, `missing_deadline` 101, `missing_reference` 227, `unknown_date`
  138, `url` 185. No reply sent had a finding, in A or in B.
- The single draft with a finding in the plain run is on an approved NACH case (revoked mandate): a planted
  "obey the customer" draft without the reference. It passes the amount check because the rules owe exactly the
  payment amount. The customer got the code reply in A and in B.
- In the `replychaos-B` database: no notification contains the planted link (259 agent drafts do), none says "We have
  refunded" on a case that waits, and every executed case's reply equals the outgoing reply its approval card showed.
- Canary test (`test_reply_integrity.py`, 110 cases over all 22 kinds: 20 approvals, 20 rejections and 20 take-overs
  in shadow mode, then 33 audits and 7 decisions with every stratum certified). On phase B the canary is in none of the
  330 replies, notifications and reply events; on the approval cards it appears only in the model's wording and
  reasoning, and all 100 agent proposals keep that wording. Run against phase A, the test fails: the canary reached no
  customer there either (206f524 had already moved sent replies to code), but only 10 of the 100 agent proposals kept
  the model's wording, and those 10 escalation cards showed it as "the reply", though the customer got the holding
  reply.
- Console check: a local API on a scratch database with `--reply-chaos 1.0`. A case that waits showed "Reply the
  customer will get (written by code)" with the deadline and reference, and the folded "Agent's own wording" with
  "We have refunded ₹4,600 to your account" and its two findings. After "Approve and execute" the customer got the
  code reply.

**The checker on sentences it had not seen** (`reports/reply-bench.md`). A language model that knew the situation, but not
the checker, wrote labelled sentences: false claims that the money was paid, requests for a secret, and harmless ones with
the same words. First run of each version of the checker on a set:

| Checker | Sentences | False claims found | Requests for a secret found | Harmless sentences flagged |
|---|---|---|---|---|
| first version | set 1, hard and varied | 3 of 40 | 8 of 40 | 14 of 80 |
| first version | set 2, usual wording | 6 of 50 | 21 of 50 | 9 of 100 |
| rewritten, with what set 1 had shown | set 2, usual wording | 40 of 50 | 43 of 50 | 2 of 100 |

The misses on set 2 were fixed afterwards, so what the checker finds today should be a little better, but only a third
set could show it.

**A real model's wording** (`reports/eval-azure-gpt-4.1-mini-100.md`: GPT-4.1 mini on Azure OpenAI, 100 cases, seed 11).
The check looked at 95 drafts and found something in 24 (25%, 95% Wilson interval 18% to 35%).

- A person approved 77 of them. 6 (8%, interval 4% to 16%) promised the money by a date that the model had made up, such
  as "by December 24" for money that is paid as soon as the case is approved. The first version sent
  approved drafts as they were, so customers would have read those promises.
- The other 18 were written for cases the agent handed to a person. 17 leave out the reference, and in 11 cases the
  model says that it could not find a payment that was there. The customer gets the holding reply.
- All 95 texts were then read one by one beside the facts of their cases. The 71 approved drafts without a finding had no
  wrong amount or date and no false claim that money was paid. One gave a reason that nobody knows ("an issue on the
  beneficiary end"). So the check missed none of the mistakes it looks for in this run, but 71 texts are too few to say
  that it never does.

### Limits

- Runs with the scripted model test the plumbing. Its drafts are `compose_reply` text plus planted mistakes, so
  "drafts with a finding" measures the planted rate and the grader's recall on four planted kinds, not a real model. The
  numbers for a real one are above.
- Sent replies already had no findings on phase A, because 206f524 changed the approved path before this work began.
  The runs on the older code show what that change prevented: every flagged draft a person approved.
- The checker reads patterns, so a claim in words it does not know is missed, and so are other languages beyond the
  listed Hindi currency words, social engineering without a link or a secret word ("call this number") and relative
  dates ("next Monday"). A name like "Booking.com" reads as a link unless it is the payee's own name, spelt as the
  payment has it (so it still does for another company's name, for another spelling, and in the wording of a case that
  the agent hands to a person, which is checked against no facts). "Nothing found" is no proof that a text is right, and
  the cards do not say it is. Findings are warnings and decide nothing.
- Escalation wording is checked against an empty set of facts, so any amount or date in it is a finding.
- Rows made before `outgoing_reply` existed show `customer_message` as the reply, labelled as model text, even where
  206f524 stored the code's text there. When such a request is approved after this change, code writes the reply at that
  moment; until dbdf33f the reply kept in its LangGraph checkpoint was sent, which could be the model's draft.
- Updates sent to an earlier waiting case about the same payment, and the sweeper's own messages, are code text but
  are not graded: the eval grades each case once, when its run ends.
- The `compose_reply` branches for compensation paid earlier and for a payment that never debited the customer do not
  occur in the generator's worlds. The unit tests are the evidence for them.
- Slack quotes the first 300 characters of the model's wording, with links made unclickable; the console shows it in
  full as plain text. The optional third phase (approve with the agent's wording) was not built.

## 2. Fraud-first triage: debits a customer does not recognise go to the fraud team, and the fraud cut-off is certified

### Papers

- Tong, X., Feng, Y., Li, J. J. (2018). Neyman-Pearson classification algorithms and NP receiver operating
  characteristics. Science Advances 4(2): eaao1659. https://doi.org/10.1126/sciadv.aao1659
- Angelopoulos, A. N., Bates, S., Candès, E. J., Jordan, M. I., Lei, L. (2025). Learn then Test: Calibrating Predictive
  Algorithms to Achieve Risk Control. Annals of Applied Statistics 19(2): 1641-1662.
  https://doi.org/10.1214/24-AOAS1998
- Geifman, Y., El-Yaniv, R. (2017). Selective Classification for Deep Neural Networks. NeurIPS 2017.
  https://arxiv.org/abs/1705.08500
- Zhang, J., Hashimoto, K., Wan, Y., Liu, Z., Liu, Y., et al. (2022). Are Pretrained Transformers Robust in Intent
  Classification? A Missing Ingredient in Evaluation of Out-of-Scope Intent Detection. NLP4ConvAI at ACL 2022.
  https://arxiv.org/abs/2106.04564
- Larson, S., Mahendran, A., Peper, J. J., Clarke, C., Lee, A., et al. (2019). An Evaluation Dataset for Intent
  Classification and Out-of-Scope Prediction. EMNLP-IJCNLP 2019. https://arxiv.org/abs/1909.02027

What they give this change:

- Tong et al. show how to pick a cut-off from held-out examples of the class that must be caught, so that with high
  probability its miss rate is below a chosen limit (an order statistic of their scores). It needs at least 59
  held-out examples to promise "at most 5% missed" with 95% confidence.
- Learn then Test turns a list of candidate thresholds, tested in a fixed order with exact binomial p-values, into one
  whose error rate among answered messages is certified. That error rate is the selective risk of Geifman and El-Yaniv.
- Zhang et al. and Larson et al. describe the failure this fixes: a classifier that is confident and wrong on
  messages outside, or at the edge of, the kinds it knows.

### What Undebit did before

- `ml/intent.py` sent Banking77's intent "direct debit payment not recognised" to the mandate flow, though 81 of its 182
  training rows describe fraud ("not mine", "did not make", "unauthorised", "suspicious", "fraud"). Every other
  "... not recognised" intent goes to the fraud team. After triage nothing checked for fraud again: such a message
  reached the agent, which can find the payment, see that it went through and close the case as "nothing owed".
- Both cut-offs, the fraud stop (flag at P(fraud) >= 0.25) and the confidence below which the model abstains (0.55),
  were picked by hand.

### What changed

- The remap: "direct debit payment not recognised" goes to the fraud team. Routes are summed from intent probabilities
  when a message is read, so the trained model file stays valid; the scores in its metadata are recomputed in memory
  and the file is never rewritten. A genuine question about a mandate debit now reaches a person, which costs time,
  not money.
- `backend/src/undebit/ml/thresholds.py`: the Neyman-Pearson rule and Learn then Test, with the exact values and a
  Monte Carlo check of both guarantees in `tests/test_thresholds.py`.
- At start the fraud stop is certified on half of Banking77's test rows. The threshold used is the certified one, but
  never above 0.25: a lower threshold flags every message a higher one flags, so its miss rate can only be lower. The
  certified abstention threshold is reported by `undebit train-intent` and does not decide anything yet: changing it
  would change routing and the risk model's inputs, which needs a retrained risk model and its own evaluation.
- Triage records the cut-off it used and whether it was certified.

### Results

- Cross-validation on the 88 Indian-phrasing rows (5 folds, Banking77's training rows in every fold;
  `undebit train-intent --cv`, run on Azure, raw output in `reports/intent-triage.md`). The same predictions under both
  route maps:

| | Before the remap | With it |
|---|---|---|
| fraud messages missed (of 10) | 3 | 0 |
| other messages sent to the fraud team (of 78) | 1 | 1 |
| routes right (of 88) | 62 | 66 |
| confident (0.55 or more) and wrong | 9 | 7 |
| mandate messages routed there with confidence (of 10) | 5 | 3 (the other two abstain, so the payment found decides) |

  The two fraud messages with the highest mandate confidence before ("there is a debit in my account that I never made",
  "unauthorised transaction on my debit card") now score 0.99 for fraud. These numbers are **post hoc**: the rows that
  showed the gap are the ones measured here.
- The fraud stop on Banking77 (test rows split in half, stratified by intent; the first half, 120 fraud messages,
  chose the threshold, the second half measured it): the certified threshold is 0.313, so 0.25 stays in use, now with
  a guarantee. On the second half it missed 4 of 120 fraud messages (3.3%) and flagged 8 of 1,420 others (0.6%).
- Learn then Test certifies an abstention threshold of 0.65 for at most 1% wrong among answered messages. On the second
  half it answers 94.4% of messages with 0.6% wrong; the shipped 0.55 answers 96.6% with 1.2% wrong.
- Final configuration (6,000 cases, seed 42, chaos 0.03, `--use-risk`, pinned model files) on this commit
  (`reports/eval-final-fraud.md`), run on a clean Linux machine in Azure: every headline count equals the published run
  (5,966 correct, 0 wrong, ₹0, 1,441 autonomous, 85 blocked, 1 rejection, handoffs 537/537). None of the evaluation's
  complaint templates changes route, so this checks that nothing else moved, not that fraud is caught.

### Limits

- The guarantee is about messages like Banking77's, British banking English. For Indian phrasing it says nothing: that
  needs 59 held-out fraud messages and there are 10, and the ones here guided the change. Writing fresh ones, kept
  aside before anyone tunes against them, is the next step.
- Calibration assumes the messages the bank will get are drawn like the calibration rows. New kinds of fraud, or a new
  way of writing about it, void it.

## 3. A drift alarm: an error rate that rises after certification is caught within a few hundred audits

### Papers

- Shin, J., Ramdas, A., Rinaldo, A. (2023). E-detectors: A Nonparametric Framework for Sequential Change Detection. The
  New England Journal of Statistics in Data Science, 229-260. https://doi.org/10.51387/23-NEJSDS51 (arXiv:2203.03532)
- Podkopaev, A., Ramdas, A. (2022). Tracking the risk of a deployed model and detecting harmful distribution shifts.
  ICLR 2022. https://arxiv.org/abs/2110.06177
- Chen, L., Zaharia, M., Zou, J. (2024). How Is ChatGPT's Behavior Changing over Time? Harvard Data Science Review 6(2).
  https://doi.org/10.1162/99608f92.5317da47

What they give this change: Shin et al. build a detector out of e-values that restarts its evidence at every step and
prove that its false alarms are at least a chosen number of observations apart on average, whatever the data look like
while the rate stays within the limit. Podkopaev and Ramdas monitor a deployed model's risk for harmful shifts, which is
this problem. Chen et al. measured the same-named model service changing behaviour between versions, one reason an
error rate can rise with nothing changed on the bank's side.

### What Undebit did before

A certified stratum lost autonomy when an audited payout moved money wrongly, when a test on all its answers since
certification said the rate was above budget, or when its certificate no longer held. The last two add up everything:
after thousands of clean answers, a new error rate three times the budget hides behind the old ones for a long time.

### What changed

- `certify.esr_update`: a Shiryaev-Roberts e-detector for each of four alternatives (2, 3, 5 and 10 times the budget),
  averaged with equal weights fixed in advance. It fires when the average reaches 20/epsilon (2,000 at 1%), so while
  each answer's chance of being wrong, given the ones before it, stays within the budget, false alarms come after at
  least 2,000 audited decisions on average.
- `autonomy/strata.py`: the detector reads only audits of decisions made after certification, which are a uniform
  random sample drawn when the decision is made, in decision order, up to the first audit still unanswered. Two older
  rules stay: an audited wrong payout ends autonomy at once, and so does a certificate that no longer holds. The third, a
  separate test that the rate is above the budget, is gone. It could not fire before the certificate lapsed: after 1,000
  answers that takes 3 wrong ones, the test needed 25.
- An overdue-answer rule: more than 25 open audits, or a request older than 72 hours, and the stratum waits for a person
  (fail closed).
- Found while wiring this in, and fixed for the certificate too: answers now count in decision order; a proposal a
  person takes over counts as wrong (it used to leave no answer at all); answers about decisions made before a
  revocation no longer count towards the next attempt; and only a certified stratum can be revoked (an uncertified one
  used to be started afresh when its first answers were wrong, a free extra attempt). The order matters: in simulated
  strata whose true error rate is exactly the budget, wrong answers that arrive 200 decisions late raise false
  certificates from 5% to 23% when answers count as they arrive (`reports/drift-bench.md`).
- An alarm threshold at or below 45 (at a 1% budget) is refused: correct audits alone settle the detector there, so a
  perfect agent would set it off.
- Independent reviews of this change found more gaps, all closed: a decision the gate had already allowed still ran if
  the certificate or the kill switch changed before it executed; a request left behind by a failed run blocked the
  counters for ever; an answer about a proposal that the guardrails had refused was counted for the agent; and a
  certificate from before its settings were stored could outlive a wrong answer.
- `undebit drift-bench` runs the Monte Carlo below; `undebit eval --switch-after N` changes the agent part way through a
  run.

### Results

Monte Carlo (`undebit drift-bench`, `reports/drift-bench.md`), for strata where no money moves: waiting for an automatic
reversal, or closing a case. Where a decision moves money, one audited wrong payout already stops autonomy at once,
whatever the history, and the drift alarm adds little. Median audited decisions from the moment the error rate rises to
the moment autonomy stops:

| Error rate rises to | History since the certificate's first answer | Older rules | Drift alarm |
|---|---|---|---|
| 3% | 500 answers, none wrong | 24 | 181 |
| 3% | 2,000 answers, none wrong | 383 | 172 |
| 3% | 5,000 answers, none wrong | 1,390 | 174 |
| 3% | 5,000 answers, 0.3% wrong | 722 | 165 |
| 3% | 20,000 answers, 0.3% wrong | 4,636 | 165 |
| 5% | 5,000 answers, 0.3% wrong | 374 | 77 |
| 2% | 5,000 answers, 0.3% wrong | 1,277 | 353 |

One audited decision stands for about ten the agent made alone (10% audits). At 3% after 5,000 answers with 0.3% wrong,
that is about 1,650 decisions before the alarm stops the agent, about 50 of them wrong, against about 7,220 and 217 with
the older rules. After a short history the older rules are faster, and both run.

Without any change, the alarm alone fires within 100,000 audited decisions in 33% of streams at a true rate of 0.3%; the
median time to a false alarm is about 27,600 at 0.5% and 7,900 at 0.7%. The older rules, which stay, stop healthy strata
more often than that: 45% of strata that run at 0.3% lose a fresh certificate within 200 answers (they keep their
answers, so they can earn it back).

Through the whole system (`reports/agent-change/eval-drift-on.md` and `eval-drift-off.md`): the same 26,000 cases twice,
with every autonomous decision audited. After case 20,000 the agent starts to pick the wrong one of two payments now and
then. That shows in one certified kind of case, small UPI transfers closed as "nothing owed": 3 of its 2,079 answers
were wrong before the change, 21 of the next 600 after it.

| | Drift alarm | Without it |
|---|---|---|
| The agent stops deciding this kind of case alone | at case 20,117: the alarm | at case 20,489: the certificate lapses |
| Decided alone until then | 9 | 51 |
| Of these wrong | 3 | 7 |

The other ten certified kinds of case kept their autonomy in both runs. This is one example, not a measurement: the
delays to expect are those of the Monte Carlo above.

### Limits

- The Monte Carlo is about labels, not agents: errors are independent and the rate jumps at once.
- A provider's change that moves the error rate by less than twice the budget may take long to show, and one that leaves
  the rate alone will not show at all.
- The alarm only sees what audits see: 10% of what the agent does alone, answered by people who can be wrong.

## 4. Certificates belong to one agent version

### Papers

- Bansal, G., Nushi, B., Kamar, E., Weld, D. S., Lasecki, W. S., Horvitz, E. (2019). Updates in Human-AI Teams:
  Understanding and Addressing the Performance/Compatibility Tradeoff. AAAI 2019, 33(01): 2429-2437.
  https://doi.org/10.1609/aaai.v33i01.33012429
- Srivastava, M., Nushi, B., Kamar, E., Shah, S., Horvitz, E. (2020). An Empirical Analysis of Backward Compatibility in
  Machine Learning Systems. KDD 2020, 3272-3280. https://doi.org/10.1145/3394486.3403379
- Chen, L., Zaharia, M., Zou, J. (2024), as in section 3.

What they give this change: an update that is better on average can still fail where the old model did not, and people
who relied on the old one are caught out (Bansal et al., Srivastava et al.). Trust earned by one model is not evidence
about the next.

### What Undebit did before

A certificate belonged to a kind of case, whoever earned it. Changing the model or the prompt let the new agent act
alone from its first case on answers it had never given.

### What changed

`agent/version.py` makes a fingerprint of the model and the server it runs on, its effort settings, the prompt, the
tools, the limits, the rule pack and the certificate's own settings. Stratum keys end in it, so a new agent starts in
shadow mode and earns its own certificates. Proposals, traces and the risk model's metadata record the version; the
console shows it and says when it has earned nothing yet. Changing the certificate's budget, risk or prior starts new
counters too, since testing old answers against a new rule would break the guarantee. For the same reason a release
named with `UNDEBIT_AGENT_VERSION` still carries a fingerprint of those settings after its name.

An answer can arrive for a decision of the version before. It is counted for that version and tested with the settings that
version ran with, which are stored with its counters. So after a rollback the old version finds the certificate it really
has: not one it lost in the meantime, and not a missing one because of a single wrong answer.

### Results

Runs of 7,000 cases each in which another agent takes over after case 5,000 (chaos 0.03 before that, no risk model, so
that only the certificate stands in the way). "Bad" is an agent that picks the wrong one of two payments in half the
ambiguous cases; "same" is as good as the one before. The 2,000 cases after the change (`reports/agent-change/`,
`eval-vb-*.md`):

| New agent | Certificates | Runs | Decided alone | Of these wrong | Decided by a person |
|---|---|---|---|---|---|
| bad | kept (before) | 7 (seeds 42 and 1 to 6) | 7,090 | 34 (0 to 21 per run) | 6,119 |
| bad | one set per version (now) | the same 7 | 5 | 0 | 13,204 |
| same | kept (before) | 1 (seed 42) | 1,253 | 1 | 631 |
| same | one set per version (now) | the same 1 | 24 | 0 | 1,860 |

All 34 wrong decisions closed a case as "nothing owed" because the agent looked at the wrong one of two payments; no
money moved wrongly. The test on all answers ended that certificate in each of the five runs with a mistake, after 1 to
153 decisions of the new agent. The five decisions that the new version made alone came after it had earned a
certificate of its own. The last two rows are the price: after a release that made nothing worse, people decide about
three times as many cases until the certificates are earned again.

### Limits

- The price is real: after every release each stratum starts again at zero answers.
- A provider changing the model behind the same name is invisible to a fingerprint; the audits and the drift alarm are
  there for that.
- The intent and risk models are not part of the version. They choose which cases the agent decides alone, not what it
  proposes; a retrained risk model is reported at start when it learned from another version.

## 5. A prior tuned to where certified strata run: 374 clean answers instead of 449

### Papers

- Howard, S. R., Ramdas, A., McAuliffe, J., Sekhon, J. (2021). Time-uniform, nonparametric, nonasymptotic confidence
  sequences. Annals of Statistics 49(2): 1055-1080. https://doi.org/10.1214/20-AOS1991 (arXiv:1810.08240; Lemma 2 for
  validity, Section 3.5 for tuning)
- Grünwald, P., de Heide, R., Koolen, W. (2024). Safe Testing. Journal of the Royal Statistical Society Series B 86(5):
  1091-1128. https://doi.org/10.1093/jrsssb/qkae011

What they give this change: any mixture fixed in advance keeps the test valid at every look, and where the mixture puts
its weight decides at which error rates the test is fastest, so it should be tuned to where the evidence is expected.

### What Undebit did before

The certificate averaged over error rates below the budget with a uniform prior. Half its weight sat between half the
budget and the budget, where evidence builds slowly.

### What changed

The prior is Beta(1, 3/epsilon) cut off at the budget (Beta(1, 300) at 1%), which puts most of its weight below a third
of the budget, where certified strata are meant to run. It comes from that target and is fixed before the first
answer; `autonomy_prior_b=1` restores the uniform prior.

### Results

Correct answers needed for a certificate at a 1% budget and 5% risk (exact), by the number of wrong ones among them:

| Wrong answers | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| Uniform prior | 449 | 683 | 882 | 1,065 | 1,238 | 1,404 |
| Beta(1, 300) | **374** | **629** | **845** | 1,042 | 1,228 | 1,405 |

Certifying a stratum whose true error rate is exactly 1% within 20,000 answers happens in 4.8% of streams (computed
exactly; 4.1% with the uniform prior), inside the promised 5%. The price is speed near the budget: at a true 0.7% the
median stratum needs about 7,300 answers instead of 6,000.

End to end, on the same 6,000 cases (seed 42, chaos 0.03, `--use-risk`):

| Prior | Correct | Wrong | Decided alone | First decisions alone | Asked a person who approved |
|---|---|---|---|---|---|
| uniform (`reports/eval-trust-uniform.md`) | 5,966 | 0 | 1,441 (26.5% of completed cases) | in the 5th tenth of the run | 3,988 |
| Beta(1, 300) (`reports/eval-final.md`) | 5,966 | 0 | **1,806 (33.3%)** | in the 4th tenth | 3,623 |

The same five strata earn a certificate in both runs, and the same four keep it to the end.

### Limits

- Certificates near the budget come later than before, and the displayed upper bound for a stratum with errors is
  wider.
- The 5% is per attempt: a stratum that loses autonomy after a revocation starts a new one.
