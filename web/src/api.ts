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

export interface ProposalView {
  id: string;
  attempt: number;
  actions: Action[];
  customer_message: string | null;
  rationale: string | null;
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
  transaction?: TxnSummary;
}

export interface ApprovalPayload {
  approval_id: string;
  case_id: string;
  reference: string;
  route: string | null;
  customer_message: string;
  transaction: TxnSummary | null;
  proposal: { actions: Action[]; reply: string | null; rationale: string | null; findings: Finding[]; risk_score: number | null; stratum: string | null };
  reasons: string[];
  audit: boolean;
  status: string;
  requested_at: string;
}

export interface StratumRow {
  stratum: string;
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

/** Subscribe to live case events; returns a function that closes the stream. */
export function subscribe(onEvent: (e: { kind?: string; case_id?: string }) => void): () => void {
  const source = new EventSource(`${API_URL}/v1/stream`);
  const handler = (msg: MessageEvent<string>) => {
    try {
      onEvent(JSON.parse(msg.data) as { kind?: string; case_id?: string });
    } catch {
      /* ignore malformed events */
    }
  };
  for (const kind of ["triage", "proposal", "awaiting_approval", "executed", "reply"]) {
    source.addEventListener(kind, handler as EventListener);
  }
  return () => source.close();
}
