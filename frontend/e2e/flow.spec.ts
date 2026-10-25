import { expect, test } from "@playwright/test";
import { newDecision, settled } from "./helpers";

test("run an analysis on the AI Desk, read why, confirm the order, then close it", async ({ page }) => {
  await page.goto("/desk");
  await settled(page);
  await page.getByRole("button", { name: "Run analysis" }).click();
  // live agent progress over server-sent events
  await expect(page.getByLabel(/^Run XAUUSD/)).toBeVisible();
  const open = page.getByRole("link", { name: "Open the decision" });
  await expect(open).toBeVisible({ timeout: 20_000 });
  await expect(page.getByText("finished")).toBeVisible({ timeout: 20_000 });
  await open.click();

  // FR-M10-01: reason chain, provenance, confidence + calibration status
  await expect(page.getByRole("heading", { name: /XAUUSD M15 buy/ })).toBeVisible();
  await expect(page.getByText("Waiting for your confirmation").first()).toBeVisible();
  await expect(page.getByRole("region", { name: "Confidence" })).toContainText("not calibrated");
  await expect(page.getByRole("region", { name: "Confidence" })).toContainText("78");
  await expect(page.getByText("measured").first()).toBeVisible();
  await expect(page.getByText("model reasoning").first()).toBeVisible();
  await expect(page.getByRole("region", { name: "Risk engine" })).toContainText(/approve|reduce/);
  await expect(page.getByRole("region", { name: "Reason chain" })).toContainText("judge");

  // FR-M10-02: execution is explicit
  const execute = page.getByRole("button", { name: "Execute this trade" });
  await expect(execute).toBeEnabled();
  await execute.click();
  await expect(page.getByText("Order sent.")).toBeVisible();
  await expect(page.getByText("Order placed").first()).toBeVisible();
  await expect(page.getByText(/Approved by user:owner/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Execute this trade" })).toHaveCount(0); // once acted on there is nothing left to click

  await page.goto("/positions");
  await settled(page);
  await expect(page.getByRole("table", { name: /Positions opened by this platform/ })).toContainText("XAUUSD");
  page.once("dialog", (d) => void d.accept());
  await page.getByRole("button", { name: "Close", exact: true }).first().click();
  await expect(page.getByText(/^Closed XAUUSD/)).toBeVisible();
});

test("rejecting a decision is final", async ({ page, request }) => {
  const id = await newDecision(request);
  await page.goto(`/decisions/${id}`);
  await expect(page.getByRole("button", { name: "Execute this trade" })).toBeEnabled();
  await page.getByRole("button", { name: "Reject" }).click();
  await expect(page.getByText("Decision rejected. Nothing was sent.")).toBeVisible();
  await expect(page.getByText(/Rejected by user:owner/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Execute this trade" })).toHaveCount(0);
});

test("the decision replay drawer steps through the stages and closes with Escape", async ({ page, request }) => {
  const id = await newDecision(request);
  await page.goto(`/decisions/${id}`);
  await page.getByRole("button", { name: "Replay this decision" }).click();
  const dialog = page.getByRole("dialog", { name: "Decision replay" });
  await expect(dialog).toBeVisible();
  const stages = dialog.getByRole("list", { name: "Stages" }).getByRole("button");
  await expect(stages).toHaveCount(8);
  await expect(dialog.getByRole("region", { name: "Trigger" })).toBeVisible();
  await dialog.getByRole("button", { name: "Next" }).click();
  await expect(dialog.getByRole("region", { name: "Verified data" })).toBeVisible();
  await stages.nth(5).click();
  await expect(dialog.getByRole("region", { name: "Risk engine (no AI)" })).toContainText("What it saw");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(page.getByRole("button", { name: "Replay this decision" })).toBeFocused();
});
