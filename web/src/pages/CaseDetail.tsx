import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, handsOver, keepTransaction, post, type CaseDetail as Detail, type ProposalView } from "../api";
import { actionName, rupees, statusName, statusTone, when } from "../format";
import { EVENT_KINDS, reloadOn } from "../live";
import StratumLabel from "../Stratum";

/**
 * The reply a proposal sends, and for the agent's proposals the model's own wording beside it. The reply is written
 * by code from the facts that run; the model's wording and reasoning are shown as unverified text and are never sent.
 * A proposal the guardrails stopped sends nothing, so only the model's wording is shown. Other rows without an
 * outgoing_reply were made before replies were written by code: their text is labelled as the agent's.
 * A proposal that carries out nothing (see handsOver) sends its reply whatever the person answers, so its heading
 * does not say "if you approve". If such a row has only the agent's wording (it was made before replies were written by
 * code), that wording is not what the customer gets: every answer sends the holding reply, and the heading says so.
 */
export function ProposalReply({ p, pending }: { p: ProposalView; pending: boolean }) {
  const byAgent = (p.source ?? "llm") === "llm";
  const stopped = p.decision === "BLOCK";
  const byCode = p.outgoing_reply != null || !byAgent || stopped;
  const reply = p.outgoing_reply ?? (stopped ? null : p.customer_message);
  const findings = p.draft_findings ?? [];
  const what = p.reply_sent
    ? "Reply the customer got"
    : pending
      ? handsOver(p)
        ? "Reply the customer gets"
        : "Reply the customer gets if you approve"
      : "Reply prepared for this proposal, not sent";
  const writer = byCode ? "written by code" : "the agent's wording: model text, unverified";
  const notSent = pending && handsOver(p) && !byCode && !p.reply_sent;
  const heading = notSent
    ? "Agent's wording, not sent: the customer is told that a colleague is reviewing the case (older record; model text, unverified)"
    : `${what} (${writer})`;
  return (
    <>
      {reply && (
        <>
          <p className="muted" style={{ marginBottom: 4 }}>
            {heading}
          </p>
          <div className={(p.reply_sent || pending) && !notSent ? "reply" : "draft"}>{reply}</div>
        </>
      )}
      {byAgent && byCode && p.customer_message && (
        <details className="model-text">
          <summary>
            Agent's own wording (not sent; model text, unverified)
            {findings.length > 0 && <span className="finding"> · {findings.length === 1 ? "1 finding" : `${findings.length} findings`}</span>}
          </summary>
          <div className="draft">{p.customer_message}</div>
          {findings.length > 0 ? (
            <ul className="list">
              {findings.map((f) => (
                <li key={f.code} className="finding">
                  {f.message}
                </li>
              ))}
            </ul>
          ) : (
            p.draft_findings && <p className="muted">Code found nothing in it that contradicts the facts.</p>
          )}
        </details>
      )}
      {p.rationale && (
        <p className="muted">
          {byAgent && p.rationale_source !== "code" ? "Agent's reasoning (model text, unverified):" : "Reason:"} {p.rationale}
        </p>
      )}
    </>
  );
}

type Verdict = "approve" | "reject" | "take_over";

/**
 * What the toast says after a decision, read from the case that the answer brought back. An approval is carried out
 * only if there was something to carry out and the facts still stood: a request that hands the case over pays
 * nothing, and when the facts changed after the request was made, a person is asked again.
 */
export function decisionToast(verdict: Verdict, after: Detail): string {
  if (verdict !== "approve") return verdict === "reject" ? "Rejected" : "You own this case now";
  if (after.status === "RESOLVED" || after.status === "WAITING_ON_RAIL") return "Approved and executed";
  if (after.status === "ESCALATED") return "Approved. Nothing was paid: a person has the case now";
  const askedAgain = after.status === "AWAITING_APPROVAL" && after.approvals.some((a) => a.status === "PENDING" && !a.audit);
  return askedAgain ? "Approved, but not executed: the facts changed and a person is asked again" : "Approved";
}

const TOAST_MS = 4000; // long enough to read the longest of them

/** What the guardrails found in the proposals that they stopped (nothing: no heading either). */
function Stopped({ heading, proposals }: { heading: string; proposals: ProposalView[] }) {
  const found = proposals.flatMap((p) =>
    p.findings.filter((f) => f.severity === "block").map((f, i) => ({ key: `${p.id}-${i}`, message: f.message })),
  );
  if (found.length === 0) return null;
  return (
    <>
      <p style={{ marginBottom: 4 }}>{heading}</p>
      <ul className="list">
        {found.map((f) => (
          <li key={f.key} className="finding">
            {f.message}
          </li>
        ))}
      </ul>
    </>
  );
}

