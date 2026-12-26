// Side by side in the browser against the demo fleet: launching one agent is unchanged, the
// compare mode says what is missing. Needs the Makefile's
// Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const skip = !demo && "no Playwright";

test("compare mode adds the tapped agents to one run", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light"), sent = [];
    await page.route("**/api/windows", (r) => { sent.push(["one", r.request().postDataJSON()]); return r.fulfill({ status: 404, json: { detail: "stop here" } }); });
    await page.route("**/api/side-by-side", (r) => { if (r.request().method() === "GET") return r.fallback(); sent.push(["many", r.request().postDataJSON()]); return r.fulfill({ status: 409, json: { detail: "disk full" } }); });
    const agent = (name) => page.click(`#launch-choices button:has-text("${name}")`), why = () => page.textContent("#compare-why");
    await page.click("#new-window");
    await agent("OpenCode");
    await page.waitForFunction(() => document.getElementById("launch-error").textContent === "stop here");
    assert.deepEqual(sent.map(([k, b]) => [k, b.launcher]), [["one", "OpenCode"]]);

    await page.click("#launch-several");
    await page.fill("#compare-dir", "/work/shop-api");
    await page.locator("#compare-dir").blur();
    await page.waitForFunction(() => /7be41c09/.test(document.getElementById("compare-src").textContent));
    await page.dispatchEvent("#compare-go", "click"); // greyed, and says why
    assert.equal(await why(), "Add at least two agents.");
    await agent("Shell");
    assert.match(await why(), /Shell: takes no opening prompt/);
    let release; const held = new Promise((r) => { release = r; }); // Freehand's models land after Claude's model is chosen
    const long = "example/large-2-with-a-long-context-window";
    await page.route("**/api/launchers/models", async (r) => { const { launcher } = r.request().postDataJSON(); if (launcher === "Freehand") await held; return launcher === "Claude" ? r.fulfill({ json: { models: ["example/large-2", long] } }) : r.fallback(); });
    await agent("Claude"); await agent("Freehand");
    const picker = await page.waitForSelector('[data-model="0"]'), kept = (s) => s.isConnected && s === document.activeElement && s.value === "example/large-2";
    await picker.focus();
    await page.selectOption('[data-model="0"]', long); // its full name shows below, the picker kept
    assert.equal(await page.textContent(".sbs-pick .sbs-full:not([hidden])"), long);
    await page.selectOption('[data-model="0"]', "example/large-2");
    assert.ok(await picker.evaluate(kept), "a choice keeps its picker and its focus: drawn anew and focused, iOS opens it again");
    assert.equal(await page.$(".sbs-pick .sbs-full:not([hidden])"), null);
    await page.focus('[data-drop="1"]'); release(); await page.waitForSelector('[data-model="1"]');
    assert.ok(await picker.evaluate((s) => s.isConnected && s.value === "example/large-2"), "another agent's models leave this picker alone");
    assert.equal(await page.evaluate(() => document.activeElement.dataset.drop), "1", "its own row, drawn anew, hands focus to its new Remove");
    await page.selectOption('[data-model="1"]', "example/small-2");
    await page.dispatchEvent("#compare-go", "click");
    assert.equal(await why(), "Write the prompt to send.");
    await page.fill("#compare-prompt", "Sort the rows");
    const warned = await page.textContent("#compare-warn");
    assert.match(warned, /happens twice/); assert.match(warned, /2 uncommitted changes/);
    await page.dispatchEvent("#compare-go", "click");
    await page.waitForFunction(() => document.getElementById("compare-why").textContent === "disk full");
    assert.deepEqual(sent.slice(1), [["many", { cwd: "/work/shop-api", prompt: "Sort the rows", entries: [{ launcher: "Claude", model: "example/large-2" }, { launcher: "Freehand", model: "example/small-2" }], seen: ["7be41c09d2", 2], usual: { claude: "~/.claude", codex: "~/.codex" } }]]);

    await page.click("#compare-past"); // the way to a run the list no longer shows
    await page.waitForSelector(".sbs-entry");
    await page.evaluate(() => { location.hash = ""; });
    await page.click("#new-window"); await page.waitForSelector("#launch-choices button");
    await agent("Codex");
    await page.waitForFunction(() => document.getElementById("launch-error").textContent === "stop here");
    assert.deepEqual(sent.at(-1).map((x) => x.launcher || x), ["one", "Codex"]);
  } finally { await api.close(); }
});

test("a launcher may be named as any word, and an archived page only leaves its card", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light");
    await page.route("**/api/launchers", async (r) => { const d = await (await r.fetch()).json(); d.launchers.find((x) => x.label === "OpenCode").label = "constructor"; await r.fulfill({ json: d }); });
    await page.route("**/api/launchers/models", (r) => r.fulfill({ json: { models: ["example/large-2"] } }));
    await page.click("#new-window"); await page.waitForSelector('#launch-choices button:has-text("constructor")');
    await page.click("#launch-several");
    for (const dir of ["/work/shop-api", "/work/docs-site"]) {
      await page.fill("#compare-dir", dir); await page.locator("#compare-dir").blur();
      if (dir === "/work/shop-api") await page.click('#launch-choices button:has-text("constructor")');
      await page.selectOption('[data-model="0"]', "example/large-2");
    }
    const left = await page.evaluate(async () => {
      const post = await fetch("/api/scratch", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: "archive", names: ["csv-edge-cases"] }) });
      if (!post.ok) throw new Error(await post.text());
      const list = await fetch("/api/side-by-side");
      return list.ok ? (await list.json()).runs.map((r) => r.entries.map((e) => e.pages.length)) : list.status;
    });
    assert.deepEqual(left[0], [1, 1, 0]);
  } finally { await api.close(); }
});

