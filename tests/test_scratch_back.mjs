// A scratch page opens over the view it was tapped in, and leaving it, by its Back or the
// browser's, is one step back to that view where it was. In a real browser, since history,
// scroll and the page's own moves in its frame are the browser's. Needs the Makefile's
// Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const PANE = "#pane=%255", GALLERY = "#view=scratch", LINK = '#overview a[href$="/scratch/checkout-variants/"]';

for (const [engine, browse] of Object.entries(demo?.ENGINES || { chromium: null }))
test(`${engine}: leaving a scratch page returns to where it was opened`, { skip: !demo && "no Playwright" }, async (t) => {
  const api = await demo.startDemo(undefined, {}, browse).catch((e) => engine === "chromium" || process.env.PLAYWRIGHT_WEBKIT_WS || process.env.CI ? Promise.reject(e) : t.skip(`no ${engine}`));
  if (!api) return;
  const at = (page) => page.evaluate(() => ({ hash: location.hash, reading: document.getElementById("scratch-viewer").open, top: document.getElementById("overview").scrollTop }));
  const open = (hash, prepare) => api.open(demo.PHONE, "light", hash, undefined, async (page) => {
    await page.route("**/scratch/checkout-variants/**", (route) => route.fulfill({ contentType: "text/html", body: '<a href="next.html">Next</a>' }));
    await prepare?.(page);
  });
  const reading = (page, yes = true) => page.waitForFunction((want) => document.getElementById("scratch-viewer").open === want, yes);
  const frame = (page) => page.frameLocator("#scratch-viewer iframe").getByText("Next");
  const tap = async (page) => { // the pane's link, scrolled to
    await page.waitForSelector(LINK);
    await page.evaluate(() => { document.getElementById("overview").scrollTop = 100; });
    const before = await at(page);
    assert.ok(before.top > 0, "the overview scrolls");
    await page.tap(LINK); await frame(page).waitFor();
    return before;
  };
  const ways = { "its Back": (page) => page.tap("#close-viewer"), "the browser's Back": (page) => page.evaluate(() => history.back()),
    "its Back, once its page moved": async (page) => {
      await frame(page).click(); await page.waitForFunction(() => document.querySelector("#scratch-viewer iframe").loads === 2);
      await page.tap("#close-viewer");
    },
    "its Back, after a reload": async (page) => { await page.reload(); await reading(page); await page.tap("#close-viewer"); } };
  const noNav = (p) => p.addInitScript(() => { Object.defineProperty(globalThis, "navigation", { value: undefined }); }); // a browser without the Navigation API
  const openRestore = async (page) => { // by its button, as the list shows an offer
    await page.waitForSelector("#restore:not([hidden])", { state: "attached" });
    await page.evaluate(() => document.getElementById("restore").click()); await page.waitForFunction(() => location.hash === "#view=restore");
  };
  const pin = async (page) => { await page.waitForSelector("#pin-checkout-variants", { state: "attached" }); await page.evaluate(() => document.getElementById("pin-checkout-variants").click()); };
  const left = async (page, hash) => { await reading(page, false); await page.waitForFunction((h) => location.hash === h, hash); };
  try {
    for (const [way, leave] of Object.entries(ways)) await t.test(way, async () => {
      const page = await open(PANE), before = await tap(page);
      await leave(page); await left(page, before.hash);
      if (!way.includes("reload")) assert.deepEqual(await at(page), before);
      await page.evaluate(() => history.forward()); await reading(page);
      await page.context().close();
    });
    await t.test("its Back, without the Navigation API", async () => {
      const page = await open(PANE, (p) => noNav(p));
      const before = await tap(page);
      await page.tap("#close-viewer"); await left(page, before.hash);
      assert.deepEqual(await at(page), before);
      await page.context().close();
    });
    // /api/state through `edit`, once it is set; `refresh` has the app ask again.
    const edited = (edit) => (p) => p.route("**/api/state*", async (route) => {
      const response = await route.fetch().catch(() => null), state = await response?.json().catch(() => null);
      if (!state) return route.abort().catch(() => {});
      await route.fulfill({ response, json: edit(state) }).catch(() => {});
    });
    const refresh = (page) => page.evaluate(() => dispatchEvent(new Event("online")));
    await t.test("its pane closing under it leaves the page open, over the list", async () => {
      let panes = (all) => all;
      const page = await open(PANE, edited((state) => ({ ...state, panes: panes(state.panes) })));
      await tap(page);
      panes = (all) => all.filter((p) => p.pane_id !== "%5"); await refresh(page);
      await page.waitForFunction(() => !location.hash.includes("pane="));
      assert.equal((await at(page)).reading, true);
      await page.waitForSelector('#sessions a[href="#pane=%255"]', { state: "detached" });
      panes = (all) => all.map((p) => p.pane_id === "%5" ? { ...p, birth: 1 } : p); await refresh(page); // another pane, its id reused
      await page.waitForSelector('#sessions a[href="#pane=%255"]');
      await page.tap("#close-viewer"); await left(page, "");
      await page.context().close();
    });
    for (const way of ["its Back", "the browser's Back", "the browser's Back, without the Navigation API, offline"]) await t.test(`a Restore offer spent under it leaves the page open, over the dashboard: ${way}`, async () => {
      let spent = false, offline = false;
      const page = await open("#view=dashboard", async (p) => {
        if (way.includes("without")) await noNav(p);
        await edited((state) => spent ? { ...state, tmux_running: !state.tmux_running } : state)(p);
        await p.route("**/api/pins", (route) => route.fulfill({ json: [{ name: "checkout-variants", href: "checkout-variants/", title: "Checkout", icon: "" }] }));
        await p.route("**/api/restore", (route) => offline ? route.abort() : spent ? route.fulfill({ json: { candidate: null } }) : route.continue());
      });
      await openRestore(page);
      await pin(page); await frame(page).waitFor();
      spent = true; await refresh(page);
      await page.waitForFunction(() => location.hash.startsWith("#view=dashboard"));
      assert.equal((await at(page)).reading, true);
      offline = way.endsWith("offline"); // the offer known spent: left without asking again
      await (ways[way] || ways["the browser's Back"])(page);
      await left(page, "#view=dashboard");
      if (way !== "its Back") { await page.evaluate(() => history.forward()); await reading(page); } // past the spent offer's entry
      await page.context().close();
    });
    for (const nav of ["", ", without the Navigation API"]) await t.test(`a Restore offer spent after another view was opened from it turns into the dashboard, and Forward still reaches that view${nav}`, async () => {
      let spent = false;
      const page = await open(PANE, async (p) => {
        if (nav) await noNav(p);
        await edited((state) => spent ? { ...state, tmux_running: !state.tmux_running } : state)(p);
        await p.route("**/api/pins", (route) => route.fulfill({ json: [{ name: "checkout-variants", href: "checkout-variants/", title: "Checkout", icon: "" }] }));
        await p.route("**/api/restore", (route) => spent ? route.fulfill({ json: { candidate: null } }) : route.continue());
      });
      await openRestore(page);
      await pin(page); await frame(page).waitFor();
      await page.evaluate(() => history.back()); await left(page, "#view=restore");
      await page.evaluate(() => document.getElementById("prs-tab").click()); await page.waitForFunction(() => location.hash === "#view=prs"); // drops the page ahead
      await page.evaluate(() => history.back()); await page.waitForFunction(() => location.hash === "#view=restore");
      spent = true; await refresh(page);
      await page.waitForFunction(() => location.hash === "#view=dashboard");
      await page.evaluate(() => history.forward()); await page.waitForFunction(() => location.hash === "#view=prs");
      await page.context().close();
    });
    for (const way of ["its Back", "its Back, once its page moved, without the Navigation API"]) await t.test(`a page over a pane pauses its activity until it closes: ${way}`, async () => {
      let seq = 0, asked = 0;
      const page = await open(PANE, async (p) => {
        if (way.endsWith("API")) await noNav(p);
        await edited((state) => ({ ...state, panes: state.panes.map((q) => q.pane_id === "%5" ? { ...q, events_seq: seq, headline: `Step ${seq}` } : q) }))(p);
      });
      await tap(page);
      if (way.endsWith("API")) { await frame(page).click(); await page.waitForFunction(() => document.querySelector("#scratch-viewer iframe").loads === 2); }
      page.on("request", (r) => { if (r.url().includes("/events")) asked++; });
      seq = 1; await refresh(page); await page.waitForFunction(() => document.body.textContent.includes("Step 1")); // the new sequence, drawn under the page
      assert.equal(asked, 0);
      const resumed = page.waitForRequest((r) => r.url().includes("/events"));
      await page.tap("#close-viewer"); await resumed;
      await page.context().close();
    });
    for (const nav of ["", ", without the Navigation API"]) await t.test(`a Restore offer spent with nothing ahead goes Back to where Restore was opened${nav}`, async () => {
      let spent = false;
      const page = await open("#view=dashboard", async (p) => {
        if (nav) await noNav(p);
        await edited((state) => spent ? { ...state, tmux_running: !state.tmux_running } : state)(p);
        await p.route("**/api/restore", (route) => spent ? route.fulfill({ json: { candidate: null } }) : route.continue());
      });
      await openRestore(page);
      const length = await page.evaluate(() => history.length);
      spent = true; await refresh(page);
      await page.waitForFunction(() => location.hash === "#view=dashboard");
      assert.equal(await page.evaluate(() => history.length), length); // Back, not a second dashboard pushed or replaced in
      await page.evaluate(() => { history.replaceState({ ...history.state, first: true }, ""); globalThis.seen = []; addEventListener("popstate", () => seen.push(location.hash)); history.forward(); });
      await page.waitForFunction(() => seen.includes("#view=restore")); // the Restore entry is still ahead
      await page.waitForFunction(() => location.hash === "#view=dashboard"); // known spent, it leaves again
      assert.ok(!(await page.evaluate(() => history.state?.first))); // in place, not Back: reached by Forward, what is ahead of it can't be known
      await page.evaluate(() => history.back()); await page.waitForFunction(() => history.state?.first); // one Back to the first dashboard
      await page.context().close();
    });
    await t.test("Back to Restore before a reload has asked keeps an offer that still stands", async () => {
      let hold = null, release;
      const page = await open("#view=dashboard", async (p) => {
        await p.route("**/api/pins", (route) => route.fulfill({ json: [{ name: "checkout-variants", href: "checkout-variants/", title: "Checkout", icon: "" }] }));
        await p.route("**/api/restore", async (route) => { await hold; await route.continue().catch(() => {}); });
      });
      await openRestore(page);
      await pin(page); await frame(page).waitFor();
      hold = new Promise((r) => { release = r; }); await page.reload(); await reading(page);
      await page.evaluate(() => history.back()); await left(page, "#view=restore"); // its reply held
      await page.evaluate(() => new Promise(requestAnimationFrame)); assert.equal((await at(page)).hash, "#view=restore");
      release(); await page.waitForSelector("#restore:not([hidden])", { state: "attached" });
      assert.equal((await at(page)).hash, "#view=restore");
      await page.context().close();
    });
    await t.test("a page over a terminal pauses its stream until it closes", async () => {
      let live = 0, held = false, first;
      const page = await open(`${PANE}&view=terminal`, async (p) => {
        first = p.waitForRequest((r) => r.url().includes("/live?"));
        await p.route("**/api/pins", (route) => route.fulfill({ json: [{ name: "checkout-variants", href: "checkout-variants/", title: "Checkout", icon: "" }] }));
        await p.route(/\/live\?/, (route) => { live++; if (held) return route.continue(); held = true; }); // the first poll is held open
      });
      await first;
      const stopped = page.waitForEvent("requestfailed", (r) => r.url().includes("/live")); // the held poll, cancelled
      await pin(page); await frame(page).waitFor(); await stopped;
      await page.waitForTimeout(1500); // a stream restarted would ask again at once
      assert.equal(live, 1);
      const resumed = page.waitForRequest((r) => r.url().includes("/live"));
      await page.tap("#close-viewer"); await resumed;
      await page.context().close();
    });
    await t.test("a terminal under a page linked straight to streams again when the page closes", async () => {
      const page = await open(`${PANE}&view=terminal&open=/scratch/checkout-variants/`);
      await frame(page).waitFor();
      const resumed = page.waitForRequest((r) => r.url().includes("/live?"));
      await page.tap("#close-viewer"); await left(page, `${PANE}&view=terminal`); await resumed; // closed in place, not by history
      await page.context().close();
    });
    for (const nav of ["", ", without the Navigation API"]) await t.test(`a Restore offer spent while another site was open turns into the dashboard on the way Back${nav}`, async () => {
      let spent = false;
      const page = await open("#view=dashboard", async (p) => {
        if (nav) await noNav(p);
        await p.route("**/api/restore", (route) => spent ? route.fulfill({ json: { candidate: null } }) : route.continue());
      });
      await openRestore(page);
      await page.goto("about:blank"); spent = true;
      await page.goBack();
      await page.waitForFunction(() => location.hash === "#view=dashboard"); // reloaded or from the cache: in place
      await page.goForward(); assert.equal(page.url(), "about:blank"); // and Forward still reaches the other page
      await page.context().close();
    });
    await t.test("a link to a spent Restore with a page the viewer refuses shows the dashboard", async () => {
      const page = await open("#view=restore&open=/scratch/old%255Cname/", (p) => p.route("**/api/restore", (route) => route.fulfill({ json: { candidate: null } })));
      await page.waitForFunction(() => location.hash === "#view=dashboard"); // and the refused page is not carried along
      await page.context().close();
    });
    await t.test("a page back from the back/forward cache asks Restore again at once", async () => {
      let spent = false;
      const page = await open("#view=dashboard", (p) => p.route("**/api/restore", (route) => spent ? route.fulfill({ json: { candidate: null } }) : route.continue()));
      await openRestore(page);
      spent = true;
      await page.evaluate(() => { dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true })); dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })); });
      await page.waitForFunction(() => location.hash === "#view=dashboard", null, { timeout: 5000 }); // not at the next minute's recheck
      await page.context().close();
    });
    await t.test("a page opened over a picker being walked ends the walk: no key after the one already out", async () => {
      let sel = 0, parsed = 1, sends = 0, release, stepped;
      const out = new Promise((done) => { stepped = done; });
      const question = () => ({ prompt: "Which bed?", options: ["North", "South", "East"], answer_style: "cursor", selected: sel,
        keymap: { next: "Down", prev: "Up", select: "Enter" }, picker: `bed-${sel}` });
      const page = await open(PANE, async (p) => {
        await edited((state) => ({ ...state, panes: state.panes.map((q) => q.pane_id === "%5" ? { ...q, activity: "waiting", waiting_on: "user", question: question(), parsed_at: parsed } : q) }))(p);
        await p.route("**/api/pins", (route) => route.fulfill({ json: [{ name: "checkout-variants", href: "checkout-variants/", title: "Checkout", icon: "" }] }));
        await p.route("**/api/panes/*/send", async (route) => {
          if (++sends === 1) await new Promise((done) => { release = done; stepped(); }); // the walk's first step, held
          sel++; parsed++; await route.fulfill({ json: { ok: true, picker: `bed-${sel}` } }); // the screen the step made
        });
      });
      await page.click('#options button:has-text("East")');
      await Promise.race([out, page.waitForTimeout(10000).then(() => assert.fail("the walk sent no first step"))]);
      await pin(page); await frame(page).waitFor();
      release(); await refresh(page); await page.waitForTimeout(5000); // a walk left going reads its step's frame and sends the next well within this
      assert.equal(sends, 1);
      assert.doesNotMatch(await page.evaluate(() => document.getElementById("viewer-notice").textContent + document.getElementById("notice").textContent), /keyboard/); // ended, not stuck: nothing said over the page
      await page.context().close();
    });
    await t.test("a page over the PR board pauses its refresh until it closes", async () => {
      let board = 0, loaded;
      const page = await open("#view=prs", async (p) => {
        loaded = p.waitForResponse((r) => new URL(r.url()).pathname === "/api/prs"); // the board's first answer, so none is still out
        await p.route("**/api/pins", (route) => route.fulfill({ json: [{ name: "checkout-variants", href: "checkout-variants/", title: "Checkout", icon: "" }] }));
      });
      page.on("request", (r) => { if (new URL(r.url()).pathname === "/api/prs") board++; });
      await (await loaded).finished(); await page.evaluate(() => new Promise(requestAnimationFrame));
      await pin(page); await frame(page).waitFor();
      const before = board;
      await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange"))); // the board's own cue to ask again
      await page.evaluate(() => new Promise(requestAnimationFrame));
      assert.equal(board, before);
      const resumed = page.waitForRequest((r) => new URL(r.url()).pathname === "/api/prs");
      await page.tap("#close-viewer"); await resumed;
      await page.context().close();
    });
    await t.test("the gallery's page, and a link's, return to the gallery", async () => {
      const page = await open(GALLERY);
      await page.frameLocator(".scratch-frame").locator('article[data-name="checkout-variants"] h2 a').click();
      await frame(page).waitFor(); await page.tap("#close-viewer"); await left(page, GALLERY);
      await page.context().close();
      const linked = await open(`${GALLERY}&open=/scratch/checkout-variants/`);
      await frame(linked).waitFor(); await linked.tap("#close-viewer"); await left(linked, GALLERY);
      await linked.context().close();
    });
  } finally { await api.close(); }
});
