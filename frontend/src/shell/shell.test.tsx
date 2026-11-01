import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import Overview from "../pages/Overview";
import { META, mockApi, overview, renderWithApp } from "../test/helpers";
import { KillSwitch } from "./KillSwitch";
import { Shell } from "./Shell";
import { Route, Routes } from "react-router-dom";

afterEach(() => vi.unstubAllGlobals());

function app(route = "/") {
  return renderWithApp(
    <Routes>
      <Route element={<Shell />}>
        <Route index element={<Overview />} />
        <Route path="decisions" element={<p>decisions page</p>} />
      </Route>
    </Routes>,
    route,
  );
}

describe("the shell on every page", () => {
  it("always shows the environment badge, the kill switch and the main navigation", async () => {
    mockApi({ "/api/v1/meta": META, "/api/v1/overview": overview() });
    app("/decisions");
    expect(await screen.findByTestId("env-badge")).toHaveTextContent("PAPER");
    expect(screen.getByTestId("kill-switch-button")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(screen.getByText("decisions page")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Skip to content" })).toHaveAttribute("href", "#main");
  });

  it("shows an unmistakable LIVE badge and an always-visible AUTO indicator", async () => {
    mockApi({ "/api/v1/meta": { ...META, environment: "LIVE" }, "/api/v1/overview": overview({ environment: "LIVE", auto_strategies: ["gold"] }) });
    app();
    expect(await screen.findByTestId("env-badge")).toHaveTextContent("LIVE");
    expect(await screen.findByTestId("auto-indicator")).toHaveTextContent("AUTO ON — gold");
  });

  it("says plainly when the API cannot be reached instead of spinning forever", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("down"); }));
    app();
    expect(await screen.findByText(/cannot reach the API/i)).toBeInTheDocument();
    expect(screen.getByTestId("env-badge")).toHaveTextContent("OFFLINE");
  });

  it("lists the broker accounts in the switcher with their environments", async () => {
    mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview({ brokers: [{ key: "paper", venue: "paper", environment: "PAPER", label: "Paper account", connected: true, detail: "ok", account_ref: "p" }, { key: "bybit-1", venue: "bybit", environment: "DEMO", label: "Bybit testnet", connected: true, detail: "ok", account_ref: "b" }] }),
    });
    app();
    const select = await screen.findByTestId("broker-switcher");
    await waitFor(() => expect(within(select).getAllByRole("option")).toHaveLength(2));
    expect(within(select).getByRole("option", { name: "Bybit testnet (DEMO)" })).toBeInTheDocument();
  });
});

describe("the TradingView connectivity badge (top right)", () => {
  const conn = (tradingview: Record<string, unknown>) => ({
    tradingview,
    mt5: { linked: true, connected: true, detail: "ok" },
    data_feed: { provider: "mt5", live: true },
  });

  it("shows Connected with the chart and the data source on hover", async () => {
    mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview(),
      "/api/v1/connectivity": conn({ state: "connected", chart: { symbol: "OANDA:XAUUSD", timeframe: "5" }, detail: "" }),
    });
    app();
    const badge = await screen.findByTestId("tv-status");
    await waitFor(() => expect(badge).toHaveAttribute("data-state", "connected"));
    expect(badge).toHaveTextContent("TradingView · Connected");
    expect(screen.getByRole("tooltip")).toHaveTextContent("Chart: OANDA:XAUUSD · 5");
    expect(screen.getByRole("tooltip")).toHaveTextContent("Chart data: live (mt5)");
  });

  it("shows Disconnected with the reason", async () => {
    mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview(),
      "/api/v1/connectivity": conn({ state: "disconnected", chart: null, detail: "TradingView Desktop is not reachable on its debug port" }),
    });
    app();
    const badge = await screen.findByTestId("tv-status");
    await waitFor(() => expect(badge).toHaveAttribute("data-state", "disconnected"));
    expect(screen.getByRole("tooltip")).toHaveTextContent("not reachable on its debug port");
  });
});

