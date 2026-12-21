import { useEffect, useState } from "react";
import { NavLink, Route, Routes } from "react-router-dom";
import { BookOpen, CheckSquare, FlaskConical, Inbox, Search, ShieldCheck, Wallet } from "lucide-react";
import { api, type Health, type Metrics } from "./api";
import { when } from "./format";
import { reloadOn, type EventKind } from "./live";
import Cases from "./pages/Cases";
import CaseDetail from "./pages/CaseDetail";
import Approvals from "./pages/Approvals";
import Autonomy from "./pages/Autonomy";
import Rules from "./pages/Rules";
import Simulator from "./pages/Simulator";
import Track from "./pages/Track";

// The figures shown here (waiting count, money paid, the agent's share) change with these kinds.
// Health does not change with case events, so only the 15 s timer reloads it.
const METRIC_CHANGES: EventKind[] = ["proposal", "awaiting_approval", "executed", "reply"];

export function SandboxNote() {
  return (
    <div className="sandbox-note">
      Public sandbox. Payments, customers and the clock are simulated, and the model is a scripted stand-in that
      plants mistakes in a few proposals so you can watch the checks catch them. Anyone can use it; it resets every
      night. Everything typed here is visible to everyone, so do not enter real account numbers, UPI IDs or phone
      numbers.
    </div>
  );
}

export default function App() {
  const [health, setHealth] = useState<Health | null>(null);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [offline, setOffline] = useState(false);

  useEffect(() => {
    const load = () =>
      Promise.all([api<Health>("/health"), api<Metrics>("/v1/metrics")])
        .then(([h, m]) => {
          setHealth(h);
          setMetrics(m);
          setOffline(false);
        })
        .catch(() => setOffline(true));
    const loadMetrics = () =>
      api<Metrics>("/v1/metrics")
        .then((m) => {
          setMetrics(m);
          setOffline(false);
        })
        .catch(() => setOffline(true));
    load();
    const stop = reloadOn(METRIC_CHANGES, loadMetrics);
    const timer = window.setInterval(load, 15000);
    return () => {
      stop();
      window.clearInterval(timer);
    };
  }, []);

  return (
    <div className="shell">
      <aside className="side">
        <div className="brand">
          <Wallet size={18} />
          <div>
            Undebit
            <small>Failed-payment resolution</small>
          </div>
        </div>
        <nav className="nav">
          <NavLink to="/" end>
            <Inbox size={16} /> Cases
          </NavLink>
          <NavLink to="/approvals">
            <CheckSquare size={16} /> Approvals
            {metrics && metrics.pending_approvals + metrics.pending_audits > 0 && (
              <span className="count">{metrics.pending_approvals + metrics.pending_audits}</span>
            )}
          </NavLink>
          <NavLink to="/autonomy">
            <ShieldCheck size={16} /> Autonomy
          </NavLink>
          <NavLink to="/rules">
            <BookOpen size={16} /> Rules
          </NavLink>
          <NavLink to="/simulator">
            <FlaskConical size={16} /> Simulator
          </NavLink>
          <NavLink to="/track">
            <Search size={16} /> Track a case
          </NavLink>
        </nav>
      </aside>
      <div className="main">
        <header className="topbar">
          <span className="muted">Operations console</span>
          <span className="spacer" />
          <span className="meta">
            {offline && <span className="chip bad">API not reachable</span>}
            {health && (
              <>
                <span title="Clock used for TAT deadlines">{health.sim_clock ? "Simulated time" : "Time"}: {when(health.now)}</span>
                <span className="chip">{health.llm}</span>
                {health.slack && <span className="chip good">Slack connected</span>}
                {health.tracing && <span className="chip info">Tracing on</span>}
              </>
            )}
          </span>
        </header>
        {health?.sandbox && <SandboxNote />}
        <Routes>
          <Route path="/" element={<Cases />} />
          <Route path="/cases/:id" element={<CaseDetail />} />
          <Route path="/approvals" element={<Approvals />} />
          <Route path="/autonomy" element={<Autonomy />} />
          <Route path="/rules" element={<Rules />} />
          <Route path="/simulator" element={<Simulator metrics={metrics} />} />
          <Route path="/track" element={<Track />} />
        </Routes>
      </div>
    </div>
  );
}
