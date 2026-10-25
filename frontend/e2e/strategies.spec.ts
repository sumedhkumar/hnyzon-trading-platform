import { expect, test } from "@playwright/test";
import { settled } from "./helpers";

test("going live is blocked with reasons, and auto mode needs a checklist and a typed word (FR-M10-04)", async ({ page }) => {
  await page.goto("/strategies");
  await settled(page);
  await page.getByRole("link", { name: "gold-intraday" }).click();
  await expect(page.getByRole("heading", { name: "gold-intraday" })).toBeVisible();

  // promotion
  const goLive = page.getByRole("button", { name: "Go live…" });
  await expect(goLive).toBeDisabled();
  await expect(page.getByText("Disabled until every criterion above is met.")).toBeVisible();
  await expect(page.getByRole("region", { name: "State" })).toContainText("closed paper trades");

  // auto mode
  await expect(page.getByTestId("auto-indicator")).toHaveCount(0);
  await page.getByRole("button", { name: "Enable auto mode…" }).click();
  const dialog = page.getByRole("dialog", { name: "Enable auto mode?" });
  const enable = dialog.getByRole("button", { name: "Enable auto mode" });
  await expect(enable).toBeDisabled();
  await dialog.getByLabel("Type AUTO to confirm").fill("AUTO");
  await dialog.getByLabel(/I reviewed the risk limits/).check();
  await enable.click();
  await expect(page.getByTestId("auto-indicator")).toBeVisible(); // always visible, on every page
  await page.goto("/positions");
  await expect(page.getByTestId("auto-indicator")).toContainText("gold-intraday");

  // and back
  await page.goto("/strategies");
  await page.getByRole("link", { name: "gold-intraday" }).click();
  await page.getByRole("button", { name: "Turn auto mode off" }).click();
  await expect(page.getByTestId("auto-indicator")).toHaveCount(0);
});
