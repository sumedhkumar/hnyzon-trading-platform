import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, errorText } from "../api/client";
import { useLoad } from "../api/hooks";
import type { Strategy } from "../api/types";
import { useShell } from "../shell/context";
import { Badge } from "../ui/Badge";
import { ConfirmDialog } from "../ui/ConfirmDialog";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";
import { calibrationTone } from "../ui/format";

const STATE_TONE = { draft: "neutral", paper: "info", live: "bad", paused: "warn" } as const;

export function StrategyList() {
  const toast = useToast();
  const navigate = useNavigate();
  const { data, error, loading, reload } = useLoad<{ items: Strategy[] }>((s) => api.get("/api/v1/strategies", s));
  const [form, setForm] = useState({ name: "", instrument: "XAUUSD", timeframe: "M15", profile: "intraday", trigger_mode: "ai_filter" });
  const [busy, setBusy] = useState(false);

  async function create() {
    setBusy(true);
    try {
      const s = await api.post<Strategy>("/api/v1/strategies", form);
      toast(`Created ${s.name}. It is a draft: bind a skill, then move it to paper.`);
      navigate(`/strategies/${s.id}`);
    } catch (e) {
      toast(errorText(e), "bad");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="stack">
      <h1>Strategies</h1>
      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Loading what="Loading strategies" />}
      {data && (
        <div className="card table-wrap">
          {data.items.length === 0 ? (
            <Empty>No strategies yet. Create your first one below.</Empty>
          ) : (
            <table>
              <caption className="sr-only">Strategies</caption>
              <thead>
                <tr>
                  <th scope="col">Name</th>
                  <th scope="col">Market</th>
                  <th scope="col">State</th>
                  <th scope="col">Execution</th>
                  <th scope="col">Skills</th>
                  <th scope="col">Calibration</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((s) => (
                  <tr key={s.id}>
                    <td>
                      <Link to={`/strategies/${s.id}`}>{s.name}</Link>
                    </td>
                    <td>
                      {s.instrument} {s.timeframe} · {s.profile}
                    </td>
                    <td>
                      <Badge tone={STATE_TONE[s.state as keyof typeof STATE_TONE] ?? "neutral"}>{s.state}</Badge>
                    </td>
                    <td>{s.execution_mode === "auto" ? <Badge tone="warn">AUTO</Badge> : "manual confirm"}</td>
                    <td>{s.skills.map((k) => `${k.slug}@${k.version}`).join(", ") || "none"}</td>
                    <td>
                      <Badge tone={calibrationTone(s.calibration.status)}>{s.calibration.status === "calibrated" ? "calibrated" : "not calibrated"}</Badge>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
      <section className="card" aria-label="New strategy">
        <h2>New strategy</h2>
        <form
          className="row"
          style={{ alignItems: "flex-end" }}
          onSubmit={(e) => {
            e.preventDefault();
            void create();
          }}
        >
          <label>
            Name
            <input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required minLength={3} placeholder="gold-intraday" />
          </label>
          <label>
            Instrument
            <input value={form.instrument} onChange={(e) => setForm({ ...form, instrument: e.target.value })} required />
          </label>
          <label>
            Timeframe
            <select value={form.timeframe} onChange={(e) => setForm({ ...form, timeframe: e.target.value })}>
              {["M5", "M15", "M30", "H1", "H4", "D1"].map((t) => (
                <option key={t}>{t}</option>
              ))}
            </select>
          </label>
          <label>
            Style
            <select value={form.profile} onChange={(e) => setForm({ ...form, profile: e.target.value })}>
              {["scalp", "intraday", "swing", "positional"].map((t) => (
                <option key={t}>{t}</option>
              ))}
            </select>
          </label>
          <label>
            Triggers
            <select value={form.trigger_mode} onChange={(e) => setForm({ ...form, trigger_mode: e.target.value })}>
              <option value="ai_filter">AI filters rule signals</option>
              <option value="rules_only">rules only (no AI)</option>
              <option value="shadow">shadow (record, never trade)</option>
            </select>
          </label>
          <button className="primary" disabled={busy}>
            Create
          </button>
        </form>
      </section>
    </div>
  );
}

export function StrategyPage() {
  const { id } = useParams();
  const toast = useToast();
  const { refresh } = useShell();
  const { data: s, error, loading, reload } = useLoad<Strategy>((sig) => api.get(`/api/v1/strategies/${id}`, sig), [id]);
  const skills = useLoad<{ items: { slug: string; name: string; active_version: string | null }[] }>((sig) => api.get("/api/v1/skills", sig));
  const [bindSlug, setBindSlug] = useState("");
  const [confirmAuto, setConfirmAuto] = useState(false);
  const [limitsReviewed, setLimitsReviewed] = useState(false);
  const [autoError, setAutoError] = useState<string | null>(null);
  const [liveDialog, setLiveDialog] = useState(false);
  const [liveError, setLiveError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  if (loading && !s) return <Loading what="Loading strategy" />;
  if (error && !s) return <ErrorBox error={error} onRetry={reload} />;
  if (!s) return null;

  async function move(to: string, extra: Record<string, unknown> = {}): Promise<boolean> {
    try {
      await api.post(`/api/v1/strategies/${id}/state`, { to, ...extra });
      toast(`Strategy is now ${to}.`);
      reload();
      refresh();
      return true;
    } catch (e) {
      toast(errorText(e), "bad");
      return false;
    }
  }
  async function setAuto(enabled: boolean) {
    setBusy(true);
    setAutoError(null);
    try {
      await api.post(`/api/v1/strategies/${id}/auto-mode`, { enabled, limits_reviewed: limitsReviewed, confirm: enabled ? "AUTO" : "" });
      toast(enabled ? "Auto mode is ON for this strategy." : "Back to manual confirmation.");
      setConfirmAuto(false);
      reload();
      refresh();
    } catch (e) {
      setAutoError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  async function bind() {
    try {
      await api.post(`/api/v1/strategies/${id}/skills`, { slug: bindSlug });
      toast(`Bound ${bindSlug}.`);
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }

  return (
    <div className="stack">
      <p>
        <Link to="/strategies">← All strategies</Link>
      </p>
      <div className="row">
        <h1 style={{ margin: 0 }}>{s.name}</h1>
        <Badge tone={STATE_TONE[s.state as keyof typeof STATE_TONE] ?? "neutral"}>{s.state}</Badge>
        {s.execution_mode === "auto" && <Badge tone="warn">AUTO</Badge>}
      </div>
      <p className="muted">
        {s.instrument} {s.timeframe} · {s.profile} · triggers: {s.trigger_mode} · broker: {s.broker_key ?? "none"} · {s.decisions} decisions
      </p>

      <div className="grid cols-2">
        <section className="card" aria-label="State">
          <h2>Lifecycle</h2>
          <div className="row">
            {s.state === "draft" && <button className="primary" onClick={() => void move("paper")}>Start paper trading</button>}
            {(s.state === "paper" || s.state === "live") && <button onClick={() => void move("paused")}>Pause</button>}
            {s.state === "paused" && <button onClick={() => void move("paper")}>Resume on paper</button>}
            {s.state === "live" && <button onClick={() => void move("paper")}>Back to paper</button>}
          </div>
          <h3 style={{ marginTop: "0.8rem" }}>Going live</h3>
          <p className="muted">
            Needs {s.policy?.min_paper_trades} closed paper trades over {s.policy?.min_paper_days}+ days, drawdown under {s.policy?.max_drawdown_r} R, positive expectancy and calibrated confidence. A person must confirm; automation cannot.
          </p>
          <ul className="checks">
            {s.promotion?.criteria.map((c) => (
              <li key={c.name}>
                <Badge tone={c.ok ? "ok" : "warn"}>{c.ok ? "met" : "not yet"}</Badge>
                <span>{c.detail}</span>
              </li>
            ))}
          </ul>
          <button disabled={!s.promotion?.qualified || s.state === "live"} onClick={() => setLiveDialog(true)}>
            Go live…
          </button>
          {!s.promotion?.qualified && <span className="reason">Disabled until every criterion above is met.</span>}
          <ConfirmDialog
            open={liveDialog}
            title="Go live with real money?"
            phrase="LIVE"
            confirmLabel="Go live"
            error={liveError}
            onCancel={() => setLiveDialog(false)}
            onConfirm={async () => {
              setLiveError(null);
              if (await move("live", { acknowledge_real_money: true })) setLiveDialog(false);
              else setLiveError("The platform refused. See the message above.");
            }}
          >
            <p>This strategy will be allowed to place orders on a LIVE account. You are responsible for the money at risk. The risk limits and the kill switch still apply.</p>
          </ConfirmDialog>
        </section>

        <section className="card" aria-label="Auto mode">
          <h2>Auto mode</h2>
          <p className="muted">In auto mode the strategy places risk-approved orders without asking you. It needs calibrated confidence, otherwise orders still wait for your confirmation.</p>
          <ul className="checks">
            {s.auto_checklist?.map((c) => (
              <li key={c.id}>
                <Badge tone={c.ok === true ? "ok" : c.ok === false ? (c.required ? "bad" : "warn") : "neutral"}>{c.ok === true ? "ok" : c.ok === false ? "no" : "you confirm"}</Badge>
                <span>
                  {c.label} — <span className="muted">{c.detail}</span>
                </span>
              </li>
            ))}
          </ul>
          {s.execution_mode === "auto" ? (
            <button disabled={busy} onClick={() => void setAuto(false)}>
              Turn auto mode off
            </button>
          ) : (
            <button onClick={() => setConfirmAuto(true)}>Enable auto mode…</button>
          )}
          <ConfirmDialog open={confirmAuto} title="Enable auto mode?" phrase="AUTO" confirmLabel="Enable auto mode" danger={false} busy={busy} error={autoError} onCancel={() => setConfirmAuto(false)} onConfirm={() => void setAuto(true)}>
            <label className="inline">
              <input type="checkbox" checked={limitsReviewed} onChange={(e) => setLimitsReviewed(e.target.checked)} /> I reviewed the risk limits in Settings
            </label>
          </ConfirmDialog>
        </section>
      </div>

      <section className="card" aria-label="Skills">
        <h2>Skills</h2>
        <p className="muted">Skills are the playbooks the AI reads. They are plain text, versioned, and cannot change risk limits.</p>
        <ul>
          {s.skills.map((k) => (
            <li key={k.slug}>
              <Link to={`/skills/${k.slug}`}>{k.name}</Link> <span className="mono muted">{k.slug}@{k.version}</span>
            </li>
          ))}
          {s.skills.length === 0 && <li className="muted">No skill is bound. The AI will judge without a playbook.</li>}
        </ul>
        <div className="row">
          <label className="inline">
            Bind
            <select value={bindSlug} onChange={(e) => setBindSlug(e.target.value)}>
              <option value="">choose a skill…</option>
              {skills.data?.items.map((k) => (
                <option key={k.slug} value={k.slug}>
                  {k.name} ({k.active_version})
                </option>
              ))}
            </select>
          </label>
          <button disabled={!bindSlug} onClick={() => void bind()}>
            Bind skill
          </button>
          <Link to="/skills">Open the skill editor</Link>
        </div>
      </section>
    </div>
  );
}
