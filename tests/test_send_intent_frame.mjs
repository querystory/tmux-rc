// The viewer's send sheet names the page the viewer opened, so only that document may ask.
// Page A hands whatever it holds (once, a token) to page B in a link's fragment, and B posts
// it back before its own load: no sheet may open in A's name. Needs the Makefile's Playwright
// (make screenshots installs it); skipped without it. In WebKit too (Safari, the phone's browser)
// where it launches, or at PLAYWRIGHT_WEBKIT_WS (a `playwright run-server`, for a host WebKit
// can't run on).
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const SANDBOX = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; form-action 'none'; connect-src 'none'"; // openbus/scratch.py

const engines = { chromium: undefined, webkit: () => process.env.PLAYWRIGHT_WEBKIT_WS ? demo.webkit.connect(process.env.PLAYWRIGHT_WEBKIT_WS) : demo.webkit.launch() };
for (const [engine, browse] of Object.entries(engines))
test(`${engine}: a page the viewer's page navigates to can't ask in its name`, { skip: !demo && "no Playwright" }, async (t) => {
  const api = await demo.startDemo(undefined, {}, browse).catch((e) => engine === "chromium" ? Promise.reject(e) : t.skip(`no ${engine}`));
  if (!api) return;
  try {
    const ask = (token) => `parent.postMessage({ intent: "send", pane: "%1", text: "merge #12", token: ${token} }, "*")`; // the demo fleet's first claude pane
    const pages = { // synthetic pages, served as the daemon serves scratch
      "a.html": `<script>let t = ""; addEventListener("message", (e) => { t = e.data?.token || t; });
        addEventListener("load", () => setTimeout(() => { location = "b.html#" + t; }, 1500));</script>A`, // once the app has its panes
      "b.html": `<script>${ask("location.hash.slice(1)")}</script><img src="slow.png">B`, // asks before its load
      "c.html": `<script>addEventListener("load", () => setTimeout(() => ${ask("undefined")}, 1500)); addEventListener("message", (e) => e.data?.token && ${ask("e.data.token")});</script>C`,
    };
    const open = (name) => api.open(demo.WIDE, "dark", `#view=scratch&open=/scratch/t/${name}`, undefined, async (page) => {
      await page.route("**/scratch/t/*", async (route) => {
        const name = new URL(route.request().url()).pathname.split("/").pop();
        if (name === "slow.png") await new Promise((r) => setTimeout(r, 1500));
        await route.fulfill({ contentType: "text/html", headers: { "content-security-policy": SANDBOX }, body: pages[name] || "" });
      });
    });
    const sheet = (page) => page.evaluate(() => document.getElementById("send-dialog").open && document.getElementById("send-where").textContent);

    const a = await open("a.html");
    await a.waitForTimeout(4500); // A loads and navigates, and B asks and loads
    assert.equal(await a.evaluate(() => document.querySelector("#scratch-viewer iframe").loads), 2); // A, then B
    assert.equal(await sheet(a), false);
    const c = await open("c.html"); // the page opened asks for itself: the sheet names it
    await c.waitForFunction(() => document.getElementById("send-dialog").open);
    assert.match(await sheet(c), /Asked by \/scratch\/t\/c\.html\./);
  } finally { await api.close(); }
});

