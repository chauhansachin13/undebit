import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, keepTransaction, post, type CaseDetail as Detail, type ProposalView } from "../api";
import { actionName, rupees, statusName, statusTone, when } from "../format";
import { EVENT_KINDS, reloadOn } from "../live";
import StratumLabel from "../Stratum";

/**
 * The reply a proposal sends, and for the agent's proposals the model's own wording beside it. The reply is written
 * by code from the facts that run; the model's wording and reasoning are shown as unverified text and are never sent.
 * A proposal the guardrails stopped sends nothing, so only the model's wording is shown. Other rows without an
 * outgoing_reply were made before replies were written by code: their text is labelled as the agent's.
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
      ? "Reply the customer gets if you approve"
      : "Reply prepared for this proposal, not sent";
  const writer = byCode ? "written by code" : "the agent's wording: model text, unverified";
  return (
    <>
      {reply && (
        <>
          <p className="muted" style={{ marginBottom: 4 }}>
            {what} ({writer})
          </p>
          <div className={p.reply_sent || pending ? "reply" : "draft"}>{reply}</div>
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

  async function decide(verdict: "approve" | "reject" | "take_over") {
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
        approval_id: pending?.id ?? null, // the request on screen; a newer one is not decided by this click
      });
      setCase((prev) => keepTransaction(d, prev)); // the answer may come without the payment
      setNote("");
      setToast(verdict === "approve" ? "Approved and executed" : verdict === "reject" ? "Rejected" : "You own this case now");
      window.setTimeout(() => setToast(null), 2500);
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

  const pending = c.approvals.find((a) => a.status === "PENDING" && !a.audit);
  const pendingAudit = c.approvals.find((a) => a.status === "PENDING" && a.audit);
  // The one a person has to decide on, else the newest.
  const last = c.proposals.find((p) => p.id === (pending ?? pendingAudit)?.proposal_id) ?? c.proposals[c.proposals.length - 1];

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
                {last.source === "policy" ? "The rule pack's own fix" : "Agent's proposal"}{" "}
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
              {c.proposals.some((p) => p.findings.some((f) => f.severity === "block")) && (
                <>
                  <p style={{ marginBottom: 4 }}>Guardrails stopped earlier attempts:</p>
                  <ul className="list">
                    {c.proposals.flatMap((p) => p.findings.filter((f) => f.severity === "block").map((f, i) => (
                      <li key={`${p.id}-${i}`} className="finding">
                        {f.message}
                      </li>
                    )))}
                  </ul>
                </>
              )}
              {last.gate_reasons.length > 0 && (
                <>
                  <p style={{ marginBottom: 4 }}>Why a person decides:</p>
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
              <textarea id="note" value={note} onChange={(e) => setNote(e.target.value)} placeholder="What you checked, or what is wrong" />
              <div className="row" style={{ marginTop: 10 }}>
                {pending ? (
                  <>
                    <button className="primary" disabled={busy} onClick={() => decide("approve")}>
                      Approve and execute
                    </button>
                    <button className="danger" disabled={busy} onClick={() => decide("reject")}>
                      Reject
                    </button>
                    <button disabled={busy} onClick={() => decide("take_over")}>
                      Take over
                    </button>
                  </>
                ) : (
                  <>
                    <button className="primary" disabled={busy} onClick={() => audit(pendingAudit!.id, true)}>
                      Correct
                    </button>
                    <button className="danger" disabled={busy} onClick={() => audit(pendingAudit!.id, false)}>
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
