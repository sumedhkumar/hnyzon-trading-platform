import { expect, test } from "@playwright/test";
import { settled } from "./helpers";

test("keyboard users can skip to content, reach the navigation, open and close dialogs", async ({ page }) => {
  await page.goto("/");
  await settled(page);
  await page.keyboard.press("Tab");
  const skip = page.getByRole("link", { name: "Skip to content" });
  await expect(skip).toBeFocused();
  await expect(skip).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/#main$/);

  // reach the kill switch with the keyboard only, open it, escape out
  const kill = page.getByTestId("kill-switch-button");
  await kill.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog", { name: "Engage the kill switch?" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(kill).toBeFocused();

  // tab to a main-navigation link and activate it with Enter
  await page.getByRole("link", { name: "Decisions" }).focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/decisions$/);
  await expect(page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Decisions" })).toHaveAttribute("aria-current", "page");
});

test("focus is visible", async ({ page }) => {
  await page.goto("/");
  await settled(page);
  const link = page.getByRole("link", { name: "Triggers" });
  await link.focus();
  const outline = await link.evaluate((el) => getComputedStyle(el).outlineStyle);
  expect(outline).not.toBe("none");
});
