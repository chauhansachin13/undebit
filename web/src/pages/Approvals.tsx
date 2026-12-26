import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, handsOver, type ApprovalPayload } from "../api";
import Empty from "../Empty";
import { actionName, rupees, when } from "../format";
import { reloadOn, type EventKind } from "../live";

// Requests are added (awaiting_approval; executed adds random audits) and decided (executed, reply).
const CHANGES: EventKind[] = ["awaiting_approval", "executed", "reply"];

export default function Approvals() {
  const [items, setItems] = useState<ApprovalPayload[] | null>(null); // null: not known yet
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    api<{ approvals: ApprovalPayload[] }>("/v1/approvals?status=PENDING")
      .then((r) => {
        setItems(r.approvals);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  }, []);

  useEffect(() => {
    load();
    return reloadOn(CHANGES, load);
  }, [load]);

  const decisions = items && items.filter((a) => !a.audit);
  const audits = items && items.filter((a) => a.audit);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Approvals</h1>
          <p>Proposals waiting for a person, and random audits of decisions the agent made on its own. The same list is posted in Slack.</p>
        </div>
      </div>
      {error && <div className="banner bad">{error}</div>}
      <Section title="Waiting for a decision" items={decisions} failed={error != null} />
      <div style={{ height: 16 }} />
      <Section title="Audits" items={audits} failed={error != null} />
    </div>
  );
}

/** What a request proposes, with a note where approving it carries out nothing: the list has no button that says so. */
export function Proposed({ a }: { a: ApprovalPayload }) {
  return (
    <>
      {a.proposal.actions.map((x) => (
        <div key={x.action}>
          {actionName(x.action)} {x.amount_paise ? <strong>{rupees(x.amount_paise)}</strong> : null}
        </div>
      ))}
      {!a.audit && handsOver(a.proposal) && <div className="muted">Approving pays nothing: a person takes the case</div>}
    </>
  );
}

function Section({ title, items, failed }: { title: string; items: ApprovalPayload[] | null; failed: boolean }) {
  return (
    <div className="card" style={{ padding: 0 }}>
      <h2 style={{ padding: "14px 16px 0" }}>{items ? `${title} (${items.length})` : title}</h2>
      {!items || items.length === 0 ? (
        <Empty loaded={items != null} failed={failed}>
          Nothing here.
        </Empty>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Case</th>
              <th>Proposed</th>
              <th>Why a person</th>
              <th>Asked</th>
            </tr>
          </thead>
          <tbody>
            {items.map((a) => (
              <tr key={a.approval_id}>
                <td>
                  <Link to={`/cases/${a.case_id}`} className="mono">
                    {a.reference}
                  </Link>
                  {a.customer_message_source === "code" ? (
                    <div className="muted">{a.customer_message}</div>
                  ) : (
                    <div className="muted clip" style={{ maxWidth: 260 }} title="What the customer wrote">
                      Customer: “{a.customer_message}”
                    </div>
                  )}
                </td>
                <td>
                  <Proposed a={a} />
                </td>
                <td>
                  <ul className="list">
                    {a.reasons.slice(0, 3).map((r) => (
                      <li key={r}>{r}</li>
                    ))}
                  </ul>
                </td>
                <td className="muted">{when(a.requested_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