test("each agent in a comparison can be put on an account of its own", { skip }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const sent = [], page = await api.open(demo.PHONE, "light"), pick = (n, what) => page.locator(`[data-${what}="${n}"]`);
    await page.route("**/api/launchers/models", (r) => { const { launcher, account } = r.request().postDataJSON(); return r.fulfill({ json: { models: ["example/large-2", ...(account ? [] : [`example/${launcher.toLowerCase()}-only`])] } }); });
    await page.route("**/api/side-by-side", (r) => { if (r.request().method() === "GET") return r.fallback(); sent.push(r.request().postDataJSON().entries); return r.fulfill({ status: 409, json: { detail: "Claude: that account is no longer signed in here." } }); });
    await page.click("#new-window"); await page.waitForSelector("#launch-dialog .acct-picker", { state: "attached" });
    await page.click("#launch-several");
    await page.fill("#compare-dir", "/work/shop-api"); await page.fill("#compare-prompt", "Sort the rows");
    for (const name of ["Claude", "Claude", "Codex"]) await page.click(`#launch-choices button:has-text("${name}")`);
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    // What it gets unasked is named, and listed once; Codex, with one account, has no choice.
    await page.waitForFunction(() => /Work/.test(document.querySelector('[data-account="1"]')?.textContent));
    assert.deepEqual(await pick(1, "account").locator("option").allTextContents(), ["Default account (Work)", "Personal"]);
    assert.equal(await pick(2, "account").count(), 0);
    // Another account has its own models: one it lacks goes, one it has stays.
    await pick(0, "model").selectOption("example/large-2"); await pick(1, "model").selectOption("example/claude-only");
    for (const n of [0, 1]) await pick(n, "account").selectOption({ label: "Personal" });
    await page.waitForFunction(() => [0, 1].every((n) => document.querySelector(`[data-model="${n}"]`)?.options.length === 2));
    assert.deepEqual([await pick(0, "model").inputValue(), await pick(1, "model").inputValue()], ["example/large-2", ""]);
    await pick(1, "account").selectOption("");
    // Not read (a new folder asks again), the model chosen stays, for Start to check.
    let down = true;
    await page.route("**/api/launchers/models", (r) => down && r.request().postDataJSON().account ? r.fulfill({ status: 502, json: { detail: "down" } }) : r.fulfill({ json: { models: ["example/large-2"] } }));
    await page.fill("#compare-dir", "/work/docs-site"); await page.locator("#compare-dir").blur();
    await page.waitForFunction(() => document.querySelector('[data-model="1"]') && !document.querySelector('[data-model="0"]') && /Default model/.test(document.querySelector(".sbs-pick small").textContent));
    await pick(0, "account").selectOption(""); await pick(0, "model").selectOption("example/large-2");
    await pick(0, "account").selectOption({ label: "Personal" });
    await page.waitForFunction(() => document.querySelector('[data-model="0"]')?.value === "example/large-2" && document.getElementById("compare-go").getAttribute("aria-disabled") === "false");
    down = false;
    // Signed out by the time Start is tapped: said, and still the account shown.
    await page.route("**/api/accounts", async (r) => { const d = await (await r.fetch()).json(); d.profiles.find((p) => p.name === "Personal").signed_in = false; await r.fulfill({ json: d }); });
    await page.click("#compare-go");
    await page.waitForFunction(() => /Signed out/.test(document.querySelector('[data-account="0"]')?.textContent));
    assert.match(await page.textContent("#compare-why"), /no longer signed in here/);
    assert.deepEqual(await pick(0, "account").locator("option").allTextContents(), ["Default account (Work)", "Signed out"]);
    assert.equal(await pick(0, "account").inputValue(), "~/.claude-personal");
    assert.equal(await pick(1, "account").count(), 0); // one login left: no choice
    await pick(0, "account").selectOption(""); // but the way back to it
    await page.waitForFunction(() => !document.querySelector("[data-account]"));
    assert.equal(await page.evaluate(() => document.activeElement.dataset.drop), "0");
    // The folder's default is another login by now: its models are asked for anew, and the one
    // signed in is a choice again.
    await page.route("**/api/side-by-side/source", async (r) => { const d = await (await r.fetch()).json(); d.accounts.claude = "~/.claude-gone"; await r.fulfill({ json: d }); });
    const anew = page.waitForRequest("**/api/launchers/models");
    await page.click("#compare-go"); await anew;
    await page.waitForFunction(() => document.querySelector('[data-account="0"]'));
    assert.deepEqual(await pick(0, "account").locator("option").allTextContents(), ["Default account", "Work"]);
    const ask = (account) => page.request.post(new URL("/api/launchers/models", page.url()).href, { headers: { Origin: new URL(page.url()).origin }, data: { launcher: "Claude", account } }).then((r) => r.status());
    assert.deepEqual([await ask("~/.claude-personal"), await ask("~/.codex")], [200, 502]); // the server's own answer
    assert.deepEqual(sent.slice(0, 1), [[{ launcher: "Claude", model: "example/large-2", account: "~/.claude-personal" }, { launcher: "Claude", model: null }, { launcher: "Codex", model: null }]]);
  } finally { await api.close(); }
});

test("a card names the account chosen for it, and only then", { skip }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, (page) => page.route("**/api/side-by-side", async (r) => {
      const d = await (await r.fetch()).json(); d.runs.find((x) => x.pick == null).entries[0].account = "~/.claude-personal"; await r.fulfill({ json: d }); }));
    await page.waitForFunction(() => /Personal/.test(document.querySelector(".sbs-entry h3")?.textContent));
    assert.deepEqual(await page.locator(".sbs-entry h3").allTextContents(), ["OpenCode · Large 2 · Personal", "OpenCode · Small 2", "Codex · GPT Example"]);
  } finally { await api.close(); }
});

test("a run named by its long prompt keeps its title to two lines", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const long = "Sort the rows of the table by date, newest first, and keep ties in their order. ".repeat(8);
    // a session's or a ready page's own title shows whole, even one the same as the prompt's line
    for (const [session, ready, clamped] of [[null, false, true], [long, false, false], [null, true, false]]) {
      const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, (page) => page.route("**/api/side-by-side", async (r) => {
        const d = await (await r.fetch()).json(), run = d.runs.find((x) => x.pick == null);
        Object.assign(run, { name: long, prompt: long, entries: run.entries.map((e, n) => ({ ...e, name: n ? null : session, pages: ready && !n ? [{ name: "index.html", title: long, description: "", pending: false }] : (e.pages || []).map((x) => ({ ...x, pending: true })) })) });
        await r.fulfill({ json: d }); }));
      // measured in one go on the heading shown, as a repaint can replace it meanwhile
      const [height, line] = await (await page.waitForFunction(() => { const h = [...document.querySelectorAll(".sbs-card .landing-head h2")].find((x) => x.textContent.startsWith("Sort the rows") && x.clientHeight > 0);
        return h && [h.clientHeight, parseFloat(getComputedStyle(h).lineHeight)]; })).jsonValue();
      assert.ok(height > 0 && line > 0);
      assert.equal(height <= 2.1 * line, clamped, `${height}px for ${line}px lines`);
    }
  } finally { await api.close(); }
});

test("compare mode leaves a pending account step, and Start waits for a new folder's answer", { skip }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await api.open(demo.PHONE, "light");
    await page.click("#new-window"); await page.waitForSelector("#launch-dialog .acct-picker", { state: "attached" });
    await page.click('#launch-choices button:has-text("Claude")');
    await page.waitForSelector("#launch-dialog .acct-picker:not([hidden])");
    await page.click("#launch-several");
    await page.waitForSelector("#launch-dialog .acct-picker", { state: "hidden" });
    await page.fill("#compare-dir", "/work/shop-api"); await page.fill("#compare-prompt", "Sort the rows");
    for (let i = 0; i < 2; i++) await page.click('#launch-choices button:has-text("OpenCode")');
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    let answer;
    await page.route("**/api/side-by-side/source", (r) => { answer = () => r.fallback(); });
    await page.fill("#compare-dir", "/work/shop-web"); await page.locator("#compare-dir").blur();
    await page.waitForSelector('#compare-go[aria-disabled="true"]');
    assert.equal(await page.getAttribute("#compare-go", "data-why"), "Checking the repository...");
    answer();
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
  } finally { await api.close(); }
});

