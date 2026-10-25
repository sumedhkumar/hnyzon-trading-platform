import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";
import type { Overview } from "../api/types";
import { ShellProvider } from "../shell/context";
import { ToastProvider } from "../ui/Toast";

export type Handler = (url: string, init?: RequestInit) => { status?: number; body: unknown } | undefined;

/** Replace fetch with a route table. Unmatched requests fail the test loudly instead of hanging. */
export function mockApi(handlers: Record<string, Handler | unknown>): ReturnType<typeof vi.fn> {
  const calls = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      calls(url, init);
      const path = String(url).split("?")[0];
      const key = Object.keys(handlers).find((k) => path === k || path.startsWith(k + "/") || (k.endsWith("*") && path.startsWith(k.slice(0, -1))));
      if (!key) throw new Error(`unexpected request: ${init?.method ?? "GET"} ${url}`);
      const h = handlers[key];
      const out = typeof h === "function" ? (h as Handler)(String(url), init) : { body: h };
      const status = out?.status ?? 200;
      return new Response(JSON.stringify(out?.body ?? {}), { status, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

export function overview(patch: Partial<Overview> = {}): Overview {
  return {
    safety: { level: "ok", headline: "All checks pass. The system is safe to run.", checks: [{ id: "kill_switch", label: "Kill switch", ok: true, detail: "Not engaged", blocking: false }] },
    environment: "PAPER",
    live_execution_enabled: false,
    kill_switch: { engaged: false, reason: null, by: null, at: null },
    brokers: [{ key: "paper", venue: "paper", environment: "PAPER", label: "Paper account", connected: true, detail: "reachable", account_ref: "paper-****0001" }],
    services: [],
    today: { decisions: 0, taken: 0, executed: 0, vetoed: 0, pnl_r: "0", open_positions: 0, llm_usd: "0" },
    pending_approvals: [],
    recent_decisions: [],
    calibration: [],
    auto_strategies: [],
    notifications_failed_24h: 0,
    ...patch,
  };
}

export const META = { version: "0.1.0", environment: "PAPER", live_execution_enabled: false, single_tenant: true };

export function renderWithApp(ui: ReactElement, route = "/") {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <ToastProvider>
        <ShellProvider>{ui}</ShellProvider>
      </ToastProvider>
    </MemoryRouter>,
  );
}
