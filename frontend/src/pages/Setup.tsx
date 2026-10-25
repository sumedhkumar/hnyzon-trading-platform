import { CheckCircle2, Circle } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { api, errorText } from "../api/client";

export interface SetupStatus {
  mt5: { linked: boolean; account_ref?: string; environment?: string; connected?: boolean; detail?: string };
  tradingview: { connected: boolean; chart: string | null; skipped: boolean; bridge_found: boolean; node_found: boolean };
  started: boolean;
  ready: boolean;
  wizard: boolean;
}

/** First run: connect MetaTrader 5 and TradingView, then the app starts with default limits and a starter strategy on the demo account. */
export default function Setup({ initial, onDone }: { initial: SetupStatus; onDone: () => void }) {
  const [status, setStatus] = useState<SetupStatus>(initial);
  const [form, setForm] = useState({ login: "", password: "", server: "", environment: "DEMO" });
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => setStatus(await api.get<SetupStatus>("/api/v1/setup/status")), []);
  useEffect(() => {
    if (status.ready || !status.wizard) onDone();
  }, [status, onDone]);

  async function run(name: string, fn: () => Promise<unknown>) {
    setBusy(name);
    setError(null);
    try {
      await fn();
      await refresh();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  }
  const linkMt5 = () =>
    run("mt5", async () => {
      await api.post("/api/v1/settings/brokers", {
        venue: "mt5",
        environment: form.environment,
        label: `MT5 ${form.environment}`,
        credentials: { login: form.login.trim(), password: form.password, server: form.server.trim() },
        attest_trade_only: true,
        live_acknowledged: false,
      });
      setForm({ ...form, password: "" });
    });
  const connectTv = () => run("tv", () => api.post("/api/v1/setup/tradingview/connect", {}));
  const start = () =>
    run("start", async () => {
      if (!status.tradingview.connected && !status.tradingview.skipped) await api.post("/api/v1/setup/tradingview/skip", {});
      await api.post("/api/v1/setup/start", {});
    });

  const tv = status.tradingview;
  return (
    <main className="card" style={{ maxWidth: 560, margin: "3rem auto", padding: "1.75rem", display: "grid", gap: "1rem" }} data-testid="setup">
      <h1 style={{ margin: 0 }}>Connect and start</h1>
      <p className="muted">Link your MetaTrader 5 account and TradingView, and the app starts. Sensible defaults are applied; an admin can change them later in Settings. Real-money trading stays off.</p>
      {error && (
        <p className="badge bad" role="alert">
          {error}
        </p>
      )}

      <section aria-label="MetaTrader 5" className="stack">
        <h2 style={{ display: "flex", gap: ".5rem", alignItems: "center" }}>
          {status.mt5.linked ? <CheckCircle2 color="var(--ok)" aria-hidden /> : <Circle aria-hidden />} 1. MetaTrader 5
        </h2>
        {status.mt5.linked ? (
          <p>
            Connected: <span className="mono">{status.mt5.account_ref}</span> ({status.mt5.environment}) {status.mt5.connected ? "" : "- terminal not reachable"}
          </p>
        ) : (
          <>
            <p className="muted">Uses the MetaTrader 5 terminal installed on this PC (no cloud service). Keep MT5 installed, switch on Algo Trading, and use the master (trading) password. Connecting confirms the password cannot withdraw funds.</p>
            <div style={{ display: "grid", gap: ".75rem" }}>
              <label>
                Login (account number)
                <input value={form.login} inputMode="numeric" autoComplete="off" placeholder="e.g. 5057859917" onChange={(e) => setForm({ ...form, login: e.target.value })} />
              </label>
              <label>
                Password
                <input type="password" autoComplete="new-password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} />
              </label>
              <label>
                Server
                <input value={form.server} autoComplete="off" placeholder="e.g. MetaQuotes-Demo" onChange={(e) => setForm({ ...form, server: e.target.value })} />
              </label>
              <button className="primary" style={{ justifySelf: "start" }} disabled={busy !== null || !form.login.trim() || !form.password || !form.server.trim()} onClick={() => void linkMt5()}>
                {busy === "mt5" ? "Connecting…" : "Connect MT5"}
              </button>
            </div>
          </>
        )}
      </section>

      <section aria-label="TradingView" className="stack">
        <h2 style={{ display: "flex", gap: ".5rem", alignItems: "center" }}>
          {tv.connected ? <CheckCircle2 color="var(--ok)" aria-hidden /> : <Circle aria-hidden />} 2. TradingView
        </h2>
        {tv.connected ? (
          <p>Connected to your TradingView chart ({tv.chart}). Indicator values on that chart feed the AI decisions.</p>
        ) : (
          <>
            <p className="muted">
              Reads indicator values from your TradingView Desktop chart through the local bridge. TradingView must be open with its debug port enabled (run <span className="mono">scripts\launch_tv_debug.bat</span> in the bridge folder).
            </p>
            {!tv.bridge_found && <p className="badge warn">The tradingview-bridge folder was not found next to the project.</p>}
            {!tv.node_found && <p className="badge warn">Node.js is not installed.</p>}
            <div className="row">
              <button disabled={busy !== null || !tv.bridge_found || !tv.node_found} onClick={() => void connectTv()}>
                {busy === "tv" ? "Connecting…" : "Connect TradingView"}
              </button>
            </div>
          </>
        )}
      </section>

      <div className="row">
        <button className="primary" style={{ opacity: !status.mt5.linked || busy !== null ? 0.45 : 1 }} disabled={busy !== null || !status.mt5.linked} onClick={() => void start()}>
          {busy === "start" ? "Starting…" : tv.connected ? "Start the app" : "Start without TradingView"}
        </button>
        {!status.mt5.linked && <span className="muted">Connect MT5 first.</span>}
      </div>
    </main>
  );
}
