import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { post, type CustomerView, type Metrics, type Sample } from "../api";

export default function Simulator({ metrics }: { metrics: Metrics | null }) {
  const [samples, setSamples] = useState<Sample[]>([]);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();

  async function run<T>(fn: () => Promise<T>, done: (r: T) => string) {
    setBusy(true);
    setError(null);
    try {
      setNote(done(await fn()));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Simulator</h1>
          <p>
            A simulated payment network so the whole system runs without a bank. Create customers with real-looking failures, send their
            complaints, move the clock forward and let the sweeper find what nobody complained about.
          </p>
        </div>
      </div>
      {error && <div className="banner bad">{error}</div>}
      {note && <div className="banner good">{note}</div>}

      {metrics && (
        <div className="grid cols-4" style={{ marginBottom: 12 }}>
          <div className="card stat">
            <div className="label">Refunded</div>
            <div className="value">{metrics.refunded}</div>
          </div>
          <div className="card stat">
            <div className="label">Compensation paid</div>
            <div className="value">{metrics.compensation_paid}</div>
          </div>
          <div className="card stat">
            <div className="label">Decided by the agent alone</div>
            <div className="value">{Math.round(metrics.autonomous_share * 100)}%</div>
          </div>
          <div className="card stat">
            <div className="label">Waiting for people</div>
            <div className="value">{metrics.pending_approvals + metrics.pending_audits}</div>
          </div>
        </div>
      )}

      <div className="card">
        <h2>Controls</h2>
        <div className="row">
          <button
            className="primary"
            disabled={busy}
            onClick={() =>
              run(
                () => post<{ samples: Sample[] }>("/v1/sim/seed", { scenarios: 12, seed: Math.floor(Math.random() * 10000) }),
                (r) => {
                  setSamples((s) => [...r.samples, ...s]);
                  return `Created ${r.samples.length} customers with payments.`;
                },
              )
            }
          >
            Create 12 customers
          </button>
          {[6, 24, 72].map((h) => (
            <button key={h} disabled={busy} onClick={() => run(() => post<{ now: string }>("/v1/sim/advance", { hours: h }), (r) => `Clock moved to ${new Date(r.now).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" })}.`)}>
              +{h < 24 ? `${h} h` : `${h / 24} day${h > 24 ? "s" : ""}`}
            </button>
          ))}
          <button
            disabled={busy}
            onClick={() =>
              run(
                () => post<{ opened: number; closed_waiting: number; rail_updates: number }>("/v1/sweeper/run", {}),
                (r) => `Sweeper: ${r.rail_updates} network updates, ${r.opened} new case(s), ${r.closed_waiting} waiting case(s) closed.`,
              )
            }
          >
            Run the sweeper
          </button>
        </div>
      </div>

      <div className="card" style={{ padding: 0 }}>
        <h2 style={{ padding: "14px 16px 0" }}>Complaints ready to send</h2>
        {samples.length === 0 ? (
          <div className="empty">Create customers first.</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Customer</th>
                <th>Scenario</th>
                <th>Message</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {samples.map((s, i) => (
                <tr key={`${s.customer_id}-${i}`}>
                  <td className="mono">{s.customer_id}</td>
                  <td className="muted">{s.kind.replaceAll("_", " ")}</td>
                  <td>{s.message ?? <span className="muted">No complaint: the sweeper will find it.</span>}</td>
                  <td>
                    {s.message && (
                      <button
                        className="small"
                        disabled={busy}
                        onClick={() =>
                          run(
                            () => post<CustomerView>("/v1/cases?wait=true", { customer_id: s.customer_id, message: s.message }),
                            (c) => {
                              navigate(`/cases/${c.id}`);
                              return `Opened ${c.reference}.`;
                            },
                          )
                        }
                      >
                        Send
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
