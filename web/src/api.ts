// Thin client for the Undebit API. Types mirror the JSON the backend returns.

export const API_URL: string = (import.meta.env.VITE_API_URL as string | undefined) ?? "http://127.0.0.1:8000";

export type CaseStatus =
  | "OPEN"
  | "INVESTIGATING"
  | "AWAITING_APPROVAL"
  | "WAITING_ON_RAIL"
  | "RESOLVED"
  | "ESCALATED"
  | "REJECTED";

export interface CaseRow {
  id: string;
  reference: string;
  status: CaseStatus;
  route: string | null;
  decision: string | null;
  channel: string;
  customer_id: string | null;
  txn_id: string | null;
  message: string;
  stratum: string | null;
  flags: string[];
  created_at: string;
  updated_at: string;
}

export interface Action {
  action: string;
  amount_paise: number;
  reason?: string;
}

export interface Finding {
  code: string;
  severity: "block" | "warn";
  message: string;
}

/** Something code found in the model's own wording (it contradicts the facts, or adds a link or the like). */
export interface DraftFinding {
  code: string;
  message: string;
}

export interface ProposalView {
  id: string;
  attempt: number;
  /** "llm": the agent's proposal; "policy": the rule pack's own fix, written by code. */
  source?: string;
  actions: Action[];
  /** What an approval of this proposal carries out (absent on answers of an older API). See handsOver. */
  executes?: Action[];
  /** The agent's own wording for "llm" proposals (model text, never sent); the code's text for "policy" ones. */
  customer_message: string | null;
  /** The reply the customer gets if this proposal runs, written by code (absent on rows made before it existed). */
  outgoing_reply?: string | null;
  /** Whether the customer was sent this proposal's reply (not after a rejection, for example). */
  reply_sent?: boolean;
  /** What code found in the agent's own wording; null when it was not checked. */
  draft_findings?: DraftFinding[] | null;
  rationale: string | null;
  /** "code" for the rule pack's own fix, and for an escalation that code made because the model did not finish. */
  rationale_source?: "model" | "code";
  guardrail_ok: boolean | null;
  findings: Finding[];
  risk_score: number | null;
  decision: string | null;
  gate_reasons: string[];
  stratum: string | null;
  created_at: string;
}

export interface ApprovalView {
  id: string;
  proposal_id: string;
  status: string;
  reasons: string[];
  audit: boolean;
  requested_at: string;
  decided_at: string | null;
  decided_by: string | null;
  note: string | null;
}

export interface TxnSummary {
  txn_id: string;
  date: string;
  amount_rupees: number;
  counterparty: string;
  rail: string;
  flow: string;
  status: string;
  utr: string;
  domestic: boolean;
}

export interface CaseEvent {
  at: string;
  kind: string;
  actor: string;
  text: string | null;
  data: Record<string, unknown>;
}

export interface CaseDetail extends Omit<CaseRow, "message"> {
  message: string | null;
  intent: string | null;
  intent_confidence: number | null;
  reply: string | null;
  resolved_at: string | null;
  events: CaseEvent[];
  proposals: ProposalView[];
  approvals: ApprovalView[];
  executions: { action: string; amount_paise: number; journal_id: string | null; external_ref: string | null; executed_at: string }[];
  transaction?: TxnSummary | null;
}

export interface ApprovalPayload {
  approval_id: string;
  case_id: string;
  reference: string;
  route: string | null;
  /** What the customer wrote, or ("code") a note that there was no complaint. */
  customer_message: string;
  customer_message_source?: "customer" | "code";
  transaction: TxnSummary | null;
  proposal: {
    actions: Action[];
    /** What an approval carries out (absent on answers of an older API). See handsOver. */
    executes?: Action[];
    /** The reply the customer gets if this is approved (for an audit: the reply that was sent). */
    reply: string | null;
    /** "code": written by code from the executed facts; "model": a row made before replies were (unverified). */
    reply_source?: "code" | "model";
    /** The agent's own wording: model text, unverified, not sent. */
    model_draft?: string | null;
    draft_findings?: DraftFinding[] | null;
    rationale: string | null;
    rationale_source?: "model" | "code";
    findings: Finding[];
    risk_score: number | null;
    stratum: string | null;
    source?: string;
  };
  reasons: string[];
  audit: boolean;
  status: string;
  /** Once the request is decided: what the customer has been told since (null: nothing yet). */
  customer_got?: string | null;
  requested_at: string;
}

export interface StratumRow {
  stratum: string;
  /** The kind of case, without the agent version. */
  kind?: string;
  version?: string | null;
  /** The drift alarm's level; the stratum loses autonomy when it reaches drift_threshold. */
  drift?: number | null;
  pending_audits?: number;
  /** Certified, but every case of this kind goes to a person at the moment: why. */
  paused?: string | null;
  n: number;
  wrong: number;
  certified: boolean;
  revoked: boolean;
  revoke_reason: string | null;
  upper_bound: number | null;
  needs_more: number | null;
  certified_at: string | null;
}

export interface Health {
  ok: boolean;
  sandbox?: boolean;
  version: string;
  llm: string;
  now: string;
  sim_clock: boolean;
  redis: boolean;
  slack: boolean;
  tracing: boolean;
}

export interface Metrics {
  cases_by_status: Record<string, number>;
  decisions: Record<string, number>;
  pending_approvals: number;
  pending_audits: number;
  refunded: string;
  compensation_paid: string;
  autonomous_share: number;
}

export interface PolicyPack {
  pack: string;
  title: string;
  citation: string;
  source_url: string;
  compensation_per_day: string;
  general_instructions: string[];
  interpretations: { id: string; text: string }[];
  rules: { id: string; annex_row: string; rail: string; flow: string; incident: string; remedy: string; tat_days: number; compensation: string }[];
}

/** What POST /v1/cases returns: the customer's view only. */
export interface CustomerView {
  id: string;
  reference: string;
  status: CaseStatus;
  reply: string | null;
  opened: string;
  updated: string;
}

export interface Sample {
  customer_id: string;
  kind: string;
  message: string | null;
  sweeper_txn: string | null;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

function token(): string | null {
  return localStorage.getItem("undebit.token");
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  if (init.body) headers.set("Content-Type", "application/json");
  const t = token();
  if (t) headers.set("Authorization", `Bearer ${t}`);
  const res = await fetch(`${API_URL}${path}`, { ...init, headers });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = (await res.json()) as { detail?: unknown };
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* keep statusText */
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

export const post = <T>(path: string, body: unknown) => api<T>(path, { method: "POST", body: JSON.stringify(body) });

/**
 * Whether approving this proposal carries out nothing: the agent asked for a person, or its proposal was refused and
 * the rule pack has no fix. Nothing is paid then and a person takes the case, whatever is clicked. False where the
 * API does not say what an approval carries out, so that an older answer is shown as it always was.
 */
export function handsOver(p: { executes?: Action[] | null } | null | undefined): boolean {
  const runs = p?.executes;
  return Array.isArray(runs) && runs.length === 0;
}

/** A case answer without the payment (the decision endpoint used to leave it out) keeps the payment already shown. */
export function keepTransaction(next: CaseDetail, prev: CaseDetail | null): CaseDetail {
  if (next.transaction != null || prev?.id !== next.id || prev.transaction == null) return next;
  return { ...next, transaction: prev.transaction };
}
