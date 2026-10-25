import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, errorText } from "../api/client";
import { useEvents, useLoad } from "../api/hooks";
import type { ProgressEvent, Strategy } from "../api/types";
import { useShell } from "../shell/context";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";

const STAGES = ["started", "data", "context", "analysts", "judge", "risk", "journal", "execution", "done"];

interface Run {
  triggerId: string;
  label: string;
  events: ProgressEvent[];
  decisionId?: string;
}

/** AI Desk: run the full pipeline on demand and watch each stage as it happens (server-sent events). */
export default function Desk() {
  const toast = useToast();
  const { refresh } = useShell();
  const strategies = useLoad<{ items: Strategy[] }>((s) => api.get("/api/v1/strategies", s));
  const [strategyId, setStrategyId] = useState("");
  const [direction, setDirection] = useState("");
  const [busy, setBusy] = useState(false);
  const [runs, setRuns] = useState<Run[]>([]);
  const triggerIds = useRef(new Set<string>());

  useEvents((e) => {
    if (e.kind === "progress") {
      const p = e.data as unknown as ProgressEvent;
      if (!triggerIds.current.has(p.trigger_id)) return;
      setRuns((rs) => rs.map((r) => (r.triggerId === p.trigger_id ? { ...r, events: [...r.events, p] } : r)));
      if (p.stage === "journal") {
        setRuns((rs) => rs.map((r) => (r.triggerId === p.trigger_id ? { ...r, decisionId: p.detail } : r)));
        refresh();
      }
    }
  }, ["progress"]);

  const active = strategies.data?.items.filter((s) => s.state === "paper" || s.state === "live") ?? [];
  const chosen = active.find((s) => s.id === strategyId) ?? active[0];

  async function run() {
    if (!chosen) return;
    setBusy(true);
    try {
      const r = await api.post<{ outcome: string; trigger_id: string | null; reason?: string | null }>("/api/v1/triggers", {
        strategy: chosen.id,
        instrument: chosen.instrument,
        timeframe: chosen.timeframe,
        direction: direction || null,
      });
      if (!r.trigger_id) {
        toast(`Not started: ${r.reason ?? r.outcome}`, "bad");
        return;
      }
      triggerIds.current.add(r.trigger_id);
      setRuns((rs) => [{ triggerId: r.trigger_id as string, label: `${chosen.instrument} ${direction || "setup"}`, events: [] }, ...rs]);
    } catch (e) {
      toast(errorText(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="stack">
      <h1>AI Desk</h1>
      <p className="muted">Run the whole analysis now on one of your strategies. Nothing is traded unless you then confirm the decision (or the strategy is in auto mode).</p>
      {strategies.error && <ErrorBox error={strategies.error} onRetry={strategies.reload} />}
      {strategies.loading && !strategies.data && <Loading what="Loading strategies" />}
      {strategies.data && active.length === 0 && (
        <Empty>
          No strategy is active. <Link to="/strategies">Create one and move it to paper</Link>.
        </Empty>
      )}
      {active.length > 0 && (
        <div className="card row">
          <label>
            Strategy
            <select value={chosen?.id ?? ""} onChange={(e) => setStrategyId(e.target.value)}>
              {active.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name} — {s.instrument} {s.timeframe}
                </option>
              ))}
            </select>
          </label>
          <label>
            Direction
            <select value={direction} onChange={(e) => setDirection(e.target.value)}>
              <option value="">let the AI decide</option>
              <option value="buy">buy</option>
              <option value="sell">sell</option>
            </select>
          </label>
          <button className="primary" onClick={() => void run()} disabled={busy}>
            {busy ? "Starting…" : "Run analysis"}
          </button>
        </div>
      )}
      {runs.map((r) => {
        const seen = new Set(r.events.map((e) => e.stage));
        const done = seen.has("done");
        return (
          <section key={r.triggerId} className="card" aria-label={`Run ${r.label}`}>
            <div className="row">
              <h2 style={{ margin: 0 }}>{r.label}</h2>
              <Badge tone={done ? "ok" : "info"}>{done ? "finished" : "running"}</Badge>
              {r.decisionId && (
                <Link className="right" to={`/decisions/${r.decisionId}`}>
                  Open the decision
                </Link>
              )}
            </div>
            <ol className="timeline" style={{ marginTop: "0.6rem" }} aria-live="polite">
              {STAGES.filter((s) => seen.has(s)).map((s) => {
                const ev = [...r.events].reverse().find((e) => e.stage === s);
                return (
                  <li key={s}>
                    <span className="tag">{s}</span>
                    {ev?.detail}
                  </li>
                );
              })}
              {!done && <li className="muted">waiting for the next stage…</li>}
            </ol>
          </section>
        );
      })}
    </div>
  );
}
