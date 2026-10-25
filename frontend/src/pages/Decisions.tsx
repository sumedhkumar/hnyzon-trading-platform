import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, query } from "../api/client";
import { useEvents, useLoad } from "../api/hooks";
import type { DecisionSummary } from "../api/types";
import { Badge } from "../ui/Badge";
import { DecisionView } from "../ui/DecisionView";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { statusTone, time } from "../ui/format";

const STATUSES = ["", "awaiting_confirmation", "executed", "declined", "vetoed", "rejected", "shadow", "blocked", "ai_unavailable"];

export function DecisionList() {
  const [status, setStatus] = useState("");
  const navigate = useNavigate();
  const { data, error, loading, reload } = useLoad<{ items: DecisionSummary[] }>((s) => api.get(`/api/v1/decisions${query({ status, limit: 100 })}`, s), [status], 15000);
  useEvents(() => reload(), ["decision"]);
  return (
    <div className="stack">
      <h1>Decisions</h1>
      <div className="row">
        <label className="inline">
          Show
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {s ? s.replace(/_/g, " ") : "all"}
              </option>
            ))}
          </select>
        </label>
      </div>
      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Loading what="Loading decisions" />}
      {data && (
        <div className="card table-wrap">
          {data.items.length === 0 ? (
            <Empty>No decisions match. Run one from the AI Desk.</Empty>
          ) : (
            <table>
              <caption className="sr-only">Decisions</caption>
              <thead>
                <tr>
                  <th scope="col">Time</th>
                  <th scope="col">Signal</th>
                  <th scope="col">Outcome</th>
                  <th scope="col">Conf.</th>
                  <th scope="col">Strategy</th>
                  <th scope="col">Why</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((d) => (
                  <tr key={d.id} className="clickable" onClick={() => navigate(`/decisions/${d.id}`)}>
                    <td>{time(d.created_at)}</td>
                    <td>
                      <Link to={`/decisions/${d.id}`} onClick={(e) => e.stopPropagation()}>
                        {d.instrument} {d.timeframe} {d.direction ?? "setup"}
                      </Link>
                    </td>
                    <td>
                      <Badge tone={statusTone(d.status)}>{d.status_label}</Badge>
                      {d.cached_judgment && <Badge tone="info">cached</Badge>}
                    </td>
                    <td>{d.confidence ?? "—"}</td>
                    <td>{d.strategy}</td>
                    <td>{d.headline}</td>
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

export function DecisionPage() {
  const { id } = useParams();
  return (
    <div className="stack">
      <p>
        <Link to="/decisions">← All decisions</Link>
      </p>
      {id ? <DecisionView id={id} /> : <Empty>No decision selected.</Empty>}
    </div>
  );
}
