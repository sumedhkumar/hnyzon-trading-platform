import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { PAGES, newDecision, settled } from "./helpers";

async function audit(page: Page, label: string) {
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${label}: ${v.id} (${v.impact}) ${v.nodes.slice(0, 2).map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
}

test.describe("axe: no serious or critical violations (WCAG 2.1 AA)", () => {
  for (const { path, name } of PAGES) {
    test(`${name} (light)`, async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem("hnyzon.theme", "light"));
      await page.goto(path);
      await settled(page);
      await audit(page, `${name}/light`);
    });
    test(`${name} (dark)`, async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem("hnyzon.theme", "dark"));
      await page.goto(path);
      await settled(page);
      await audit(page, `${name}/dark`);
    });
  }

  test("a decision with its reason chain, and its open dialogs", async ({ page, request }) => {
    const id = await newDecision(request);
    await page.goto(`/decisions/${id}`);
    await expect(page.getByRole("heading", { name: /XAUUSD M15 buy/ })).toBeVisible();
    await audit(page, "decision");
    await page.getByRole("button", { name: "Replay this decision" }).click();
    await expect(page.getByRole("dialog", { name: "Decision replay" })).toBeVisible();
    await page.waitForTimeout(600); // let the stage animation finish: axe would measure contrast mid-fade
    await audit(page, "replay-drawer");
    await page.keyboard.press("Escape");
    await page.getByTestId("kill-switch-button").click();
    await expect(page.getByRole("dialog", { name: "Engage the kill switch?" })).toBeVisible();
    await audit(page, "kill-switch-dialog");
  });
});
