import { useEffect, useState } from "react";
import { api, type StratumRow } from "../api";
import StratumLabel from "../Stratum";

interface StrataResponse {
  epsilon: number;
  alpha: number;
  strata: StratumRow[];
}

export default function Autonomy() {
  const [data, setData] = useState<StrataResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api<StrataResponse>("/v1/strata")
      .then(setData)
      .catch((e: Error) => setError(e.message));
  }, []);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Autonomy</h1>
          <p>
            The agent acts on its own only in a stratum (kind of case, actions, amount band) whose evidence shows an error rate below{" "}
            {data ? `${data.epsilon * 100}%` : "the budget"} at {data ? `${(1 - data.alpha) * 100}%` : ""} confidence. The test stays valid
            when it is re-checked after every label, so autonomy can be granted, and taken away, the moment the evidence changes.
          </p>
        </div>
      </div>
      {error && <div className="banner bad">{error}</div>}
      <div className="card" style={{ padding: 0 }}>
        {!data || data.strata.length === 0 ? (
          <div className="empty">No labelled decisions yet. Approve or reject a few proposals to start collecting evidence.</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Stratum</th>
                <th className="num">Labelled</th>
                <th className="num">Wrong</th>
                <th className="num" title="95% anytime-valid upper bound on the error rate">Error below</th>
                <th>Status</th>
                <th className="num" title="Correct decisions still needed for a certificate">Still needed</th>
              </tr>
            </thead>
            <tbody>
              {data.strata.map((s) => (
                <tr key={s.stratum}>
                  <td>
                    <StratumLabel value={s.stratum} />
                  </td>
                  <td className="num">{s.n}</td>
                  <td className="num">{s.wrong}</td>
                  <td className="num">{s.upper_bound == null ? "-" : `${(s.upper_bound * 100).toFixed(2)}%`}</td>
                  <td>
                    {s.certified ? (
                      <span className="chip good">Autonomous</span>
                    ) : s.revoked ? (
                      <span className="chip bad" title={s.revoke_reason ?? ""}>
                        Revoked
                      </span>
                    ) : (
                      <span className="chip">Shadow mode</span>
                    )}
                  </td>
                  <td className="num">{s.certified ? "-" : s.needs_more ?? "error rate too high"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
