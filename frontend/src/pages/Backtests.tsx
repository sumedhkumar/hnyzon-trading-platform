import { useState } from "react";
import { api, errorText } from "../api/client";
import { useLoad } from "../api/hooks";
import type { Strategy } from "../api/types";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";
import { num, signed, time } from "../ui/format";

interface Run {
  id: string;
  status: "running" | "done" | "failed";
  error: string | null;
  created_at: string;
  params: { start: string; end: string; signals: { kind: string } };
  report: {
    bars: number;
    triggers: number;
    decisions: number;
    executed: number;
    cached_decisions: number;
    fingerprint: string;
    metrics: { trades: number; expectancy_r: string | null; profit_factor: string | null; max_drawdown_r: string; total_r: string; warnings: string[] };
    ab: string | null;
    assumptions?: string[];
    cost_note?: string;
  } | null;
}

function localInput(daysAgo: number, hour: number): string {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() - daysAgo);
  d.setUTCHours(hour, 0, 0, 0);
  return d.toISOString().slice(0, 16);
}

/** FR-M9-08: the caveat is part of the page, not a footnote. */
export default function Backtests() {
  const toast = useToast();
  const caveat = useLoad<{ llm_backtest: string; costs: string }>((s) => api.get("/api/v1/backtests/caveats", s));
  const strategies = useLoad<{ items: Strategy[] }>((s) => api.get("/api/v1/strategies", s));
  const runs = useLoad<{ items: Run[] }>((s) => api.get("/api/v1/backtests", s), [], 4000);
  const [form, setForm] = useState({ strategy_id: "", start: localInput(7, 7), end: localInput(7, 17), kind: "every_n_bars", every: 16, direction: "buy", confirm: false, useCache: true });
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const sid = form.strategy_id || strategies.data?.items[0]?.id || "";

  async function start() {
    setBusy(true);
    try {
      await api.post("/api/v1/backtests", {
        strategy_id: sid,
        params: {
          start: `${form.start}:00Z`,
          end: `${form.end}:00Z`,
          signals: { kind: form.kind, every_n_bars: form.every, direction: form.direction },
          use_cache: form.useCache,
          confirm_llm_cost: form.confirm,
        },
      });
      toast("Backtest started. It runs in a scratch database; your live journal is not touched.");
      runs.reload();
    } catch (e) {
      toast(errorText(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="stack">
      <h1>Backtests</h1>
      <div className="banner caveat" role="note" data-testid="backtest-caveat">
        <div>
          <strong>Read this before trusting a result.</strong> {caveat.data?.llm_backtest ?? "LLM backtests are simulations, not evidence."}
          <div className="muted">{caveat.data?.costs}</div>
        </div>
      </div>
      <section className="card" aria-label="New backtest">
        <h2>Replay a period</h2>
        <form
          className="row"
          style={{ alignItems: "flex-end" }}
          onSubmit={(e) => {
            e.preventDefault();
            void start();
          }}
        >
          <label>
            Strategy
            <select value={sid} onChange={(e) => setForm({ ...form, strategy_id: e.target.value })}>
              {strategies.data?.items.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </select>
          </label>
          <label>
            From (UTC)
            <input type="datetime-local" value={form.start} onChange={(e) => setForm({ ...form, start: e.target.value })} />
          </label>
          <label>
            To (UTC)
            <input type="datetime-local" value={form.end} onChange={(e) => setForm({ ...form, end: e.target.value })} />
          </label>
          <label>
            Signals from
            <select value={form.kind} onChange={(e) => setForm({ ...form, kind: e.target.value })}>
              <option value="rule">the strategy's rule</option>
              <option value="every_n_bars">every N bars (synthetic)</option>
            </select>
          </label>
          {form.kind === "every_n_bars" && (
            <>
              <label>
                N bars
                <input type="number" min={1} value={form.every} onChange={(e) => setForm({ ...form, every: Number(e.target.value) })} style={{ width: "6rem" }} />
              </label>
              <label>
                Direction
                <select value={form.direction} onChange={(e) => setForm({ ...form, direction: e.target.value })}>
                  <option>buy</option>
                  <option>sell</option>
                </select>
              </label>
            </>
          )}
          <label className="inline">
            <input type="checkbox" checked={form.useCache} onChange={(e) => setForm({ ...form, useCache: e.target.checked })} /> reuse cached model answers (free, repeatable)
          </label>
          <label className="inline">
            <input type="checkbox" checked={form.confirm} onChange={(e) => setForm({ ...form, confirm: e.target.checked })} /> I understand a real model costs money
          </label>
          <button className="primary" disabled={busy || !sid}>
            Start
          </button>
        </form>
      </section>
      {runs.error && <ErrorBox error={runs.error} onRetry={runs.reload} />}
      {runs.loading && !runs.data && <Loading what="Loading backtests" />}
      {runs.data && runs.data.items.length === 0 && <Empty>No backtests yet.</Empty>}
      {runs.data?.items.map((r) => (
        <section key={r.id} className="card" aria-label={`Backtest ${r.id}`}>
          <div className="row">
            <h2 style={{ margin: 0 }}>
              {time(r.params.start)} → {time(r.params.end)}
            </h2>
            <Badge tone={r.status === "done" ? "ok" : r.status === "failed" ? "bad" : "info"}>{r.status}</Badge>
            {r.report && r.report.cached_decisions > 0 && <Badge tone="info">{r.report.cached_decisions} cached judgments</Badge>}
            <button className="right" onClick={() => setOpen(open === r.id ? null : r.id)}>
              {open === r.id ? "Hide" : "Details"}
            </button>
          </div>
          {r.error && <p role="alert" className="badge bad">{r.error}</p>}
          {r.report && (
            <p>
              {r.report.bars} bars · {r.report.decisions} decisions · {r.report.executed} executed · {r.report.metrics.trades} closed · expectancy {signed(r.report.metrics.expectancy_r)} R · total {signed(r.report.metrics.total_r)} R · max drawdown {num(r.report.metrics.max_drawdown_r)} R
            </p>
          )}
          {open === r.id && r.report && (
            <div className="stack">
              <p className="muted">{r.report.ab}</p>
              {r.report.metrics.warnings.length > 0 && <p className="badge warn">{r.report.metrics.warnings.join(" ")}</p>}
              <ul>{(r.report.assumptions ?? []).map((a) => <li key={a}>{a}</li>)}</ul>
              <p className="mono muted">fingerprint {r.report.fingerprint.slice(0, 16)}… (two runs with the same fingerprint made identical decisions)</p>
            </div>
          )}
        </section>
      ))}
    </div>
  );
}
