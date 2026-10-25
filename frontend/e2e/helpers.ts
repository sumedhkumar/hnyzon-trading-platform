import { expect, type APIRequestContext, type Page } from "@playwright/test";

export const PAGES: { path: string; name: string }[] = [
  { path: "/", name: "overview" },
  { path: "/triggers", name: "triggers" },
  { path: "/decisions", name: "decisions" },
  { path: "/desk", name: "ai-desk" },
  { path: "/positions", name: "positions" },
  { path: "/markets", name: "markets" },
  { path: "/strategies", name: "strategies" },
  { path: "/skills", name: "skills" },
  { path: "/analytics", name: "analytics" },
  { path: "/review", name: "weekly-review" },
  { path: "/backtests", name: "backtests" },
  { path: "/settings", name: "settings" },
  { path: "/account", name: "account" },
  { path: "/admin", name: "admin" },
];

/** Wait for the page to finish its first load (no spinner text left) so assertions and screenshots see real content. */
export async function settled(page: Page) {
  await expect(page.getByTestId("env-badge")).toBeVisible();
  await expect(page.locator("main").getByText(/^Loading/)).toHaveCount(0, { timeout: 15_000 });
}

/** Create a pending decision through the API and return its id (the same path a TradingView alert takes). */
export async function newDecision(request: APIRequestContext): Promise<string> {
  const strategies = (await (await request.get("/api/v1/strategies")).json()) as { items: { id: string }[] };
  const before = ((await (await request.get("/api/v1/decisions")).json()) as { items: { id: string }[] }).items.map((d) => d.id);
  const res = await request.post("/api/v1/triggers", { data: { strategy: strategies.items[0].id, instrument: "XAUUSD", timeframe: "M15", direction: "buy" } });
  expect(res.ok()).toBeTruthy();
  let id = "";
  await expect
    .poll(
      async () => {
        const items = ((await (await request.get("/api/v1/decisions")).json()) as { items: { id: string }[] }).items;
        id = items.find((d) => !before.includes(d.id))?.id ?? "";
        return id;
      },
      { timeout: 20_000 },
    )
    .not.toBe("");
  return id;
}