test("a run just started is the one shown, not an older one", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light");
    const old = (await page.evaluate(() => fetch("/api/side-by-side").then((r) => r.json()))).runs[0];
    const fresh = { ...old, id: "f00dcafe", prompt: "Sort the rows" };
    let made = 0;
    await page.route("**/api/side-by-side", (r) => { const get = r.request().method() === "GET"; made += !get; return r.fulfill({ json: get ? { runs: made ? [fresh, old] : [old], most: 4 } : fresh }); });
    await page.click("#new-window"); await page.waitForSelector("#launch-choices button"); await page.click("#launch-several");
    await page.fill("#compare-dir", "/work/shop-api"); await page.fill("#compare-prompt", "Sort the rows");
    for (let i = 0; i < 2; i++) await page.click('#launch-choices button:has-text("OpenCode")');
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    await page.evaluate(() => { const b = document.getElementById("compare-go"); b.click(); b.click(); });
    await page.waitForSelector(".sbs-entry");
    assert.equal(made, 1); // a double tap starts one run
    assert.equal(await page.textContent(".sbs-prompt p"), "Sort the rows");
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth && document.querySelector(".sbs-card").scrollWidth <= innerWidth));
  } finally { await api.close(); }
});

test("a run that starts late leaves a newer draft in the sheet alone", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light");
    const old = (await page.evaluate(() => fetch("/api/side-by-side").then((r) => r.json()))).runs[0];
    let answer, sent;
    await page.route("**/api/side-by-side", (r) => { if (r.request().method() === "GET") return r.fallback(); sent = r; answer = () => r.fulfill({ json: { ...old, id: "f00dcafe" } }); });
    await page.click("#new-window"); await page.waitForSelector("#launch-choices button"); await page.click("#launch-several");
    await page.fill("#compare-dir", "/work/shop-api"); await page.fill("#compare-prompt", "Sort the rows");
    for (let i = 0; i < 2; i++) await page.click('#launch-choices button:has-text("OpenCode")');
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    await page.click("#compare-go");
    while (!answer) await page.waitForTimeout(50);
    await page.selectOption('[data-model="0"]', "example/small-2"); // the prompt untouched: still a newer draft
    answer();
    await page.waitForFunction(() => /The comparison started/.test(document.body.textContent));
    assert.equal(await page.inputValue("#compare-prompt"), "Sort the rows");
    assert.equal(await page.inputValue('[data-model="0"]'), "example/small-2");
    assert.ok(await page.evaluate(() => document.getElementById("launch-dialog").open));

    let lists = 0; // once more, its run in the list, and further on, by the time Start answers
    const fresh = { ...old, id: "0ddba11", pick: 0 }, held = new Promise(() => {}); // what is read after Start answers never comes
    answer = null;
    await page.click("#compare-go");
    while (!answer) await page.waitForTimeout(50);
    await page.route("**/api/side-by-side", async (r) => { if (r.request().method() !== "GET") return r.fallback(); if (++lists > 1) await held; return r.fulfill({ json: { runs: [{ ...fresh, name: "Further on by now" }, { ...fresh, id: "another" }], most: 4 } }); });
    await page.click("#launch-several"); await page.click("#launch-several"); // opened again: the list is read
    while (!lists) await page.waitForTimeout(50);
    await page.waitForFunction(() => /Past comparisons \(2\)/.test(document.getElementById("compare-past").textContent));
    await sent.fulfill({ json: { ...fresh, name: "As it was at the start", pick: null } });
    for (let i = 0; i < 200 && lists < 2; i++) await page.waitForTimeout(50);
    assert.ok(lists > 1); // it was asked for
    await page.evaluate(() => document.getElementById("compare-past").click());
    await page.waitForSelector(".sbs-run");
    assert.deepEqual(await page.locator(".sbs-run b:first-child").first().textContent(), "Further on by now");
    assert.equal(await page.locator(".sbs-run").count(), 2);
    await page.unrouteAll({ behavior: "ignoreErrors" });
  } finally { await api.close(); }
});

test("a later turn's changes show, however quick, and only on the server that opened the pane", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let version = 1, server = "demo", changed = false, told = false, poll;
    const turn = new Promise((go) => { poll = go; }); // called before the long poll is out, it still answers it
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, async (page) => {
      await page.route("**/api/side-by-side", async (r) => { const res = await r.fetch(), d = await res.json();
        d.runs[0].entries.forEach((e) => { e.server = "demo"; }); d.runs[0].entries[2].pane = "%31"; // idle: read at its turn's end
        d.server = server; await r.fulfill({ json: d }); });
      await page.route("**/api/side-by-side/*/2", (r) => r.fulfill({ json: { commits: 0, elsewhere: 0, uncommitted: +changed } }));
      // A first poll as it is; a long one only once told to, its idle panes read again after a
      // turn, their state_since kept as the watcher keeps it.
      await page.route("**/api/state*", async (r) => { try { if (r.request().url().includes("?v=")) await (told ? new Promise(() => {}) : turn);
        const res = await r.fetch({ url: r.request().url().replace(/\?.*/, ""), timeout: 0 }), d = await res.json();
        d.version = version++; if (changed) { told = true; d.panes.forEach((p) => { p.parsed_at += 5; }); } await r.fulfill({ json: d }); } catch (e) { if (!/closed/.test(e.message)) throw e; } });
    });
    const codex = page.locator(".sbs-entry").nth(2);
    await page.waitForFunction(() => /No files changed/.test(document.querySelectorAll(".sbs-entry")[2]?.textContent));
    assert.match(await codex.textContent(), /Open pane/);
    changed = true; server = "rebooted"; poll();
    await page.waitForFunction(() => !/No files changed/.test(document.querySelectorAll(".sbs-entry")[2].textContent));
    assert.doesNotMatch(await codex.textContent(), /Open pane/);
  } finally { await api.close(); }
});

test("an agent that exits unseen has its changes read again with its exit", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let exited = false, told = false, poll;
    const turn = new Promise((go) => { poll = go; });
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, async (page) => {
      await page.route("**/api/side-by-side", async (r) => { const res = await r.fetch(), d = await res.json();
        d.runs[0].entries.forEach((e) => { e.server = "gone"; }); // no pane, so no turn to see
        if (exited) d.runs[0].entries[2].exit = { code: 0, output: "done" };
        await r.fulfill({ json: d }); });
      await page.route("**/api/side-by-side/*/2", (r) => r.fulfill({ json: { commits: 0, elsewhere: 0, uncommitted: +exited } }));
      await page.route("**/api/state*", async (r) => { try { if (r.request().url().includes("?v=")) await (told ? new Promise(() => {}) : turn);
        const res = await r.fetch({ url: r.request().url().replace(/\?.*/, ""), timeout: 0 }), d = await res.json();
        if (exited) { d.side_by_side = "exited"; told = true; } await r.fulfill({ json: d }); } catch (e) { if (!/closed/.test(e.message)) throw e; } });
    });
    await page.waitForFunction(() => /No files changed/.test(document.querySelectorAll(".sbs-entry")[2]?.textContent));
    exited = true; poll();
    await page.waitForFunction(() => !/No files changed/.test(document.querySelectorAll(".sbs-entry")[2].textContent));
  } finally { await api.close(); }
});

