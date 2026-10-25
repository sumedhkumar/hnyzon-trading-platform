import { expect, test } from "@playwright/test";
import { PAGES, settled } from "./helpers";

test.describe("every page", () => {
  for (const { path, name } of PAGES) {
    test(`${name}: environment badge, kill switch and navigation are always there (FR-M10-03/07)`, async ({ page }) => {
      await page.goto(path);
      await settled(page);
      await expect(page.getByTestId("env-badge")).toHaveText("PAPER");
      await expect(page.getByTestId("kill-switch-button")).toBeVisible();
      await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    });
  }

  test("an unknown route says so instead of showing a blank page", async ({ page }) => {
    await page.goto("/no-such-page");
    await expect(page.getByText("That page does not exist.")).toBeVisible();
    await expect(page.getByTestId("env-badge")).toBeVisible();
  });
});

test("the overview answers: is it safe, what did it decide, why", async ({ page }) => {
  await page.goto("/");
  await settled(page);
  await expect(page.getByRole("heading", { name: /1\. Is the system safe/ })).toBeVisible();
  await expect(page.getByRole("heading", { name: /2\. What did it decide/ })).toBeVisible();
  await expect(page.getByRole("heading", { name: /3\. Why/ })).toBeVisible();
  const banner = page.getByTestId("safety-banner");
  await expect(banner).toBeVisible();
  await expect(banner).toContainText(/safe|attention|blocked/i);
  await expect(page.getByTestId("check-kill_switch")).toContainText("Not engaged");
  await expect(page.getByTestId("check-brokers")).toBeVisible();
});
