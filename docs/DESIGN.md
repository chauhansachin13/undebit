# Undebit: design

Status: v0.1 design, written before the code and kept in step with it.

## 1. The problem

"Money debited, payment failed" is one of the most common complaints in digital payments.

In India the Reserve Bank already says what must happen. The circular
[DPSS.CO.PD No.629/02.01.014/2019-20](https://www.rbi.org.in/Scripts/NotificationUser.aspx?Id=11693&Mode=0)
(20 September 2019, in force from 15 October 2019, still listed under RBI Master Directions) fixes a
turn-around time (TAT) for every kind of failed transaction: for example a UPI transfer that debited the
sender but never reached the receiver must be reversed by T+1, an ATM that did not give out cash by T+5.
For every day of delay beyond the TAT the customer gets ₹100, and this money must be paid
"suo moto, without waiting for a complaint". A second circular,
[DPSS.CO.PD No.116/02.12.004/2020-21](https://www.rbi.org.in/Scripts/NotificationUser.aspx?Id=11946&Mode=0)
(6 August 2020), asks every payment system to offer online dispute resolution (ODR) for failed
transactions that is "rule-based, system-driven ... with zero or minimal manual intervention", gives each
complaint a reference number and lets the customer track it.

In practice the work is still mostly manual. A support agent reads the message, finds the payment,
checks its status on the switch, works out whether the TAT has passed, calculates what is owed, asks a
colleague to approve a refund and writes back. Compensation is often missed unless the customer asks.

The same shape exists everywhere: card refunds, Regulation E error resolution in the US, chargebacks.

## 2. What Undebit is

An open-source resolution engine that a bank, wallet or payments app plugs into its support desk.
It takes a customer message (or finds a failed payment on its own), works out what the rules say is owed,
and either fixes it on its own or asks a person in Slack, and it learns which kinds of case it can be
trusted with.

It combines three kinds of system, each doing the part it is best at:

| Part | Kind | Job |
|---|---|---|
| Policy engine, ledger, guardrails | deterministic code | what is owed, by when; moving money; hard limits |
| Intent model, risk model | predictive ML | what is the customer asking; how likely is this decision wrong |
| Resolution agent, sweeper, postmortem agent | agentic (LLM) | reading messy messages, investigating, explaining, improving the system |

The central rule: **the LLM never moves money.** It investigates with read-only tools and proposes a
resolution. Code checks the proposal against the ledger and the rule pack, a gate decides whether a human
must approve, and only then does deterministic code post to the ledger.

## 3. Flow of one case

```
customer message ──► triage ──► agent (LLM + read-only tools) ──► proposal
                      │                                              │
     intent model ────┤                                     guardrails (code)
     injection screen ┘                                              │
                                                             autonomy gate
                                                    ┌────────────┴───────────┐
                                                 AUTO                    HUMAN (Slack / console)
                                                    │                        │ approve / reject / take over
                                                    └──────► execute (ledger, idempotent) ◄┘
                                                                     │
                                                         notify customer, close, learn
```

1. **Triage.** The intent model (trained on Banking77, 77 banking intents) routes the message. Fraud
   claims ("I did not make this payment") and anything outside failed payments go to a person at once.
   A prompt-injection screen flags messages that try to instruct the agent.
2. **Investigate.** A LangGraph agent reads the message and calls tools: find the customer's
   transactions, get one transaction with its rail events, ask the rail for live status, and evaluate
   the policy. All tools are read-only.
3. **Propose.** The agent calls `propose_resolution` with actions (for example reverse ₹2,400 and pay
   ₹300 compensation), a message for the customer and its reasons.
4. **Guardrails (code).** Every proposed action is checked against facts computed by code: the amount
   must equal the outstanding debit, compensation must equal the rule-pack figure, nothing may be paid
   twice, the action must be allowed for the transaction's state, limits apply. A failed check sends the
   proposal back to the agent once with the reason, then to a person.
5. **Autonomy gate.** The case is executed without a person only if all of these hold: the guardrails
   passed, triage found no fraud or injection, the amount is under the ceiling, the risk model is
   confident, and the case's stratum (incident type x actions x amount band) holds a valid
   statistical certificate (section 5). Otherwise the graph pauses (LangGraph `interrupt`) and a person
   decides in Slack or the web console.
6. **Execute.** Code posts balanced double-entry ledger entries with an idempotency key, so a retry can
   never pay twice. Amounts always come from the rule pack, never from the LLM text.
7. **Notify and learn.** The customer gets a reference number, what was done and by when. Human
   verdicts and audits update the certificates and become training data for the risk model.

A **sweeper** runs the same graph without any customer message: it scans for failed payments that are
past their TAT with money still owed or compensation unpaid, and resolves them before anyone complains, as
the circular requires.

## 4. Rule pack

`policy/packs/rbi_tat_2019.yaml` holds every row of the annex: payment system, incident, TAT in
calendar days and compensation per day, with the citation. General instructions from the annex that
the engine applies:

- T is the calendar date of the transaction (we use Asia/Kolkata dates).
- R is the day the reversal reaches the issuer; delay is counted from T+N to R, or to today if open.
- Only domestic transactions are covered; others go to a person.
- Compensation is paid without a complaint.

One interpretation is ours and is written down in the pack. For credit-push failures (UPI P2P, IMPS) the
annex rows ask for a reversal by T+1 and do not say who receives the ₹100 per day. General instruction 1
names the beneficiary when the credit is late, and the originator only when the originator's bank starts a
transaction late. We treat a failed transfer as a late reversal and credit the remitter (the debited
customer), whose money is missing. A different reading is more than one YAML change: the ledger always
credits the debited customer, so the pack parser refuses any other `compensation_to`, and paying someone
else needs code. The parser refuses in the same way whatever else the code would read and then ignore:
another daily rate, currency or time zone (replies and the ledger's notes spell out ₹100 a day), and a key
that this version does not know, such as a misspelt one.

## 5. Certified autonomy

A wrong refund costs money; at payment scale a 1% error rate means thousands of wrong decisions. So the
system must earn autonomy, kind of case by kind of case, with evidence.

- Decisions are grouped into **strata**: incident type, action set, amount band, and the **agent version** that made
  them. The version is a fingerprint of the model and the server it runs on, the prompt, the tools, the limits, the rule
  pack and the certificate settings, so changing any of them starts a new agent without certificates: an unproven agent
  acts alone in nothing until it has earned it. A release can have a name instead (`UNDEBIT_AGENT_VERSION`); a
  fingerprint of the certificate settings is added to it, because answers collected under one rule must not be tested
  with another.
- Each stratum keeps two counters: answers `n` and wrong ones `k`. Answers come from human verdicts while a person
  approves everything (shadow mode), and afterwards from a random 10% audit of the agent's own decisions and from the
  decisions the gate still sends to a person. Rejected, audited wrong or taken over by a person counts as wrong. What the
  guardrails refused is not counted either way: it could not have run.
- Answers count in the order the decisions were **asked for**, stopping at the first one still waiting. Counted in the
  order people answer, a slow answer about a wrong proposal would make a certificate easier to earn: in simulated strata
  exactly at the budget, wrong answers that come 200 decisions late raise false certificates from 5% to 23%
  (`reports/drift-bench.md`). The approval queue shows the oldest request first, because the counters wait for it.
- An answer about a decision of another agent version than the one now running is tested with the settings that version
  ran with, which are stored with its counters. A certificate without them (from a release that did not store them yet)
  ends at the first wrong answer.
- A stratum is **certified** when a one-sided beta-binomial mixture e-process rejects "error rate >= epsilon" at level
  alpha (Ville's inequality). Unlike a Clopper-Pearson bound, this test stays valid when it is re-checked after every
  answer. At a true error rate exactly at the 1% budget, naive re-checking of Clopper-Pearson certified 22.8% of 20,000
  simulated streams of 5,000 decisions; the e-process with a uniform prior certified 3.4%. The shipped prior,
  Beta(1, 3/epsilon) cut off at the budget, puts its weight where certified strata are meant to run, about a third of
  the budget: it certifies 4.8% of such streams within 20,000 answers (computed exactly), inside the 5% promise, and a
  clean stratum needs 374 answers instead of 449. It is fixed by the design target, before any answer is counted.
- **Losing autonomy.** A certified stratum loses it when one audited payout moved money wrongly (at once), when the
  certificate itself no longer holds, or when the **drift alarm** fires. The certificate looks at every answer since the
  attempt began, so a long clean history can hide a new, higher error rate. The alarm (a mixture of Shiryaev-Roberts
  e-detectors, `certify.esr_update`) reads only audits of decisions made after certification, in decision order, and
  restarts its evidence at every answer. At 1% it stops a stratum whose error rate rose to 3% after a median of about
  180 audited decisions, whatever the history; the older rules need about 1,390 after a clean history of 5,000. False
  alarms come after at least 2,000 audited decisions on average. A revocation (the audited payout or the alarm) starts a
  new attempt from the decisions made after that moment, and the 5% is per attempt; when only the certificate lapses,
  counting goes on. An uncertified stratum keeps every answer it has. The alarm's threshold must lie above the level
  that correct audits alone reach (45 at 1%), and the settings refuse a lower one.
- While answers are overdue (more than 25 open audits in a stratum, or a request older than 72 hours) the stratum waits
  for a person: the alarm cannot see past an unanswered audit.
- **Checked again before anything runs.** Time can pass between the gate's decision and its execution (a restart, a
  retry). Just before an autonomous decision runs, the gate looks once more, on today's amounts: at the kind of case,
  the amount limit, the certificate, overdue answers and the kill switch. If it would no longer let the decision run
  alone, a person decides.

Defaults: epsilon = 1%, alpha = 5%. With no errors a stratum needs 374 labelled decisions.

## 6. Data model (PostgreSQL)

- `customers`, `accounts` (customer, network settlement, receivable from network disputes, compensation
  expense).
- `transactions`: rail, incident key, amount (paise), T (date), status as last known, UTR / RRN.
- `rail_events`: debit, credit, reversal, with timestamps (what the rail reported).
- `journals`: one per money movement, with a unique idempotency key. `ledger_entries`: its double-entry
  postings (`journal_id`).
- `cases`: reference number (ODR id), customer, transaction, channel, status, route.
- `case_events`: append-only timeline of everything that happened (audit trail).
- `proposals`, `approvals`, `executions`.
- `strata`: n, k, certified, revoked, timestamps.

LangGraph checkpoints live in the same database (its own tables).

Redis: per-case locks across processes, API idempotency keys, per-customer rate limits and a pub/sub channel that
feeds the live case stream. The sweeper's leader lock is a PostgreSQL advisory lock, so it works without Redis and
cannot expire in the middle of a long tick.

## 7. Models

- **Intent**: TF-IDF (word 1-2 grams + char 2-5 grams) and logistic regression on Banking77
  (CC BY 4.0, PolyAI). Predictions below a confidence threshold abstain: the agent still investigates, and
  the payment it finds decides the route. The guardrails and the gate then apply as usual. Only fraud claims
  and messages that are not about a failed payment go straight to a person.
- **Risk**: gradient boosting over features of the proposal and of how the agent reached it (how many
  payments matched the search, the status of the payment it picked, steps and retries, money involved,
  policy status, intent confidence, injection score) to predict "a person would reject this". It targets
  the errors guardrails cannot see, such as picking the wrong one of two similar payments. Trained from
  labelled decisions; the shipped numbers come from simulated decisions and say so.
- **LLM**: any of Claude (default `claude-opus-5-5`), OpenAI, or an OpenAI-compatible server (Grok,
  Qwen, GLM, Kimi, OpenRouter, a local Ollama). A deterministic scripted model runs the same graph with
  no key for tests, CI and the offline demo, and a "chaos" mode makes it draw planted mistakes for a set
  share of cases so the guardrails and the gate can be tested.

## 8. Evals

A scenario generator creates cases with known right answers: within TAT, past TAT, partly reversed,
successful payment, duplicate debit, ATM cash, international, fraud claim, off-topic, prompt injection,
wrong claimed amount. The runner drives the real graph in process and reports correct outcomes, wrong
money moved (must be zero), the autonomous share and the cases handed to a person unsolved. CI fails if
wrong money moved is above zero. Every reply sent is graded by code against the executed facts, apart from
correctness.

## 9. Postmortem agent

`undebit postmortem`, run by hand, starts a Claude Agent SDK agent over the last day's failures (guardrail
blocks, rejections, wrong audits, revoked strata). It reads the case timelines and the code, writes a short
report and saves failures as regression scenarios, which `undebit eval --regressions` replays. Its tools
are limited: read-only project access, writes only in `evals/regressions/` and `reports/`, and shell only
for `pytest`.

## 10. Observability

LangFuse traces every graph run (session = case reference; tags = channel, model and agent version).
Personal data (phone, email, card numbers, Aadhaar, UPI IDs) is masked before it leaves the process. Logs
are structured JSON.

## 11. Failure handling (added after the independent review)

- **Decisions are claimed in the database.** A person's click runs
  `UPDATE approvals SET status = 'CLAIMED', verdict = ... WHERE id = :seen AND status = 'PENDING'`. Only one click can
  win, the click must name the request the person saw, and the step that waited reads the verdict from that row.
  LangGraph is only told to go on: an answer that it held itself could be replayed after a failed step.
- **Runs heal themselves.** A failed step is retried from its checkpoint; after three failures the case goes to a person
  with a holding reply. A run in flight is marked on the case (`run_started_at`), and the mark is refreshed every
  minute, so a slow run (a model that takes its time) is not taken for a dead one. A run that ends clears the mark; a
  run that is cut off (a killed process, or a task cancelled when the server stops) leaves it, and once it is 30 minutes
  old the sweeper re-drives the case from its last checkpoint. A sweep takes a case over only if the mark is still the
  one it saw when it looked for dead runs, so a run that shows a sign of life in between keeps its case. A mark is the
  time with a random fraction of a second, so no two runs hold the same one, also where the clock stands still (the
  sandbox's does until somebody moves it). The hand-over after three failures takes the case's row lock first: a payment
  of the same case that is being stored at that moment is waited for and seen, not overwritten. A decision that the gate
  stopped at the moment of payment is stored as a person's on its proposal, so no later run of the case carries it out
  alone, also if the gate would allow it by then. Work that must not be lost does not hang on the mark, because a run
  that was taken for dead has none: a case that still waits for a person who has answered is found by that alone after
  five minutes, whoever applied the answer and went no further. On shutdown the API first waits up to 20 seconds for
  runs in flight.
- **Two runs of a case can overlap, and need not agree.** A machine that was suspended wakes up long after another
  process went on with its case, and the two runs can have got different answers from their models. Three rules keep
  that safe. Each run stores what it found as a proposal of its own: the id is made from the step and from what the
  proposal says, so no run can replace the proposal that another one is about to ask a person about, or to pay. What is
  carried out is read from the stored proposal that the approver's card shows, never from the state of the run that
  happens to carry it out. And every step looks at the case, under its row lock, before it writes: while a person is
  asked, or their answer still waits to be carried out, a run goes to that request from whatever step it had reached,
  and a settled case stops it. So an approval pays what the card showed, once, also when the process that took the
  click has died and another run of the case has written to the thread since. A run cannot ask a second time, put a
  settled case back into the queue, or pay again.
- **Every step is safe to run twice.** A proposal has one approval request and one audit, however often the step that
  asks for them runs. The transaction that settles a case also stores its reply and its status, so a case cannot be paid
  and then told something else. Once a payment is committed, a repeated step neither judges nor pays it again: it only
  finishes what comes after. What is left to do after a payment is stored is the dispute with the network, to get back
  the money that was refunded first. It does not hang on a run or its mark: the sweeper looks through the payments of
  the last 30 days for a proposal that names a dispute which was not raised, and raises it while the ledger says that
  the network still owes the money. A network that refused is asked again after six hours. A Slack post that was cut off
  is sent again (one that Slack refused is recorded on the case; the console shows every open request in any case), and
  every money movement has an idempotency key.
- **One owner at a time.** A case that a person has is never paid by a later run or sweep.
- **An open request can always be answered.** If a run fails for good after it has asked a person, the request stays open,
  and the answer starts the case again at that point, from what is stored with the request: what the approver was shown
  is what runs. A decision that was given but cannot be carried out is counted and handed over with the case. Without
  that the counters of its stratum would stop, because they read answers in order. A request whose approval carries
  out nothing (the agent asked for a person, or its proposal was refused and the rule pack has no fix) is stored and
  shown as the hand-over it is: the card, the console and the MCP tools say that nothing is paid.
- **Starting up is quiet.** The schema check reads the catalog first and changes only what is missing, one statement per
  transaction, so a new version can start while another one is still working on the same database. An advisory lock lets
  one process check at a time, so two that start together do not both create the same column. LangGraph's own tables are
  set up one process at a time as well, and the first rows (the ledger's own accounts, the simulated clock) are written by
  whichever process comes first.
- **Every reply a customer gets is written by code.** After executed actions (an autonomous decision, or a proposal a
  person approved) the reply is composed from the facts and amounts that run. While a person owns the case the customer
  gets a holding reply with the reference. No text the model wrote is sent on any path, so a promise in words ("fifty
  thousand"), a link or a wrong date cannot reach a customer. The model's own wording is kept with the proposal
  (`customer_message`; the reply is `outgoing_reply`), checked by code against the facts (amounts, dates, reference,
  claims that money was paid, links, requests for an OTP or PIN) and shown to approvers as unverified model text with
  what the check found. The check reads patterns, not meaning (`docs/RESEARCH.md` section 1 has its error rates), so
  where it found nothing the card says only that. The approval card's reply is exactly what the customer will read. The
  eval grades every reply sent the same way (`docs/EVALS.md`).
- **Every text says who wrote it.** Slack cards, the console, the API and the MCP tools name the author of each text
  (the customer, code or the model) and whether the customer got it. When the rule pack or the retry limit speaks
  instead of the model, the text is neither shown nor graded as the model's. Slack gets customer and model text as plain
  text, with links made unclickable.
- **Code refreshes the facts.** Before any money decision, code asks the network for the live status; the model's
  choice of tools cannot make the system act on a stale status. At execution time the rule pack is applied again: if
  only the daily compensation grew, today's figure is paid; if anything else changed, a person is asked again, always
  with that day's amounts and reply.
- **The sweeper only scans what can still be owed.** Payments are marked settled when nothing more can be owed, so the
  scan does not grow with history, and a payment that a person owns is never reopened automatically. It also waits
  while a complaint from the same customer has not yet worked out which payment it is about.
- **Lookups stay cheap as the history grows.** Every step of a case looks up the request and the payments of its
  proposal, and both columns have an index. To check it, run `undebit eval --cases 2000 --chaos 0.03 --use-risk --seed
  42` and read `seq_scan` and `seq_tup_read` in `pg_stat_user_tables`: without the two indexes `approvals` and
  `executions` were read from end to end 8,857 times (8.3 million rows), with them 232 times (47 thousand rows), with
  the same outcome in every case.
- **Fail closed.** With no trained risk model, nothing runs autonomously; Slack buttons stay off until an approver list
  is set; the customer endpoint needs a channel token outside development.

## 12. Out of scope for v0.1

Real bank or NPCI connections (the rail adapter interface is there; the simulator implements it),
languages other than English, chargebacks on international cards.