test("opening the view reads each entry once, and shows no state it does not know", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const asked = [];
    let answer;
    const go = new Promise((r) => { answer = r; });
    const page = await api.open(demo.PHONE, "light", "", undefined, async (page) => {
      await page.route("**/api/side-by-side/*/*", (r) => { asked.push(r.request().url().slice(-1)); return r.fallback(); });
    });
    await page.click("#side-by-side");
    await page.waitForSelector(".sbs-entry .sbs-pages");
    await page.waitForTimeout(500);
    assert.deepEqual(asked.sort(), ["0", "1", "2"]);

    const link = await page.context().newPage(); // a link, before anything has been read
    await link.route("**/api/state*", async (r) => { await go; await r.fallback(); });
    await link.goto(page.url().replace(/#.*/, "#view=compare"));
    await link.waitForTimeout(1500);
    assert.doesNotMatch(await link.textContent("body"), /Pick|No comparisons yet/);
    answer();
    await link.waitForFunction(() => /Open pane/.test(document.querySelector(".sbs-grid")?.textContent));
  } finally { await api.close(); }
});

test("a pane just opened is starting, not closed", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, async (page) => {
      await page.route("**/api/side-by-side", async (r) => { const res = await r.fetch(), d = await res.json();
        const now = await page.evaluate(() => Date.now() / 1000);
        Object.assign(d.runs[0].entries[0], { pane: "%900", started: now, began: null, finished: null });
        Object.assign(d.runs[0].entries[1], { pane: "%901", started: now - 3600 });
        Object.assign(d.runs[0].entries[2], { pane: "%31", started: now }); // an idle pane
        const { panes } = await (await r.fetch({ url: r.request().url().replace(/side-by-side$/, "state") })).json();
        d.runs[0].entries.push({ ...d.runs[0].entries[2], pane: panes.find((p) => p.activity === "quota_blocked").pane_id });
        await r.fulfill({ json: d }); });
    });
    await page.waitForFunction(() => /Open pane/.test(document.querySelector(".sbs-grid")?.textContent));
    const state = async (n) => (await page.locator(".sbs-entry .stale-head small").nth(n).textContent()).split(" · ")[0];
    assert.equal(await state(0), "Starting");
    assert.equal(await state(1), "4m"); // done: what it took, not that its window is gone
    assert.equal(await state(2), "Starting"); // idle as it loads, with nothing changed yet: not Just finished
    assert.match(await state(3), /^Quota blocked/); // says why it cannot go on, however young
  } finally { await api.close(); }
});

test("a repaint keeps the keyboard's place, and a slow reading never replaces a newer one", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let reads = 0;
    const page = await api.open(demo.PHONE, "light", "#view=compare");
    await page.waitForSelector(".sbs-entry .sbs-pages");
    const held = [];
    await page.route("**/api/side-by-side/*/2", async (r) => { const n = ++reads; if (n === 1) await new Promise((go) => held.push(go));
      await r.fulfill({ status: 409, json: { detail: `Reading ${n}` } }); });
    const refresh = () => page.evaluate(() => document.querySelector('.sbs-card [data-act="refresh"]').click());
    await page.focus('.sbs-entry [data-pick="1"]');
    await refresh(); await page.waitForFunction(() => true); while (!held.length) await page.waitForTimeout(50);
    await refresh();
    await page.waitForFunction(() => /Reading 2/.test(document.querySelector(".sbs-grid").textContent));
    assert.equal(await page.evaluate(() => document.activeElement.dataset.pick), "1");
    held[0](); await page.waitForTimeout(500);
    assert.match(await page.textContent(".sbs-grid"), /Reading 2/);
  } finally { await api.close(); }
});

// The demo's run, changed by `edit`, and what `facts` says of each entry.
// Its only one where a pick is looked at: of several, none waiting, the view lists them.
const only = (run, d) => { d.runs = [run]; };
const withRun = (edit, facts) => async (page) => {
  await page.route("**/api/side-by-side", async (r) => { const res = await r.fetch(), d = await res.json(); edit(d.runs[0], d); await r.fulfill({ json: d }); });
  if (facts) await page.route(/side-by-side\/\w+\/\d$/, (r) => r.fulfill({ json: { commits: 0, elsewhere: 0, uncommitted: 0, ...facts[+r.request().url().slice(-1)] } }));
};

test("several runs waiting are listed, and a run's cards lead with their pages, or the pane's headline until then", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "", undefined, withRun((_run, d) => { d.runs[1].pick = null; d.runs[1].entries[0].reply = "**Done.** Every heading has an anchor."; d.runs[1].entries[1].pane = "%901"; }));
    await page.waitForFunction(() => /2 to compare/.test(document.getElementById("side-by-side").textContent));
    await page.click("#side-by-side");
    await page.waitForSelector(".sbs-run");
    assert.equal(await page.locator(".sbs-run").count(), 2);
    const flat = (all) => all.map((x) => x.replace(/\n/g, "")); // as shown: the words are placed by the screen's width
    const tiles = page.locator(".sbs-run").first().locator(".sbs-tile"), words = page.locator(".sbs-run").nth(1).locator(".sbs-tile");
    assert.match(await page.textContent(".sbs-what"), /^Empty CSV import fix1 of 3 working · shop-api · 25m ago$/);
    assert.deepEqual(await tiles.allInnerTexts().then(flat), ["Large 26m", "Small 24m", "Checking 3 major upgrades against the changelogs.GPT ExampleWorking"]);
    assert.equal(await tiles.locator("img[src^='/scratch/']").count(), 2); // the third has no page yet
    assert.deepEqual(await words.allInnerTexts().then(flat), ["Done. Every heading has an anchor.Large 2", "No page or messageSmall 2"]); // what is not known is not said
    assert.ok(await page.evaluate(() => document.querySelector(".sbs-card").scrollWidth <= innerWidth));
    await page.setViewportSize(demo.WIDE); // room for what each one made, beside its page or its agent's icon
    assert.deepEqual(await tiles.allInnerTexts().then(flat), ["Large 26m · 118k tokensThe parser drops blank lines; a new test covers an empty file.", "Small 24m · 64k tokensBlank rows are filtered after the split. No test added.", "GPT ExampleWorkingChecking 3 major upgrades against the changelogs."]);
    assert.deepEqual(await words.allInnerTexts().then(flat), ["Large 2Done. Every heading has an anchor.", "Small 2No page or message"]);
    await page.setViewportSize(demo.PHONE);
    await page.click(".sbs-run");
    await page.waitForSelector(".sbs-pages img:not([hidden])");
    const card = (n) => page.locator(".sbs-entry").nth(n);
    assert.equal(await card(0).locator(".sbs-pages span").textContent(), "Empty CSV: zero rows, with a test");
    assert.equal(await card(0).locator(".sbs-pages small").textContent(), "The parser drops blank lines; a new test covers an empty file.");
    assert.match(await card(0).locator(".sbs-pages a").getAttribute("href"), /\/scratch\/side-by-side-3c9e51d0-1-opencode\/$/);
    assert.deepEqual(await card(1).locator(".sbs-pages span").allTextContents(), ["Empty CSV now imports nothing", "CSV edge cases, before and after"]);
    assert.match(await card(1).locator("small").first().textContent(), /^4m · 64k tokens · \$0\.04$/);
    assert.equal(await card(1).locator("h3").textContent(), "OpenCode · Small 2"); // the model once, as the list has it
    assert.doesNotMatch(await page.textContent(".sbs-grid"), /\+\d|csv\.ts/); // no line counts, no file names
    assert.equal(await card(2).locator(".sbs-pages").count(), 0);
    assert.match(await card(2).locator(".sbs-now").textContent(), /major upgrades/);
    await page.click('[data-act="runs"]');
    await page.waitForSelector(".sbs-run");
  } finally { await api.close(); }
});

