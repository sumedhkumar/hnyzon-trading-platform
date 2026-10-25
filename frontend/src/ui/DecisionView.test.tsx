import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DecisionDetail } from "../api/types";
import { META, mockApi, overview, renderWithApp } from "../test/helpers";
import { DecisionView } from "./DecisionView";

afterEach(() => vi.unstubAllGlobals());

function detail(patch: Partial<DecisionDetail> = {}): DecisionDetail {
  return {
    id: "d1", created_at: "2026-01-05T12:00:00Z", status: "awaiting_confirmation", status_label: "Waiting for your confirmation", instrument: "XAUUSD", timeframe: "M15", strategy_id: "s1", strategy: "gold",
    direction: "buy", take: true, ai_reviewed: true, block_reason: null, mode: "ai_filter", risk_action: "approve", size: "0.1", cached_judgment: false, headline: "Mild upward drift",
    trigger: null,
    verdict: { thesis: "Analysts agree on a mild upward drift.", invalidation: "A close below the swing low.", risk_notes: "Thin liquidity." },
    reason_chain: [{ stage: "data", text: "usable" }, { stage: "judge", text: "take=True confidence=78" }],
    confidence: { value: 78, calibration_status: "not_calibrated", ece: null, samples: 0, note: "Stated confidence is not a probability until the strategy is calibrated." },
    analysts: [{ agent: "technical", headline: "range", bias: "bullish", claims: [{ text: "RSI is near 53", provenance: "live" }, { text: "momentum is mildly positive", provenance: "model_reasoning" }] }, { agent: "macro", failed: true, error: "llm_unavailable" }],
    risk: { action: "approve", size: "0.1", sl: "1990", tp: "2020", entry_price: "2000", risk_amount: "82.5", requires_manual_confirm: true, calibration_status: "not_calibrated", ruleset_version: "1", reasons: [{ rule: "kill_switch", outcome: "pass", detail: "not engaged" }, { rule: "confidence_gate", outcome: "note", detail: "manual confirmation required" }] },
    skills: [{ slug: "smc-intraday", version: "1.0.0" }], prompt_version: "judge@1.0.0", model_id: "claude-opus-5-5", context_hash: "abcdef0123456789", cost: { calls: 5, usd: "0.0123", unpriced_calls: 0 },
    execution: null, outcome: null, baseline: null, action: null,
    execute: { can_execute: true, reasons: [] },
    ...patch,
  } as DecisionDetail;
}

function api(d: DecisionDetail, extra: Record<string, unknown> = {}) {
  return mockApi({ "/api/v1/meta": META, "/api/v1/overview": overview(), "/api/v1/decisions/d1": d, ...extra });
}

describe("DecisionView (FR-M10-01)", () => {
  it("separates measured facts from model reasoning, names failed analysts and states the calibration status", async () => {
    api(detail());
    renderWithApp(<DecisionView id="d1" />);
    expect(await screen.findByRole("heading", { name: /XAUUSD M15 buy/ })).toBeInTheDocument();
    expect(screen.getByText("measured")).toBeInTheDocument();
    expect(screen.getByText("model reasoning")).toBeInTheDocument();
    expect(screen.getByText("RSI is near 53")).toBeInTheDocument();
    expect(screen.getByText("llm_unavailable")).toBeInTheDocument();
    const confidence = screen.getByRole("region", { name: "Confidence" });
    expect(confidence).toHaveTextContent("78");
    expect(confidence).toHaveTextContent("not calibrated");
    expect(confidence).toHaveTextContent("not a probability");
    expect(screen.getByRole("region", { name: "Reason chain" })).toHaveTextContent("take=True confidence=78");
    expect(screen.getByText(/prompt judge@1.0.0/)).toHaveTextContent("smc-intraday@1.0.0");
  });

  it("shows every reason when execution is not available, and no click can send an order", async () => {
    const calls = api(detail({ status: "vetoed", status_label: "Vetoed by the risk engine", execute: { can_execute: false, reasons: ["the risk engine vetoed it: XAUUSD is not in allowed_instruments", "the kill switch is engaged (drill)"] } }));
    renderWithApp(<DecisionView id="d1" />);
    const button = await screen.findByRole("button", { name: /Execute this trade/ });
    expect(button).toBeDisabled();
    expect(screen.getByText(/XAUUSD is not in allowed_instruments/)).toBeInTheDocument();
    expect(screen.getByText(/the kill switch is engaged/)).toBeInTheDocument();
    await userEvent.setup().click(button);
    expect(calls.mock.calls.some((c) => String(c[0]).includes("/confirm"))).toBe(false);
  });

  it("confirms explicitly, tells the user, and reloads the decision", async () => {
    const user = userEvent.setup();
    let confirmed = false;
    const calls = mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview(),
      "/api/v1/decisions/d1/confirm": () => {
        confirmed = true;
        return { body: { status: "executed", message: "order placed" } };
      },
      "/api/v1/decisions/d1": () => ({ body: confirmed ? detail({ status: "executed", status_label: "Order placed", action: { action: "approved", actor: "user:owner", at: "2026-01-05T12:01:00Z" }, execute: { can_execute: false, reasons: ["an order was already placed for this decision"] } }) : detail() }),
    });
    renderWithApp(<DecisionView id="d1" />);
    await user.click(await screen.findByRole("button", { name: /Execute this trade/ }));
    expect(await screen.findByText("Order sent.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText(/Approved by user:owner/)).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: /Execute this trade/ })).toBeNull();
    expect(calls.mock.calls.filter((c) => String(c[0]).endsWith("/confirm"))).toHaveLength(1);
  });

  it("surfaces a refusal from the server instead of pretending it worked", async () => {
    const user = userEvent.setup();
    mockApi({
      "/api/v1/meta": META,
      "/api/v1/overview": overview(),
      "/api/v1/decisions/d1/confirm": () => ({ status: 409, body: { error: { code: "http_409", message: "blocked: order blocked by pre-flight: price_moved" } } }),
      "/api/v1/decisions/d1": detail(),
    });
    renderWithApp(<DecisionView id="d1" />);
    await user.click(await screen.findByRole("button", { name: /Execute this trade/ }));
    expect(await screen.findByText(/price_moved/)).toBeInTheDocument();
  });

  it("labels a replayed model answer as a cached judgment", async () => {
    api(detail({ cached_judgment: true }));
    renderWithApp(<DecisionView id="d1" />);
    expect(await screen.findByText("cached judgment")).toBeInTheDocument();
  });

  it("explains an error loading the decision and offers a retry", async () => {
    mockApi({ "/api/v1/meta": META, "/api/v1/overview": overview(), "/api/v1/decisions/d1": () => ({ status: 404, body: { error: { code: "http_404", message: "unknown decision" } } }) });
    renderWithApp(<DecisionView id="d1" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("unknown decision");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
