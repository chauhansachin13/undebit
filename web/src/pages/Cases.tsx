import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, type CaseRow } from "../api";
import Empty from "../Empty";
import { statusName, statusTone, when } from "../format";
import { EVENT_KINDS, reloadOn } from "../live";

const FILTERS = ["", "AWAITING_APPROVAL", "WAITING_ON_RAIL", "RESOLVED", "ESCALATED"];

export default function Cases() {
  const [rows, setRows] = useState<CaseRow[] | null>(null); // null: not known yet
  const [total, setTotal] = useState(0);
  const [status, setStatus] = useState("");
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();

  const load = useCallback(() => {
    api<{ total: number; cases: CaseRow[] }>(`/v1/cases?limit=100${status ? `&status=${status}` : ""}`)
      .then((r) => {
        setRows(r.cases);
        setTotal(r.total);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  }, [status]);

  useEffect(() => {
    load();
    return reloadOn(EVENT_KINDS, load); // every kind changes a row: a new case, its status, decision or time
  }, [load]);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Cases</h1>
          <p>Every complaint and every payment the sweeper found, newest first.</p>
        </div>
        <span className="spacer" />
        <div className="row">
          {FILTERS.map((f) => (
            <button key={f || "all"} className={`small ${status === f ? "primary" : ""}`} onClick={() => setStatus(f)}>
              {f ? statusName(f) : "All"}
            </button>
          ))}
        </div>
      </div>
      {error && <div className="banner bad">{error}</div>}
      <div className="card" style={{ padding: 0 }}>
        {!rows || rows.length === 0 ? (
          <Empty loaded={rows != null} failed={error != null}>
            {status ? "No case has this status." : "No cases yet. Open the Simulator to create payments and send a complaint."}
          </Empty>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Reference</th>
                <th>Status</th>
                <th>Decided by</th>
                <th>Kind</th>
                <th>What the customer said</th>
                <th>Updated</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((c) => (
                <tr key={c.id} className="clickable" onClick={() => navigate(`/cases/${c.id}`)}>
                  <td className="mono">{c.reference}</td>
                  <td>
                    <span className={`chip ${statusTone(c.status)}`}>{statusName(c.status)}</span>
                  </td>
                  <td>{c.decision === "AUTO" ? <span className="chip good">Agent</span> : c.decision === "HUMAN" ? "Person" : "-"}</td>
                  <td className="muted">{c.channel === "sweeper" ? "Found by sweeper" : (c.route ?? "").replaceAll("_", " ")}</td>
                  <td className="clip">
                    {c.message || <span className="muted">(no complaint)</span>}
                    {c.flags.includes("possible_prompt_injection") && <span className="chip bad" style={{ marginLeft: 6 }}>injection?</span>}
                  </td>
                  <td className="muted">{when(c.updated_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
      {rows && <p className="muted">{total} case(s)</p>}
    </div>
  );
}