test("a picked run is not waiting for a comparison: listed under Picked, and the row counts the rest", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const more = (pick) => withRun((run, d) => { // and a run stored when an entry could be discarded
      run.pick = pick; run.entries[0].pages[0].thumb = null; run.entries[2].pages = [{ title: "First", description: "Its first report", href: "first/", at: 1, thumb: null }, run.entries[1].pages[0]]; // of an agent at work
      Object.assign(d.runs[1].entries[1], { pane: "%901", discarded: 1, kept: { why: "it is locked", left: [], count: 0, id: "" } });
    });
    const page = await api.open(demo.PHONE, "light", "", undefined, more(null)), row = page.locator("#side-by-side:not([hidden])");
    await row.waitFor();
    assert.match(await row.textContent(), /1 to compare/);
    await row.click();
    await page.waitForSelector(".sbs-entry"); // the one waiting opens at once
    assert.equal(await page.textContent(".sbs-card h2"), "Empty CSV import fix");
    await page.click('[data-act="runs"]');
    assert.deepEqual(await page.locator(".sbs-card > h3").allTextContents(), ["1 to compare", "Picked"]);
    assert.match(await page.locator(".sbs-tile.wordy").first().innerText(), /^The parser drops blank lines/); // its report, not yet pictured
    assert.match(await page.locator(".sbs-tile.wordy").nth(1).innerText(), /^Its first report/); // not the later one, nor what it does now
    assert.match(await page.locator(".sbs-run").nth(1).textContent(), /linkable\.Picked OpenCode · docs-site/);

    await page.click('.sbs-run:has-text("linkable")');
    await page.waitForFunction(() => /omp · Small 2/.test(document.querySelector(".sbs-other")?.textContent));
    assert.doesNotMatch(await page.textContent(".sbs-card"), /iscard|locked|Window closed/);

    const done = await api.open(demo.PHONE, "light", "", undefined, more(1));
    assert.equal(await done.locator("#side-by-side").isHidden(), true); // nothing waits
    await done.evaluate(() => { location.hash = "#view=compare"; });
    await done.waitForSelector(".sbs-run");
    assert.deepEqual(await done.locator(".sbs-card > h3").allTextContents(), ["Picked"]);
    assert.equal(await done.locator(".sbs-tile.picked").count(), 2);
    for (const p of [page, done]) await p.unrouteAll({ behavior: "ignoreErrors" }); // a list still being read
  } finally { await api.close(); }
});

test("an idle agent never asked for a report gets the request as a draft in its pane, and nothing is sent", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const sent = [];
    const page = await api.open(demo.PHONE, "light", "", undefined, (page) => page.route("**/api/panes/*/{send,compose}", (r) => { sent.push(r.request().url()); return r.fulfill({ json: { ok: true } }); }));
    await page.click("#side-by-side:not([hidden])");
    await page.waitForSelector(".sbs-entry"); // the one run waiting opens at once
    assert.equal(await page.locator("[data-request]").count(), 0); // reports in, or still working
    await page.click('[data-act="runs"]');
    await page.click('.sbs-run:has-text("reference pages")');
    await page.click("[data-request]");
    await page.waitForFunction(() => /pane=%2522/.test(location.hash) && /write a short report/.test(document.getElementById("reply").textContent)); // its own pane
    assert.match(await page.textContent("#reply"), /^When you finish, write a short report .*\/side-by-side-8a41f2c7-1-opencode\/\./);
    assert.deepEqual(sent, []);
  } finally { await api.close(); }
});

test("an idle agent whose subagents still work is not asked for a report", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, async (page) => {
      await withRun((run, d) => { const asked = d.runs[1].entries[0]; Object.assign(run.entries[0], { pane: asked.pane, pages: [], ask: asked.ask }); })(page);
      await page.route("**/api/state*", async (r) => { if (r.request().url().includes("?v=")) return; const d = await (await r.fetch()).json(); d.panes.find((p) => p.pane_id === "%22").agents = 2; await r.fulfill({ json: d }); });
    });
    await page.waitForFunction(() => /Open pane/.test(document.querySelector(".sbs-entry")?.textContent));
    assert.equal(await page.locator("[data-request]").count(), 0);
  } finally { await api.close(); }
});

test("what git did not look at is said to be unread, never that nothing changed", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, withRun((run, d) => { run.pick = 0; only(run, d); }, [{ overlooked: true }, { overlooked: true }, {}]));
    const card = (n) => page.locator(".sbs-entry").nth(n);
    await page.waitForFunction(() => /No files changed/.test(document.querySelector(".sbs-grid")?.textContent));
    for (const n of [0, 1]) assert.match(await card(n).textContent(), /Some files not checked/);
    for (const n of [0, 1]) assert.doesNotMatch(await card(n).textContent(), /No files changed|It changed no files/);
    assert.match(await card(0).textContent(), /git was told to overlook/);
    const inner = await api.open(demo.PHONE, "light", "#view=compare", undefined, withRun((run, d) => { run.pick = 0; only(run, d); }, [{ submodules: true }, {}, {}]));
    await inner.waitForFunction(() => /Submodules in its folder were not checked/.test(document.querySelector(".sbs-entry.picked")?.textContent));
    assert.doesNotMatch(await inner.textContent(".sbs-entry.picked"), /No files changed|It changed no files/);
    for (const p of [page, inner]) await p.unrouteAll({ behavior: "ignoreErrors" });
  } finally { await api.close(); }
});

test("with no page a card has its agent's closing message, and with neither it says so", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, withRun((run) => {
      run.entries.forEach((e) => Object.assign(e, { pages: [], pane: "%901", started: 1 }));
      run.entries[0].reply = "Blank rows are dropped.\n\n- **Two** files, <b>one</b> test\n" + "- And another\n".repeat(20);
      run.entries[1].said = "Filtered the blank rows";
    }));
    const card = (n) => page.locator(".sbs-entry").nth(n), reply = card(0).locator(".sbs-reply");
    await page.waitForFunction(() => /Blank rows are dropped/.test(document.querySelector(".sbs-grid")?.textContent));
    // Git's facts repaint the cards, and the third reads "No files changed" once they have.
    await page.waitForFunction(() => /No files changed/.test(document.querySelectorAll(".sbs-entry")[2]?.textContent));
    assert.equal(await reply.locator("strong").textContent(), "Two");
    assert.equal(await reply.locator("b").count(), 0); // an agent's HTML stays text
    // Found and measured in the page in one step, should anything repaint the card between calls.
    const height = () => page.evaluate(() => document.querySelector(".sbs-reply").getBoundingClientRect().height);
    const folded = await height();
    await reply.locator("summary").click();
    await page.waitForFunction(() => document.querySelector(".sbs-reply").open);
    assert.ok(await height() > folded);
    assert.equal(await card(1).locator(".sbs-now").textContent(), "Filtered the blank rows");
    assert.match(await card(2).textContent(), /It left no page and no closing message\./);
  } finally { await api.close(); }
});

