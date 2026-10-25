import { expect, test } from "@playwright/test";
import { PAGES, settled } from "./helpers";

test.use({ viewport: { width: 375, height: 800 } });

test.describe("375 px wide (FR-M10-06)", () => {
  for (const { path, name } of PAGES) {
    test(`${name}: no horizontal page scroll, safety controls still visible`, async ({ page }) => {
      await page.goto(path);
      await settled(page);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(overflow).toBeLessThanOrEqual(1);
      await expect(page.getByTestId("env-badge")).toBeVisible();
      await expect(page.getByTestId("kill-switch-button")).toBeVisible();
    });
  }
});
