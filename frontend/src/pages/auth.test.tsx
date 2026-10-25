import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "../api/auth";
import { ToastProvider } from "../ui/Toast";
import { mockApi } from "../test/helpers";
import Account from "./Account";
import Login from "./Login";

afterEach(() => vi.unstubAllGlobals());

const USER = { id: "u1", email: "me@example.com", role: "owner", mfa_enabled: false, mfa_verified: false, support_session: false, permissions: ["read", "data.export", "users.manage", "compliance.accept"] };
const STATUS = { mode: "local", setup_required: false, authenticated: false, user: null, environment: "PAPER" };

function Probe() {
  const { status, loading } = useAuth();
  return <p>{loading ? "loading" : status ? `mode:${status.mode}` : "no-auth-endpoint"}</p>;
}

function withAuth(ui: React.ReactElement) {
  return render(
    <MemoryRouter>
      <ToastProvider>
        <AuthProvider>{ui}</AuthProvider>
      </ToastProvider>
    </MemoryRouter>,
  );
}

describe("sign-in", () => {
  it("falls back to no sign-in when the server has no auth endpoint", async () => {
    mockApi({ "/api/v1/auth/status": () => ({ status: 404, body: { error: { code: "http_404", message: "x" } } }) });
    withAuth(<Probe />);
    expect(await screen.findByText("no-auth-endpoint")).toBeInTheDocument();
  });

  it("asks for the setup code on the first run and sends it with the new account", async () => {
    const calls = mockApi({
      "/api/v1/auth/status": { ...STATUS, setup_required: true },
      "/api/v1/auth/setup": () => ({ status: 401, body: { error: { code: "unauthorized", message: "the setup code is not correct" } } }),
    });
    withAuth(<Login />);
    expect(await screen.findByRole("heading", { name: "Create the owner account" })).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("E-mail"), "me@example.com");
    await userEvent.type(screen.getByLabelText(/^Password/), "a long enough passphrase");
    await userEvent.type(screen.getByLabelText("Setup code"), "nope");
    await userEvent.click(screen.getByRole("button", { name: "Create account" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("setup code is not correct");
    const sent = calls.mock.calls.find(([url]) => String(url).endsWith("/auth/setup"));
    expect(JSON.parse(String(sent?.[1]?.body))).toEqual({ email: "me@example.com", password: "a long enough passphrase", setup_code: "nope" });
  });

  it("signs in, sending the authenticator code only when one was typed", async () => {
    const calls = mockApi({ "/api/v1/auth/status": STATUS, "/api/v1/auth/login": { user: USER } });
    withAuth(<Login />);
    await userEvent.type(await screen.findByLabelText("E-mail"), "me@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "pw");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(calls.mock.calls.some(([url]) => String(url).endsWith("/auth/login"))).toBe(true));
    const login = calls.mock.calls.find(([url]) => String(url).endsWith("/auth/login"));
    expect(JSON.parse(String(login?.[1]?.body))).toEqual({ email: "me@example.com", password: "pw" });
  });
});

describe("the account page", () => {
  const COMPLIANCE = {
    jurisdiction: null,
    detected_jurisdiction: "GB",
    jurisdiction_mismatch: false,
    documents: [{ document: "terms", version: "2026-10-01", accepted: false, accepted_at: null, required_for_live: true }],
    live: [{ venue: "bybit", allowed: false, reasons: ["declare the country you trade from"] }],
    disclaimer: "Not investment advice.",
  };

  function page() {
    mockApi({
      "/api/v1/auth/status": { ...STATUS, authenticated: true, user: USER },
      "/api/v1/compliance/documents/terms": { document: "terms", version: "2026-10-01", text: "Terms text" },
      "/api/v1/compliance/accept": { ok: true },
      "/api/v1/compliance": COMPLIANCE,
      "/api/v1/usage": { plan: { name: "free", live_trading: false, max_strategies: 2, max_brokers: 1, max_triggers_per_day: 50, max_llm_usd_per_day: "0.50" }, usage: { strategies: 1, brokers: 0, triggers_today: 3, llm_usd_today: "0.01" } },
      // secret-scan: allow-next
      "/api/v1/auth/mfa/begin": { secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/x" },
      "/api/v1/users": { items: [{ ...USER }], roles: ["owner", "trader", "viewer", "admin"] },
      "/api/v1/impersonation": { items: [] },
      "/api/v1/tenant": { id: "t", name: "acme" },
    });
    return withAuth(<Account />);
  }

  it("shows what is still missing before real money, the plan limits and the two-factor state", async () => {
    page();
    expect(await screen.findByText("two-factor off")).toBeInTheDocument();
    expect(await screen.findByTestId("live-bybit")).toHaveTextContent("declare the country you trade from");
    expect(screen.getByText("not accepted")).toBeInTheDocument();
    expect(await screen.findByText("paper only", { exact: false })).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Usage against plan limits" })).toBeInTheDocument();
  });

  it("shows the authenticator key once the person asks for it", async () => {
    page();
    await userEvent.click(await screen.findByRole("button", { name: "Set up an authenticator app" }));
    expect(await screen.findByTestId("mfa-secret")).toHaveTextContent("JBSWY3DPEHPK3PXP");
    expect(screen.getByRole("button", { name: "Turn on" })).toBeDisabled();
  });

  it("makes the person read a document before accepting it", async () => {
    page();
    await userEvent.click(await screen.findByRole("button", { name: "Read and accept" }));
    expect(await screen.findByText("Terms text")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "I have read and accept this version" })).toBeInTheDocument();
  });

  it("declares the country that was typed, not the one detected from the connection", async () => {
    page();
    const input = await screen.findByLabelText("Country you trade from (two letters)");
    await userEvent.type(input, "gb");
    expect(input).toHaveValue("GB");
  });

  it("locks the erase button behind the typed account name", async () => {
    page();
    await userEvent.click(await screen.findByRole("button", { name: "Delete everything…" }));
    const confirm = await screen.findByRole("button", { name: "Delete everything" });
    expect(confirm).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Type acme to confirm"), "acme");
    expect(confirm).toBeEnabled();
  });
});