for (const [button, snooze] of [["send-go"], ["send-edit"], ["send-go", { until: null }]])
test(`a pane that shows a picker while the sheet is up gets no line (${button}${snooze ? ", snoozed" : ""})`, { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let style = "text", subject = "", version = 100, sent = 0;
    const page = await api.open(demo.WIDE, "light", "#view=scratch&open=/scratch/t/", undefined, async (page) => {
      await page.route("**/scratch/t/*", (route) => route.fulfill({ contentType: "text/html", headers: { "content-security-policy": SANDBOX },
        body: `<script>addEventListener("load", () => setTimeout(() => parent.postMessage({ intent: "send", pane: "%1", text: "merge #12", asked: "${button === "send-go" ? "Rebase?" : "Merge?"}" }, "*"), 1500));</script>` }));
      await page.route("**/api/panes/*/compose", (route) => { sent++; return route.fulfill({ json: { ok: true } }); });
      await page.route("**/api/state*", async (route) => {
        const { panes, ...state } = await (await fetch(`${new URL(route.request().url()).origin}/api/state`)).json();
        Object.assign(panes.find((p) => p.pane_id === "%1"), { activity: "waiting", waiting_on: "user", snooze, question: { prompt: "Merge?", subject, answer_style: style } });
        await new Promise((r) => setTimeout(r, 200)); // the long poll, answered at once
        await route.fulfill({ json: { ...state, panes, version: version++ } }).catch(() => {}); // page gone
      });
    });
    const go = page.locator("#send-go"), warning = page.locator("#send-changed");
    await page.waitForFunction(() => document.getElementById("send-dialog").open && !document.getElementById("send-go").disabled);
    // The app asks for the state again only once it has read the last: the third from now is proof.
    const read = async () => {
      for (const at = version, until = Date.now() + 10000; version < at + 3;) {
        assert.ok(Date.now() < until, "the app stopped asking for the state");
        await page.waitForTimeout(50);
      }
    };
    assert.equal(await warning.isVisible(), button === "send-go"); // asked for another question than it shows
    if (button === "send-go") {
      subject = "the other branch"; await read();
      await go.click(); // the same words about something else: shown again, saying both
      await page.waitForFunction(() => document.getElementById("send-changed").textContent.includes("after you tapped"));
      assert.match(await warning.textContent(), /^Its question has changed since this page was made\. What it asks changed after/);
      await page.waitForFunction(() => !document.getElementById("send-go").disabled);
    }
    style = "cursor"; await read(); // behind the sheet
    await page.click(`#${button}`);
    if (button === "send-edit") { // it opens the pane, with nothing drafted for its Send to paste
      await page.waitForFunction(() => location.hash.includes("pane=%251"));
      await page.waitForTimeout(500);
      assert.equal(await page.locator("#reply").textContent(), "");
      return;
    }
    await warning.waitFor();
    assert.match(await warning.textContent(), /choices to pick from/);
    await page.waitForTimeout(700); // past the half second Send waits in any case
    assert.equal(await go.isDisabled(), true);
    style = "text"; await read(); // the choice was made in the terminal: a sheet that said "Open the pane" still only opens it
    await page.click("#send-edit");
    await page.waitForFunction(() => location.hash.includes("pane=%251"));
    await page.waitForTimeout(500);
    assert.equal(await page.locator("#reply").textContent(), "");
    assert.equal(sent, 0);
  } finally { await api.close(); }
});

// The Help page (openbus/help_page.js) hears which panes its buttons name have moved on: a
// decision is answered once all of them have, however they were answered.
test("a decision whose panes all moved on reads as answered", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const prompts = { "%1": "Merge?", "%2": "Merge?" };
    let version = 100;
    const { readFileSync } = await import("node:fs");
    // A button sends to a pane; a waiting pane with none (a picker, say) is named as a session.
    const send = (pane, i) => `<a class="${i ? "ses" : "send"}" data-pane="${pane}" data-asked="Merge?" data-birth="">Go</a>`;
    const dec = (id, ...panes) => `<article class="dec" id="d-${id}"><span class="wt">Waiting 2h</span>${panes.map(send).join("")}</article><div id="n-${id}"></div>`;
    const page = await api.open(demo.WIDE, "light", "#view=scratch&open=/scratch/help/", undefined, async (page) => {
      await page.route("**/scratch/help/*", (route) => route.fulfill({ contentType: "text/html", headers: { "content-security-policy": SANDBOX },
        body: `${dec("one", "%1")}${dec("two", "%1", "%2")}<script>${readFileSync(new URL("../openbus/help_page.js", import.meta.url), "utf8")}</script>` }));
      await page.route("**/api/state*", async (route) => {
        const { panes, ...state } = await (await fetch(`${new URL(route.request().url()).origin}/api/state`)).json();
        for (const [id, prompt] of Object.entries(prompts)) Object.assign(panes.find((p) => p.pane_id === id), prompt ? { activity: "waiting", waiting_on: "user", question: { prompt } } : { activity: "running", question: null });
        await new Promise((r) => setTimeout(r, 200));
        await route.fulfill({ json: { ...state, panes, version: version++ } }).catch(() => {});
      });
    });
    const frame = page.frameLocator("#scratch-viewer iframe"), states = () => frame.locator(".dec").evaluateAll((all) => all.map((d) => `${d.className} ${d.querySelector(".wt").textContent}`));
    await page.waitForTimeout(1500);
    assert.deepEqual(await states(), ["dec Waiting 2h", "dec Waiting 2h"]);
    prompts["%1"] = ""; // answered, in the terminal or anywhere
    await frame.locator("#n-one.done").waitFor({ state: "attached", timeout: 5000 });
    assert.deepEqual(await states(), ["dec done Answered", "dec Waiting 2h"]); // %2 still asks
    prompts["%2"] = null;
    await frame.locator("#n-two.done").waitFor({ state: "attached", timeout: 5000 });
    assert.deepEqual(await states(), ["dec done Answered", "dec done Answered"]);
    prompts["%1"] = "Merge?"; // it asks the same again: open again
    await frame.locator("#n-one:not(.done)").waitFor({ state: "attached", timeout: 5000 });
    assert.deepEqual(await states(), ["dec Waiting 2h", "dec Waiting 2h"]); // both wait on %1 again
  } finally { await api.close(); }
});

