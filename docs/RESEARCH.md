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
  (`UNDEBIT_REPLY_CHAOS_RATE`) makes the scripted model plant a wording mistake in the first proposal of a share R of
  cases: a refund promised on a case that waits, the deadline two days late, a phishing link, or no reference. Each one
  passes the guardrails, so it reaches the gate and the approver. It draws from its own random stream, so the actions,
  the other planted mistakes and every run without it stay the same.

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
  `customer_message_source` is `customer`. The case view's proposals add `source`, `outgoing_reply` and
  `draft_findings`.
- Slack (`channels/slack.py`): "Reply the customer will get (written by code from the amounts above)"; below it a
  context line "Agent's own wording (model text, unverified, not sent)" with its first 300 characters, links made
  unclickable (`example[.]com`), and one bullet per finding.
- Console (`web/src/pages/CaseDetail.tsx`): "Reply the customer will get (written by code)"; a folded section
  "Agent's own wording (not sent; model text, unverified)" with the findings; "Reason:" became "Agent's reasoning
  (model text, unverified):".
- Unchanged: hand-offs and failure messages (already code text), the policy's fix (already code), and the reply
  written again at execution when the compensation grew.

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
| `final` (published) | 206f524 | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | not graded | not checked | - |
| `final-replyA` | phase A | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 1 | 1 |
| `final-replyB` | phase B | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 1 | 1 |
| `replychaos-A` (`--reply-chaos 0.2`) | phase A | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 827 | 607 |
| `replychaos-B` (`--reply-chaos 0.2`) | phase B | 5,966 | 0 | ₹0 | 0 | 1,441 | 85 | 1 | 537/537 | 0 | 827 | 607 |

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

### Limits

- Runs with the scripted model test the plumbing. Its drafts are `compose_reply` text plus planted mistakes, so
  "drafts with a finding" measures the planted rate and the grader's recall on four planted kinds, not a real model.
  The plan's real-model run (Qwen3 8B on the Colab notebook, 20 cases, drafts with a finding with a 95% Wilson
  interval) was not run in this round: it needs the notebook and a GPU.
- Sent replies already had no findings on phase A, because 206f524 changed the approved path before this work began.
  The same grader on the code before 206f524, when an approved draft was sent, is measured with the next upgrade.
- The checker reads patterns. It catches the listed amounts, dates, references and phrasings. It misses paraphrases
  ("your money is back"), other languages beyond the listed Hindi currency words, social engineering without a link or
  a secret word ("call this number"), and relative dates ("next Monday"). It can also misfire: "we have sent your
  complaint" counts as a payment claim (the verb list follows the plan), and a missing space after a full stop
  ("credited.In") reads as a link. Findings are warnings and decide nothing; once every reply is written by code, the
  grader is mainly a regression test for `compose_reply` and the fixed texts.
- Escalation wording is checked against an empty set of facts, so any amount or date in it is a finding.
- Rows made before `outgoing_reply` existed show `customer_message` as the reply, labelled as model text, even where
  206f524 stored the code's text there. An approval requested by a version before 206f524 and decided after this change
  still sends the reply kept in its LangGraph checkpoint, which can be the model's draft. The public sandbox resets
  every night.
- Updates sent to an earlier waiting case about the same payment, and the sweeper's own messages, are code text but
  are not graded: the eval grades each case once, when its run ends.
- The `compose_reply` branches for compensation paid earlier and for a payment that never debited the customer do not
  occur in the generator's worlds. The unit tests are the evidence for them.
- Slack quotes the first 300 characters of the model's wording, with links made unclickable; the console shows it in
  full as plain text. The optional third phase (approve with the agent's wording) was not built.
