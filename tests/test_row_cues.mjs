// What a phone's session row says beside its name and summary, on the demo server. Needs the
// Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a row says its state, session and account once, each where there are several", { skip: !browser && "no Playwright", timeout: 240000 }, async () => {
  for (const several of [true, false]) {
    const demo = await browser.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: several ? "2" : "1" });
    try {
      let accounts;
      const page = await demo.open(browser.PHONE, "light", "", undefined, async (p) => {
        accounts = p.waitForResponse("**/api/accounts").then((r) => r.finished());
        await p.route("**/api/state*", async (route) => {
          if (/[?&]v=/.test(route.request().url())) return; // the long poll: this one state is the test's
          const response = await route.fetch({ timeout: 60000 }), data = await response.json(), now = await p.evaluate(() => Date.now() / 1000);
          const idle = data.panes.filter((pane) => pane.activity === "idle" && !pane.stale && !pane.agents);
          Object.assign(idle[0], { title: "delegating", state_since: now - 120, agents: 2 });
          Object.assign(idle[1], { title: "finished", state_since: now - 120 });
          Object.assign(idle[2], { title: "older", state_since: now - 7200 });
          Object.assign(idle[3], { title: "unread", activity: "unknown" });
          Object.assign(data.panes.find((pane) => pane.activity === "quota_blocked"), { title: "blocked", resets: "4:00pm (America/Chicago)" });
          if (!several) for (const pane of data.panes) pane.session = "solo";
          await route.fulfill({ response, json: data });
        });
      });
      const row = (title) => page.locator(".pane-row", { has: page.getByText(title, { exact: true }) });
      const says = (title, part) => row(title).locator(part).textContent();
      const mark = (title) => row(title).evaluate((el) => [getComputedStyle(el, "::before").backgroundColor !== "rgba(0, 0, 0, 0)", !!el.querySelector(".pane-icon .working")]);
      const claude = row("api contract diff"), dot = claude.locator('.acct-dot[role="img"]');
      await accounts;
      if (several) await dot.waitFor();
      else await page.waitForTimeout(1000); // nothing to wait for: time to draw a dot that should not be there

      // [gutter dot, working ring], the time and the words: a pane whose subagents run is working, not finished.
      const state = async (title) => [await mark(title), await says(title, ".row-age"), await says(title, ".badge")];
      assert.deepEqual(await state("delegating"), [[false, true], "", "Working"]);
      assert.deepEqual(await state("finished"), [[true, false], "Idle 2m", "Just finished"]);
      assert.deepEqual(await state("older"), [[false, false], "Idle 2h", ""]);
      for (const [title, words] of [["delegating", "Working"], ["finished", "Just finished"]]) { // the words are a screen reader's
        assert.equal((await row(title).locator(".badge").boundingBox()).width, 1);
        await page.getByRole("link", { name: new RegExp(`${title}.*${words}`) }).waitFor();
      }
      assert.deepEqual(await state("unread"), [[false, false], "", "Unknown"]);

      assert.equal(await says("api contract diff", ".row-where"), several ? "shop-api" : "");
      assert.equal(await dot.count(), several ? 1 : 0);
      assert.equal(await row("migration planner").locator(".acct-dot").count(), 0); // Codex, which has one account either way
      if (!several) continue;

      // The filter menu explains the dot: the same one, beside the account's name.
      const look = (el) => { const { backgroundColor, width, height, borderRadius } = getComputedStyle(el); return [backgroundColor, width, height, borderRadius]; };
      const [name] = (await dot.getAttribute("aria-label")).split(" account");
      const drawn = await dot.evaluate(look);
      await page.click("#side-filter-picker summary");
      assert.deepEqual(await page.locator("#acct-filter .acct-opt", { hasText: name }).locator(".acct-dot").evaluate(look), drawn);
      const [codex] = await page.locator("#acct-filter .acct-opt", { hasText: "Codex" }).locator(".acct-dot").evaluate(look);
      assert.equal(codex, "rgba(0, 0, 0, 0)"); // its rows have no dot to explain
      // Clear filters heads the sheet, inside it and in view as it opens, and only with a filter on.
      const clear = page.locator("#side-filter-picker .menu-clear"), summary = page.locator("#side-filter-picker summary");
      const reopen = async () => { await page.keyboard.press("Escape"); await summary.click(); };
      assert.equal(await clear.isVisible(), false);
      await page.click('#side-filter-picker [data-v="blocked"]');
      await reopen();
      assert.equal(await page.locator("#side-filter-picker .acct-opt").first().textContent(), "Clear filters");
      assert.ok(await clear.evaluate((el) => { const r = el.getBoundingClientRect(), m = el.parentElement.getBoundingClientRect(); return r.height > 0 && r.top >= m.top && r.bottom <= innerHeight; }));
      await clear.dispatchEvent("click");
      assert.equal(await summary.getAttribute("data-n"), "");
      await reopen();
      assert.equal(await clear.isVisible(), false);
      await page.keyboard.press("Escape");

      // Needs you: the question's full width, and Reply beside Snooze.
      const ask = page.locator(".pane-card", { has: page.locator(".needs-you") }).first();
      assert.equal(await ask.locator(".row-title .row-where").count(), 1);
      const [reply, snooze] = await Promise.all(["Reply", "Snooze"].map((label) => ask.getByRole("button", { name: label }).boundingBox()));
      assert.equal(reply.y, snooze.y);

      // Two Claude accounts of one colour, the palette being six: the row names its own, cut to leave the title room.
      const long = `${name} engineering, production support`;
      await page.route("**/api/accounts", async (route) => {
        const response = await route.fetch(), data = await response.json();
        for (const p of data.profiles) { p.color = 0; if (p.name === name) p.name = long; }
        await route.fulfill({ response, json: data });
      });
      await page.reload();
      const chip = claude.locator(".acct-badge", { hasText: long });
      await chip.waitFor();

      await page.setViewportSize({ width: 320, height: 700 }); // a long reset time leaves the name room, and is all there
      await row("blocked").locator(".badge").waitFor(); // visible
      // However much stands beside them, a name and a summary keep a third of their line.
      const kept = await page.evaluate(() => [...document.querySelectorAll(".pane-row:has(.acct-badge)")].map((el) => {
        el.querySelector(".row-where").firstChild.textContent = "a-long-session-name";
        el.querySelector(".row-twin").textContent = "Window 12";
        const line = el.querySelector(".row-title").clientWidth, name = el.querySelector("strong"), status = el.querySelector(".row-status");
        return Math.min(name.clientWidth, status.clientWidth) / line;
      }));
      assert.ok(kept.length && Math.min(...kept) > 0.33, `${kept}`);
      const [title, resets] = await Promise.all(["strong", ".badge"].map((part) => row("blocked").locator(part).evaluate((el) => [el.clientWidth, el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight, el.textContent])));
      assert.ok(title[0] > 60);
      assert.deepEqual(resets.slice(1), [true, "Quota blocked · resets 4:00pm (America/Chicago)"]);
    } finally { await demo.close(); }
  }
});
