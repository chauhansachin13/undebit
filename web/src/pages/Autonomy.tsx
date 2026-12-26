import { useEffect, useState } from "react";
import { api, type StratumRow } from "../api";
import Empty from "../Empty";
import StratumLabel from "../Stratum";

interface StrataResponse {
  agent_version?: string | null;
  epsilon: number;
  alpha: number;
  drift_threshold?: number;
  clean_answers_needed?: number | null;
  strata: StratumRow[];
}

/** "45 / 2,000": how close the drift alarm is to stopping this kind of case. */
export function driftText(level: number | null | undefined, threshold: number | undefined): string {
  if (level == null || !threshold) return "-";
  return `${Math.round(level).toLocaleString("en-IN")} / ${Math.round(threshold).toLocaleString("en-IN")}`;
}

/** What the agent may do with this kind of case at the moment, and why if it may not. */
export function standing(s: StratumRow): { label: string; tone: string; why?: string } {
  if (s.certified && s.paused) return { label: "Paused", tone: "warn", why: s.paused };
  if (s.certified) return { label: "Autonomous", tone: "good" };
  if (s.revoked) return { label: "Revoked", tone: "bad", why: s.revoke_reason ?? undefined };
  return { label: "Shadow mode", tone: "" };
}

/** What the page says while nothing runs alone. It speaks of now: a certificate can have been earned and lost again. */
export function nothingRunsAlone(strata: StratumRow[], needed?: number | null): string | null {
  const certified = strata.filter((s) => s.certified);
  if (certified.some((s) => !s.paused)) return null;
  if (certified.length > 0) return "Every decision goes to a person at the moment, also for the kinds of case with a certificate.";
  const answers = needed ? ` (${needed} correct answers with none wrong)` : "";
  return `This agent version holds no certificate at the moment. Every decision goes to a person until its kind of case earns one${answers}.`;
}

function Standing({ row }: { row: StratumRow }) {
  const { label, tone, why } = standing(row);
  return (
    <>
      <span className={`chip ${tone}`.trim()}>{label}</span>
      {why && <div className="muted">{why}</div>}
    </>
  );
}

export default function Autonomy() {
  const [data, setData] = useState<StrataResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const alone = data && nothingRunsAlone(data.strata, data.clean_answers_needed);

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
      {data?.agent_version && (
        <p className="muted">
          Agent version <span className="mono">{data.agent_version}</span>. Certificates belong to one version: a new model, prompt,
          tool set or rule pack earns its own.
        </p>
      )}
      {alone && <div className="banner warn">{alone}</div>}
      <div className="card" style={{ padding: 0 }}>
        {!data || data.strata.length === 0 ? (
          <Empty loaded={data != null} failed={error != null}>
            No labelled decisions yet. Approve or reject a few proposals to start collecting evidence.
          </Empty>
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
                <th className="num" title="The drift alarm: audits of the agent's own decisions push it up when they are wrong. At the limit the agent stops deciding this kind of case alone.">
                  Drift
                </th>
                <th className="num" title="Audits nobody has answered yet. While too many wait, the agent does not act alone.">Open audits</th>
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
                    <Standing row={s} />
                  </td>
                  <td className="num">{s.certified ? "-" : s.needs_more ?? "error rate too high"}</td>
                  <td className="num">{driftText(s.drift, data.drift_threshold)}</td>
                  <td className="num">{s.pending_audits ?? 0}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
