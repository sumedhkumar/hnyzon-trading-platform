import { useEffect, useState } from "react";
import { api, errorText } from "../api/client";
import { useLoad } from "../api/hooks";
import { Badge } from "../ui/Badge";
import { ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";
import { time } from "../ui/format";

interface Limits {
  effective: Record<string, string | number | boolean | string[] | string[][]>;
  pending: { field: string; new_value: unknown; effective_at: string }[];
  system_caps: { risk_pct_max: string; note: string };
}

const EDITABLE: { key: string; label: string; hint: string; kind: "number" | "list" | "bool" }[] = [
  { key: "risk_pct", label: "Risk per trade (%)", hint: "Capped by the system limit; lowering applies at once, raising waits 24 hours.", kind: "number" },
  { key: "daily_loss_cap_pct", label: "Daily loss cap (%)", hint: "Trading stops for the day beyond this.", kind: "number" },
  { key: "weekly_loss_cap_pct", label: "Weekly loss cap (%)", hint: "", kind: "number" },
  { key: "max_drawdown_cap_pct", label: "Max drawdown (%)", hint: "Pauses the strategy when reached.", kind: "number" },
  { key: "max_open_positions", label: "Max open positions", hint: "", kind: "number" },
  { key: "max_positions_per_instrument", label: "Max positions per instrument", hint: "", kind: "number" },
  { key: "confidence_floor", label: "Confidence floor for auto mode", hint: "Auto orders below this wait for you.", kind: "number" },
  { key: "allowed_instruments", label: "Allowed instruments", hint: "Comma separated. Empty means NOTHING may trade.", kind: "list" },
  { key: "allowed_sessions", label: "Allowed sessions", hint: "Comma separated (london, new_york, ...). Empty means any.", kind: "list" },
];

function LimitsPanel() {
  const toast = useToast();
  const { data, error, loading, reload } = useLoad<Limits>((s) => api.get("/api/v1/settings/limits", s));
  const [draft, setDraft] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!data) return;
    const next: Record<string, string> = {};
    for (const f of EDITABLE) {
      const v = data.effective[f.key];
      next[f.key] = Array.isArray(v) ? v.join(", ") : String(v ?? "");
    }
    setDraft(next);
  }, [data]);
  if (loading && !data) return <Loading what="Loading limits" />;
  if (error && !data) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return null;
  async function save() {
    if (!data) return;
    const changes: Record<string, unknown> = {};
    for (const f of EDITABLE) {
      const raw = draft[f.key] ?? "";
      const current = data.effective[f.key];
      const parsed = f.kind === "list" ? raw.split(",").map((x) => x.trim()).filter(Boolean) : raw;
      if (JSON.stringify(parsed) !== JSON.stringify(Array.isArray(current) ? current : String(current))) changes[f.key] = parsed;
    }
    if (Object.keys(changes).length === 0) return toast("Nothing changed.");
    try {
      const r = await api.put<Limits & { events: { field: string; decision: string }[] }>("/api/v1/settings/limits", { changes });
      toast(r.events.map((e) => `${e.field}: ${e.decision}`).join(", "));
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <section className="card" aria-label="Risk limits">
      <h2>Risk limits</h2>
      <p className="muted">
        System cap: risk per trade can never exceed <strong>{data.system_caps.risk_pct_max}%</strong> — it is not editable. Tightening a limit applies immediately; loosening one takes effect after a 24-hour cooling-off.
      </p>
      <div className="grid cols-3">
        {EDITABLE.map((f) => (
          <label key={f.key}>
            {f.label}
            <input value={draft[f.key] ?? ""} onChange={(e) => setDraft({ ...draft, [f.key]: e.target.value })} inputMode={f.kind === "number" ? "decimal" : "text"} />
            {f.hint && <span className="field-hint">{f.hint}</span>}
          </label>
        ))}
      </div>
      {data.pending.length > 0 && (
        <p className="badge warn" role="status">
          Waiting out the cooling-off: {data.pending.map((p) => `${p.field} → ${JSON.stringify(p.new_value)} on ${time(p.effective_at)}`).join("; ")}
        </p>
      )}
      <button className="primary" onClick={() => void save()}>
        Save limits
      </button>
    </section>
  );
}

