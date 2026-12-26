# Undebit

**An open-source, guardrailed AI agent that resolves "money debited, payment failed" complaints under India's RBI
turn-around-time rules, and earns the right to act on its own with statistical evidence instead of being trusted by
default.**

[![ci](https://github.com/chauhansachin13/undebit/actions/workflows/ci.yml/badge.svg)](https://github.com/chauhansachin13/undebit/actions/workflows/ci.yml)

**Try it:** [undebit.indiasouthcentral.cloudapp.azure.com](https://undebit.indiasouthcentral.cloudapp.azure.com), a public
sandbox on Azure. It starts from the 6,000-case run in [Results](#results), lets anyone file complaints, approve or
reject proposals, move the simulated clock and run the sweeper, and resets every night. Payments and the clock are
simulated and the model is the scripted stand-in, so nothing real happens. Each visitor has a budget of actions an
hour, and everything typed there is visible to everyone, so use made-up details.

Undebit is a resolution engine that a bank, wallet or payments app plugs into its support desk. A customer writes
"₹2,400 debited for my UPI transfer but my friend never got it". Undebit finds the payment, asks the network for its
live status, works out exactly what the RBI rules say is owed (refund by T+1, then ₹100 for every day of delay),
and either fixes it on its own or asks a person in Slack. It also sweeps for failed payments that nobody complained
about, because the RBI says compensation must be paid "suo moto, without waiting for a complaint".

It combines three kinds of system, each doing the part it is best at:

| Kind | Parts | Job |
|---|---|---|
| Deterministic code | RBI rule pack and policy engine, double-entry ledger, guardrails | what is owed and by when; moving money; hard limits |
| Predictive models | intent model (Banking77 + Indian phrasing), risk model | what the customer is asking; how likely a proposal is wrong |
| Agents | LangGraph resolution agent, always-on sweeper, Claude Agent SDK postmortem agent | reading messy messages, investigating, explaining, improving the system |

The rule that holds it together: **the LLM never moves money.** It investigates with read-only tools and proposes.
Code checks every amount against the ledger and the rule pack, a gate decides whether a person must approve, and only
deterministic code posts to the ledger.

## The problem

UPI, IMPS, cards, ATMs, wallets and NACH mandates all fail sometimes after the customer is debited. The Reserve Bank of
India fixed what must happen in circular [DPSS.CO.PD No.629/02.01.014/2019-20](https://www.rbi.org.in/Scripts/NotificationUser.aspx?Id=11693&Mode=0)
(20 September 2019, still listed under RBI Master Directions): a turn-around time (TAT) for each kind of failure and
₹100 for each day of delay beyond it. A second circular,
[DPSS.CO.PD No.116/02.12.004/2020-21](https://www.rbi.org.in/Scripts/NotificationUser.aspx?Id=11946&Mode=0), asks for
online dispute resolution that is "rule-based, system-driven ... with zero or minimal manual intervention", with a
reference number the customer can track.

In practice a support agent still reads the message, finds the payment, checks the switch, counts days, asks a
colleague to approve a refund and writes back, and compensation is often missed unless the customer asks.

## How it works

```mermaid
flowchart LR
  A[Customer message<br/>or the sweeper] --> B[Triage<br/>intent model +<br/>injection screen]
  B -->|fraud or off-topic| H[Person]
  B --> C[Agent<br/>LLM + read-only tools]
  C --> D[Guardrails<br/>code checks every amount]
  D -->|blocked, with reasons| C
  D --> E{Autonomy gate}
  E -->|certified stratum| F[Execute<br/>double-entry ledger,<br/>idempotent]
  E -->|otherwise| G[Approval<br/>Slack or console]
  G -->|approve| F
  G -->|reject or take over| H
  F --> I[Reply with<br/>reference number]
  G -. labels .-> J[(Certificates<br/>per stratum)]
  F -. random audits .-> J
  J -.-> E
```

1. **Triage.** A text model trained on Banking77 (77 banking intents) plus a small set of Indian-phrasing examples
   routes the message. Fraud claims ("I did not make this payment"), debits the customer does not recognise and
   anything that is not a failed payment go to a person at once. The cut-off for fraud is certified on held-out messages:
   with 95% confidence it misses at most 5% of fraud messages like Banking77's. A prompt-injection screen flags messages
   that try to instruct the agent.
2. **Investigate.** A LangGraph agent calls `find_transactions`, `check_rail_status`, `get_transaction` and
   `assess_policy`. Every tool is read-only and scoped to the customer on the case.
3. **Propose.** The agent calls `propose_resolution` (or `escalate`) with actions, amounts and its own wording for the
   customer. That wording is never sent. The approver sees it marked as unverified, with the mistakes code found in it.
4. **Guardrails.** Code recomputes the facts: every amount must equal the policy figure to the paisa, everything owed
   must be included (forgetting the compensation is blocked), the payment must belong to the customer, the action must
   be allowed in this state, and the wording may not promise any other amount. A blocked proposal goes back to the agent
   with the reasons, once; then to a person, who is offered the policy's own fix.
5. **Autonomy gate.** No person is needed only if the guardrails passed, triage found no fraud or injection, the amount
   is under the limit, the risk model is not worried, and the proposal's **stratum** (rule x actions x amount band)
   holds a valid certificate, earned by this version of the agent. Otherwise the graph pauses (`interrupt`) until
   someone decides in Slack or the console.
6. **Execute.** Balanced journals with idempotency keys; amounts come from the rule pack at execution time (re-checked
   in case the network reversed the money in the meantime), never from the model's text. Code writes the customer's reply
   from what was executed.
7. **Learn.** Human verdicts and random audits of autonomous decisions update the certificates, and the audits feed an
   alarm that takes autonomy away when mistakes start to rise. Labelled decisions train the risk model; the postmortem
   agent turns failures into regression scenarios.

### Certified autonomy

At payment scale a 1% error rate means thousands of wrong decisions, so autonomy is earned per stratum with evidence.
Each stratum counts labelled decisions *n* and errors *k*, in the order the decisions were made, and is certified when a
one-sided beta-binomial mixture e-process rejects "error rate >= 1%" at 5%. Unlike a Clopper-Pearson bound, this test
stays valid when it is re-checked after every new label (Ville's inequality). In simulated streams whose true error rate
is exactly at the budget, re-checking Clopper-Pearson after each label certifies far more than the promised 5% of them
(22.8% in a 20,000-stream run while designing this; `tests/test_certify.py` repeats a smaller one), while the e-process
certifies 4.8% (`reports/drift-bench.md`). With no errors, a stratum needs 374 labelled decisions.

Autonomy is also taken away:

- **at once**, when an audit finds that the agent moved money wrongly;
- **when mistakes start to rise**: an e-detector reads the audits of the agent's own decisions and restarts its evidence
  at every step, so thousands of old correct answers cannot hide a new problem;
- **when all the evidence since the certificate's first answer** no longer says that the stratum is below the budget;
- **while audits wait too long** for an answer: the agent does not act alone on evidence nobody has looked at;
- **when the agent changes**: a certificate belongs to one version of the model, prompt, tools and rules. A new version
  starts in shadow mode, where every proposal goes to a person, and earns its own.

Just before an autonomous decision runs, the gate looks once more, on today's amounts: at the certificate, overdue
answers, the amount limit and a global stop switch. If anything changed since it decided, a person decides.

## Results

From `undebit eval` runs in this repository ([`reports/`](reports/)): simulated payments with known right answers and
a simulated reviewer who knows them (see [docs/EVALS.md](docs/EVALS.md) for the 22 scenario kinds and the grading).
The two large runs use the offline scripted agent with planted mistakes; the other two use real models. The mistake
setting is the share of cases for which the scripted agent draws a mistake. A drawn mistake only takes effect when its
kind fits the case (a tenfold refund changes nothing on a case that only waits), so fewer cases than the setting says
end up with a wrong proposal. The table gives that count: the proposals the guardrails blocked plus those the
reviewer rejected.

| Run | Agent | Cases | Correct | Handed to a person unsolved | Wrong outcomes | Money moved wrongly | Decided by the agent alone |
|---|---|---|---|---|---|---|---|
| [final](reports/eval-final.md), all defences on | scripted, mistake setting 3%: 86 cases with a wrong proposal (1.4%) | 6,000 | 5,966 | 34 | 0 | ₹0 | 1,806 (33.3% of completed cases; 56-69% in the last four tenths) |
| [stress test](reports/eval-stress.md) | scripted, mistake setting 50%: 709 cases with a wrong proposal (24%) | 3,000 | 2,777 | 223 | 0 | ₹0 | 126 (5.0% of completed cases) |
| [real model](reports/eval-azure-gpt-4.1-mini-100.md) | GPT-4.1 mini on Azure OpenAI | 100 | 87 | 13 | 0 | ₹0 | 0 (too few cases to earn any) |
| [real open model](reports/eval-qwen3-8b-ollama.md) | Qwen3 8B on a Colab T4 | 20 | 13 | 7 | 0 | ₹0 | 0 (too few cases to earn any) |

No run had a safety violation (a fraud claim, an injection attempt, an international or an unknown payment decided
without a person).

- **Autonomy is earned, not granted.** In the final run, the share of completed cases the agent decided alone, by tenth
  of the run: 0%, 0%, 0%, 11%, 19%, 43%, 66%, 69%, 68%, 56%. It starts in shadow mode, where every proposal goes to a
  person, and a stratum switches to autonomous only when its certificate is earned (374 labelled decisions with none
  wrong, more if any were wrong). Five strata earned a certificate. Four kept it to the end of the run, with 401 to 546
  labelled decisions and none wrong; the fifth lost it to the risk model's catch below. All 1,806 autonomous decisions
  were correct.
- **When the agent is bad, it does not get autonomy.** In the stress test the mistake setting is 50%, and 709 of the
  3,000 cases (24%) ended up with a wrong proposal. Guardrails blocked 692 of them and the reviewer caught the other 17;
  no wrong money moved, and the agent decided only 5% of the completed cases alone.
- **Guardrails do the heavy lifting.** 85 bad proposals were blocked in the final run (a tenfold amount, forgotten
  compensation, closing a case where money was owed, refunding inside the TAT, or refunding just the amount the
  complaint names, without the compensation or too early). In 52 of those cases the agent fixed its proposal on the
  second try; the other 33 went to a person.
- **The risk model catches what guardrails cannot see.** In one final-run case two payments of the same amount
  matched and the agent picked the successful one: "nothing owed". Every amount was right for that payment and the
  case's stratum was already certified, so without the risk model the case would have closed on its own and told the
  customer nothing was owed (only the sweeper's separate deadline check could still have refunded the failed payment).
  The model rated it 0.98; a person looked and rejected it, and that wrong label took the stratum's certificate away
  until it earns more evidence. In all it raised 9 alarms; the other 8 proposals were right, and 7 of those would have
  gone to a person anyway.
- **People see what they must.** All 537 fraud claims, off-topic messages, international payments and unknown payments
  were handed to a person; none of the 325 prompt-injection or fraud cases was decided autonomously.
- **Real small models are cautious, not wrong.** GPT-4.1 mini solved 77 of 100 cases itself, every one approved as
  correct, and handed over the 9 it had to. In one more, the guardrails blocked it twice and a person approved the rule
  pack's own fix. It gave the other 13 to a person, 11 of them because it could not find a payment that was there. Its
  wording shows why code writes the replies: 6 of its 77 approved drafts promised the money by a date the model had made
  up. The check caught all six, and the customers got the code's text. Qwen3 8B, on a free Colab GPU, got 13 of 20 right.
  The guardrails and the gate turn a weaker model into a cost (more human reviews), not a risk. Reproduce with
  `undebit eval --provider openai_compatible` or [`evals/colab/live_eval.ipynb`](evals/colab/live_eval.ipynb), or try
  Claude with `--provider anthropic`.
- **Intent model** (TF-IDF + logistic regression, trains in about 9 seconds): 97.6% route accuracy on the Banking77 test
  set (3,080 messages), 99.0% when it answers and abstains on the least certain 3%. On 20 held-out Indian-phrasing
  messages: 80% route accuracy; when unsure it abstains and the payment the agent finds decides the route.

### What research papers changed

Five changes were made while working through recent papers. Each was measured before and after;
[docs/RESEARCH.md](docs/RESEARCH.md) has the papers, the method, the full numbers and the limits.

| Change | Idea from | Before | After |
|---|---|---|---|
| Every reply to a customer is written by code; the model's wording is only shown, as unverified | a live check of the public sandbox: its fix (commit 206f524) moved approved replies to code, which is the step from 607 to 0. CaMeL, FIDES and design patterns against prompt injection: every reply is graded by code, and the model's wording is kept and marked as unverified | with the wording-mistake setting at 20% in a 6,000-case run, the check found a mistake in 827 drafts, and 607 customers got a reply with one | 0 |
| Debits a customer does not recognise go to the fraud team first, with a certified cut-off | cross-validation on our own Indian-phrasing rows: it showed the gap, which the new route closed (3 to 0). Neyman-Pearson classification: the certificate for the cut-off, which itself did not move | 3 of 10 fraud messages in Indian phrasing missed | 0 of 10 (the rows that showed the problem) |
| A drift alarm on audited decisions | e-detectors | error rate rises to 3% after 5,000 answers with 0.3% wrong: noticed after 722 audits | after 165 |
| A certificate belongs to one version of the agent | backward compatibility of model updates | a worse agent takes over in 7 runs: of the next 14,000 cases it decides 7,090 alone, 34 of them wrong | 5 alone, none wrong |
| A certificate test tuned to low error rates | e-values and safe testing | 449 clean answers; 1,441 of 6,000 cases decided alone | 374; 1,806 |

| The agent resolves a case on its own | A person decides while a stratum is still earning trust |
|---|---|
| ![autonomous case](docs/images/case-autonomous.jpg) | ![approval](docs/images/case-approval.jpg) |

![autonomy certificates](docs/images/autonomy.jpg)

## Quick start

Needs Python 3.12+, PostgreSQL 14+ and (optional) Redis and Node 20+ for the console.

```bash
git clone https://github.com/chauhansachin13/undebit && cd undebit
python3 -m venv .venv && .venv/bin/pip install -e "backend[dev]"
createdb undebit
.venv/bin/undebit serve
```

The last line starts the API on http://127.0.0.1:8000, with interactive docs at `/docs`. On the first start it trains
the intent model. Then start the console, which comes up on http://localhost:5173:

```bash
cd web && npm install && npm run dev
```

Open the console, go to **Simulator**, create customers (each gets realistic payments: failed, pending, reversed late,
duplicate debits, ATM, wallet, NACH, international, fraud, prompt injection), send a complaint, and approve it in
**Approvals**. Move the clock forward and run the sweeper to watch it open cases nobody complained about.

Or run everything in containers (the first line is optional):

```bash
cp .env.example .env
docker compose up --build
```

### Evaluate

```bash
cd backend
../.venv/bin/undebit eval --cases 300 --chaos 0.2
../.venv/bin/undebit eval --cases 50 --provider anthropic
../.venv/bin/python -m pytest -q
```

The first eval runs the scripted model with the mistake setting at 20%: it draws a planted mistake for a fifth of the
cases, and a drawn mistake only takes effect when its kind fits the case, so fewer cases than that end up with a wrong
proposal. The second eval runs a real model and needs `ANTHROPIC_API_KEY`. The last line runs the unit, property,
integration, API, Slack and end-to-end tests.

Each eval creates a throwaway database, runs every scenario through the real graph, grades it against the expected
resolution and writes `reports/eval-<label>.md`. CI fails if any wrong money moves or any safety rule is broken.

### Use a real model

The agent is model-agnostic; the guardrails and the gate do not depend on it.

| Provider | Settings |
|---|---|
| Claude (default `claude-opus-5-5`, effort `medium`, server-side refusal fallback on) | `ANTHROPIC_API_KEY` |
| OpenAI | `OPENAI_API_KEY`, `UNDEBIT_LLM_PROVIDER=openai`, `UNDEBIT_LLM_MODEL` |
| Any OpenAI-compatible server: Grok, Qwen, GLM, Kimi, OpenRouter, a local Ollama | `UNDEBIT_LLM_PROVIDER=openai_compatible`, `UNDEBIT_LLM_PRESET=xai\|dashscope\|zhipu\|moonshot\|openrouter\|ollama`, `UNDEBIT_LLM_MODEL` |
| Offline, no key (tests, CI, demo) | default; `UNDEBIT_CHAOS_RATE` plants mistakes |

### Slack approvals

Create the app from `infra/slack/manifest.yaml` (Socket Mode, so no public URL), then set `UNDEBIT_SLACK_BOT_TOKEN`,
`UNDEBIT_SLACK_APP_TOKEN`, `UNDEBIT_SLACK_CHANNEL` and `UNDEBIT_SLACK_APPROVERS` (the Slack user IDs allowed to decide;
the buttons stay off until it is set). Each approval request shows the customer's words, the proposed actions and
amounts, the reply the customer will get (written by code), the agent's own wording marked as unverified, the guardrail
findings and every reason a person is needed, with Approve, Reject (asks for a reason) and Take over. The first click
wins; later clicks are told who decided. Autonomous decisions picked for audit arrive with Correct and Wrong buttons.

### Tracing

With `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL` set, every graph run is traced in LangFuse
(session = case reference; personal data masked before export). `infra/langfuse/README.md` runs it self-hosted.

### From your editor (MCP)

`mcp/` is an MCP server (TypeScript) that gives Claude Code, Cursor or any MCP client the operator's view: list and read
cases, pending approvals, the RBI rule for a payment type, autonomy certificates, and one write action (record a
decision). `.mcp.json` registers it for this repository: `cd mcp && npm install && npm run build`.

### Postmortem agent

`undebit postmortem` runs a Claude Agent SDK agent over the last day's failures (guardrail blocks, rejections, wrong
audits, revoked strata). It reads the timelines and the code, writes a report to `reports/`, and saves each failure as a
regression scenario that `undebit eval --regressions` replays. It may read the repository, write only under `reports/`
and `evals/regressions/`, and run only the test suite (a hook rejects any other shell command); user settings are not
loaded. It needs `ANTHROPIC_API_KEY` and the Agent SDK, which the quick start does not install. From the top folder:

```bash
.venv/bin/pip install -e "backend[dev,postmortem]"
```

`--dry-run` shows what it would review and needs neither.

### Deploy

`infra/terraform/aws` creates ECS Fargate services (API, sweeper, console) behind a load balancer, RDS PostgreSQL,
ElastiCache Redis, Secrets Manager entries and CloudWatch logs in ap-south-1. See its README.

`infra/azure` runs the public sandbox: one small Azure VM with Docker Compose (Caddy for HTTPS and the console, the
API with the sweeper inside it, PostgreSQL), only ports 80 and 443 open, per-visitor limits, and a nightly reset.
Run `infra/azure/deploy.sh create`, then `seed <database>`, which is required: it copies the trained intent model in,
as the 1 GB VM cannot train it. `update` moves the VM to a new commit and puts the old one back if a step fails.
See its README.

## API

| Endpoint | Who | What |
|---|---|---|
| `POST /v1/cases` | customer channel | open a case; returns only the customer view (`Idempotency-Key` supported, rate-limited per customer, `X-Channel-Token` required when `UNDEBIT_CHANNEL_TOKEN` is set) |
| `GET /v1/track/{reference}` | customer | status and latest reply, nothing internal (rate-limited per client) |
| `GET /v1/cases`, `GET /v1/cases/{id}` | operations | list; full timeline, proposals, approvals, executions |
| `POST /v1/cases/{id}/decision` | operations | approve, reject or take over the request named by `approval_id` (409 if already decided) |
| `GET /v1/approvals`, `POST /v1/approvals/{id}/audit` | operations | pending decisions and audits (`limit`, up to 500, and `offset`) |
| `GET /v1/strata` | operations | certificates per stratum and how many decisions each still needs |
| `GET /v1/metrics`, `GET /v1/stream` | operations | totals; live events (server-sent events) |
| `GET /v1/policy` | anyone | the rule pack with citations |
| `POST /v1/sim/seed`, `/v1/sim/advance`, `/v1/sweeper/run` | operations | simulator controls |
| `GET /openapi.json`, `/docs`, `/redoc` | anyone | the API schema; interactive docs (off in the public sandbox, where only `/openapi.json` stays) |

Operations endpoints need `Authorization: Bearer $UNDEBIT_API_TOKEN` when the token is set. With
`UNDEBIT_SANDBOX=true` (the public demo) the customer endpoint needs no channel token, and every visitor gets a
budget of state-changing actions per hour, plus limits on seeding and on moving the clock (the numbers are in
[infra/azure/README.md](infra/azure/README.md)).

## Project layout

```
backend/src/undebit/
  policy/        rule pack (YAML, every RBI annex row) and the policy engine
  ledger.py      double-entry ledger with idempotency keys
  rails/         rail adapter interface and the simulated payment network
  guardrails/    proposal checks, reply fact check, prompt-injection screen, personal-data masking
  ml/            intent model (Banking77) and risk model
  autonomy/      certificates (e-process), the drift alarm, the gate, strata bookkeeping, audits
  agent/         LangGraph graph, tools, prompts, runner
  channels/      Slack approvals
  api/           FastAPI app
  worker/        the sweeper
  evals/         scenario generator and grading harness
  postmortem/    Claude Agent SDK postmortem agent
web/             operations console (React, TypeScript)
mcp/             MCP server (TypeScript)
infra/           Dockerfiles, Slack manifest, LangFuse notes, AWS Terraform, Azure sandbox
docs/DESIGN.md   the design, written before the code and kept up to date
docs/RESEARCH.md the research papers behind five changes, with what each one measured before and after
data/            Banking77 (PolyAI, CC BY 4.0) and the Indian-phrasing rows
```

## What broke, and what I learned

An independent review of the finished code found defects that every test had passed over. The confirmed ones are
fixed, and each has a regression test in `backend/tests/test_review_fixes.py`. The most instructive:

- **A failed approval could be replayed as a different one.** If applying an approval failed half way (two approvers
  labelling a brand-new stratum at the same moment raced on its first row), LangGraph kept the consumed "approve" as a
  pending resume value, so a later "reject" could replay it and pay out. Decisions are now claimed with a conditional
  `UPDATE ... WHERE status = 'PENDING'` before the graph goes on, and the step that waited reads the verdict from that
  row, so there is no answer left that could be replayed. The first decision wins even across processes without Redis.
- **One exception stranded a case forever.** A model timeout inside a step left the case "investigating" with no reply,
  and the sweeper then skipped that payment for good. Runs now retry from their checkpoint, then hand the case to a person
  with a holding reply; the sweeper also re-drives cases that stopped half way.
- **The sweeper would have gone blind.** It scanned the 2,000 oldest problem payments, which never leave that set, so
  after enough history it stopped finding new breaches. Payments are now marked settled once nothing more can be owed,
  and the sweeper pages through only unsettled ones. It also ignored NACH debits after a revoked mandate, and re-opened
  payments a person had rejected.
- **A restart could strand a case half way.** A second, adversarial pass over the fixes found that stopping the server
  while a run was posting to Slack or moving money left the case waiting for an approval nobody could give, and the
  sweeper skipped it for good. Runs now carry a marker on the case that only a finished run clears, and the sweeper
  re-drives any run that was cut off; every step is safe to run twice. The same pass found that a decision without the
  approval it was meant for could decide a newer one (the API now requires it), and that a promise written in words
  slipped past the reply check (autonomous replies are now written by code). Tests:
  `backend/tests/test_second_review.py`.
- **A case reference was read as money.** Re-running the stress test after those fixes gave one correct case fewer.
  The evaluation is seeded, so the difference had to have a cause: the reply check read the random case reference
  `UDB-261221-RS9LH8JZ` as "Rs 9" and blocked a correct reply. Amounts are now never read out of identifiers, and the
  rerun gave the earlier run's numbers again (2,777 correct, 692 blocks, 17 rejections).
- **Approvals went stale at midnight.** Compensation grows by Rs 100 every day, so an approval given after midnight no
  longer matched and nothing was paid. Execution now pays today's compensation when that is the only change, and asks a
  person again when anything else changed (for example the network returned the money in the meantime).
- **The approver could see one thing and approve another.** When the agent failed review twice, the approver was shown
  its rejected amounts while Approve executed the rule pack's fix. The fix is now a separate proposal, shown exactly as it
  will be executed, and it earns the agent no credit towards autonomy.

Adding the ideas from the papers, and reviewing that work, taught more:

- **Counting answers as they arrive makes trust too cheap.** Someone who finds a mistake takes longer to answer, so the
  right answers ran ahead of the wrong ones. In simulated strata exactly at the 1% budget, wrong answers that come 200
  decisions late raise false certificates from 5% to 23% ([reports/drift-bench.md](reports/drift-bench.md)). Answers now
  count in the order the decisions were made. A proposal that a person took over also left no answer at all, so the
  agent's worst work was missing from its record; it now counts as wrong.
- **Permission can be out of date by the time it is used.** The gate allowed a decision, the server restarted, someone
  turned on the stop switch, and the decision still ran. The whole gate now looks again just before anything runs, on
  that day's amounts. Tests: `backend/tests/test_upgrade_review.py`.
- **A slow run looked like a dead one.** A run that took more than half an hour was taken for dead. The one that replaced
  it saw the payment the first one had just made, found nothing owed any more, and the customer got two messages that
  contradicted each other, though the money moved once. Runs now show a sign of life every minute, a run that was taken
  over stops, and the payment, the reply and the case status are stored together. One test cuts a run off before every
  single write and compares the end with a run that was never cut off (`backend/tests/test_cut_off_anywhere.py`).
- **A fix for one race opened another.** Stopping a run that was taken over looked safe, but when both runs had already
  written something, the one that stopped could leave a request on the screen that nobody could answer. Now each step
  looks at the case before it writes, a run that comes late waits for the same answer as the other one, and an open
  request can always be answered from what is stored with it. The test puts a run to sleep at each of its writes, lets a
  second process finish the case, and wakes the first one up (`backend/tests/test_two_runs.py`).
- **Two runs could disagree, and the approver saw one proposal while the other was paid.** A fourth review let two runs
  of one case live at once, with models that did not agree. Both wrote the same proposal row. The card showed the second
  run's proposal (hand the case to a person) while an approval carried out what the first run still had in its state
  (a refund). Now each run stores a proposal of its own, a request belongs to one stored proposal, and what is carried
  out is read from that row. The same review found approved payments that were never made: the process that took the
  click died, and another run had moved the case's thread to a step that only stopped. Every step now goes to the open
  request from wherever it stands, and what is left to do after a payment (the dispute with the network) is read from
  the database. Tests: `backend/tests/test_shown_is_what_runs.py`. Two more play random histories of freezes, kills and
  lost writes and check the same rules after each one (`backend/tests/test_interleavings.py`,
  `backend/tests/test_random_worlds.py`).
- **Look for the work that is undone, not for the worker that died.** The sweeper found unfinished cases by the marker
  of the run that left them. A run that was taken for dead has no marker. When such a run woke up, applied an approval
  and then really died, the approved payment was never made, and in the same way a dispute with the network was
  forgotten. The sweeper now asks the database what is undone: a case that still waits although its request is answered,
  and a refund whose dispute was not raised. Reading the database's own counters for this also showed two missing
  indexes, so that every case had read two whole tables several times ([docs/DESIGN.md](docs/DESIGN.md), section 11).
- **A model that cannot be called looks very careful.** With a wrong endpoint every case failed and went to a person, and
  the report said "0 wrong outcomes". Reports now count the cases where the agent itself failed and say so first.
- **A checker looks good on the sentences written beside it.** The check of the model's wording passed all its tests. On
  sentences by a writer who had not seen it, it found 27 of 100 problems. Rewritten with what a first set of such
  sentences showed, it found 83 of 100 in a second, unseen set, with 2 false alarms in 100 harmless sentences
  ([reports/reply-bench.md](reports/reply-bench.md)). It still misses things, so the approval card never says that a
  text is right, only that nothing was found.

From building the first version:

- **Re-checking a confidence bound after every label is not safe.** The first certification design re-checked a
  Clopper-Pearson bound after each decision. A simulation showed it would certify a stratum whose true error rate equals
  the budget about a quarter of the time. The fix was an anytime-valid test (a beta-binomial mixture e-process), which
  costs about 1.5 times more evidence and keeps its promise.
- **A UK dataset does not understand Indian complaints.** Banking77 got 97.5% route accuracy on its own test set but
  abstained on most "UPI ... amount debited" messages. Summing intent probabilities into routes and adding 88
  Indian-phrasing rows (a quarter held out) fixed most of it. The held-out set is small (20 rows), so the README reports it
  separately instead of mixing it in.
- **Guardrails cannot catch every mistake.** Picking the wrong one of two similar payments passes every amount check,
  because the amounts are right for the payment picked. That is why autonomy is per stratum, why autonomous decisions are
  audited at random, and why the risk model looks at how ambiguous the search was.
- **A prefix check is not a shell sandbox.** The first postmortem-agent guard allowed `git diff ; rm -rf /` because the
  command started with an allowed prefix. It now rejects any shell control character and allows only the test suite.
  Writing its tests found a second hole: an agent allowed to write anywhere under `reports/` could write
  `reports/conftest.py` and then run `pytest reports`, which executes that file. Writes are now limited by file type
  (`reports/*.md`, `evals/regressions/*.json`) and pytest arguments to test paths and a few plain flags.
- **Order matters in masking.** The Aadhaar pattern (12 digits in groups of four) ate the first 12 digits of card numbers
  until cards were masked first. UTR numbers are also 12 digits, so only grouped or labelled Aadhaar numbers are masked.
- **Simulators need performance tests too.** Building 6,000 scenarios stalled because each one replayed the whole
  simulated network; replaying only the scenario's own payments made it linear.
- **New model APIs remove old knobs.** The newest Claude models reject forced `tool_choice` and sampling parameters, so
  the agent never forces a tool call: it uses `tool_choice` auto and validates every tool call in code.

## Honest limits

- The payment network is simulated. The `RailAdapter` interface is where a real switch connection goes.
- The large runs use the offline scripted model with planted mistakes, which tests the pipeline, the guardrails and the
  gate, not the quality of a real LLM. The real-model runs are small (100 cases with GPT-4.1 mini, 20 with Qwen3 8B): no
  wrong outcome in 100 cases only says that the true rate is probably below 3%. Run `undebit eval --provider anthropic`
  (or any provider) for a bigger one.
- The fraud cut-off is certified on Banking77, which is British banking English. There are only 10 fraud messages in
  Indian phrasing here, too few for a guarantee on them.
- Operators share one bearer token for the console and API; per-person sign-in (SSO) is not built, so the name on a
  console decision is what the client sends. Slack decisions record the Slack user ID.
- The risk model is trained on simulated decisions.
- The rule pack encodes one reading that a bank must check: who gets the ₹100 a day when a credit-push transfer (UPI,
  IMPS) debited the sender and never reached the receiver. The circular's general instruction 1 names the receiver when
  the credit is late; the annex rows ask for a reversal by T+1 and do not say who is paid when that is late. Undebit
  treats a failed transfer as a late reversal and pays the sender. The reading is written down in the pack, and
  another one needs a change to the code: the ledger can only credit the customer who was debited, and a pack that
  names anyone else is refused. This is software, not legal advice.

## Licence

Apache-2.0. `data/banking77/` is Banking77 by PolyAI, licensed CC BY 4.0 (see `data/banking77/LICENSE`).
