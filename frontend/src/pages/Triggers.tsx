import { useState } from "react";
import { api, query } from "../api/client";
import { useLoad } from "../api/hooks";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { time, type Tone } from "../ui/format";

interface TriggerRow {
  id: string;
  instrument: string;
  timeframe: string;
  direction: string | null;
  source: string;
  mode: string;
  effective_mode: string;
  status: string;
  status_reason: string | null;
  received_at: string;
  duplicate_count: number;
}

const TONE: Record<string, Tone> = { judged: "ok", processing: "info", received: "neutral", queued: "warn", blocked: "bad", deduped: "neutral", failed: "bad" };
const STATUSES = ["", "received", "queued", "processing", "judged", "blocked", "deduped"];

/** The trigger inbox: every signal that arrived and what became of it, with the reason when it was stopped. */
export default function Triggers() {
  const [status, setStatus] = useState("");
  const { data, error, loading, reload } = useLoad<{ items: TriggerRow[] }>((s) => api.get(`/api/v1/triggers${query({ status, limit: 100 })}`, s), [status], 8000);
  return (
    <div className="stack">
      <h1>Trigger inbox</h1>
      <div className="row">
        <label className="inline">
          Status
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {s || "all"}
              </option>
            ))}
          </select>
        </label>
        <button onClick={reload}>Refresh</button>
      </div>
      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Loading what="Loading triggers" />}
      {data && (
        <div className="card table-wrap">
          {data.items.length === 0 ? (
            <Empty>No triggers yet. Send one from the AI Desk, a TradingView alert or an EA (see docs/webhooks.md).</Empty>
          ) : (
            <table>
              <caption className="sr-only">Triggers</caption>
              <thead>
                <tr>
                  <th scope="col">Received</th>
                  <th scope="col">Signal</th>
                  <th scope="col">Source</th>
                  <th scope="col">Mode</th>
                  <th scope="col">Status</th>
                  <th scope="col">Why</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((t) => (
                  <tr key={t.id}>
                    <td>{time(t.received_at)}</td>
                    <td>
                      {t.instrument} {t.timeframe} {t.direction ?? "setup"}
                      {t.duplicate_count > 0 && <span className="muted"> (+{t.duplicate_count} duplicates)</span>}
                    </td>
                    <td>{t.source}</td>
                    <td>{t.effective_mode}</td>
                    <td>
                      <Badge tone={TONE[t.status] ?? "neutral"}>{t.status}</Badge>
                    </td>
                    <td>{t.status_reason ?? ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </div>
  );
}
