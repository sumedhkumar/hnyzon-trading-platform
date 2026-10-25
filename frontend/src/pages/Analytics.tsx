import { useState } from "react";
import { api, query } from "../api/client";
import { useLoad } from "../api/hooks";
import type { Metrics, Strategy } from "../api/types";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { calibrationTone, num, signed } from "../ui/format";

interface Calibration {
  status: string;
  samples: number;
  ece: string | null;
  brier: string | null;
  reason: string;
  buckets: { lo: number; hi: number; n: number; mean_confidence: string; win_rate: string }[];
}
interface AB {
  ai_filtered: Metrics;
  rules_only: Metrics;
  skipped: { n: number; avoided_losers: number; missed_winners: number; net_r_saved: string; verdict: string };
  delta_expectancy_r: string | null;
  summary: string;
}

function Stat({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="card">
      <div className="muted">{label}</div>
      <strong style={{ fontSize: "1.35rem" }}>{value}</strong>
      {hint && <div className="muted">{hint}</div>}
    </div>
  );
}

/** Reliability diagram: stated confidence (x) against realised win rate (y). The diagonal is perfect calibration. */
function CalibrationChart({ buckets }: { buckets: Calibration["buckets"] }) {
  const size = 240;
  const pt = (c: number, w: number) => [30 + (c / 100) * (size - 40), size - 25 - w * (size - 40)] as const;
  return (
    <svg viewBox={`0 0 ${size} ${size}`} role="img" aria-label="Calibration curve: realised win rate against stated confidence" style={{ width: "100%", maxWidth: 320 }}>
      <rect x="30" y="15" width={size - 40} height={size - 40} fill="none" stroke="var(--border)" />
      <line x1="30" y1={size - 25} x2={size - 10} y2="15" stroke="var(--muted)" strokeDasharray="4 3" />
      {buckets.map((b) => {
        const [x, y] = pt(Number(b.mean_confidence), Number(b.win_rate));
        return (
          <g key={b.lo}>
            <circle cx={x} cy={y} r={3 + Math.min(8, b.n / 4)} fill="var(--accent)" opacity="0.8">
              <title>{`${b.lo}-${b.hi}: said ${b.mean_confidence}, won ${(Number(b.win_rate) * 100).toFixed(0)}% of ${b.n}`}</title>
            </circle>
          </g>
        );
      })}
      <text x="30" y={size - 6} fontSize="9" fill="var(--muted)">stated confidence →</text>
      <text x="2" y="14" fontSize="9" fill="var(--muted)">win rate ↑</text>
    </svg>
  );
}

function Equity({ points }: { points: { t: string; cumulative_r: string }[] }) {
  if (points.length < 2) return <p className="muted">The equity curve appears after two closed trades.</p>;
  const ys = points.map((p) => Number(p.cumulative_r));
  const lo = Math.min(0, ...ys);
  const hi = Math.max(0, ...ys);
  const span = hi - lo || 1;
  const d = points.map((p, i) => `${i === 0 ? "M" : "L"}${(i / (points.length - 1)) * 300 + 5},${95 - ((Number(p.cumulative_r) - lo) / span) * 85}`).join(" ");
  return (
    <svg viewBox="0 0 310 100" role="img" aria-label={`Equity curve in R over ${points.length} closed trades, ending at ${signed(ys[ys.length - 1])} R`} style={{ width: "100%" }}>
      <line x1="5" x2="305" y1={95 - ((0 - lo) / span) * 85} y2={95 - ((0 - lo) / span) * 85} stroke="var(--border)" />
      <path d={d} fill="none" stroke="var(--accent)" strokeWidth="2" />
    </svg>
  );
}

