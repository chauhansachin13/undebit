import { useEffect, useState } from "react";
import { api, type PolicyPack } from "../api";

export default function Rules() {
  const [pack, setPack] = useState<PolicyPack | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api<PolicyPack>("/v1/policy")
      .then(setPack)
      .catch((e: Error) => setError(e.message));
  }, []);

  if (!pack) return <div className="page">{error ? <div className="banner bad">{error}</div> : <p className="muted">Loading…</p>}</div>;

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Rules</h1>
          <p>
            {pack.title}.{" "}
            <a href={pack.source_url} target="_blank" rel="noreferrer">
              {pack.citation}
            </a>
          </p>
        </div>
      </div>
      <div className="card" style={{ padding: 0 }}>
        <table>
          <thead>
            <tr>
              <th>Annex row</th>
              <th>Payment</th>
              <th>Incident</th>
              <th>What must happen</th>
              <th className="num">TAT</th>
              <th>Compensation</th>
            </tr>
          </thead>
          <tbody>
            {pack.rules.map((r) => (
              <tr key={r.id}>
                <td>{r.annex_row}</td>
                <td>
                  {r.rail} <span className="muted">{r.flow.replaceAll("_", " ")}</span>
                </td>
                <td>{r.incident}</td>
                <td>{r.remedy}</td>
                <td className="num">{r.tat_days ? `T+${r.tat_days}` : "-"}</td>
                <td>{r.compensation || "-"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="grid cols-2" style={{ marginTop: 12 }}>
        <div className="card">
          <h2>General instructions (quoted)</h2>
          <ul className="list">
            {pack.general_instructions.map((g) => (
              <li key={g}>{g}</li>
            ))}
          </ul>
        </div>
        <div className="card">
          <h2>How Undebit reads them</h2>
          <ul className="list">
            {pack.interpretations.map((i) => (
              <li key={i.id}>{i.text}</li>
            ))}
          </ul>
        </div>
      </div>
    </div>
  );
}