test("a pick says where the work is, and a tap commits it", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let pick = 0, uncommitted = 2;
    const facts = [{ get uncommitted() { return uncommitted; }, get commits() { return uncommitted ? 0 : 1; } }, { commits: 1 }, { elsewhere: 1, uncommitted: 2, on: "try-again" }], sent = [];
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, async (page) => {
      await withRun((run, d) => { run.pick = pick; only(run, d); }, facts)(page);
      await page.route("**/api/side-by-side/*/commit", async (r) => { sent.push(r.request().postDataJSON()); uncommitted = 0;
        const d = await page.evaluate(() => fetch("/api/side-by-side").then((x) => x.json())); d.runs[0].entries[0].committed = 1; await r.fulfill({ json: d.runs[0] }); });
    });
    const says = (re) => page.waitForFunction((s) => new RegExp(s).test(document.querySelector(".sbs-entry.picked")?.textContent), re);
    const again = async (n) => { pick = n; await page.click('[data-act="refresh"]'); };
    await says("Not on its branch yet. 2 changes are only in .* would bring nothing");
    await page.click("[data-commit]");
    await page.waitForFunction(() => !document.querySelector("[data-commit]"));
    assert.deepEqual(sent, [{ entry: 0 }]);
    await again(1); await says("Small 2.*Picked. Nothing was merged");
    await again(2); await says("Not on its branch. .* is on try-again now, with 1 commit and 2 uncommitted changes that .* does not have"); // which Commit would refuse
    assert.equal(await page.locator("[data-commit]").count(), 0);
    await page.unrouteAll({ behavior: "ignoreErrors" });
  } finally { await api.close(); }
});

// The demo's run with its second picked, what it changed, and what Continue answers.
const picked = async (api, edit, fact, answer) => {
  const sent = [], page = await api.open(demo.PHONE, "light", "#view=compare", undefined, async (page) => {
    await withRun((run, d) => { run.pick = 1; edit(run.entries[1]); only(run, d); }, [{}, { commits: 1, pushable: true, on: "b", ...fact }, {}])(page);
    await page.route("**/api/side-by-side/*/continue", async (r) => { sent.push(r.request().postDataJSON());
      const { runs } = await page.evaluate(() => fetch("/api/side-by-side").then((x) => x.json()));
      await r.fulfill(answer.detail ? { status: 409, json: answer } : { json: { ...answer, run: runs[0] } }); });
  });
  await page.waitForSelector(".sbs-entry.picked");
  await page.waitForFunction(() => !/undefined/.test(document.querySelector(".sbs-grid").textContent));
  return { page, sent, go: page.locator(".sbs-go") };
};

test("a pick leads to its agent, with the pull request ready to ask for and nothing sent", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const { page, sent, go } = await picked(api, () => {}, {}, { pane: "%44", how: "open" });
    let typed = 0;
    await page.route("**/api/panes/*/{send,compose}", (r) => { typed++; return r.fulfill({ json: { ok: true } }); });
    await page.waitForFunction(() => /open a pull request/.test(document.querySelector(".sbs-entry.picked").textContent));
    const first = page.locator(".sbs-entry").first(); // the picked one, and its next step on the first screen
    assert.match(await first.getAttribute("class"), /picked/);
    const box = await go.boundingBox();
    assert.ok(box.y + box.height < demo.PHONE.height - 80);
    assert.equal(await page.locator(".sbs-other:not([open])").count(), 2);
    assert.doesNotMatch(await page.textContent(".sbs-card"), /Merging it is yours/);
    assert.equal(await go.textContent(), "Continue with OpenCode");
    await go.click();
    await page.waitForFunction(() => /pane=%2544/.test(location.hash) && /I picked your version/.test(document.getElementById("reply").textContent));
    assert.equal(await page.textContent("#reply"), "I picked your version. Push its branch and open a draft pull request for it.");
    await page.waitForFunction(() => document.activeElement?.id === "reply");
    assert.deepEqual(sent, [{ entry: 1 }]);
    assert.equal(typed, 0);
    await page.unrouteAll({ behavior: "ignoreErrors" });
  } finally { await api.close(); }
});

test("with nothing to push the composer opens empty", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const { page, go } = await picked(api, () => {}, { pushable: false }, { pane: "%44", how: "open" });
    await go.click();
    await page.waitForFunction(() => /pane=%2544/.test(location.hash) && document.activeElement?.id === "reply");
    assert.equal((await page.textContent("#reply")).trim(), "");
    await page.unrouteAll({ behavior: "ignoreErrors" });
  } finally { await api.close(); }
});

test("a closed pick says whether it resumes or starts afresh, and why it could not", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let shut = (e) => Object.assign(e, { pane: "%901", started: 1, resumes: true });
    const resumes = await picked(api, shut, {}, { detail: "Its session could not be resumed: can't tell whether it's already running." });
    assert.equal(await resumes.go.textContent(), "Continue with OpenCode");
    await resumes.go.click();
    await resumes.page.waitForFunction(() => /could not be resumed/.test(document.body.textContent));
    shut = (e) => Object.assign(e, { pane: "%901", started: 1, resumes: false });
    const fresh = await picked(api, shut, {}, { pane: "%44", how: "started" });
    assert.equal(await fresh.go.textContent(), "Start OpenCode on this work");
    await fresh.go.click();
    await fresh.page.waitForFunction(() => /^I picked the work on this branch\. Read what changed since 7be41c0,/.test(document.getElementById("reply").textContent));
    const gone = await picked(api, shut, { on: null }, {});
    await gone.page.waitForFunction(() => /its folder is gone/.test(document.querySelector(".sbs-entry.picked").textContent));
    assert.equal(await gone.go.count(), 0);
    for (const { page } of [resumes, fresh, gone]) await page.unrouteAll({ behavior: "ignoreErrors" });
  } finally { await api.close(); }
});

test("a card says when its agent needs you, or has exited", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, withRun((run) => {
      Object.assign(run.entries[0], { pane: "%48", ask: "When you finish, write a report." }); // the demo's pane that asks
      run.entries[0].pages = [];
      Object.assign(run.entries[1], { pane: "%901", started: 1, exit: { code: 1, output: "error: no such model <x>" } });
      run.entries[2].exit = { code: 2, output: "" }; // its pane is still there, as remain-on-exit leaves it
    }));
    const card = (n) => page.locator(".sbs-entry").nth(n);
    await page.waitForFunction(() => document.querySelector(".sbs-entry .sbs-need"));
    assert.match(await card(0).locator(".sbs-need").textContent(), /^Needs you$/);
    assert.equal(await card(0).locator("[data-request]").count(), 0); // Enter would answer its question
    assert.match(await card(1).textContent(), /Exited.*Exited with code 1\. The last it showed:error: no such model <x>/s);
    assert.match(await card(2).textContent(), /Exited.*Exited with code 2\./s);
  } finally { await api.close(); }
});

