import { expect, test } from "@playwright/test";
import { newDecision } from "./helpers";

test("the kill switch needs a reason and a typed word, reports every position, blocks execution with a reason, and is released by typing", async ({ page, request }) => {
  // an open position for the sweep to close, and a second decision still waiting for confirmation
  const first = await newDecision(request);
  await request.post(`/api/v1/decisions/${first}/confirm`, { data: {} });
  const pending = await newDecision(request);

  await page.goto(`/decisions/${pending}`);
  await expect(page.getByRole("heading", { name: /XAUUSD/ })).toBeVisible();

  await page.getByTestId("kill-switch-button").click();
  const dialog = page.getByRole("dialog", { name: "Engage the kill switch?" });
  await expect(dialog).toBeVisible();
  const confirm = dialog.getByRole("button", { name: "Engage and close positions" });
  await expect(confirm).toBeDisabled();
  await dialog.getByLabel("Reason for engaging the kill switch").fill("browser drill");
  await expect(confirm).toBeDisabled(); // still needs the word
  await dialog.getByLabel("Type ENGAGE to confirm").fill("ENGAGE");
  await expect(confirm).toBeEnabled();
  await confirm.click();

  const result = page.getByTestId("kill-switch-result");
  await expect(result).toBeVisible();
  await expect(result).toContainText(/Closed \d+ position/);
  await page.keyboard.press("Escape");

  // the shell now says so, everywhere
  await expect(page.getByTestId("kill-switch-button")).toContainText("ENGAGED");
  await page.reload();
  await expect(page.getByRole("button", { name: "Execute this trade" })).toBeDisabled();
  await expect(page.getByText(/the kill switch is engaged/)).toBeVisible();
  await page.goto("/");
  await expect(page.getByTestId("safety-banner")).toContainText(/blocked/i);

  // release (typed)
  await page.getByTestId("kill-switch-button").click();
  const release = page.getByRole("dialog", { name: "Release the kill switch?" }).getByRole("button", { name: "Release" });
  await expect(release).toBeDisabled();
  await page.getByLabel("Type RELEASE to confirm").fill("RELEASE");
  await release.click();
  await expect(page.getByText("Kill switch released.")).toBeVisible();
  await expect(page.getByTestId("kill-switch-button")).toHaveText("Kill switch");
});
