// What the tools show a model. The API's rows name their texts for the console, which labels them on screen; here the
// names have to say it: who wrote a text, and whether the customer ever got it.

export interface Wording {
  text: string;
  written_by: string;
  sent_to_customer: boolean;
  /** What code found in it: it contradicts the facts, or adds a link and the like. */
  code_found?: string[];
}

const MODEL = "the agent's model (unverified)";

/** The agent's own wording of a reply. It is kept for the reviewer and not sent; until replies were written by code
 *  it was the reply. */
function wording(text: string | null | undefined, sent: boolean, findings: { message: string }[] | null | undefined): Wording | null {
  if (!text) return null;
  return { text, written_by: MODEL, sent_to_customer: sent, ...(findings ? { code_found: findings.map((f) => f.message) } : {}) };
}

function reasoning(text: string | null | undefined, source: string | undefined) {
  return text ? { text, written_by: source === "code" ? "code" : MODEL } : null;
}

function proposal(p: any) {
  const byAgent = (p.source ?? "llm") === "llm";
  const { customer_message, outgoing_reply, reply_sent, draft_findings, rationale, rationale_source, source, ...rest } = p;
  return {
    ...rest,
    proposed_by: byAgent ? "agent" : "the rule pack",
    reply: outgoing_reply ? { text: outgoing_reply, written_by: "code", sent_to_customer: Boolean(reply_sent) } : null,
    agent_wording: byAgent ? wording(customer_message, Boolean(reply_sent) && !outgoing_reply, draft_findings) : null,
    reasoning: reasoning(rationale, rationale_source ?? (byAgent ? "model" : "code")),
  };
}

/** GET /v1/cases/{id}, and what a decision returns. Each proposal keeps `executes`: what an approval of it carries out
 *  (empty: nothing is paid and a person takes the case). */
export function caseForModel(c: any) {
  const { message, reply, proposals, ...rest } = c;
  return { ...rest, customer_wrote: message, last_reply_sent: reply, proposals: (proposals ?? []).map(proposal) };
}

/** GET /v1/cases: rows without proposals. */
export function caseRowForModel(c: any) {
  const { message, ...rest } = c;
  return { ...rest, customer_wrote: message };
}

/** GET /v1/approvals */
export function approvalForModel(a: any) {
  const p = a.proposal;
  const byCode = p.reply_source === "code";
  return {
    approval_id: a.approval_id,
    case_id: a.case_id,
    reference: a.reference,
    audit: a.audit,
    customer_wrote: a.customer_message_source === "code" ? null : a.customer_message, // else a note that nobody complained
    payment: a.transaction,
    actions: p.actions,
    // What an approval carries out. Empty: nothing is paid and a person takes the case, whatever the verdict. Null: not
    // known (an API that does not say), or nothing to approve (an audit: its decision has run).
    approving_executes: a.audit ? null : (p.executes ?? null),
    why_a_person: a.reasons,
    guardrail_findings: (p.findings ?? []).map((f: any) => f.message),
    risk_score: p.risk_score,
    // For an audit the reply was sent; otherwise the customer gets it if the proposal is approved (whatever the
    // verdict, when approving executes nothing).
    reply: p.reply ? { text: p.reply, written_by: byCode ? "code" : MODEL, sent_to_customer: Boolean(a.audit) } : null,
    agent_wording: byCode ? wording(p.model_draft, false, p.draft_findings) : null,
    reasoning: reasoning(p.rationale, p.rationale_source),
  };
}
