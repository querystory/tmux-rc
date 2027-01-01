// Radial History's Most expensive shortcut opens the pricier session's card with its price.
// Needs the Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

const session = (title, cost, i) => ({ id: `s${i}`, title, area: "widgets", repo: "widgets", size: 5e5 * (i + 1), steered: true, runs: 1, messages: 3,
  last: Date.now() / 1000 - 3600, tool: "claude", account: "claude", account_dir: "~/.claude", branch: "", parent: -1, ...cost == null ? {} : { cost } });
const answer = { areas: [["widgets", "#4e79a7"]], links: [], sessions: [session("Cheap fix", 7, 0), session("Dear refactor", 30, 1), session("No price", null, 2)] };

test("radial History's Most expensive opens the pricier session's card, with its price", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.WIDE, "light", "#view=graph", undefined, async (p) => {
      await p.addInitScript(() => { localStorage.setItem("tmuxrc-graph-mode", "History"); localStorage.setItem("tmuxrc-graph-style-history", "Radial"); });
      await p.route("**/api/history-graph*", (r) => r.fulfill({ contentType: "application/json", body: JSON.stringify(answer) }));
    });
    const shortcut = page.locator(".fg-call button", { hasText: "Most expensive" });
    await shortcut.waitFor();
    assert.match(await shortcut.textContent(), /Dear refactor.*\$30\.00/);
    await shortcut.click();
    const card = page.locator(".fg-box > .fg-pop");
    await card.waitFor();
    assert.match(await card.textContent(), /Dear refactor/);
    assert.match(await card.textContent(), /\$30\.00/);
  } finally {
    await api.close();
  }
});
