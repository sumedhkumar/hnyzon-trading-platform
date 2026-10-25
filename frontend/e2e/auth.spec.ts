import AxeBuilder from "@axe-core/playwright";
import { createHmac } from "node:crypto";
import { expect, test } from "@playwright/test";

// A second backend with sign-in switched on (scripts/e2e_server.py --auth local); its clock is frozen at this instant.
const AUTH_URL = `http://127.0.0.1:${Number(process.env.E2E_PORT ?? 8765) + 1}`;
const NOW = Date.UTC(2026, 0, 5, 12, 0, 0);
const PASSWORD = "an example passphrase";

test.use({ baseURL: AUTH_URL });
test.describe.configure({ mode: "serial" });

function base32(text: string): Buffer {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  let bits = "";
  for (const c of text.replace(/=+$/, "")) bits += alphabet.indexOf(c).toString(2).padStart(5, "0");
  const bytes: number[] = [];
  for (let i = 0; i + 8 <= bits.length; i += 8) bytes.push(parseInt(bits.slice(i, i + 8), 2));
  return Buffer.from(bytes);
}

/** RFC 6238 code for the server's (frozen) clock plus `ahead` seconds. */
function totp(secret: string, ahead = 0): string {
  const step = Math.floor((NOW + ahead * 1000) / 30_000);
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(step));
  const mac = createHmac("sha1", base32(secret)).update(counter).digest();
  const offset = mac[mac.length - 1] & 0x0f;
  const value = (mac.readUInt32BE(offset) & 0x7fffffff) % 1_000_000;
  return String(value).padStart(6, "0");
}

test("the first visit asks for the setup code and creates the owner", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Create the owner account" })).toBeVisible();
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
  expect(results.violations.filter((v) => v.impact === "serious" || v.impact === "critical").map((v) => v.id)).toEqual([]);

  await page.getByLabel("E-mail").fill("owner@example.com");
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByLabel("Setup code").fill("wrong-code");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("alert")).toContainText(/setup code/i);

  await page.getByLabel("Setup code").fill("e2e-setup-code");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByTestId("env-badge")).toBeVisible();
  await expect(page.getByTestId("user-chip")).toHaveText("owner");
  await expect(page.getByRole("contentinfo")).toContainText(/not investment advice/i);
});

test("two-factor sign-in, the compliance steps and signing out and in again", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("E-mail").fill("owner@example.com");
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("env-badge")).toBeVisible();

  await page.goto("/account");
  await page.getByRole("button", { name: "Set up an authenticator app" }).click();
  const secret = (await page.getByTestId("mfa-secret").textContent()) ?? "";
  expect(secret.length).toBeGreaterThan(10);
  await page.getByLabel("Code from the app").fill(totp(secret));
  await page.getByRole("button", { name: "Turn on" }).click();
  await expect(page.getByText("two-factor on")).toBeVisible();

  // nothing may go live until the documents are accepted and a country is declared
  await expect(page.getByTestId("live-bybit")).toContainText("not cleared");
  for (const name of ["terms", "risk disclosure", "privacy"]) {
    await page.getByRole("listitem").filter({ hasText: name }).getByRole("button").click();
    await expect(page.locator("pre.legal-text")).toContainText(/DRAFT FOR COUNSEL/);
    await page.getByRole("button", { name: "I have read and accept this version" }).click();
    await expect(page.getByRole("dialog")).toHaveCount(0); // the modal closes before the page can be used again
  }
  await page.getByLabel("Country you trade from (two letters)").fill("GB");
  await page.getByRole("button", { name: "Save country" }).click();
  await expect(page.getByTestId("live-bybit")).toContainText("cleared");
  await expect(page.getByTestId("live-bybit")).not.toContainText("not cleared");

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to Hnyzon" })).toBeVisible();

  // with two-factor on, the password alone is not enough
  await page.getByLabel("E-mail").fill("owner@example.com");
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  await page.getByLabel(/Authenticator code/).fill(totp(secret, 31 * 2)); // each sign-in attempt moves the frozen clock one step
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByTestId("env-badge")).toBeVisible();
});

test("requests without a session get nothing, whatever the page does", async ({ request }) => {
  const status = await request.get("/api/v1/auth/status");
  expect(status.ok()).toBeTruthy();
  expect(((await status.json()) as { authenticated: boolean }).authenticated).toBe(false);
  expect((await request.get("/api/v1/overview")).status()).toBe(401);
  expect((await request.get("/api/v1/events")).status()).toBe(401);
  const forged = await request.post("/api/v1/kill-switch/engage", { data: { reason: "x" }, headers: { origin: "https://evil.example" } });
  expect(forged.status()).toBe(401);
});
