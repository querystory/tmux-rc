// Escape in the Fleet graph's view: it closes the open session card first and stays in the
// view, and pressed in docked Chat it is Chat's alone, leaving the card open. Needs the
// Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Escape closes the graph's card before anything else, and is docked Chat's when pressed there", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.WIDE, "light", "#view=graph", undefined, (p) => p.addInitScript(() => localStorage.setItem("tmuxrc-graph-mode", "History")));
    await page.waitForSelector(".fg-call button:not([hidden])");
    const card = () => page.locator(".fg-stage .fg-pop").isVisible();
    await page.click(".fg-call button");
    assert.ok(await card(), "Jump to opens the session's card");
    await demo.start(page, "chat");
    await page.waitForSelector("#voice-dialog[open]");
    await page.focus("#voice-dialog textarea, #voice-dialog input, #voice-dialog [tabindex]");
    await page.keyboard.press("Escape");
    assert.ok(await card(), "Escape in docked Chat leaves the graph's card open");
    await page.locator(".fg-stage").focus();
    await page.keyboard.press("Escape");
    assert.ok(!await card(), "Escape on the graph closes its card");
    assert.ok(await page.locator(".fg-view").isVisible(), "and stays in the view");
  } finally {
    await api.close();
  }
});
