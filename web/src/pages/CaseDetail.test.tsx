import { renderToStaticMarkup } from "react-dom/server";
import { StaticRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import type { ApprovalPayload, ApprovalView, CaseDetail as Detail, ProposalView } from "../api";
import { Proposed } from "./Approvals";
import { CaseView, ProposalReply, decisionToast } from "./CaseDetail";

const REF = "UDB-261221-ABCD2345";
const CODE_REPLY = `Your payment of ₹2,400 to Ravi Kumar on 2026-12-21 did not complete, and the money is on its way back. Under RBI rules it must reach you by 2026-12-22. Your reference number is ${REF}.`;
const DRAFT = `We have refunded ₹2,400 to your account. Your reference number is ${REF}.`;

const agent: ProposalView = {
  id: "prop_1",
  attempt: 1,
  source: "llm",
  actions: [{ action: "WAIT_FOR_AUTO_REVERSAL", amount_paise: 0 }],
  customer_message: DRAFT,
  outgoing_reply: CODE_REPLY,
  draft_findings: [
    { code: "false_completion", message: "Says money was paid or returned, but no payment is part of this resolution." },
  ],
  rationale: "assess_policy: within_tat under upi.p2p_not_credited.",
  guardrail_ok: true,
  findings: [],
  risk_score: null,
  decision: "HUMAN",
  gate_reasons: [],
  stratum: null,
  created_at: "2026-12-21T10:00:00+00:00",
};

function render(p: ProposalView, pending = true): string {
  return renderToStaticMarkup(<ProposalReply p={p} pending={pending} />).replaceAll("&#x27;", "'");
}

describe("proposal reply", () => {
  it("shows the code-written reply first and the model's wording apart, as unverified text", () => {
    const html = render(agent);
    expect(html).toContain("Reply the customer gets if you approve (written by code)");
    expect(html).toContain("Agent's own wording (not sent; model text, unverified)");
    expect(html).toContain("Says money was paid or returned, but no payment is part of this resolution.");
    expect(html).toContain("Agent's reasoning (model text, unverified): assess_policy");
    expect(html).not.toContain("Reason:");
    expect(html.indexOf(CODE_REPLY)).toBeGreaterThan(-1);
    expect(html.indexOf(CODE_REPLY)).toBeLessThan(html.indexOf(DRAFT));
    expect(html).toContain("<details");
  });

  it("says the wording was checked when code found nothing in it", () => {
    const html = render({ ...agent, customer_message: CODE_REPLY, draft_findings: [] });
    expect(html).toContain("Code found nothing in it that contradicts the facts.");
  });

  it("says whether the customer got the reply once the proposal is decided", () => {
    const sent = render({ ...agent, reply_sent: true }, false);
    expect(sent).toContain("Reply the customer got (written by code)");
    const rejected = render({ ...agent, reply_sent: false }, false);
    expect(rejected).toContain("Reply prepared for this proposal, not sent (written by code)");
    expect(rejected).not.toContain('class="reply"');
    for (const html of [sent, rejected]) expect(html).not.toContain("if you approve");
  });

  it("does not call code's reason for giving up the agent's reasoning, nor invent a wording for it", () => {
    const html = render({ ...agent, customer_message: "", draft_findings: null, rationale: "The model declined this request.", rationale_source: "code" });
    expect(html).toContain("Reason: The model declined this request.");
    expect(html).not.toContain("model text");
  });

  it("labels the text of a row made before replies were written by code as the agent's", () => {
    const html = render({ ...agent, outgoing_reply: undefined, draft_findings: undefined, reply_sent: true }, false);
    expect(html).toContain("Reply the customer got (the agent's wording: model text, unverified)");
    expect(html).toContain(DRAFT);
    expect(html).not.toContain("<details");
  });

  it("never presents the wording of a proposal the guardrails stopped as a reply", () => {
    const html = render({ ...agent, decision: "BLOCK", guardrail_ok: false, outgoing_reply: null, draft_findings: null }, false);
    expect(html).not.toContain("Reply the customer");
    expect(html).not.toContain("Reply prepared");
    expect(html).toContain("Agent's own wording (not sent; model text, unverified)");
    expect(html).toContain(DRAFT);
  });

  it("shows the rule pack's own fix as code text with a plain reason", () => {
    const html = render({ ...agent, source: "policy", customer_message: CODE_REPLY, outgoing_reply: CODE_REPLY, draft_findings: null, rationale: "The rule pack's own resolution." });
    expect(html).toContain("Reply the customer gets if you approve (written by code)");
    expect(html).toContain("Reason: The rule pack's own resolution.");
    expect(html).not.toContain("model text");
  });
});

// What an approval carries out is in `executes`. An empty list: nothing is paid and a person takes the case.
const HOLDING = `A colleague is reviewing your case and will reply soon. Your reference number is ${REF}.`;
const REFUSAL = "REVERSE_DEBIT is not allowed here; the policy (None, status not_covered) allows: ESCALATE_TO_HUMAN.";

/** The agent's refund of a payment that the rules do not cover: the guardrails stopped it. */
const refused: ProposalView = {
  ...agent,
  id: "prop_refused",
  actions: [{ action: "REVERSE_DEBIT", amount_paise: 150000 }],
  executes: [],
  outgoing_reply: null,
  draft_findings: null,
  guardrail_ok: false,
  findings: [{ code: "action_not_allowed", severity: "block", message: REFUSAL }],
  decision: "BLOCK",
  gate_reasons: ["the proposal failed the guardrails"],
};

/** What is stored when the rule pack has no fix either: a person takes the case. */
const handOver: ProposalView = {
  ...agent,
  id: "prop_hand_over",
  attempt: 2,
  source: "policy",
  actions: [{ action: "ESCALATE_TO_HUMAN", amount_paise: 0 }],
  executes: [],
  customer_message: HOLDING,
  outgoing_reply: HOLDING,
  draft_findings: null,
  rationale: "The rule pack has no resolution that code can carry out here, so a person takes the case.",
  rationale_source: "code",
  gate_reasons: ["the agent's proposal failed review 2 time(s)", REFUSAL],
};

const PAID = [
  { action: "REVERSE_DEBIT", amount_paise: 240000 },
  { action: "PAY_COMPENSATION", amount_paise: 30000 },
];
const payout: ProposalView = { ...agent, id: "prop_payout", actions: PAID, executes: PAID, gate_reasons: ["this kind of case is not certified yet"] };

function request(p: ProposalView, more: Partial<ApprovalView> = {}): ApprovalView {
  return {
    id: `apr_${p.id}`,
    proposal_id: p.id,
    status: "PENDING",
    reasons: p.gate_reasons,
    audit: false,
    requested_at: "2026-12-21T10:00:00+00:00",
    decided_at: null,
    decided_by: null,
    note: null,
    ...more,
  };
}

function aCase(proposals: ProposalView[], approvals: ApprovalView[], more: Partial<Detail> = {}): Detail {
  return {
    id: "case_1",
    reference: REF,
    status: "AWAITING_APPROVAL",
    route: "failed_transfer",
    decision: "HUMAN",
    channel: "chat",
    customer_id: "cus_00001",
    txn_id: null,
    message: "Where is my money?",
    stratum: null,
    flags: [],
    created_at: "2026-12-21T10:00:00+00:00",
    updated_at: "2026-12-21T10:05:00+00:00",
    intent: null,
    intent_confidence: null,
    reply: null,
    resolved_at: null,
    events: [],
    proposals,
    approvals,
    executions: [],
    ...more,
  };
}

/** The page of a case, as the console shows it once the case is loaded. */
function page(c: Detail): string {
  const nothing = () => {};
  return renderToStaticMarkup(
    <StaticRouter location={`/cases/${c.id}`}>
      <CaseView c={c} error={null} note="" busy={false} toast={null} onNote={nothing} onDecide={nothing} onAudit={nothing} />
    </StaticRouter>,
  ).replaceAll("&#x27;", "'");
}

function buttons(html: string): string[] {
  return [...html.matchAll(/<button[^>]*>([^<]*)<\/button>/g)].map((m) => m[1]);
}

/** The list under a heading of the proposal card ("" when the heading is not on the page). */
function listUnder(html: string, heading: string): string {
  const at = html.indexOf(heading);
  return at < 0 ? "" : html.slice(at, html.indexOf("</ul>", at));
}

const NOTHING_PAID = "Nothing is paid whichever button you choose: the case goes to a person.";

describe("case page: what an approval carries out", () => {
  it("does not offer to execute a request that only hands the case to a person", () => {
    const html = page(aCase([refused, handOver], [request(handOver)]));
    expect(buttons(html)).toEqual(["Approve", "Reject", "Take over"]);
    expect(html).toContain(NOTHING_PAID);
    expect(html.indexOf(NOTHING_PAID)).toBeLessThan(html.indexOf("<button")); // above the buttons
    // The customer gets the holding reply whatever is clicked.
    expect(html).toContain("Reply the customer gets (written by code)");
    expect(html).not.toContain("if you approve");
    expect(html).not.toContain("Approve and execute");
  });

  it("does not call it the rule pack's own fix when the rule pack has none", () => {
    expect(page(aCase([refused, handOver], [request(handOver)]))).toContain("<h2>The rule pack has no fix");
    const fix: ProposalView = { ...payout, id: "prop_fix", source: "policy", customer_message: CODE_REPLY, rationale_source: "code" };
    expect(page(aCase([refused, fix], [request(fix)]))).toContain("<h2>The rule pack's own fix");
    const decided = aCase([refused, handOver], [request(handOver, { status: "APPROVED" })], { status: "ESCALATED" });
    expect(page(decided)).toContain("<h2>The rule pack has no fix");
    // The agent's own request for a person keeps its heading.
    const asked: ProposalView = { ...handOver, source: "llm", rationale_source: "model" };
    expect(page(aCase([asked], [request(asked)]))).toContain("<h2>Agent's proposal");
  });

  it("says the same of a request that an older release opened on the refused proposal itself", () => {
    const asked: ProposalView = { ...refused, decision: "HUMAN", outgoing_reply: HOLDING, gate_reasons: handOver.gate_reasons };
    const html = page(aCase([asked], [request(asked)]));
    expect(html).toContain("₹1,500"); // what was proposed is still shown
    expect(buttons(html)).toEqual(["Approve", "Reject", "Take over"]);
    expect(html).toContain(NOTHING_PAID);
    expect(html).not.toContain("if you approve");
  });

  it("does not call the agent's wording of an old escalation the reply that the customer gets", () => {
    // Made before replies were written by code: no outgoing_reply. Every answer to it sends the holding reply.
    const old: ProposalView = { ...agent, id: "prop_old", actions: [{ action: "ESCALATE_TO_HUMAN", amount_paise: 0 }], executes: [] };
    const asked: ProposalView = { ...old, outgoing_reply: null, customer_message: "We will call you back.", decision: "HUMAN" };
    const html = page(aCase([asked], [request(asked)]));
    expect(html).toContain("Agent's wording, not sent: the customer is told that a colleague is reviewing the case");
    expect(html).toContain('<div class="draft">We will call you back.</div>');
    expect(html).not.toContain("Reply the customer gets (the agent's wording");
    expect(html).toContain(NOTHING_PAID);
  });

  it("offers to execute a payout, and says that its reply depends on the approval", () => {
    const html = page(aCase([payout], [request(payout)]));
    expect(buttons(html)).toEqual(["Approve and execute", "Reject", "Take over"]);
    expect(html).toContain("Reply the customer gets if you approve (written by code)");
    expect(html).not.toContain("Nothing is paid");
  });

  it("reads as before when the API does not say what an approval carries out", () => {
    const { executes: _executes, ...older } = handOver;
    const html = page(aCase([older], [request(older)]));
    expect(buttons(html)).toEqual(["Approve and execute", "Reject", "Take over"]);
    expect(html).toContain("Reply the customer gets if you approve (written by code)");
    expect(html).not.toContain("Nothing is paid");
  });
});

describe("case page: the toast after a decision", () => {
  const after = (status: Detail["status"], approvals: ApprovalView[] = []) => aCase([payout], approvals, { status });
  const approved = request(payout, { status: "APPROVED" });

  it("says that an approval was executed only when it was", () => {
    expect(decisionToast("approve", after("RESOLVED", [approved]))).toBe("Approved and executed");
    expect(decisionToast("approve", after("WAITING_ON_RAIL", [approved]))).toBe("Approved and executed");
  });

  it("says that a person has the case when the approval carried out nothing", () => {
    expect(decisionToast("approve", after("ESCALATED", [approved]))).toBe("Approved. Nothing was paid: a person has the case now");
  });

  it("says that a person is asked again when the facts changed before the payment", () => {
    const again = request(handOver);
    expect(decisionToast("approve", after("AWAITING_APPROVAL", [approved, again]))).toBe(
      "Approved, but not executed: the facts changed and a person is asked again",
    );
    // No new request, and nothing settled yet: only what is known is said.
    expect(decisionToast("approve", after("AWAITING_APPROVAL", [approved]))).toBe("Approved");
    expect(decisionToast("approve", after("INVESTIGATING", [approved]))).toBe("Approved");
  });

  it("keeps the words for a rejection and a take-over", () => {
    expect(decisionToast("reject", after("ESCALATED"))).toBe("Rejected");
    expect(decisionToast("take_over", after("ESCALATED"))).toBe("You own this case now");
  });
});

describe("case page: who decided, and what the guardrails stopped", () => {
  it("does not say that a person decides a case which the agent decided alone", () => {
    const alone: ProposalView = { ...payout, decision: "AUTO", reply_sent: true, gate_reasons: ["all checks passed and the stratum is certified"] };
    const audit = request(alone, { audit: true, reasons: ["random audit of an autonomous decision"] });
    const html = page(aCase([alone], [audit], { status: "RESOLVED", decision: "AUTO" }));
    expect(listUnder(html, "Why the agent decided alone:")).toContain("all checks passed and the stratum is certified");
    expect(html).not.toContain("Why a person decides");
    expect(buttons(html)).toEqual(["Correct", "Wrong"]);
  });

  it("says why a person decides when one does", () => {
    const html = page(aCase([payout], [request(payout)]));
    expect(listUnder(html, "Why a person decides:")).toContain("this kind of case is not certified yet");
    expect(html).not.toContain("Why the agent decided alone");
  });

  it("lists under earlier attempts only what the guardrails found in the other proposals", () => {
    const html = page(aCase([refused, handOver], [request(handOver)]));
    expect(listUnder(html, "Guardrails stopped earlier attempts:")).toContain(REFUSAL);
    expect(html).not.toContain("Guardrails stopped this proposal");

    // The run failed after a second refusal, so the proposal on the page is itself one that was stopped.
    const TYPO = "PAY_COMPENSATION must be ₹300, as the rules compute it.";
    const second: ProposalView = { ...refused, id: "prop_second", attempt: 2, findings: [{ code: "amount_mismatch", severity: "block", message: TYPO }] };
    const stopped = page(aCase([refused, second], [], { status: "ESCALATED" }));
    expect(listUnder(stopped, "Guardrails stopped earlier attempts:")).toContain(REFUSAL);
    expect(listUnder(stopped, "Guardrails stopped earlier attempts:")).not.toContain(TYPO);
    expect(listUnder(stopped, "Guardrails stopped this proposal:")).toContain(TYPO);
    expect(listUnder(stopped, "Guardrails stopped this proposal:")).not.toContain(REFUSAL);

    // One proposal, stopped: there are no earlier attempts to speak of.
    expect(page(aCase([refused], [], { status: "INVESTIGATING" }))).not.toContain("earlier attempts");
  });
});

describe("approvals list", () => {
  const NOTE = "Approving pays nothing: a person takes the case";

  function row(proposal: Partial<ApprovalPayload["proposal"]>, audit = false): ApprovalPayload {
    return {
      approval_id: "apr_1",
      case_id: "case_1",
      reference: REF,
      route: null,
      customer_message: "Where is my money?",
      transaction: null,
      proposal: { actions: [], reply: HOLDING, rationale: null, findings: [], risk_score: null, stratum: null, ...proposal },
      reasons: [],
      audit,
      status: "PENDING",
      requested_at: "2026-12-21T10:00:00+00:00",
    };
  }

  const cell = (a: ApprovalPayload) => renderToStaticMarkup(<Proposed a={a} />);

  it("says next to the actions when approving a request pays nothing", () => {
    expect(cell(row({ actions: handOver.actions, executes: [] }))).toContain(NOTE);
    const older = cell(row({ actions: refused.actions, executes: [] })); // it still names the refused amount
    expect(older).toContain("₹1,500");
    expect(older).toContain(NOTE);
  });

  it("says nothing of the kind about a payout, an audit, or a row that does not say what runs", () => {
    expect(cell(row({ actions: PAID, executes: PAID }))).not.toContain("pays nothing");
    expect(cell(row({ actions: handOver.actions }))).not.toContain("pays nothing");
    expect(cell(row({ actions: handOver.actions, executes: [] }, true))).not.toContain("pays nothing");
  });
});
