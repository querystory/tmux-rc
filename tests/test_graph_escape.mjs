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
    const card = () => page.locator(".fg-stage .fg-pop").isVisible(), chat = () => page.locator("#voice-dialog[open]").isVisible();
    await demo.chat("Which panes need me?")(page); // a chat under way docks beside the work, non-modal
    await page.waitForSelector("#voice-dialog[open]:not(.beside)");
    // With Chat docked, Escape from a shortcut outside the picture closes only the card.
    await page.click(".fg-call button");
    assert.ok(await card(), "Jump to opens the session's card");
    await page.focus(".fg-call button");
    await page.keyboard.press("Escape");
    assert.ok(!await card(), "Escape on the graph closes its card while Chat is docked");
    assert.ok(await chat(), "and leaves Chat open");
    assert.ok(await page.locator(".fg-view").isVisible(), "and stays in the view");
    // Pressed inside Chat, Escape is Chat's alone.
    await page.click(".fg-call button");
    await page.focus("#chat-input");
    await page.keyboard.press("Escape");
    assert.ok(await card(), "Escape in docked Chat leaves the graph's card open");
    assert.ok(!await chat(), "and closes Chat");
  } finally {
    await api.close();
  }
});
