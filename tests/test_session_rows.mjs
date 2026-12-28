// What a session's row and its Scratch pages link say, on the demo server. Needs the
// Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a row says its state once, and a window number only between twins; the pages link counts only what it hides", { skip: !browser && "no Playwright", timeout: 180000 }, async () => {
  const demo = await browser.startDemo();
  try {
    let pages = 3, held; // held: a promise the pages wait on
    const page = await demo.open(browser.PHONE, "light", "", undefined, async (p) => {
      await p.route("**/api/state*", async (route) => {
        if (/[?&]v=/.test(route.request().url())) return; // the long poll: this one state is the test's
        const response = await route.fetch({ timeout: 60000 }), data = await response.json(), now = await p.evaluate(() => Date.now() / 1000);
        const idle = data.panes.filter((pane) => pane.activity === "idle" && !pane.stale && !pane.agents), busy = data.panes.find((pane) => pane.activity === "running");
        const row = (pane, title, more) => Object.assign(pane, { title, tool: "codex", session: "work" }, more);
        row(busy, "busy"); row(idle[0], "just stopped", { state_since: now - 20 }); row(idle[1], "stopped", { state_since: now - 1500 });
        row(idle[2], "twin", { window_index: "3" }); row(idle[3], "twin", { window_index: "7" });
        const href = `${demo.base}/scratch/./page-3`; // the fourth page, shown by the question instead, however its address is written
        Object.assign(data.panes.find((pane) => pane.pane_id === "%11"), { activity: "waiting", waiting_on: "user", links: [{ href, text: "Page 3" }], question: { prompt: "Does the page look right?", link: href } });
        await route.fulfill({ response, json: data });
      });
      await p.route("**/api/panes/*/scratch", async (route) => (await held, route.fulfill({ json: Array.from({ length: pages }, (_, i) => ({ href: `page-${i}/`, title: `Page ${i}`, at: 1, thumb: `page-${i}/thumb.png` })) })));
    });
    const row = (title) => page.locator(".pane-row", { has: page.getByText(title, { exact: true }) });
    const says = (title, part) => row(title).locator(part).allTextContents();
    await row("busy").waitFor();
    assert.deepEqual([await says("busy", ".row-age"), await says("busy", ".badge"), await row("busy").locator(".pane-icon img").first().getAttribute("alt")], [[""], ["Running"], "codex"]);
    assert.deepEqual([await says("just stopped", ".row-age"), await says("just stopped", ".badge")], [["Idle"], ["Just finished"]]);
    assert.deepEqual([await says("stopped", ".row-age"), await says("stopped", ".badge"), await says("stopped", ".row-twin")], [["Idle 25m"], [""], [""]]);
    assert.deepEqual((await says("twin", ".row-twin")).sort(), ["Window 3", "Window 7"]);

    const link = (id, says) => page.goto(`${demo.base}/m/#pane=${encodeURIComponent(id)}`)
      .then(() => page.locator("#more-pages", { hasText: new RegExp(`^${says}$`) }).waitFor()); // waited for: the last pane's shows until this one's is in
    await link("%9", "Details");
    pages = 4;
    await link("%10", "See all 4");
    let release; held = new Promise((done) => { release = done; });
    await page.goto(`${demo.base}/m/#pane=%2511`);
    await page.locator("#ask-link a").evaluate((a) => { window.plain = a; }); // the bare link, before its page is in
    release();
    await page.locator("#more-pages", { hasText: /^Details$/ }).waitFor();
    assert.ok(await page.locator("#ask-link a").evaluate((a) => a === window.plain)); // the same row: a tap on it is never cut off
    assert.match(await page.textContent("#ask-link"), /Page 3/);
    assert.match(await page.textContent("#ask-link small"), / ago$/); // the page's own row, not a bare link
    assert.match(await page.getAttribute("#ask-link img", "src"), /page-3\/thumb\.png$/); // with its thumbnail
  } finally { await demo.close(); }
});

test("a row names its account and tmux session only when there are several, whatever the search", { skip: !browser && "no Playwright", timeout: 240000 }, async () => {
  for (const several of [false, true]) { // one account a provider, and one session; then two Claude accounts, and the fleet's sessions
    const demo = await browser.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: several ? "2" : "1" });
    try {
      const page = await demo.open(browser.PHONE, "light", "", undefined, (p) => several ? null : p.route("**/api/state*", async (route) => {
        if (/[?&]v=/.test(route.request().url())) return;
        const response = await route.fetch({ timeout: 60000 }), data = await response.json();
        for (const pane of data.panes) pane.session = "solo";
        await route.fulfill({ response, json: data });
      }));
      const row = (title) => page.locator(".pane-row", { has: page.getByText(title, { exact: true }) });
      const tags = (title) => Promise.all([".row-where > :first-child", ".acct-dot"].map((tag) => row(title).locator(tag).isVisible()));
      await page.click("#menu-open"); await page.click('#drawer-nav [data-via="settings-open"]');
      await page.locator("#settings-accounts > *").first().waitFor(); // the accounts are in, and the rows painted with them
      await page.keyboard.press("Escape");
      assert.deepEqual(await tags("api contract diff"), [several, several]);
      assert.deepEqual(await tags("migration planner"), [several, false]); // Codex, which has one account either way
      await page.fill("#search", "api contract diff");
      await row("migration planner").waitFor({ state: "detached" });
      assert.equal(await row("api contract diff").isVisible(), true);
      assert.deepEqual(await tags("api contract diff"), [several, several]);
    } finally { await demo.close(); }
  }
});

test("answers drop their numbers only where that keeps them on one row, and get them back with the room", { skip: !browser && "no Playwright", timeout: 60000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const page = await demo.open(browser.PHONE, "light", "#pane=%2548");
    await page.locator("#options .ny-n").nth(1).waitFor();
    await page.evaluate(() => addEventListener("error", (e) => (window.errors ??= []).push(e.message))); // a refit inside the observer is a resize loop
    const at = (width) => page.evaluate(async (width) => {
      const box = document.querySelector("#options"), frame = () => new Promise(requestAnimationFrame);
      box.style.width = width;
      for (let i = 0; i < 4; i++) await frame(); // the resize is seen, then refitted a frame later
      const [a, b] = box.children;
      return { width: box.getBoundingClientRect().width, numbers: a.querySelector(".ny-n").checkVisibility(), oneRow: a.offsetTop === b.offsetTop };
    }, width);
    const { width, ...fits } = await at("max-content"); // just wide enough for both, numbers and all
    assert.deepEqual(fits, { numbers: true, oneRow: true });
    for (const [px, numbers, oneRow] of [[width - 10, false, true], [150, true, false], [width - 10, false, true], [width + 10, true, true]]) {
      const { width: _, ...is } = await at(`${px}px`);
      assert.deepEqual(is, { numbers, oneRow }, `${px}px of ${width}`);
    }
    assert.deepEqual(await page.evaluate(() => window.errors ?? []), []);
  } finally { await demo.close(); }
});
