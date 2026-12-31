// New session's sheet: the agents are there as it opens, whatever the accounts take, and once
// a control can be tapped it stays where it is, so a tap never lands on an agent it was not
// aimed at. Needs the Makefile's Playwright; skipped without it. In WebKit too (Safari, the
// phone's browser) where it launches, or at PLAYWRIGHT_WEBKIT_WS.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const engines = { chromium: undefined, webkit: () => process.env.PLAYWRIGHT_WEBKIT_WS ? demo.webkit.connect(process.env.PLAYWRIGHT_WEBKIT_WS) : demo.webkit.launch() };
// Answers held back until let go, so no case turns on how fast the machine is.
function gate(url) {
  let go;
  const open = new Promise((r) => { go = r; });
  return { go, hold: (page) => page.route(url, async (route) => { await open; await route.fallback().catch(() => {}); }) };
}
// The app's own motion, which the demo turns off for its shots.
const move = async (page, reducedMotion = "no-preference") => {
  await page.emulateMedia({ reducedMotion });
  await page.evaluate(() => [...document.querySelectorAll("style")].filter((s) => s.textContent.includes("demo-still")).forEach((s) => s.remove()));
};
const both = (...prepares) => async (page) => { for (const p of prepares) await p(page); };
const launchers = (answer) => (page) => page.route("**/api/launchers*", (route) => answer(route));
const agents = (...labels) => ({ json: { launchers: labels.map((label) => ({ label, icon: label.toLowerCase(), provider: ["Claude", "Codex"].includes(label) ? label.toLowerCase() : "" })) } });

// From before the sheet opens, every frame: where each control that a tap would reach is
// (a control under the fold or the animation is not one), and when the first agent was.
const watch = (page) => page.evaluate(() => {
  const seen = window.seen = { at: null, agents: null, moved: [], through: 0, first: {} };
  document.getElementById("new-window").addEventListener("click", () => { seen.at = performance.now(); }, true);
  const frame = () => {
    const sheet = document.getElementById("launch-dialog");
    if (sheet.open) {
      const r = sheet.getBoundingClientRect(); // its heading: a click there never reaches what is behind
      if (!sheet.contains(document.elementFromPoint(r.x + r.width / 2, r.y + 30))) seen.through++;
    }
    for (const el of sheet.open ? sheet.querySelectorAll("button, select, input") : []) {
      const r = el.getBoundingClientRect(), hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      if (!r.width || !el.contains(hit)) continue;
      const id = el.id || el.textContent, at = [r.x, r.y, r.width, r.height].map(Math.round).join();
      if (el.closest("#launch-choices") && !el.disabled) seen.agents ??= Math.round(performance.now() - seen.at);
      seen.first[id] ??= at;
      if (seen.first[id] !== at) seen.moved.push(`${id}: ${seen.first[id]} then ${at}`);
    }
    seen.frame = requestAnimationFrame(frame);
  };
  frame();
});
const seen = (page) => page.evaluate(() => ({ ...window.seen, moved: [...new Set(window.seen.moved)] }));
// Every request out has been answered, and the app has had the answers: one asked after them,
// from the page, has come back too.
async function answered(page) {
  do await page.waitForTimeout(100); while (Number.isNaN(page.network()));
  await page.evaluate(async () => { await (await fetch("/api/version")).text(); await new Promise((r) => setTimeout(r)); });
}
const agent = (page, label) => page.locator("#launch-choices button", { hasText: label }).first();
const line = (page) => page.evaluate(() => { const el = document.getElementById("launch-error"); return [el.textContent, el.classList.contains("bad")]; });
const picked = (page) => page.evaluate(() => document.getElementById("launch-session").selectedOptions[0].textContent);
const posts = (page) => { const sent = []; page.on("request", (r) => { if (r.method() === "POST" && /windows|sessions|teleport/.test(r.url())) sent.push(r.postDataJSON()); }); return sent; };
const middle = async (page, selector) => { const r = await page.locator(selector).first().boundingBox(); return [r.x + r.width / 2, r.y + r.height / 2]; };