export default function CaseDetail() {
  const { id } = useParams();
  const [c, setCase] = useState<Detail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const reviewer = localStorage.getItem("undebit.reviewer") || "ops.console";

  const load = useCallback(() => {
    api<Detail>(`/v1/cases/${id}`)
      .then((d) => {
        setCase(d);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  }, [id]);

  useEffect(() => {
    load();
    if (!id) return;
    // Every kind changes this page. Only this case's events count, and a short wait keeps it prompt
    // while still folding the few events of one step into one reload.
    return reloadOn(EVENT_KINDS, load, { caseId: id, waitMs: 300 });
  }, [id, load]);

  async function decide(verdict: Verdict, approvalId: string) {
    if (verdict === "reject" && note.trim().length < 10) {
      setError("Please write what is wrong (at least 10 characters) before rejecting.");
      return;
    }
    setBusy(true);
    try {
      const d = await post<Detail>(`/v1/cases/${id}/decision`, {
        verdict,
        by: reviewer,
        note: note || null,
        approval_id: approvalId, // the request on screen; a newer one is not decided by this click
      });
      setCase((prev) => keepTransaction(d, prev)); // the answer may come without the payment
      setNote("");
      setToast(decisionToast(verdict, d));
      window.setTimeout(() => setToast(null), TOAST_MS);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function audit(approvalId: string, correct: boolean) {
    setBusy(true);
    try {
      await post(`/v1/approvals/${approvalId}/audit`, { correct, by: reviewer, note: note || null });
      load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (!c) return <div className="page">{error ? <div className="banner bad">{error}</div> : <p className="muted">Loading…</p>}</div>;
  return <CaseView c={c} error={error} note={note} busy={busy} toast={toast} onNote={setNote} onDecide={decide} onAudit={audit} />;
}

interface ViewProps {
  c: Detail;
  error: string | null;
  note: string;
  busy: boolean;
  toast: string | null;
  onNote: (text: string) => void;
  /** A click on one of the three buttons, with the request that was on screen. */
  onDecide: (verdict: Verdict, approvalId: string) => void;
  onAudit: (approvalId: string, correct: boolean) => void;
}

/** The page of a loaded case. It keeps no state of its own, so a test can render it from a case as the API returns it. */
export function CaseView({ c, error, note, busy, toast, onNote, onDecide, onAudit }: ViewProps) {
  const pending = c.approvals.find((a) => a.status === "PENDING" && !a.audit);
  const pendingAudit = c.approvals.find((a) => a.status === "PENDING" && a.audit);
  // The one a person has to decide on, else the newest.
  const last = c.proposals.find((p) => p.id === (pending ?? pendingAudit)?.proposal_id) ?? c.proposals[c.proposals.length - 1];
  // The request on screen carries out nothing: every button then ends the same way, and the page says so.
  const handOver = pending != null && last?.id === pending.proposal_id && handsOver(last);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <p>
            <Link to="/">Cases</Link> / <span className="mono">{c.reference}</span>
          </p>
          <h1>
            {c.channel === "sweeper" ? "Failed payment found by the sweeper" : "Customer complaint"}{" "}
            <span className={`chip ${statusTone(c.status)}`}>{statusName(c.status)}</span>{" "}
            {c.decision === "AUTO" && <span className="chip good">Resolved by the agent alone</span>}
            {c.decision === "HUMAN" && c.status !== "AWAITING_APPROVAL" && <span className="chip">Decided by a person</span>}
          </h1>
        </div>
      </div>
      {error && <div className="banner bad">{error}</div>}
      <div className="grid cols-2">
        <div>
          <div className="card">
            <h2>What the customer said</h2>
            {c.message ? <div className="quote">{c.message}</div> : <p className="muted">No complaint: Undebit opened this case itself.</p>}
            <dl className="kv" style={{ marginTop: 12 }}>
              <dt>Route</dt>
              <dd>
                {(c.route ?? "-").replaceAll("_", " ")}
                {c.intent_confidence != null && <span className="muted"> ({Math.round(c.intent_confidence * 100)}% sure, intent {c.intent})</span>}
              </dd>
              <dt>Opened</dt>
              <dd>{when(c.created_at)}</dd>
              {c.stratum && (
                <>
                  <dt>Stratum</dt>
                  <dd>
                    <StratumLabel value={c.stratum} />
                  </dd>
                </>
              )}
            </dl>
          </div>

          {last && (
            <div className="card">
              <h2>
                {last.source !== "policy" ? "Agent's proposal" : handsOver(last) ? "The rule pack has no fix" : "The rule pack's own fix"}{" "}
                {last.source !== "policy" && c.proposals.length > 1 && <span className="muted">(attempt {last.attempt})</span>}
              </h2>
              <table>
                <tbody>
                  {last.actions.map((a) => (
                    <tr key={a.action}>
                      <td>{actionName(a.action)}</td>
                      <td className="num">{a.amount_paise ? rupees(a.amount_paise) : ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <ProposalReply p={last} pending={pending?.proposal_id === last.id} />
              <Stopped heading="Guardrails stopped this proposal:" proposals={[last]} />
              <Stopped heading="Guardrails stopped earlier attempts:" proposals={c.proposals.filter((p) => p.id !== last.id)} />
              {last.gate_reasons.length > 0 && (
                <>
                  {/* The gate gives its reasons for every decision, also for letting the agent act alone. */}
                  <p style={{ marginBottom: 4 }}>{last.decision === "AUTO" ? "Why the agent decided alone:" : "Why a person decides:"}</p>
                  <ul className="list">
                    {last.gate_reasons.map((r) => (
                      <li key={r}>{r}</li>
                    ))}
                  </ul>
                </>
              )}
              {last.risk_score != null && <p className="muted">Risk model: {last.risk_score.toFixed(2)}</p>}
            </div>
          )}

          {(pending || pendingAudit) && (
            <div className="card" style={{ borderColor: "#f0c36d" }}>
              <h2>{pending ? "Your decision" : "Audit this autonomous decision"}</h2>
              <label htmlFor="note">Note (required to reject)</label>
              <textarea id="note" value={note} onChange={(e) => onNote(e.target.value)} placeholder="What you checked, or what is wrong" />
              {handOver && (
                <p className="muted" style={{ margin: "10px 0 0" }}>
                  Nothing is paid whichever button you choose: the case goes to a person.
                </p>
              )}
              <div className="row" style={{ marginTop: 10 }}>
                {pending ? (
                  <>
                    <button className="primary" disabled={busy} onClick={() => onDecide("approve", pending.id)}>
                      {handOver ? "Approve" : "Approve and execute"}
                    </button>
                    <button className="danger" disabled={busy} onClick={() => onDecide("reject", pending.id)}>
                      Reject
                    </button>
                    <button disabled={busy} onClick={() => onDecide("take_over", pending.id)}>
                      Take over
                    </button>
                  </>
                ) : (
                  <>
                    <button className="primary" disabled={busy} onClick={() => onAudit(pendingAudit!.id, true)}>
                      Correct
                    </button>
                    <button className="danger" disabled={busy} onClick={() => onAudit(pendingAudit!.id, false)}>
                      Wrong
                    </button>
                  </>
                )}
              </div>
            </div>
          )}

          {c.reply && (
            <div className="card">
              <h2>Sent to the customer</h2>
              <div className="reply">{c.reply}</div>
            </div>
          )}
        </div>

        <div>
          {c.transaction && (
            <div className="card">
              <h2>Payment</h2>
              <dl className="kv">
                <dt>Amount</dt>
                <dd>{rupees(Math.round(c.transaction.amount_rupees * 100))}</dd>
                <dt>To</dt>
                <dd>{c.transaction.counterparty}</dd>
                <dt>Type</dt>
                <dd>
                  {c.transaction.rail} {c.transaction.flow.replaceAll("_", " ")}
                  {!c.transaction.domestic && <span className="chip bad"> international</span>}
                </dd>
                <dt>Network says</dt>
                <dd>{c.transaction.status.replaceAll("_", " ").toLowerCase()}</dd>
                <dt>Date</dt>
                <dd>{c.transaction.date}</dd>
                <dt>UTR</dt>
                <dd className="mono">{c.transaction.utr}</dd>
              </dl>
            </div>
          )}
          {c.executions.length > 0 && (
            <div className="card">
              <h2>Executed</h2>
              <table>
                <tbody>
                  {c.executions.map((x) => (
                    <tr key={x.action}>
                      <td>{actionName(x.action)}</td>
                      <td className="num">{x.amount_paise ? rupees(x.amount_paise) : x.external_ref ?? ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <div className="card">
            <h2>Timeline</h2>
            <ul className="timeline">
              {c.events.map((e, i) => (
                <li key={i}>
                  <span className="muted">{when(e.at)}</span>
                  <span>
                    <span className="kind">{e.kind.replaceAll("_", " ")}</span> <span className="muted">· {e.actor}</span>
                    {e.text && <div>{e.text}</div>}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        </div>
      </div>
      {toast && <div className="toast">{toast}</div>}
    </div>
  );
}
