import { useState } from "react";
import { api, errorText } from "../api/client";
import { useOptionalAuth } from "../api/auth";
import { useLoad } from "../api/hooks";
import { useShell } from "../shell/context";
import { Badge } from "../ui/Badge";
import { useToast } from "../ui/Toast";

interface Overview {
  tenant_id: string;
  plan: Record<string, string | number | boolean>;
  usage: Record<string, string | number>;
  services: Record<string, string>;
  audit_chain_ok: boolean;
  audit_entries: number;
}

/** Operator tools. Only an administrator account sees the controls; everyone else sees this installation's public status. */
function Console() {
  const toast = useToast();
  const { data, reload } = useLoad<Overview>((s) => api.get("/api/v1/admin/overview", s));
  const [plan, setPlan] = useState("");
  const [grant, setGrant] = useState("");
  if (!data) return null;
  async function changePlan() {
    try {
      await api.post("/api/v1/admin/plan", { plan });
      toast("Plan changed.");
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function start() {
    try {
      await api.post("/api/v1/admin/impersonate", { grant_id: grant.trim() });
      window.location.assign("/");
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <>
      <section className="card" aria-label="Tenant health">
        <h2>Tenant health</h2>
        <p>
          Plan <Badge>{String(data.plan.name)}</Badge> · audit chain {data.audit_chain_ok ? <Badge tone="ok">intact ({data.audit_entries} entries)</Badge> : <Badge tone="bad">BROKEN</Badge>}
        </p>
        <ul className="checks">
          {Object.entries(data.services).map(([name, state]) => (
            <li key={name}>
              <span>
                {name}: <Badge tone={state === "running" ? "ok" : "warn"}>{state}</Badge>
              </span>
            </li>
          ))}
        </ul>
        <div className="row">
          <label>
            Change plan
            <input value={plan} onChange={(e) => setPlan(e.target.value)} placeholder="free, pro, team, self_host" />
          </label>
          <button onClick={() => void changePlan()} disabled={!plan}>
            Apply
          </button>
        </div>
      </section>
      <section className="card" aria-label="Support session">
        <h2>Support session</h2>
        <p className="muted">Works only with a consent the account owner granted to you. The session is read-only, expires with the consent and is recorded in the audit log.</p>
        <div className="row">
          <label>
            Consent id
            <input value={grant} onChange={(e) => setGrant(e.target.value)} />
          </label>
          <button onClick={() => void start()} disabled={grant.trim().length < 8}>
            Start read-only session
          </button>
        </div>
      </section>
    </>
  );
}

export default function Admin() {
  const { meta } = useShell();
  const auth = useOptionalAuth();
  const can = auth?.can ?? (() => false);
  const status = useLoad<{ status: string; services: Record<string, string> }>((s) => api.get("/api/v1/status", s));
  return (
    <div className="stack">
      <h1>Admin</h1>
      <section className="card">
        <h2>This installation</h2>
        <p>
          Version {meta?.version} · {meta?.single_tenant ? "single owner (self-hosted)" : "multi-tenant"} · environment <Badge>{meta?.environment}</Badge> · live execution {meta?.live_execution_enabled ? "enabled" : "disabled"} · sign-in {meta?.auth_mode ?? "none"}
        </p>
        <p>
          Status: <Badge tone={status.data?.status === "operational" ? "ok" : "warn"}>{status.data?.status ?? "…"}</Badge>
        </p>
      </section>
      {can("admin.console") ? (
        <Console />
      ) : (
        <div className="banner caveat" role="note">
          The operator console (tenant health, plan changes, consented support sessions) is available to administrator accounts only.
        </div>
      )}
    </div>
  );
}