test("a run started or picked on another client shows up here", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let mine = false, stamp = "1", poll;
    const other = new Promise((go) => { poll = go; });
    const page = await api.open(demo.PHONE, "light", "", undefined, async (page) => {
      await withRun((run, d) => { if (!mine) d.runs = []; })(page);
      await page.route("**/api/state*", async (r) => { try { if (r.request().url().includes("?v=")) await (stamp === "2" ? new Promise(() => {}) : other);
        const res = await r.fetch({ url: r.request().url().replace(/\?.*/, ""), timeout: 0 }), d = await res.json();
        if (mine) stamp = "2"; d.version = mine ? 2 : 1; d.side_by_side = stamp; await r.fulfill({ json: d }); } catch (e) { if (!/closed/.test(e.message)) throw e; } });
    });
    assert.equal(await page.locator("#side-by-side").isHidden(), true);
    mine = true; poll();
    await page.waitForSelector("#side-by-side:not([hidden])");
  } finally { await api.close(); }
});

test("an older list never replaces a newer one, and a failed one is asked for again", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let asked = 0, pick = null, version = 1, free;
    const slow = new Promise((go) => { free = go; });
    const page = await api.open(demo.PHONE, "light", "", undefined, async (page) => {
      await page.route("**/api/side-by-side", async (r) => { const n = ++asked; if (n === 1) return r.abort(); // the first fails
        const res = await r.fetch(), d = await res.json(); d.runs[0].pick = pick; if (n === 3) await slow; return r.fulfill({ json: d }); });
      await page.route("**/api/state*", async (r) => { try { const res = await r.fetch({ url: r.request().url().replace(/\?.*/, ""), timeout: 0 }), d = await res.json();
        await new Promise((go) => { setTimeout(go, 300); }); d.version = ++version; await r.fulfill({ json: d }); } catch (e) { if (!/closed|disposed/.test(e.message)) throw e; } });
    });
    await page.click("#side-by-side:not([hidden])"); // there at all: asked again after the failure
    await page.waitForFunction(() => document.querySelector(".sbs-entry"));
    while (asked < 3) await page.waitForTimeout(50); // opening the view asked: that one is slow, and knows no pick
    pick = 0;
    await page.click('[data-act="refresh"]');
    await page.waitForSelector(".sbs-entry.picked");
    free(); await page.waitForTimeout(500);
    assert.equal(await page.locator(".sbs-entry.picked").count(), 1);
    await page.unrouteAll({ behavior: "ignoreErrors" });
  } finally { await api.close(); }
});

test("the sheet offers a repository, and says what is wrong in words", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light"), sent = [];
    await page.route("**/api/side-by-side/source", (r) => (/nowhere/.test(r.request().postData()) ? r.fulfill({ status: 422, json: { detail: "That is not a folder in a git repository." } }) : r.fallback()));
    await page.route("**/api/side-by-side", (r) => { if (r.request().method() === "GET") return r.fallback(); sent.push(r.request().postDataJSON()); return r.fulfill({ status: 409, json: { detail: "The repository changed" } }); });
    await page.click("#new-window"); await page.waitForSelector("#launch-choices button"); await page.click("#launch-several");
    await page.waitForFunction(() => /7be41c09/.test(document.getElementById("compare-src").textContent)); // not home: the last repository worked in
    assert.equal(await page.inputValue("#compare-dir"), "/work/shop-api");
    await page.fill("#compare-dir", "/nowhere"); await page.locator("#compare-dir").blur();
    await page.click('#compare-repos [data-repo="/work/docs-site"]');
    await page.waitForFunction(() => /7be41c09/.test(document.getElementById("compare-src").textContent));
    assert.equal(await page.inputValue("#compare-dir"), "/work/docs-site");
    for (let i = 0; i < 2; i++) await page.click('#launch-choices button:has-text("OpenCode")');
    assert.match(await page.textContent("#compare-warn"), /without your 2 uncommitted changes and files git ignores \(\.env, dist\/\)\./);
    await page.fill("#compare-prompt", "x".repeat(12000));
    assert.match(await page.getAttribute("#compare-go", "data-why"), /^The prompt is too long, by about \d+ characters\.$/);
    await page.fill("#compare-prompt", "Sort the rows");
    await page.selectOption('[data-model="0"]', "example/large-2");
    await page.click("#compare-go");
    await page.waitForFunction(() => document.getElementById("compare-why").textContent === "The repository changed");
    assert.deepEqual(sent[0].seen, ["7be41c09d2", 2]);
    assert.equal(await page.inputValue('[data-model="0"]'), "example/large-2"); // read again, the choices kept
  } finally { await api.close(); }
});

test("a repository offered under someone's /home is started from as it is, not as ~", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light");
    await page.route("**/api/side-by-side/repos", (r) => r.fulfill({ json: { repos: ["/home/shared/bakery"] } }));
    await page.click("#new-window"); await page.waitForSelector("#launch-choices button"); await page.click("#launch-several");
    await page.waitForFunction(() => document.getElementById("compare-dir").value === "/home/shared/bakery");
  } finally { await api.close(); }
});

test("a run opens at its name, Back returns to the list where it was left, and four stay in even rows", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, withRun((run, d) => {
      run.entries.push({ ...run.entries[0], model: "other/large-2" }); // its screen says the same of both
      Object.assign(run.entries[1], { model: null, ran: "example/large-2" }); // and of this one what would tell them apart
      d.runs = [...d.runs, ...Array.from({ length: 8 }, (_, i) => ({ ...run, id: `copy${i}` }))];
    }));
    const landing = (top) => page.evaluate((y) => { const l = document.getElementById("landing"); if (y != null) l.scrollTop = y; return l.scrollTop; }, top);
    await page.waitForSelector(".sbs-run");
    const left = await landing(500);
    assert.ok(left > 0);
    await page.evaluate(() => document.querySelectorAll(".sbs-run")[3].click());
    await page.waitForSelector(".sbs-entry");
    assert.equal(await landing(), 0);
    assert.deepEqual(await page.locator(".sbs-entry h3").allTextContents(), ["OpenCode · example/large-2", "OpenCode · Default model", "Codex · GPT Example", "OpenCode · other/large-2"]);
    const rows = async (width) => { await page.setViewportSize({ width, height: 900 }); // how many cards each row has, its buttons in line
      const at = await page.evaluate(() => [...document.querySelectorAll(".sbs-entry")].map((x) => [x.getBoundingClientRect().top, x.querySelector("[data-pick]").getBoundingClientRect().bottom].map(Math.round).join()));
      return [...new Set(at)].map((r) => at.filter((x) => x === r).length); };
    assert.deepEqual([await rows(1480), await rows(1100)], [[4], [2, 2]]);
    await page.setViewportSize(demo.PHONE);
    await page.click('[data-act="runs"]');
    assert.equal(await landing(), left);
  } finally { await api.close(); }
});

