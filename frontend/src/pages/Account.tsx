import { useState } from "react";
import { api, errorText } from "../api/client";
import { useAuth } from "../api/auth";
import { useLoad } from "../api/hooks";
import { Badge } from "../ui/Badge";
import { ConfirmDialog } from "../ui/ConfirmDialog";
import { Dialog } from "../ui/Dialog";
import { ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";
import { time } from "../ui/format";

interface Compliance {
  jurisdiction: string | null;
  detected_jurisdiction: string | null;
  jurisdiction_mismatch: boolean;
  documents: { document: string; version: string; accepted: boolean; accepted_at: string | null; required_for_live: boolean }[];
  live: { venue: string; allowed: boolean; reasons: string[] }[];
  disclaimer: string;
}

function MfaPanel() {
  const { status, reload } = useAuth();
  const toast = useToast();
  const [secret, setSecret] = useState<{ secret: string; otpauth_uri: string } | null>(null);
  const [code, setCode] = useState("");
  const user = status?.user;
  if (!user) return null;
  async function begin() {
    try {
      setSecret(await api.post("/api/v1/auth/mfa/begin", {}));
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function confirm() {
    try {
      await api.post("/api/v1/auth/mfa/confirm", { code });
      setSecret(null);
      setCode("");
      toast("Two-factor sign-in is on.");
      await reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <section className="card" aria-label="Two-factor sign-in">
      <h2>Two-factor sign-in</h2>
      <p>
        Signed in as <strong>{user.email}</strong> <Badge>{user.role}</Badge>{" "}
        {user.mfa_enabled ? <Badge tone="ok">two-factor on</Badge> : <Badge tone="warn">two-factor off</Badge>}
      </p>
      {!user.mfa_enabled && <p className="muted">Going live, managing users and deleting data need a session that used an authenticator app.</p>}
      {!secret && !user.mfa_enabled && <button onClick={() => void begin()}>Set up an authenticator app</button>}
      {secret && (
        <div className="stack">
          <p>
            Add this key to your authenticator app (it is shown once): <code data-testid="mfa-secret">{secret.secret}</code>
          </p>
          <p className="muted">
            Or open <a href={secret.otpauth_uri}>the setup link</a> on the device that has the app.
          </p>
          <label>
            Code from the app
            <input value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" maxLength={6} autoComplete="one-time-code" />
          </label>
          <button className="primary" disabled={code.length !== 6} onClick={() => void confirm()}>
            Turn on
          </button>
        </div>
      )}
    </section>
  );
}

function CompliancePanel() {
  const toast = useToast();
  const { data, error, loading, reload } = useLoad<Compliance>((s) => api.get(`/api/v1/compliance?tz=${encodeURIComponent(Intl.DateTimeFormat().resolvedOptions().timeZone)}`, s));
  const [reading, setReading] = useState<{ document: string; version: string; text: string } | null>(null);
  const [country, setCountry] = useState("");
  if (loading && !data) return <Loading what="Loading compliance" />;
  if (error && !data) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return null;
  async function read(document: string) {
    try {
      setReading(await api.get(`/api/v1/compliance/documents/${document}`));
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function accept(document: string, version: string) {
    try {
      await api.post("/api/v1/compliance/accept", { document, version });
      setReading(null);
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function declare() {
    try {
      await api.post("/api/v1/compliance/jurisdiction", { jurisdiction: country || data?.detected_jurisdiction || "" });
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <section className="card" aria-label="Compliance">
      <h2>Before real money</h2>
      <p className="muted">{data.disclaimer}</p>
      <ul className="checks">
        {data.documents.map((d) => (
          <li key={d.document}>
            <span>
              <strong>{d.document.replace("_", " ")}</strong> (version {d.version}){" "}
              {d.accepted ? <Badge tone="ok">accepted {d.accepted_at ? time(d.accepted_at) : ""}</Badge> : <Badge tone="warn">not accepted</Badge>}
            </span>
            <button onClick={() => void read(d.document)}>Read{d.accepted ? "" : " and accept"}</button>
          </li>
        ))}
      </ul>
      <div className="row">
        <label>
          Country you trade from (two letters)
          <input value={country || data.jurisdiction || ""} onChange={(e) => setCountry(e.target.value.toUpperCase())} maxLength={2} placeholder={data.detected_jurisdiction ?? "GB"} style={{ width: "6rem" }} />
        </label>
        <button onClick={() => void declare()}>Save country</button>
        {data.jurisdiction_mismatch && <Badge tone="warn">your connection looks like {data.detected_jurisdiction}</Badge>}
      </div>
      <h3>Live trading by venue</h3>
      <ul className="checks">
        {data.live.map((v) => (
          <li key={v.venue} data-testid={`live-${v.venue}`}>
            <span>
              <strong>{v.venue}</strong> {v.allowed ? <Badge tone="ok">cleared</Badge> : <Badge tone="warn">not cleared</Badge>}
              {v.reasons.map((r) => (
                <span key={r} className="field-hint">
                  {r}
                </span>
              ))}
            </span>
          </li>
        ))}
      </ul>
      <Dialog open={reading !== null} title={reading ? `${reading.document.replace("_", " ")} — version ${reading.version}` : ""} onClose={() => setReading(null)}>
        {reading && (
          <>
            <pre className="legal-text">{reading.text}</pre>
            {!data.documents.find((d) => d.document === reading.document)?.accepted && (
              <button className="primary" onClick={() => void accept(reading.document, reading.version)}>
                I have read and accept this version
              </button>
            )}
          </>
        )}
      </Dialog>
    </section>
  );
}

function UsagePanel() {
  const { data } = useLoad<{ plan: Record<string, string | number | boolean>; usage: Record<string, string | number> }>((s) => api.get("/api/v1/usage", s));
  if (!data) return null;
  const limit = (v: string | number | boolean | undefined) => (v === -1 || v === "-1" ? "unlimited" : String(v));
  return (
    <section className="card" aria-label="Plan and usage">
      <h2>Plan and usage</h2>
      <p>
        Plan <Badge>{String(data.plan.name)}</Badge> {data.plan.live_trading ? "(live trading allowed)" : "(paper only)"}
      </p>
      <table>
        <caption className="sr-only">Usage against plan limits</caption>
        <thead>
          <tr>
            <th scope="col">What</th>
            <th scope="col">Used</th>
            <th scope="col">Limit</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>Strategies</td>
            <td>{data.usage.strategies}</td>
            <td>{limit(data.plan.max_strategies)}</td>
          </tr>
          <tr>
            <td>Linked broker accounts</td>
            <td>{data.usage.brokers}</td>
            <td>{limit(data.plan.max_brokers)}</td>
          </tr>
          <tr>
            <td>Triggers today</td>
            <td>{data.usage.triggers_today}</td>
            <td>{limit(data.plan.max_triggers_per_day)}</td>
          </tr>
          <tr>
            <td>AI spend today (USD)</td>
            <td>{data.usage.llm_usd_today}</td>
            <td>{limit(data.plan.max_llm_usd_per_day)}</td>
          </tr>
        </tbody>
      </table>
    </section>
  );
}

interface UserRow {
  id: string;
  email: string;
  role: string;
  mfa_enabled: boolean;
  locked: boolean;
}

function UsersPanel() {
  const toast = useToast();
  const { status } = useAuth();
  const { data, error, reload } = useLoad<{ items: UserRow[]; roles: string[] }>((s) => api.get("/api/v1/users", s));
  const [form, setForm] = useState({ email: "", password: "", role: "viewer" });
  if (error) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return null;
  async function add() {
    try {
      await api.post("/api/v1/users", form);
      setForm({ email: "", password: "", role: "viewer" });
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function role(id: string, to: string) {
    try {
      await api.post(`/api/v1/users/${id}/role`, { role: to });
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function remove(id: string) {
    try {
      await api.del(`/api/v1/users/${id}`);
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <section className="card" aria-label="People">
      <h2>People</h2>
      <table>
        <caption className="sr-only">People who can sign in</caption>
        <thead>
          <tr>
            <th scope="col">E-mail</th>
            <th scope="col">Role</th>
            <th scope="col">Two-factor</th>
            <th scope="col">
              <span className="sr-only">Actions</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {data.items.map((u) => (
            <tr key={u.id}>
              <td>{u.email}</td>
              <td>
                <select value={u.role} aria-label={`Role of ${u.email}`} disabled={u.id === status?.user?.id} onChange={(e) => void role(u.id, e.target.value)}>
                  {data.roles.map((r) => (
                    <option key={r}>{r}</option>
                  ))}
                </select>
              </td>
              <td>{u.mfa_enabled ? "on" : "off"}</td>
              <td>{u.id !== status?.user?.id && <button onClick={() => void remove(u.id)}>Remove</button>}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="grid cols-3">
        <label>
          E-mail
          <input type="email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} />
        </label>
        <label>
          Temporary password (12+ characters)
          <input type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} autoComplete="new-password" />
        </label>
        <label>
          Role
          <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })}>
            {data.roles.map((r) => (
              <option key={r}>{r}</option>
            ))}
          </select>
        </label>
      </div>
      <button onClick={() => void add()} disabled={!form.email || form.password.length < 12}>
        Add person
      </button>
    </section>
  );
}

function SupportPanel() {
  const toast = useToast();
  const people = useLoad<{ items: UserRow[] }>((s) => api.get("/api/v1/users", s));
  const grants = useLoad<{ items: { id: string; reason: string; expires_at: string; active: boolean; revoked: boolean }[] }>((s) => api.get("/api/v1/impersonation", s));
  const [operator, setOperator] = useState("");
  const [reason, setReason] = useState("");
  const admins = (people.data?.items ?? []).filter((u) => u.role === "admin");
  async function grant() {
    try {
      await api.post("/api/v1/impersonation/grant", { operator_id: operator || admins[0]?.id, reason, minutes: 60 });
      setReason("");
      grants.reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function revoke(id: string) {
    try {
      await api.post(`/api/v1/impersonation/${id}/revoke`, {});
      grants.reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <section className="card" aria-label="Support access">
      <h2>Support access</h2>
      <p className="muted">An administrator can look at your account (read-only) only while a consent you grant is active. Every use is recorded.</p>
      {admins.length === 0 ? (
        <p className="muted">There is no administrator account to grant access to.</p>
      ) : (
        <div className="row">
          <label>
            Administrator
            <select value={operator || admins[0]?.id} onChange={(e) => setOperator(e.target.value)}>
              {admins.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.email}
                </option>
              ))}
            </select>
          </label>
          <label>
            Why do they need access?
            <input value={reason} onChange={(e) => setReason(e.target.value)} />
          </label>
          <button disabled={reason.trim().length < 5} onClick={() => void grant()}>
            Allow for 60 minutes
          </button>
        </div>
      )}
      <ul className="checks">
        {(grants.data?.items ?? []).map((g) => (
          <li key={g.id}>
            <span>
              {g.reason} — {g.active ? <Badge tone="warn">active until {time(g.expires_at)}</Badge> : <Badge>{g.revoked ? "revoked" : "expired"}</Badge>}
            </span>
            {g.active && <button onClick={() => void revoke(g.id)}>Revoke now</button>}
          </li>
        ))}
      </ul>
    </section>
  );
}

function PrivacyPanel() {
  const toast = useToast();
  const tenant = useLoad<{ id: string; name: string }>((s) => api.get("/api/v1/tenant", s));
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function erase() {
    setBusy(true);
    setError(null);
    try {
      await api.post("/api/v1/privacy/erase", { confirm_name: tenant.data?.name ?? "" });
      toast("Your data was erased.");
      window.location.reload();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="card" aria-label="Your data">
      <h2>Your data</h2>
      <p className="muted">Export everything stored for this account (credentials are never included), or delete the account and all its data.</p>
      <div className="row">
        <a className="button" href="/api/v1/privacy/export" download="hnyzon-export.json">
          Download my data
        </a>
        <button className="danger" onClick={() => setOpen(true)} disabled={!tenant.data}>
          Delete everything…
        </button>
      </div>
      <ConfirmDialog open={open} title="Delete all data" phrase={tenant.data?.name ?? "—"} confirmLabel="Delete everything" onCancel={() => setOpen(false)} onConfirm={() => void erase()} busy={busy} error={error}>
        <p>This permanently deletes strategies, decisions, orders, the audit log and stored prompts, and removes broker keys from the vault. It cannot be undone. It needs two-factor sign-in and the operator&apos;s privileged database connection.</p>
      </ConfirmDialog>
    </section>
  );
}

export default function Account() {
  const { status, can } = useAuth();
  const local = status?.mode === "local";
  return (
    <div className="stack">
      <h1>Account</h1>
      {local && <MfaPanel />}
      <CompliancePanel />
      <UsagePanel />
      {local && can("users.manage") && <UsersPanel />}
      {local && can("users.manage") && <SupportPanel />}
      {can("data.export") && <PrivacyPanel />}
    </div>
  );
}
