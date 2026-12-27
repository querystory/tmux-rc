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

test("Escape closes the Top menu first: from a tick, focus returns to its button; from the map, the session stays open", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.WIDE, "light", "#view=graph", undefined, (p) => p.addInitScript(() => localStorage.setItem("tmuxrc-graph-mode", "History")));
    await page.waitForSelector(".fg-call button:not([hidden])");
    const menuOpen = () => page.locator(".fg-modes .fg-top[open]").count();
    await page.click(".fg-modes .fg-top > summary");
    await page.focus(".fg-modes .fg-top input[value=tool]");
    await page.keyboard.press("Escape");
    assert.equal(await menuOpen(), 0, "Escape from a tick closes the menu");
    assert.ok(await page.evaluate(() => document.activeElement?.matches(".fg-modes .fg-top > summary")), "and focus is on its button");
    await page.click(".fg-call button");
    await page.click(".fg-modes .fg-top > summary");
    await page.locator(".fg-stage").focus();
    await page.keyboard.press("Escape");
    assert.equal(await menuOpen(), 0, "Escape from the map closes the menu first");
    assert.ok(await page.locator(".fg-stage .fg-pop").isVisible(), "leaving the session's card open");
  } finally {
    await api.close();
  }
});

test("picking Radial with only agents' sessions in range hides and closes the Top menu and the grouping", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  const agentOnly = { areas: [["widgets", "#4e79a7"]], links: [], sessions: [{ id: "a", title: "", area: "widgets", repo: "widgets", size: 5e5, steered: false, runs: 3, messages: 0,
    last: Date.now() / 1000 - 600, tool: "codex", account: "codex", account_dir: "~/.codex", branch: "review", parent: -1 }] };
  try {
    const page = await api.open(demo.WIDE, "light", "#view=graph", undefined, async (p) => {
      await p.addInitScript(() => localStorage.setItem("tmuxrc-graph-mode", "History"));
      await p.route("**/api/history-graph*", (r) => r.fulfill({ contentType: "application/json", body: JSON.stringify(agentOnly) }));
    });
    await page.waitForSelector(".fg-stage circle");
    await page.click(".fg-modes .fg-top > summary");
    await page.selectOption(".fg-modes .atlas-range", "style:Radial");
    await page.waitForTimeout(300);
    assert.equal(await page.locator(".fg-modes .fg-top[open]").count(), 0, "Top closes");
    assert.ok(!await page.locator(".fg-modes .fg-top").isVisible(), "and hides");
    assert.ok(!await page.locator(".fg-groups").isVisible(), "the sessions picture's grouping hides too");
    assert.match(await page.locator(".fg-stage").textContent(), /draw as Sessions/, "and the picture says why there is no radial");
  } finally {
    await api.close();
  }
});