const FIELD_META: Record<string, { label: string; type: string; placeholder?: string; inputMode?: "numeric" }> = {
  login: { label: "MT5 login (account number)", type: "text", placeholder: "e.g. 5012345", inputMode: "numeric" },
  password: { label: "MT5 password", type: "password" },
  server: { label: "MT5 server", type: "text", placeholder: "e.g. MetaQuotes-Demo" },
};
const LABEL_HINT: Record<string, string> = { bybit: "Bybit testnet", dhan: "Dhan sandbox", mt5: "MT5 demo" };

function BrokersPanel() {
  const toast = useToast();
  const { data, reload } = useLoad<{ items: { key: string; venue: string; environment: string; label: string; account_ref: string; connected: boolean; detail: string }[]; required_fields: Record<string, string[]>; live_execution_enabled: boolean }>((s) => api.get("/api/v1/settings/brokers", s));
  const [form, setForm] = useState({ venue: "bybit", environment: "DEMO", label: "", attest: false, creds: {} as Record<string, string> });
  const fields = data?.required_fields[form.venue] ?? [];
  const ready = form.label.length >= 2 && fields.every((f) => (form.creds[f] ?? "").trim() !== "") && (form.venue === "bybit" || form.attest);
  async function link() {
    try {
      const r = await api.post<{ warnings: string[]; account_ref: string }>("/api/v1/settings/brokers", { venue: form.venue, environment: form.environment, label: form.label, credentials: form.creds, attest_trade_only: form.attest, live_acknowledged: form.environment === "LIVE" });
      toast(`Linked ${r.account_ref}. ${r.warnings.join(" ")}`);
      setForm({ ...form, creds: {}, label: "" });
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function unlink(key: string) {
    if (!window.confirm(`Unlink ${key}? Its stored keys are deleted.`)) return;
    try {
      await api.del(`/api/v1/settings/brokers/${key}`);
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <section className="card" aria-label="Broker accounts">
      <h2>Broker accounts</h2>
      <table>
        <tbody>
          {data?.items.map((b) => (
            <tr key={b.key}>
              <td>
                <strong>{b.label || b.key}</strong> <Badge>{b.environment}</Badge>
              </td>
              <td className="mono">{b.account_ref}</td>
              <td>
                <Badge tone={b.connected ? "ok" : "bad"}>{b.connected ? "connected" : "unreachable"}</Badge> <span className="muted">{b.detail}</span>
              </td>
              <td>{b.key !== "paper" && <button onClick={() => void unlink(b.key)}>Unlink</button>}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <h3 style={{ marginTop: "1rem" }}>Link an account</h3>
      {form.venue === "mt5" && (
        <p className="muted">
          Connects to the MetaTrader 5 terminal installed on this PC (no cloud service). Install MT5, switch on Algo Trading, and enter the account number, the master (trading) password and the broker server name exactly as shown in the MT5 login window. The investor password cannot trade.
        </p>
      )}
      <p className="muted">Use TRADE-ONLY keys. Keys that can withdraw funds are refused where the broker lets us check; for Dhan and MT5 you attest it. Keys go straight into the encrypted vault and are never shown again.</p>
      <div className="row" style={{ alignItems: "flex-end" }}>
        <label>
          Venue
          <select value={form.venue} onChange={(e) => setForm({ ...form, venue: e.target.value, creds: {} })}>
            <option value="bybit">Bybit</option>
            <option value="dhan">Dhan</option>
            <option value="mt5">MetaTrader 5</option>
          </select>
        </label>
        <label>
          Environment
          <select value={form.environment} onChange={(e) => setForm({ ...form, environment: e.target.value })}>
            <option>DEMO</option>
            <option disabled={!data?.live_execution_enabled}>LIVE</option>
          </select>
          {!data?.live_execution_enabled && <span className="field-hint">LIVE is disabled in this installation.</span>}
        </label>
        <label>
          Label
          <input value={form.label} onChange={(e) => setForm({ ...form, label: e.target.value })} placeholder={LABEL_HINT[form.venue]} />
        </label>
        {fields.map((f) => (
          <label key={f}>
            {FIELD_META[f]?.label ?? f}
            <input type={FIELD_META[f]?.type ?? "password"} inputMode={FIELD_META[f]?.inputMode} placeholder={FIELD_META[f]?.placeholder} autoComplete={FIELD_META[f]?.type === "password" || !FIELD_META[f] ? "new-password" : "off"} value={form.creds[f] ?? ""} onChange={(e) => setForm({ ...form, creds: { ...form.creds, [f]: e.target.value } })} />
          </label>
        ))}
        {form.venue !== "bybit" && (
          <label className="inline">
            <input type="checkbox" checked={form.attest} onChange={(e) => setForm({ ...form, attest: e.target.checked })} /> These credentials cannot withdraw funds
          </label>
        )}
        <button className="primary" disabled={!ready} onClick={() => void link()}>
          Verify and link
        </button>
      </div>
    </section>
  );
}

function SecretsPanel() {
  const toast = useToast();
  const { data, reload } = useLoad<{ items: { name: string; label: string; set: boolean }[] }>((s) => api.get("/api/v1/settings/secrets", s));
  const [values, setValues] = useState<Record<string, string>>({});
  async function save(name: string) {
    try {
      await api.put(`/api/v1/settings/secrets/${name}`, { value: values[name] });
      setValues({ ...values, [name]: "" });
      toast("Saved to the encrypted vault.");
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <section className="card" aria-label="Secrets">
      <h2>Keys and tokens</h2>
      <p className="muted">Write-only: once saved, a value is never displayed again. To change one, enter a new value.</p>
      {data?.items.map((s) => (
        <div key={s.name} className="row" style={{ marginBottom: "0.4rem" }}>
          <label style={{ minWidth: "16rem" }}>
            {s.label} <Badge tone={s.set ? "ok" : "neutral"}>{s.set ? "set" : "not set"}</Badge>
            <input type="password" autoComplete="off" value={values[s.name] ?? ""} onChange={(e) => setValues({ ...values, [s.name]: e.target.value })} placeholder={s.set ? "•••••••• (enter a new value to replace)" : ""} />
          </label>
          <button disabled={!values[s.name]} onClick={() => void save(s.name)}>
            Save
          </button>
        </div>
      ))}
    </section>
  );
}

interface NotifySettings {
  events: { event: string; enabled: boolean; channels: string[]; mask_amounts: boolean }[];
  channels: { configured: string[]; known: string[] };
  recent: { event: string; channel: string; status: string; error: string | null; title: string; at: string }[];
  approval_links: boolean;
}

function NotificationsPanel() {
  const toast = useToast();
  const { data, reload } = useLoad<NotifySettings>((s) => api.get("/api/v1/settings/notifications", s));
  async function save(e: NotifySettings["events"][number], patch: Partial<NotifySettings["events"][number]>) {
    const next = { ...e, ...patch };
    try {
      await api.put(`/api/v1/settings/notifications/${e.event}`, { enabled: next.enabled, channels: next.channels, mask_amounts: next.mask_amounts });
      reload();
    } catch (err) {
      toast(errorText(err), "bad");
    }
  }
  async function test() {
    try {
      const r = await api.post<{ sent: string[]; failed: Record<string, string> }>("/api/v1/settings/notifications/test", {});
      const failed = Object.entries(r.failed);
      toast(r.sent.length ? `Sent through: ${r.sent.join(", ")}.` : "Nothing was delivered.", r.sent.length && failed.length === 0 ? "ok" : "bad");
      reload();
    } catch (err) {
      toast(errorText(err), "bad");
    }
  }
  return (
    <section className="card" aria-label="Notifications">
      <h2>Notifications</h2>
      <p className="muted">
        Channels configured: {data?.channels.configured.join(", ") || "none — set a Telegram chat id in the environment and the bot token under Keys and tokens"}.{" "}
        {data?.approval_links ? "Approve/reject links are signed, expire after 30 minutes and work once." : "Approval links are off (no signing key)."}
      </p>
      <button onClick={() => void test()}>Send a test message</button>
      <table>
        <thead>
          <tr>
            <th scope="col">Event</th>
            <th scope="col">On</th>
            <th scope="col">Telegram</th>
            <th scope="col">E-mail</th>
            <th scope="col">Hide amounts</th>
          </tr>
        </thead>
        <tbody>
          {data?.events.map((e) => (
            <tr key={e.event}>
              <th scope="row">{e.event.replace(/_/g, " ")}</th>
              <td>
                <input type="checkbox" aria-label={`${e.event} enabled`} checked={e.enabled} onChange={(x) => void save(e, { enabled: x.target.checked })} />
              </td>
              {["telegram", "email"].map((c) => (
                <td key={c}>
                  <input
                    type="checkbox"
                    aria-label={`${e.event} via ${c}`}
                    checked={e.channels.includes(c)}
                    onChange={(x) => void save(e, { channels: x.target.checked ? [...e.channels, c] : e.channels.filter((y) => y !== c) })}
                  />
                </td>
              ))}
              <td>
                <input type="checkbox" aria-label={`${e.event} hide amounts`} checked={e.mask_amounts} onChange={(x) => void save(e, { mask_amounts: x.target.checked })} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <h3>Recent deliveries</h3>
      <ul className="checks">
        {data?.recent.slice(0, 8).map((r, i) => (
          <li key={i}>
            <Badge tone={r.status === "ok" ? "ok" : "bad"}>{r.status}</Badge>
            <span>
              {time(r.at)} · {r.channel} · {r.title} {r.error && <span className="muted">({r.error})</span>}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

function OpsPanel() {
  const toast = useToast();
  const jobs = useLoad<{ items: { name: string; description: string; last_status: string | null; last_detail: string | null; last_started: string | null; next_due: string }[] }>((s) => api.get("/api/v1/jobs", s), [], 15000);
  const audit = useLoad<{ items: { seq: number; at: string; actor: string; action: string; target: string }[] }>((s) => api.get("/api/v1/audit?limit=12", s));
  const verify = useLoad<{ ok: boolean; checked: number; reason: string | null }>((s) => api.get("/api/v1/audit/verify", s));
  async function run(name: string) {
    try {
      const r = await api.post<{ status: string; detail: string }>(`/api/v1/jobs/${name}/run`, {});
      toast(`${name}: ${r.status} — ${r.detail}`, r.status === "ok" ? "ok" : "bad");
      jobs.reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <>
      <section className="card" aria-label="Scheduled jobs">
        <h2>Scheduled jobs</h2>
        <table>
          <thead>
            <tr>
              <th scope="col">Job</th>
              <th scope="col">Last run</th>
              <th scope="col">Next due</th>
              <th scope="col" />
            </tr>
          </thead>
          <tbody>
            {jobs.data?.items.map((j) => (
              <tr key={j.name}>
                <td>
                  <strong>{j.name}</strong>
                  <span className="reason">{j.description}</span>
                </td>
                <td>
                  <Badge tone={j.last_status === "ok" ? "ok" : j.last_status === "failed" ? "bad" : "neutral"}>{j.last_status ?? "never"}</Badge> {j.last_detail}
                </td>
                <td>{time(j.next_due)}</td>
                <td>
                  <button onClick={() => void run(j.name)}>Run now</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="card" aria-label="Integrity and activity">
        <h2>Integrity and activity</h2>
        {verify.data && (
          <p>
            Audit log hash chain: <Badge tone={verify.data.ok ? "ok" : "bad"}>{verify.data.ok ? `intact (${verify.data.checked} entries)` : "BROKEN"}</Badge> {verify.data.reason}
          </p>
        )}
        <ul className="checks">
          {audit.data?.items.map((a) => (
            <li key={a.seq}>
              <span className="mono muted">{time(a.at)}</span>
              <span>
                {a.actor} · <strong>{a.action}</strong> · {a.target}
              </span>
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}

export default function Settings() {
  return (
    <div className="stack">
      <h1>Settings</h1>
      <LimitsPanel />
      <BrokersPanel />
      <SecretsPanel />
      <NotificationsPanel />
      <OpsPanel />
    </div>
  );
}