for (const [engine, browse] of Object.entries(engines)) test(`${engine}: New session`, { skip: !demo && "no Playwright" }, async (t) => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" }, browse).catch((e) => engine === "chromium" ? Promise.reject(e) : t.skip(`no ${engine}`));
  if (!api) return;
  const demoState = await (await fetch(`${api.base}/api/state`)).json();
  const state = (change) => (page) => { // the demo's, with `change` made to it; a long poll is left hanging
    const json = structuredClone(demoState);
    change(json);
    return page.route("**/api/state*", (route) => route.request().url().includes("v=") ? undefined : route.fulfill({ json }));
  };
  const step = (name, prepare, run, { viewport = demo.PHONE, hash = "" } = {}) => t.test(name, async () => {
    const page = await api.open(viewport, "light", hash, undefined, prepare);
    try { await run(page); } finally { await page.context().close(); }
  });
  try {
    for (const [size, viewport] of [["phone", demo.PHONE], ["wide", demo.WIDE]]) {
      const accounts = gate("**/api/accounts");
      await step(`${size}: the agents don't wait for the accounts, and nothing moves`, accounts.hold, async (page) => {
        await move(page); await watch(page);
        await page.click("#new-window");
        await page.waitForFunction(() => window.seen.agents !== null, null, { timeout: 6000 }); // under the app's own 8 s on the accounts
        accounts.go();
        await page.waitForTimeout(1000);
        const { agents, moved, through } = await seen(page);
        t.diagnostic(`${engine} ${size}: first agent after ${agents} ms`);
        assert.deepEqual([moved, through], [[], 0]);
      }, { viewport });
    }

    const list = gate("**/api/launchers*");
    await step("lists not in yet: nothing to tap but the close button, then everything at once, in place", list.hold, async (page) => {
      await move(page); await watch(page);
      await page.click("#new-window");
      await page.waitForTimeout(500);
      assert.deepEqual(await line(page), ["Loading agents...", false]);
      assert.deepEqual(Object.keys((await seen(page)).first), ["close-launch"]);
      list.go();
      await agent(page, "Claude").waitFor();
      await page.waitForTimeout(500);
      assert.deepEqual((await seen(page)).moved, []);
      assert.deepEqual(await line(page), ["", false]);
    });

    let newer;
    await step("a refresh that changes the list leaves an open sheet alone", launchers(async (route) => {
      if (newer) await newer;
      await route.fulfill(newer ? agents("Shell", "Claude") : agents("Claude", "Codex", "Shell"));
    }), async (page) => {
      const labels = () => page.locator("#launch-choices strong").allTextContents();
      await page.click("#new-window"); await agent(page, "Codex").waitFor(); await page.click("#close-launch");
      await answered(page);
      let go;
      newer = new Promise((r) => { go = r; });
      await page.click("#new-window");
      const before = await labels();
      assert.equal(before.length, 3);
      go(); await answered(page);
      assert.deepEqual(await labels(), before);
      await page.click("#close-launch"); await page.click("#new-window");
      assert.deepEqual(await labels(), ["Shell", "Claude"]);
    });

    await step("with motion reduced, a tap counts at once", undefined, async (page) => {
      await move(page, "reduce");
      await page.click("#new-window"); await agent(page, "Claude").waitFor(); await page.click("#close-launch"); // the list is in
      assert.ok(await page.evaluate(() => {
        document.getElementById("new-window").click();
        const el = document.querySelector("#launch-choices button"), r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      }));
    });

    const held = gate("**/api/accounts");
    await step("a teleport dropped after a failed load leaves the failure said", both(held.hold, launchers((route) => route.fulfill({ status: 500, json: {} }))), async (page) => {
      await page.click("#new-window");
      await agent(page, "Try again").waitFor();
      await page.fill("#teleport-id", "session_01ExampleSeedPlanner"); await page.press("#teleport-id", "Enter");
      assert.deepEqual(await line(page), ["Checking the accounts...", false]);
      const sent = posts(page);
      await page.fill("#teleport-id", "session_01ExampleOtherPlanner");
      assert.deepEqual(await line(page), ["Could not load the agents.", true]);
      held.go(); await answered(page);
      assert.equal(await page.locator(".acct-pick").count(), 0);
      assert.deepEqual(sent, []);
    });

    let phase = "offer";
    await step("an installed agent is there on the very next open once its installer is done", both(launchers((route) => route.fulfill({ json: {
      launchers: agents(...phase === "done" ? ["Claude", "Gemini"] : ["Claude"]).json.launchers,
      more: phase === "offer" ? [{ name: "gemini", label: "Gemini", desc: "An agent", icon: "/tmux-logomark.svg", source: "npm", command: "npm i gemini" }] : [] } })),
    (page) => page.route("**/api/agents/gemini/install", (route) => route.fulfill({ json: { ok: true, pane_id: "%9" } }))), async (page) => {
      await page.click("#new-window");
      await page.click("#launch-more > summary"); await page.click("#launch-more details summary");
      phase = "busy"; // the server offers neither its Install nor its launcher while it runs
      await page.click("#launch-more details[open] > button");
      await page.waitForFunction(() => location.hash.includes("terminal"));
      await page.evaluate(() => { location.hash = ""; });
      await page.click("#new-window"); await agent(page, "Claude").waitFor();
      assert.equal(await agent(page, "Gemini").count(), 0);
      await page.click("#close-launch");
      phase = "done";
      await page.click("#new-window");
      await agent(page, "Gemini").waitFor({ timeout: 5000 });
    });

    let down = true;
    await step("a failed load says so and can be tried again", launchers((route) => down ? route.fulfill({ status: 500, json: {} }) : route.fulfill(agents("Shell", "Claude"))), async (page) => {
      await page.click("#new-window");
      await agent(page, "Try again").waitFor();
      assert.deepEqual(await line(page), ["Could not load the agents.", true]);
      const where = () => Promise.all(["#close-launch", "#launch-session"].map((s) => page.locator(s).boundingBox()));
      const before = await where();
      await page.selectOption("#launch-session", "ci");
      assert.deepEqual(await where(), before); // the same form keeps the size the loading rows had
      assert.deepEqual(await line(page), ["Could not load the agents.", true]);
      assert.equal(await page.evaluate(() => { const r = document.getElementById("launch-error").getBoundingClientRect(); return document.elementFromPoint(r.x + 5, r.bottom + 10).id; }), "launch-error"); // nothing under it takes a tap
      down = false;
      const sent = posts(page);
      // A double tap whose second lands once the list is in: both made now, so they stay one
      // double tap (an event's time is when it was made) however long the list takes.
      const second = await page.evaluate(([x, y]) => new Promise((done, fail) => {
        const tap = () => [["pointerdown", PointerEvent], ["click", MouseEvent]].map(([type, C]) => new C(type, { bubbles: true, cancelable: true, clientX: x, clientY: y, detail: 1 }));
        const send = (events) => { const el = document.elementFromPoint(x, y); events.forEach((e) => el.dispatchEvent(e)); return el.textContent; };
        const [first, next] = [tap(), tap()];
        const seen = new MutationObserver(() => { if (document.querySelector("#launch-choices button img")) { seen.disconnect(); done(send(next)); } });
        seen.observe(document.getElementById("launch-choices"), { childList: true });
        setTimeout(() => { seen.disconnect(); fail(new Error("the retried list never came")); }, 5000);
        send(first);
      }), await middle(page, "#launch-choices button"));
      assert.match(second, /Shell/);
      await page.waitForTimeout(300);
      assert.deepEqual(sent, []);
      assert.deepEqual(await line(page), ["", false]);
    });

    await step("opens on no session until one is known, then on the last one looked at", undefined, async (page) => {
      const sent = posts(page);
      await page.evaluate(() => localStorage.removeItem("tmuxrc-last-session"));
      await page.click("#new-window");
      assert.equal(await picked(page), "Choose a session");
      await agent(page, "Claude").click();
      assert.deepEqual(await line(page), ["Choose a session first.", true]);
      assert.deepEqual(sent, []);
      const last = await page.evaluate(() => document.getElementById("launch-session").options[3].value);
      await page.evaluate((s) => localStorage.setItem("tmuxrc-last-session", s), last);
      await page.click("#close-launch"); await page.click("#new-window");
      assert.equal(await picked(page), last);
    });
    await step("a pane looked at sets the session, in the list too", undefined, async (page) => {
      const session = await page.evaluate(async () => (await (await fetch("/api/state")).json()).panes.find((p) => p.pane_id === "%9").session);
      assert.notEqual(session, "shop-api"); // what the demo starts on
      await page.waitForFunction((s) => localStorage.getItem("tmuxrc-last-session") === s, session);
      await page.click("#back"); await page.click("#new-window");
      assert.equal(await picked(page), session);
    }, { hash: "#pane=%259" });
    await step("one session is picked", state((s) => { const { session } = s.panes.find((p) => p.session !== "shop-api"); s.panes = s.panes.filter((p) => p.session === session); }), async (page) => {
      await page.click("#new-window");
      assert.notEqual(await picked(page), "Choose a session");
      assert.equal(await page.locator("#launch-new").isVisible(), false);
    });
    await step("none: the form for a new one", state((s) => { s.panes = []; }), async (page) => {
      await page.click("#new-window");
      assert.equal(await picked(page), "New session…");
      await agent(page, "Claude").waitFor();
      assert.equal(await page.locator("#launch-new").isVisible(), true);
    });
    const heron = gate("**/api/launchers?machine=heron");
    await step("another machine's agents are its own, and while they load another can be picked", both(state((s) => {
      s.machines = [{ name: "kestrel", online: true }, { name: "heron", online: true }];
      s.panes.push({ ...s.panes[0], pane_id: "heron:%1", session: "heron:docs" }, { ...s.panes[0], pane_id: "heron:%2", session: "heron:site" });
    }), launchers((route) => route.fulfill(route.request().url().includes("heron") ? agents("OpenCode") : agents("Claude", "Shell"))), heron.hold), async (page) => {
      await page.waitForTimeout(500);
      await page.click("#new-window");
      await page.selectOption("#launch-session", "heron:docs");
      assert.deepEqual(await line(page), ["Loading agents...", false]);
      await page.selectOption("#launch-session", "shop-api");
      assert.equal(await agent(page, "Claude").isVisible(), true);
      const at = async () => (await page.locator("#launch-session").boundingBox()).y;
      await page.selectOption("#launch-session", "heron:site");
      const y = await at();
      await page.selectOption("#launch-session", "heron:docs");
      assert.deepEqual(await line(page), ["Loading agents...", false]);
      heron.go();
      await agent(page, "OpenCode").waitFor();
      assert.equal(await at(), y);
      assert.deepEqual(await page.locator("#launch-choices strong").allTextContents(), ["OpenCode"]);
      const sent = posts(page);
      await agent(page, "OpenCode").click();
      await page.waitForFunction(() => !document.getElementById("launch-dialog").open);
      assert.equal(sent[0].session, "heron:docs");
    });

    const dropped = gate("**/api/accounts");
    await step("a pick still waiting for the accounts is dropped when the form changes", dropped.hold, async (page) => {
      const sent = posts(page);
      await page.click("#new-window");
      await agent(page, "Claude").click();
      await page.selectOption("#launch-session", "ci");
      assert.deepEqual(await line(page), ["", false]);
      dropped.go(); await answered(page);
      assert.equal(await page.locator(".acct-pick").count(), 0);
      assert.deepEqual(sent, []);
    });
    const comparing = gate("**/api/accounts");
    await step("a pick still waiting for the accounts is dropped by a switch to Compare agents", comparing.hold, async (page) => {
      const sent = posts(page);
      await page.click("#new-window");
      await agent(page, "Claude").click();
      await page.click("#launch-several");
      assert.deepEqual(await line(page), ["", false]);
      comparing.go(); await answered(page);
      assert.equal(await page.locator(".acct-pick").count(), 0);
      assert.ok(await page.evaluate(() => document.getElementById("launch-dialog").open));
      assert.deepEqual(sent, []);
    });
    const slow = gate("**/api/accounts");
    await step("Claude picked before the accounts are in asks for one, and opens nothing", slow.hold, async (page) => {
      const sent = posts(page);
      await page.click("#new-window");
      await agent(page, "Claude").click();
      assert.deepEqual(await line(page), ["Checking the accounts...", false]);
      const where = () => page.locator("#close-launch").boundingBox();
      const before = await where();
      slow.go();
      await page.waitForSelector(".acct-pick");
      assert.deepEqual(await where(), before); // the shorter account step leaves the sheet as it was
      assert.deepEqual(sent, []);
    });
    await step("a double tap in Compare agents adds no other agent the first pick moved under it", undefined, async (page) => {
      await page.click("#new-window"); await agent(page, "Claude").waitFor(); await page.click("#launch-several");
      await page.addStyleTag({ content: "#launch-dialog * { overflow-anchor: none }" }); // as where the sheet does not scroll: a pick pushes the rows down
      const aimed = page.locator("#launch-choices button:not([data-solo])").nth(2), name = await aimed.getAttribute("data-label");
      const picked = await page.evaluate(([x, y]) => {
        const tap = () => { const el = document.elementFromPoint(x, y); for (const [type, C] of [["pointerdown", PointerEvent], ["click", MouseEvent]]) el.dispatchEvent(new C(type, { bubbles: true, cancelable: true, clientX: x, clientY: y, detail: 1 })); };
        tap(); tap();
        return [...document.querySelectorAll(".sbs-pick b")].map((b) => b.textContent);
      }, await middle(page, "#launch-choices button:not([data-solo]) >> nth=2"));
      assert.ok(picked.length && picked.every((label) => label === name), `${name}: ${picked}`);
    }, { viewport: demo.WIDE });
    await step("a press that slides onto an agent, or a double tap that reaches one, opens nothing", undefined, async (page) => {
      const sent = posts(page);
      await page.click("#new-window");
      const shell = await middle(page, "#launch-choices button:last-child");
      // The press on the dropdown, and the click on what has since slid under the finger.
      const ends = ([x, y], selector, gap) => page.evaluate(([x, y, selector, gap]) => {
        const last = document.querySelector("#launch-choices button:last-child"), fire = (el, type, C) => el.dispatchEvent(new C(type, { bubbles: true, cancelable: true, clientX: x, clientY: y, detail: 1 }));
        fire(document.querySelector(selector), "pointerdown", PointerEvent);
        if (gap) { fire(document.querySelector(selector), gap, gap === "click" ? MouseEvent : PointerEvent); fire(last, "pointerdown", PointerEvent); }
        fire(last, "click", MouseEvent);
      }, [x, y, selector, gap]);
      await ends(shell, "#launch-session");
      await ends(shell, "#launch-sub", "click");
      await page.waitForTimeout(300);
      assert.deepEqual(sent, []);
      await ends(shell, "#launch-sub", "pointercancel"); // a scroll, then a tap there: it opens
      await page.waitForFunction(() => !document.getElementById("launch-dialog").open);
      assert.equal(sent.length, 1);
    });
  } finally { await api.close(); }
});
