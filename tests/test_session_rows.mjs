// What a session's row and its Scratch pages link say, on the demo server. Needs the
// Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a row says its state once, and a window number only between twins; the pages link counts only what it hides", { skip: !browser && "no Playwright", timeout: 180000 }, async () => {
  const demo = await browser.startDemo();
  try {
    let pages = 3;
    const page = await demo.open(browser.PHONE, "light", "", undefined, async (p) => {
      await p.route("**/api/state*", async (route) => {
        if (/[?&]v=/.test(route.request().url())) return; // the long poll: this one state is the test's
        const response = await route.fetch({ timeout: 60000 }), data = await response.json(), now = await p.evaluate(() => Date.now() / 1000);
        const idle = data.panes.filter((pane) => pane.activity === "idle" && !pane.stale && !pane.agents), busy = data.panes.find((pane) => pane.activity === "running");
        const row = (pane, title, more) => Object.assign(pane, { title, tool: "codex", session: "work" }, more);
        row(busy, "busy"); row(idle[0], "just stopped", { state_since: now - 20 }); row(idle[1], "stopped", { state_since: now - 1500 });
        row(idle[2], "twin", { window_index: "3" }); row(idle[3], "twin", { window_index: "7" });
        const href = `${demo.base}/scratch/page-3/`; // the fourth page, shown by the question instead
        Object.assign(data.panes.find((pane) => pane.pane_id === "%11"), { activity: "waiting", waiting_on: "user", links: [{ href, text: "Page 3" }], question: { prompt: "Does the page look right?", link: href } });
        await route.fulfill({ response, json: data });
      });
      await p.route("**/api/panes/*/scratch", (route) => route.fulfill({ json: Array.from({ length: pages }, (_, i) => ({ href: `page-${i}/`, title: `Page ${i}`, at: 1 })) }));
    });
    const row = (title) => page.locator(".pane-row", { has: page.getByText(title, { exact: true }) });
    const says = (title, part) => row(title).locator(part).allTextContents();
    await row("busy").waitFor();
    assert.deepEqual([await says("busy", ".row-age"), await says("busy", ".badge"), await row("busy").locator(".pane-icon img").first().getAttribute("alt")], [[""], ["Running"], "codex"]);
    assert.deepEqual([await says("just stopped", ".row-age"), await says("just stopped", ".badge")], [["Idle"], [""]]);
    assert.deepEqual([await says("stopped", ".row-age"), await says("stopped", ".badge"), await says("stopped", ".row-twin")], [["Idle 25m"], [""], [""]]);
    assert.deepEqual((await says("twin", ".row-twin")).sort(), ["Window 3", "Window 7"]);

    const link = async (id) => { await page.goto(`${demo.base}/m/#pane=${encodeURIComponent(id)}`); await page.locator("#page-links > *").nth(2).waitFor(); return page.textContent("#more-pages"); };
    assert.equal(await link("%9"), "Details");
    pages = 4;
    assert.equal(await link("%10"), "See all 4");
    assert.equal(await link("%11"), "Details");
    assert.match(await page.textContent("#ask-link"), /Page 3/);
  } finally { await demo.close(); }
});