export default function Analytics() {
  const strategies = useLoad<{ items: Strategy[] }>((s) => api.get("/api/v1/strategies", s));
  const [sid, setSid] = useState("");
  const chosen = sid || strategies.data?.items[0]?.id || "";
  const metrics = useLoad<{ groups: Record<string, Metrics> }>((s) => (chosen ? api.get(`/api/v1/analytics/metrics${query({ strategy_id: chosen })}`, s) : Promise.resolve({ groups: {} })), [chosen]);
  const cal = useLoad<Calibration>((s) => (chosen ? api.get(`/api/v1/analytics/calibration${query({ strategy_id: chosen, recompute: true })}`, s) : Promise.reject(new Error("no strategy"))), [chosen]);
  const ab = useLoad<AB>((s) => (chosen ? api.get(`/api/v1/analytics/ab${query({ strategy_id: chosen })}`, s) : Promise.reject(new Error("no strategy"))), [chosen]);
  const eq = useLoad<{ points: { t: string; cumulative_r: string }[] }>((s) => (chosen ? api.get(`/api/v1/analytics/equity${query({ strategy_id: chosen })}`, s) : Promise.resolve({ points: [] })), [chosen]);
  const costs = useLoad<{ total_usd: string; per_signal_usd: string | null; per_executed_trade_usd: string | null; per_r_earned_usd: string | null; decisions: number }>((s) => api.get("/api/v1/analytics/costs", s));
  const health = useLoad<{ percent: number; total: number }>((s) => api.get("/api/v1/analytics/journal-health", s));
  const all = metrics.data?.groups.all;

  return (
    <div className="stack">
      <h1>Analytics</h1>
      {strategies.error && <ErrorBox error={strategies.error} />}
      {strategies.loading && !strategies.data && <Loading what="Loading" />}
      {strategies.data && strategies.data.items.length === 0 && <Empty>Create a strategy first; analytics are computed from its closed trades.</Empty>}
      {strategies.data && strategies.data.items.length > 0 && (
        <>
          <div className="row">
            <label className="inline">
              Strategy
              <select value={chosen} onChange={(e) => setSid(e.target.value)}>
                {strategies.data.items.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>
            <a className="btn" href="/api/v1/analytics/export.csv" download="journal.csv">
              Export the journal (CSV)
            </a>
          </div>

          {all && (
            <>
              {all.warnings.length > 0 && (
                <div className="banner attention" role="status">
                  {all.warnings.join(" ")}
                </div>
              )}
              <div className="grid cols-3">
                <Stat label="Closed trades" value={String(all.trades)} />
                <Stat label="Expectancy" value={`${signed(all.expectancy_r)} R`} hint="average result per trade" />
                <Stat label="Win rate" value={all.win_rate ? `${(Number(all.win_rate) * 100).toFixed(0)}%` : "—"} />
                <Stat label="Profit factor" value={num(all.profit_factor)} />
                <Stat label="Max drawdown" value={`${num(all.max_drawdown_r)} R`} />
                <Stat label="Total" value={`${signed(all.total_r)} R`} hint={`P&L ${signed(all.total_pnl)}`} />
              </div>
            </>
          )}

          <div className="grid cols-2">
            <section className="card" aria-label="Rules versus AI">
              <h2>Rules alone vs AI-filtered</h2>
              {ab.data ? (
                <>
                  <p>{ab.data.summary}</p>
                  <table>
                    <thead>
                      <tr>
                        <th scope="col" />
                        <th scope="col">Trades</th>
                        <th scope="col">Expectancy</th>
                        <th scope="col">Profit factor</th>
                        <th scope="col">Max DD</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(
                        [
                          ["AI-filtered", ab.data.ai_filtered],
                          ["Rules only", ab.data.rules_only],
                        ] as const
                      ).map(([name, m]) => (
                        <tr key={name}>
                          <th scope="row">{name}</th>
                          <td>{m.trades}</td>
                          <td>{signed(m.expectancy_r)} R</td>
                          <td>{num(m.profit_factor)}</td>
                          <td>{num(m.max_drawdown_r)} R</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <h3 style={{ marginTop: "0.8rem" }}>Trades the AI skipped</h3>
                  <p>{ab.data.skipped.verdict}</p>
                  {ab.data.skipped.n > 0 && (
                    <p className="muted">
                      {ab.data.skipped.avoided_losers} losers avoided · {ab.data.skipped.missed_winners} winners missed · net {signed(ab.data.skipped.net_r_saved)} R
                    </p>
                  )}
                </>
              ) : (
                <Loading what="Comparing" />
              )}
            </section>
            <section className="card" aria-label="Calibration">
              <h2>Is the AI's confidence honest?</h2>
              {cal.data ? (
                <>
                  <p>
                    <Badge tone={calibrationTone(cal.data.status)}>{cal.data.status === "calibrated" ? "calibrated" : "not calibrated"}</Badge> {cal.data.reason}
                  </p>
                  {cal.data.buckets.length > 0 ? <CalibrationChart buckets={cal.data.buckets} /> : <p className="muted">The curve appears once there are closed AI-reviewed trades.</p>}
                  <p className="muted">
                    Points on the dashed line mean "70% confident" really wins 70% of the time. ECE {num(cal.data.ece, 3)} · Brier {num(cal.data.brier, 3)} · {cal.data.samples} trades
                  </p>
                </>
              ) : (
                <Loading what="Measuring" />
              )}
            </section>
          </div>

          <div className="grid cols-2">
            <section className="card" aria-label="Equity curve">
              <h2>Equity curve (R)</h2>
              {eq.data ? <Equity points={eq.data.points} /> : <Loading />}
            </section>
            <section className="card" aria-label="Cost and quality">
              <h2>What it costs, and how well it is documented</h2>
              {costs.data && (
                <p>
                  Model spend <strong>${costs.data.total_usd}</strong> over {costs.data.decisions} decisions
                  {costs.data.per_signal_usd && <> · ${num(costs.data.per_signal_usd, 4)} per signal</>}
                  {costs.data.per_executed_trade_usd && <> · ${num(costs.data.per_executed_trade_usd, 4)} per executed trade</>}
                  {costs.data.per_r_earned_usd && <> · ${num(costs.data.per_r_earned_usd, 4)} per R earned</>}
                </p>
              )}
              {health.data && (
                <p>
                  Reason-chain completeness <Badge tone={health.data.percent >= 95 ? "ok" : "warn"}>{health.data.percent}%</Badge> of {health.data.total} decisions (target 95%).
                </p>
              )}
            </section>
          </div>
        </>
      )}
    </div>
  );
}