test("Compare these: a quick read, its failure, and an agent sent to review", { skip }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const errors = [], page = await api.open(demo.PHONE, "light", "#view=compare"), box = page.locator(".cmp"), act = (what) => box.locator(`[data-act="${what}"]`);
    page.on("pageerror", (e) => errors.push(e.message));
    await page.waitForSelector(".cmp");
    assert.match(await box.textContent(), /about a cent.*isn't told which agent is which/);
    // A call that failed says why, where it was asked, and can be asked again.
    await page.route("**/api/side-by-side/*/read", (r) => r.fulfill({ status: 409, json: { detail: "The quick read failed: down." } }), { times: 1 });
    await act("read").click();
    await page.waitForSelector(".cmp-failed");
    assert.equal(await page.textContent(".cmp-failed"), "The quick read failed: down.");
    await act("read").click();
    await page.waitForSelector(".cmp-pick");
    assert.equal(await page.locator(".cmp-failed").count(), 0);
    assert.equal(await act("read").count(), 0); // it is kept, and asked once
    // A phone gets the summary: who gave each answer, and who left nothing.
    assert.ok(await page.locator(".cmp-short").isVisible()); assert.ok(!await page.locator(".cmp-table").isVisible());
    assert.match((await page.locator(".cmp-said").allTextContents()).join("|"), /Large 2Before mapping rows\|Small 2After the split/);
    assert.match(await box.textContent(), /GPT Example left nothing to read/);
    // The sheet takes one agent: the last tapped, with its own models and accounts.
    const sent = [];
    await page.route("**/api/side-by-side/*/review", (r) => { sent.push(r.request().postDataJSON()); return sent.length > 1 ? r.fallback() : r.fulfill({ status: 409, json: { detail: "disk full" } }); });
    await act("review").click();
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    assert.equal(await page.textContent("#launch-title"), "Send to an agent");
    assert.equal(await page.textContent("#compare-go"), "Send to Claude");
    for (const id of ["#compare-prompt", "#compare-dir", "#launch-several", "[data-drop]"]) assert.ok(!await page.locator(id).first().isVisible(), id);
    await page.click('#launch-choices button:has-text("Codex")');
    await page.click('#launch-choices button:has-text("Claude")');
    assert.equal(await page.locator(".sbs-pick").count(), 1);
    await page.selectOption('[data-model="0"]', "example/large-2");
    await page.focus('[data-account="0"]'); await page.selectOption('[data-account="0"]', { label: "Personal" });
    await page.waitForFunction(() => document.activeElement.id === "compare-go"); // its row drawn anew: Send, as it has no Remove
    await page.click("#compare-go");
    await page.waitForFunction(() => document.getElementById("compare-why").textContent === "disk full");
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    await page.click("#compare-transcripts input");
    await page.click("#compare-go");
    await page.waitForSelector(".cmp-agent");
    const usual = { claude: "~/.claude", codex: "~/.codex" }, body = { launcher: "Claude", model: "example/large-2", account: "~/.claude-personal", usual };
    assert.deepEqual(sent, [{ ...body, transcripts: false }, { ...body, transcripts: true }]);
    assert.match(await page.textContent(".cmp-agent"), /Claude.*Working · reading transcripts too.*Open pane/s);
    assert.equal(await act("review").count(), 0);
    // New session is itself again afterwards.
    await page.evaluate(() => { location.hash = ""; });
    await page.click("#new-window"); await page.waitForSelector("#launch-choices button");
    assert.equal(await page.textContent("#launch-title"), "New session");
    assert.ok(await page.locator("#launch-several").isVisible()); assert.ok(!await page.locator("#compare-transcripts").isVisible());
    // A wide screen gets each answer under its agent, with the words it rests on.
    const wide = await api.open(demo.WIDE, "light", "#view=compare");
    await wide.waitForSelector(".cmp-table");
    assert.ok(!await wide.locator(".cmp-short").isVisible());
    assert.deepEqual(await wide.locator(".cmp-q").first().locator(".cmp-cells > div").allTextContents(), ["Before mapping rows“now drops blank lines before mapping rows”", "After the split“Blank rows are filtered out after the split”", "Nothing to read"]);
    assert.deepEqual(await wide.getByRole("columnheader").allTextContents(), ["", "Large 2", "Small 2", "GPT Example"]);
    assert.equal(await wide.getByRole("row", { name: /Is there a new test/ }).getByRole("cell").count(), 3);
    assert.deepEqual(errors, []);
  } finally { await api.close(); }
});

test("Compare these says why it can't, and when what it read has changed", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let change = () => {};
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, (page) => page.route("**/api/side-by-side", async (r) => { const d = await (await r.fetch()).json(); change(d, d.runs.find((x) => x.pick == null)); await r.fulfill({ json: d }); }));
    const again = async (f) => { change = f; await page.click('[data-act="refresh"]'); };
    const why = (act) => page.locator(`.cmp [data-act="${act}"]`).getAttribute("data-why");
    await again((d) => { d.quick = { unset: "Quick read needs a model key.", cents: null }; });
    await page.waitForFunction(() => /needs a model key/.test(document.querySelector(".cmp").textContent));
    assert.equal(await why("read"), "Quick read needs a model key."); assert.equal(await why("review"), "");
    await again((_, run) => { run.entries[1].pages = []; });
    await page.waitForFunction(() => /At least two/.test(document.querySelector('.cmp [data-act="review"]').dataset.why));
    assert.match(await why("read"), /At least two/);
    await again((_, run) => { run.read = { old: true, unread: [], cut: [0], opinion: null, findings: [{ kind: "some", question: "Was it <b>tested</b>?", point: "It was tested.", answers: [null, { answer: "Yes", quote: "a test" }, null] }] }; });
    await page.waitForFunction(() => /have changed since/.test(document.querySelector(".cmp").textContent));
    assert.match(await page.textContent(".cmp"), /Only the start of what .*Large 2 wrote was read/);
    assert.equal(await page.locator('.cmp [data-act="read"]').count(), 1);
    assert.equal(await page.locator(".cmp-q b b").count(), 0); // the model's words are text
    // A reviewer that went without a word leaves the way to send another; one with a page does not.
    const gone = { label: "Claude", icon: "claude", pane: "%999", birth: "1", started: 1, pages: [] };
    await again((_, run) => { run.review = { ...gone, exit: { code: 1, output: "not signed in" } }; });
    await page.waitForFunction(() => /not signed in/.test(document.querySelector(".cmp-agent")?.textContent));
    assert.equal(await page.locator('.cmp [data-act="review"]').count(), 1);
    await again((_, run) => { run.review = { ...gone, took: 240, pages: [{ title: "Which to keep", description: "The first.", href: "cost-breakdown/", at: 1, pending: false, thumb: null }] }; });
    await page.waitForSelector(".cmp-agent .sbs-pages a");
    assert.match(await page.textContent(".cmp-agent"), /Claude.*Done · 4m.*Which to keep.*The first\./s);
    assert.equal(await page.locator('.cmp [data-act="review"]').count(), 0);
  } finally { await api.close(); }
});

test("New comparison opens New session's sheet comparing, from the only run and from the list", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    for (const size of [demo.PHONE, demo.WIDE]) {
      const one = await api.open(size, "light", "#view=compare", undefined, withRun(only)), many = await api.open(size, "light", "#view=compare");
      await one.waitForSelector(".sbs-grid"); // the only run opens straight in, with no way back to a list
      assert.equal(await one.locator('[data-act="runs"]').count(), 0);
      await many.click('[data-act="runs"]'); await many.waitForSelector(".sbs-run");
      for (const page of [one, many]) {
        await page.click("#sbs-new");
        await page.waitForSelector("#launch-dialog.comparing[open]");
        assert.equal(await page.textContent("#launch-title"), "Compare agents");
        await page.close();
      }
    }
  } finally { await api.close(); }
});
