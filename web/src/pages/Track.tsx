import { useState, type FormEvent } from "react";
import { api } from "../api";
import { statusName, when } from "../format";

interface Tracked {
  reference: string;
  status: string;
  reply: string | null;
  opened: string;
  updated: string;
}

/** What a customer sees with their reference number (RBI's ODR rules ask for tracking by reference). */
export default function Track() {
  const [ref, setRef] = useState("");
  const [result, setResult] = useState<Tracked | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setResult(null);
    try {
      setResult(await api<Tracked>(`/v1/track/${encodeURIComponent(ref.trim())}`));
    } catch (err) {
      setError((err as Error).message);
    }
  }

  return (
    <div className="page" style={{ maxWidth: 640 }}>
      <div className="page-head">
        <div>
          <h1>Track a case</h1>
          <p>The customer's view: status and our latest reply, nothing internal.</p>
        </div>
      </div>
      <form className="card row" onSubmit={submit}>
        <input value={ref} onChange={(e) => setRef(e.target.value)} placeholder="UDB-261221-ABC123" style={{ flex: 1 }} aria-label="Reference number" />
        <button className="primary" type="submit" disabled={ref.trim().length < 8}>
          Track
        </button>
      </form>
      {error && <div className="banner bad" style={{ marginTop: 12 }}>{error}</div>}
      {result && (
        <div className="card" style={{ marginTop: 12 }}>
          <h2>
            {result.reference} · {statusName(result.status)}
          </h2>
          {result.reply ? <div className="reply">{result.reply}</div> : <p className="muted">We are looking into it.</p>}
          <p className="muted">
            Opened {when(result.opened)} · last update {when(result.updated)}
          </p>
        </div>
      )}
    </div>
  );
}