describe("Overview answers: is it safe? what did it decide? why?", () => {
  it("renders the three questions, the checks and the pending approval", async () => {
    const decision = { id: "d1", created_at: "2026-01-05T12:00:00Z", status: "awaiting_confirmation", status_label: "Waiting for your confirmation", instrument: "XAUUSD", timeframe: "M15", strategy_id: "s", strategy: "gold", direction: "buy", take: true, confidence: 78, ai_reviewed: true, block_reason: null, mode: "ai_filter", risk_action: "approve", size: "0.1", cached_judgment: false, headline: "Analysts agree on a mild drift." };
    mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview({
        safety: { level: "attention", headline: "1 item(s) need attention; nothing is blocking.", checks: [{ id: "notifications", label: "Alerts reach you", ok: false, detail: "no channel configured", blocking: false }] },
        pending_approvals: ["d1"],
        recent_decisions: [decision],
      }),
    });
    app();
    expect(await screen.findByRole("heading", { name: /1\. Is the system safe/ })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /2\. What did it decide/ })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /3\. Why/ })).toBeInTheDocument();
    expect(screen.getByTestId("safety-banner")).toHaveTextContent("need attention");
    expect(screen.getByTestId("check-notifications")).toHaveTextContent("no channel configured");
    expect(screen.getByTestId("pending-banner")).toHaveTextContent("1 decision(s) waiting for you");
    expect(screen.getAllByText("Analysts agree on a mild drift.").length).toBeGreaterThan(0);
  });
});

describe("KillSwitch (FR-M10-03)", () => {
  it("needs a reason and the typed word, then reports every position", async () => {
    const user = userEvent.setup();
    const calls = mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview(),
      "/api/v1/kill-switch/engage": { engaged: true, closed: ["PP-000001", "PP-000002"], failed: [{ position: "PP-000003", error: "TimeoutError" }], left_alone: ["manual-9"], brokers_failed: [], elapsed_seconds: 0.42 },
    });
    renderWithApp(<KillSwitch />);
    await user.click(await screen.findByTestId("kill-switch-button"));
    const confirm = screen.getByRole("button", { name: "Engage and close positions" });
    expect(confirm).toBeDisabled();
    await user.type(screen.getByLabelText("Reason for engaging the kill switch"), "news shock");
    await user.type(screen.getByLabelText("Type ENGAGE to confirm"), "ENGAGE");
    await user.click(confirm);
    const result = await screen.findByTestId("kill-switch-result");
    expect(result).toHaveTextContent("Closed 2 position(s)");
    expect(result).toHaveTextContent("1 failed");
    expect(within(result).getByRole("alert")).toHaveTextContent("PP-000003: TimeoutError — close it at the broker manually");
    const post = calls.mock.calls.find((c) => String(c[0]).endsWith("/engage"));
    expect(JSON.parse((post?.[1] as RequestInit).body as string)).toEqual({ reason: "news shock", confirm: "ENGAGE" });
  });

  it("offers a typed release when the switch is engaged", async () => {
    const user = userEvent.setup();
    mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview({ kill_switch: { engaged: true, reason: "drill", by: "user:owner", at: "2026-01-05T12:00:00Z" } }),
      "/api/v1/kill-switch/release": { engaged: false },
    });
    renderWithApp(<KillSwitch />);
    const button = await screen.findByTestId("kill-switch-button");
    await waitFor(() => expect(button).toHaveTextContent("ENGAGED"));
    await user.click(button);
    expect(screen.getByText(/Engaged by/)).toHaveTextContent("drill");
    const release = screen.getByRole("button", { name: "Release" });
    expect(release).toBeDisabled();
    await user.type(screen.getByLabelText("Type RELEASE to confirm"), "RELEASE");
    expect(release).toBeEnabled();
  });
});
