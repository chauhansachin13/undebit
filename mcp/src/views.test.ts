import assert from "node:assert/strict";
import { test } from "node:test";
import { approvalForModel, caseForModel, caseRowForModel } from "./views.js";

const REPLY = "We have refunded ₹2,400. Your reference number is UDB-1.";
const DRAFT = "You will get ₹9,999 today.";
const FINDING = { code: "amount_not_computed", message: "Mentions an amount the rules did not compute." };

const llm = {
  id: "prop_1",
  source: "llm",
  actions: [{ action: "REVERSE_DEBIT", amount_paise: 240000 }],
  customer_message: DRAFT,
  outgoing_reply: REPLY,
  reply_sent: true,
  draft_findings: [FINDING],
  rationale: "breached",
  rationale_source: "model",
  decision: "HUMAN",
};

test("a case says who wrote each text and whether the customer got it", () => {
  const shown = caseForModel({ id: "case_1", message: "Where is my money?", reply: REPLY, proposals: [llm] });
  assert.equal(shown.customer_wrote, "Where is my money?");
  assert.equal(shown.last_reply_sent, REPLY);
  const [p] = shown.proposals;
  assert.deepEqual(p.reply, { text: REPLY, written_by: "code", sent_to_customer: true });
  assert.deepEqual(p.agent_wording, {
    text: DRAFT,
    written_by: "the agent's model (unverified)",
    sent_to_customer: false,
    code_found: [FINDING.message],
  });
  assert.equal(p.reasoning?.written_by, "the agent's model (unverified)");
  assert.ok(!JSON.stringify(shown).includes("customer_message"), "one name would stand for two writers");
});

test("rejected, blocked, rule-pack and older proposals", () => {
  const rejected = caseForModel({ proposals: [{ ...llm, reply_sent: false }] }).proposals[0];
  assert.equal(rejected.reply?.sent_to_customer, false);
  const blocked = caseForModel({ proposals: [{ ...llm, outgoing_reply: null, reply_sent: false, decision: "BLOCK" }] }).proposals[0];
  assert.equal(blocked.reply, null);
  assert.equal(blocked.agent_wording?.sent_to_customer, false);
  const rules = caseForModel({ proposals: [{ ...llm, source: "policy", customer_message: REPLY, rationale_source: "code" }] }).proposals[0];
  assert.equal(rules.proposed_by, "the rule pack");
  assert.equal(rules.agent_wording, null);
  assert.equal(rules.reasoning?.written_by, "code");
  // Before replies were written by code, the customer got the agent's wording.
  const older = caseForModel({ proposals: [{ ...llm, outgoing_reply: null }] }).proposals[0];
  assert.equal(older.reply, null);
  assert.equal(older.agent_wording?.sent_to_customer, true);
  // Code gave up in the model's place: there is no wording of the model's.
  const gaveUp = caseForModel({ proposals: [{ ...llm, customer_message: "", rationale_source: "code" }] }).proposals[0];
  assert.equal(gaveUp.agent_wording, null);
  assert.equal(gaveUp.reasoning?.written_by, "code");
});

const request = {
  approval_id: "apr_1",
  case_id: "case_1",
  reference: "UDB-1",
  audit: false,
  customer_message: "Where is my money?",
  transaction: { amount_rupees: 2400 },
  reasons: ["not certified yet"],
  proposal: { ...llm, reply: REPLY, reply_source: "code", model_draft: DRAFT, findings: [], risk_score: 0.02 },
};

test("a pending approval carries what the reviewer has to check", () => {
  const shown = approvalForModel(request);
  assert.equal(shown.customer_wrote, "Where is my money?");
  assert.deepEqual(shown.reply, { text: REPLY, written_by: "code", sent_to_customer: false });
  assert.deepEqual(shown.agent_wording?.code_found, [FINDING.message]);
  assert.equal(approvalForModel({ ...request, audit: true }).reply?.sent_to_customer, true);
  // The sweeper opened it: the text there is a note that code wrote.
  const swept = { ...request, customer_message: "(no message: opened by the sweeper)", customer_message_source: "code" };
  assert.equal(approvalForModel(swept).customer_wrote, null);
});

const TO_A_PERSON = [{ action: "ESCALATE_TO_HUMAN", amount_paise: 0 }];

test("a pending approval says what approving it carries out", () => {
  const paid = approvalForModel({ ...request, proposal: { ...request.proposal, executes: llm.actions } });
  assert.deepEqual(paid.approving_executes, [{ action: "REVERSE_DEBIT", amount_paise: 240000 }]);
  // A request that only hands the case over: nothing runs, so nothing is paid, whatever the verdict.
  const handOver = approvalForModel({ ...request, proposal: { ...request.proposal, actions: TO_A_PERSON, executes: [] } });
  assert.deepEqual(handOver.approving_executes, []);
  assert.deepEqual(handOver.actions, TO_A_PERSON);
  // A request that an older release opened on a refused proposal still names its amount. Nothing of it runs.
  const refused = approvalForModel({ ...request, proposal: { ...request.proposal, executes: [] } });
  assert.deepEqual([refused.actions, refused.approving_executes], [llm.actions, []]);
  // An API that does not say what runs: not known, which is not "nothing".
  assert.equal(approvalForModel(request).approving_executes, null);
  // An audit asks for no approval: its decision has run.
  const audit = approvalForModel({ ...request, audit: true, proposal: { ...request.proposal, executes: llm.actions } });
  assert.equal(audit.approving_executes, null);
  assert.ok(!("executes" in handOver), "one name for it in this view");
});

test("a case keeps what an approval of each proposal carries out", () => {
  const handOver = { ...llm, id: "prop_2", source: "policy", actions: TO_A_PERSON, executes: [] };
  const shown = caseForModel({ id: "case_1", proposals: [{ ...llm, executes: llm.actions }, handOver] });
  assert.deepEqual(
    shown.proposals.map((p: any) => p.executes),
    [llm.actions, []],
  );
});

test("a list row keeps its fields and says that the customer wrote the message", () => {
  assert.deepEqual(caseRowForModel({ id: "case_1", status: "RESOLVED", message: "Hello" }), {
    id: "case_1",
    status: "RESOLVED",
    customer_wrote: "Hello",
  });
});