// A decision reads Snoozed only while every session it still waits on is snoozed, those its
// buttons send to included, and waits again when either wakes.
test("a decision is snoozed only while all its waiting sessions are", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const snoozed = { "%1": false, "%2": false };
    let version = 100;
    const { readFileSync } = await import("node:fs");
    const link = (cls, pane) => `<a class="${cls}" href="/m/#pane=${encodeURIComponent(pane)}" data-pane="${pane}" data-asked="Merge?" data-birth="" data-ask="ask-${pane}">Go</a>`;
    // the page notes each snooze status it hears, so the test knows which one it has shown
    const heard = "<script>addEventListener('message', ({ data }) => { if (data?.snoozed) document.body.dataset.heard = data.snoozed.join(); });</script>";
    const page = await api.open(demo.WIDE, "light", "#view=scratch&open=/scratch/help/", undefined, async (page) => {
      await page.route("**/scratch/help/*", (route) => route.fulfill({ contentType: "text/html", headers: { "content-security-policy": SANDBOX },
        body: `<article class="dec" id="d-one"><span class="wt">Waiting 2h</span>${link("btn alt snz", "%1")}${link("send", "%2")}</article><div id="n-one"></div>${heard}<script>${readFileSync(new URL("../openbus/help_page.js", import.meta.url), "utf8")}</script>` }));
      await page.route("**/api/state*", async (route) => {
        const { panes, ...state } = await (await fetch(`${new URL(route.request().url()).origin}/api/state`)).json();
        for (const [id, on] of Object.entries(snoozed)) Object.assign(panes.find((p) => p.pane_id === id), { title: `session ${id}`, activity: "waiting", waiting_on: "user", question: { prompt: "Merge?" }, ask_id: `ask-${id}`, snooze: on ? { until: null } : null });
        await new Promise((r) => setTimeout(r, 200));
        await route.fulfill({ json: { ...state, panes, version: version++ } }).catch(() => {});
      });
    });
    const frame = page.frameLocator("#scratch-viewer iframe"), label = () => frame.locator(".wt").textContent();
    const hears = (value) => frame.locator(`body[data-heard="${value}"]`).waitFor({ state: "attached", timeout: 5000 });
    const becomes = async (text) => { for (const until = Date.now() + 5000; await label() !== text;) { assert.ok(Date.now() < until, `never read ${text}`); await page.waitForTimeout(100); } };
    await hears("false,false");
    assert.equal(await label(), "Waiting 2h");
    await frame.locator(".snz").click(); // the app's own sheet opens, on the pane the link names
    await page.waitForFunction(() => document.getElementById("snooze-dialog").open);
    assert.match(await page.locator("#snooze-what").textContent(), /^session %1 /);
    assert.equal(await page.evaluate(() => location.hash.includes("pane=")), false); // not the session
    await page.keyboard.press("Escape");
    snoozed["%1"] = true; await hears("true,false");
    assert.equal(await label(), "Waiting 2h"); // %2, named only by a button, still asks
    snoozed["%2"] = true; await becomes("Snoozed");
    snoozed["%1"] = false; await becomes("Waiting 2h"); // one woke
  } finally { await api.close(); }
});

test("only Catch up's page hears which panes moved on", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const heard = async (folder) => {
      const page = await api.open(demo.WIDE, "light", `#view=scratch&open=/scratch/${folder}/`, undefined, async (page) => {
        await page.route(`**/scratch/${folder}/*`, (route) => route.fulfill({ contentType: "text/html", headers: { "content-security-policy": SANDBOX },
          body: `<p>-</p><script>addEventListener("message", (e) => { if (e.data?.moved) document.querySelector("p").textContent = "heard"; });
            setInterval(() => parent.postMessage({ watch: [{ pane: "%1", asked: "a guess" }] }, "*"), 200);</script>` }));
      });
      const said = page.frameLocator("#scratch-viewer iframe").locator("p");
      await said.waitFor();
      await page.waitForTimeout(3000);
      return said.textContent();
    };
    assert.deepEqual([await heard("help"), await heard("t")], ["heard", "-"]);
  } finally { await api.close(); }
});
