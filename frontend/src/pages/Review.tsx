import { Link } from "react-router-dom";
import { useState } from "react";
import { api, errorText } from "../api/client";
import { useLoad } from "../api/hooks";
import type { Strategy } from "../api/types";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";
import { time } from "../ui/format";

interface Review {
  id: string;
  strategy: string | null;
  week_start: string;
  proposal_id: string | null;
  report: {
    metrics: { trades: number; expectancy_r: string | null; total_r: string };
    ab: string;
    target_achievement: { tp: number; sl: number; other: number; ratio: string | null; sample: number };
    sl_hunting: { stopped: number; hunted: number | null; rate: string | null; note?: string };
    findings: { kind: string; detail: string; trade_ids: string[] }[];
    notes: string[];
  };
}

const KIND_LABEL: Record<string, string> = { overtrading: "Overtrading", revenge_trading: "Revenge entries", off_session: "Off-session trades", sl_hunting: "Stop hunting" };

export default function ReviewPage() {
  const toast = useToast();
  const reviews = useLoad<{ items: Review[] }>((s) => api.get("/api/v1/reviews", s));
  const strategies = useLoad<{ items: Strategy[] }>((s) => api.get("/api/v1/strategies", s));
  const [busy, setBusy] = useState(false);
  async function run(strategyId: string) {
    setBusy(true);
    try {
      await api.post("/api/v1/reviews/run", { strategy_id: strategyId, force: true });
      toast("Review updated.");
      reviews.reload();
    } catch (e) {
      toast(errorText(e), "bad");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="stack">
      <h1>Weekly review</h1>
      <p className="muted">Measured by code from last week's closed trades. If the review finds a pattern, it may draft a change to a skill — which only a person can approve.</p>
      <div className="row">
        {strategies.data?.items.map((s) => (
          <button key={s.id} disabled={busy} onClick={() => void run(s.id)}>
            Review {s.name} now
          </button>
        ))}
        <Link to="/skills">Proposed skill changes</Link>
      </div>
      {reviews.error && <ErrorBox error={reviews.error} onRetry={reviews.reload} />}
      {reviews.loading && !reviews.data && <Loading what="Loading reviews" />}
      {reviews.data && reviews.data.items.length === 0 && <Empty>No review has run yet. They run on Mondays, or press a button above.</Empty>}
      {reviews.data?.items.map((r) => (
        <section key={r.id} className="card" aria-label={`Review ${r.strategy} week of ${r.week_start}`}>
          <div className="row">
            <h2 style={{ margin: 0 }}>
              {r.strategy} — week of {time(r.week_start)}
            </h2>
            {r.proposal_id && <Badge tone="warn">skill change proposed</Badge>}
          </div>
          <p>
            {r.report.metrics.trades} trades · expectancy {r.report.metrics.expectancy_r ?? "—"} R · total {r.report.metrics.total_r} R
          </p>
          <p className="muted">{r.report.ab}</p>
          <div className="grid cols-3">
            <div>
              <h3>Targets reached</h3>
              <p>{r.report.target_achievement.ratio ? `${(Number(r.report.target_achievement.ratio) * 100).toFixed(0)}%` : "—"} ({r.report.target_achievement.tp} target / {r.report.target_achievement.sl} stop exits)</p>
            </div>
            <div>
              <h3>Stop-hunting rate</h3>
              <p>{r.report.sl_hunting.rate ? `${(Number(r.report.sl_hunting.rate) * 100).toFixed(0)}% of ${r.report.sl_hunting.stopped} stop-outs` : (r.report.sl_hunting.note ?? "—")}</p>
            </div>
            <div>
              <h3>Notes</h3>
              <p>{r.report.notes.join(" ") || "—"}</p>
            </div>
          </div>
          {r.report.findings.length > 0 && (
            <ul>
              {r.report.findings.map((f, i) => (
                <li key={i}>
                  <Badge tone="warn">{KIND_LABEL[f.kind] ?? f.kind}</Badge> {f.detail} <span className="muted">({f.trade_ids.length} trades)</span>
                </li>
              ))}
            </ul>
          )}
        </section>
      ))}
    </div>
  );
}
