import { test } from "@playwright/test";
import { mkdirSync } from "node:fs";
import { PAGES, newDecision, settled } from "./helpers";

// Screenshots of every page for review (DoD). Written to ../docs/screens; run with E2E_SCREENS=1 to refresh them.
test.skip(!process.env.E2E_SCREENS, "set E2E_SCREENS=1 to regenerate docs/screens");

test("capture", async ({ page, request }) => {
  test.setTimeout(180_000);
  mkdirSync("../docs/screens", { recursive: true });
  const id = await newDecision(request);
  await page.setViewportSize({ width: 1280, height: 900 });
  for (const p of PAGES) {
    await page.goto(p.path);
    await settled(page);
    if (p.name === "markets") await page.waitForTimeout(800);
    await page.screenshot({ path: `../docs/screens/${p.name}.png`, fullPage: true });
  }
  await page.goto(`/decisions/${id}`);
  await settled(page);
  await page.screenshot({ path: "../docs/screens/decision-detail.png", fullPage: true });
  await page.getByRole("button", { name: "Replay this decision" }).click();
  await page.waitForTimeout(600);
  await page.screenshot({ path: "../docs/screens/decision-replay.png" });
  await page.keyboard.press("Escape");
  // the house look is dark (every shot above); the light palette is captured once for the docs
  await page.evaluate(() => localStorage.setItem("hnyzon.theme", "light"));
  await page.goto("/");
  await settled(page);
  await page.screenshot({ path: "../docs/screens/overview-light.png", fullPage: true });
  await page.evaluate(() => localStorage.removeItem("hnyzon.theme"));
  await page.setViewportSize({ width: 375, height: 800 });
  await page.goto("/");
  await settled(page);
  await page.screenshot({ path: "../docs/screens/overview-mobile.png", fullPage: true });
});
