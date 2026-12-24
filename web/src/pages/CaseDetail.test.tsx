import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { ProposalView } from "../api";
import { ProposalReply } from "./CaseDetail";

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
    expect(html).toContain("Reply the customer will get (written by code)");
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

  it("does not say 'will get' once nobody is deciding", () => {
    expect(render(agent, false)).toContain("Reply (written by code)");
  });

  it("labels the text of a row made before replies were written by code as the agent's", () => {
    const html = render({ ...agent, outgoing_reply: undefined, draft_findings: undefined });
    expect(html).toContain("Reply to the customer (the agent's wording: model text, unverified)");
    expect(html).toContain(DRAFT);
    expect(html).not.toContain("<details");
  });

  it("never presents the wording of a proposal the guardrails stopped as a reply", () => {
    const html = render({ ...agent, decision: "BLOCK", guardrail_ok: false, outgoing_reply: null, draft_findings: null }, false);
    expect(html).not.toContain("Reply to the customer");
    expect(html).not.toContain("Reply (written by code)");
    expect(html).toContain("Agent's own wording (not sent; model text, unverified)");
    expect(html).toContain(DRAFT);
  });

  it("shows the rule pack's own fix as code text with a plain reason", () => {
    const html = render({ ...agent, source: "policy", customer_message: CODE_REPLY, outgoing_reply: CODE_REPLY, draft_findings: null, rationale: "The rule pack's own resolution." });
    expect(html).toContain("Reply the customer will get (written by code)");
    expect(html).toContain("Reason: The rule pack's own resolution.");
    expect(html).not.toContain("model text");
  });
});
