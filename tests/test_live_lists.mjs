// A list that changes on its own: what moved slides there, what is new slides in, and a tap on
// something that just moved under the finger does nothing. Needs the Makefile's Playwright.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch((e) => { if (process.env.NEED_BROWSER) throw e; return null; }); // CI's job for these must not skip them
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

// In the page: every slide of an item as it starts, and a tap on what `find` gives, in the very frame it
// first gives something (so within the hold, however slow the machine). Whether its press, or its click, got through.
const watch = () => {
  window.tapWhen = (find, click = true, spot) => new Promise((done, failed) => {
    setTimeout(() => failed(new Error(`never came: ${find}`)), 8000);
    const look = () => {
      const el = find();
      if (!el) return requestAnimationFrame(look);
      let pressed = false;
      document.addEventListener("pointerdown", () => { pressed = true; }, { once: true });
      const r = el.getBoundingClientRect(), hit = document.elementFromPoint(...spot || [r.x + r.width / 2, r.y + r.height / 2]);
      if (!el.contains(hit)) return failed(new Error(`a finger there would hit ${hit?.outerHTML.slice(0, 120)}`));
      const [clientX, clientY] = spot || [r.x + r.width / 2, r.y + r.height / 2], at = { bubbles: true, cancelable: true, detail: 1, clientX, clientY };
      for (const type of click ? ["pointerdown", "click"] : ["pointerdown"]) if (hit.dispatchEvent(new PointerEvent(type, at)) && type === "click") pressed = true;
      done(pressed);
    };
    look();
  });
  const animate = Element.prototype.animate;
  window.ran = [];
  Element.prototype.animate = function (frames, options) {
    window.ran.push({ pane: this._p?.pane_id, id: this.id, from: frames[0]?.transform, outline: !!frames.outline });
    return animate.call(this, frames, options);
  };
};

// `sent`: what was posted to a pane, but for opening it. `fleet` gives the panes of each state, `t` ms into the page.
async function open(viewport, hash, reducedMotion, fleet, setup) {
  const api = await demo.startDemo();
  try { return { api, ...await opened(api, viewport, hash, reducedMotion, fleet, setup) }; } catch (e) { await api.close(); throw e; }
}
async function opened(api, viewport, hash, reducedMotion, fleet, setup = () => {}) {
  const state = await (await fetch(`${api.base}/api/state`)).json(), sent = [];
  let version = 100;
  const asking = state.panes.filter((p) => p.question?.options?.length > 1 && p.activity === "waiting"), idle = state.panes.filter((p) => p.activity === "idle" && !p.question);
  const page = await api.open(viewport, "light", hash, undefined, async (page) => {
    await page.emulateMedia({ reducedMotion });
    await page.addInitScript(watch);
    await page.route("**/api/state*", async (route) => { await pause(60); version++; await route.fulfill({ json: { ...state, version, panes: fleet(state.panes, { asking: asking[0], idle, n: version }) } }).catch(() => {}); });
    page.on("request", (r) => { if (r.method() === "POST" && /\/api\/panes\/(?!.*\/select$)/.test(r.url())) sent.push(r.url()); });
    await setup(page);
  });
  const card = (id) => page.locator("#side-list > *, #pane-list > *").filter({ has: page.locator(`a[href*="${encodeURIComponent(id)}"]`) });
  const middle = async (what) => { const b = await what.boundingBox(); return [b.x + b.width / 2, b.y + b.height / 2]; };
  return { page, state, sent, asking: asking[0], idle, answer: card(asking[0].pane_id).locator(".sb-replies button").first(), middle };
}

// A finger put down on an element, or lifted from it.
const finger = (on, type) => on.evaluate((el, type) => { el.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, detail: 1 })); }, type);
for (const [name, viewport, hash, list, reducedMotion] of [["wide", "WIDE", "", "#side-list", "no-preference"],
  ["phone", "PHONE", "#filter=attention", "#pane-list", "no-preference"], ["reduced motion", "WIDE", "", "#side-list", "reduce"]])
  test(`${name}: a pane that starts asking is seen to move, and what it displaced takes no tap`, { skip: !demo && "no Playwright" }, async () => {
    let on = false; // whether another pane asks too, newest and so above the first
    const { api, page, sent, asking, idle: [quiet], answer, middle } = await open({ ...demo[viewport], height: 1600 }, hash, reducedMotion, (panes, { asking, idle: [quiet] }) =>
      panes.map((p) => on && p === quiet ? { ...asking, pane_id: p.pane_id, birth: p.birth, title: p.title, state_since: Date.now() / 1000 + 1e6 } : p));
    const shifted = () => page.waitForFunction(() => window.ran.length, null, { polling: "raf" });
    try {
      await answer.waitFor();
      await pause(3500); // its pull requests are in, and it is no longer loading
      await page.evaluate(() => window.ran.splice(0));
      await pause(300);
      const middle = async () => { const b = await answer.boundingBox(); return [b.x + b.width / 2, b.y + b.height / 2]; };
      const [x, y] = await middle();
      assert.deepEqual(await page.evaluate(() => window.ran.splice(0)), [], "polls that change nothing move nothing");

      // A finger down on the answer as another card takes its place, lifted there.
      const touch = await page.context().newCDPSession(page), finger = (type) => touch.send("Input.dispatchTouchEvent", { type, touchPoints: type === "touchEnd" ? [] : [{ x, y }] });
      await finger("touchStart");
      on = true;
      await shifted();
      const ran = await page.evaluate(() => window.ran.splice(0));
      if (reducedMotion === "reduce") assert.ok(ran.every((r) => r.outline), `nothing travels: ${JSON.stringify(ran)}`);
      else assert.match(ran.find((r) => r.pane === asking.pane_id)?.from || "", /^translate\(0px, -\d/, "the card slides down from where it was");
      assert.ok(ran.some((r) => r.pane === quiet.pane_id), "the new one shows it is new");
      await pause(300);
      await finger("touchEnd");
      await pause(100);
      assert.deepEqual([sent, new URL(page.url()).hash], [[], hash], "the lifted finger answered or opened the card that came under it");

      // A tap on it as it moves back does nothing either; at rest, it answers.
      await pause(400);
      const from = (await answer.boundingBox()).y;
      on = false;
      await page.evaluate(([sel, gone, id, from]) => {
        const node = (id) => [...document.querySelectorAll(sel)].find((n) => n._p?.pane_id === id);
        return tapWhen(() => {
          const b = node(id).querySelector(".sb-replies button"), r = b.getBoundingClientRect();
          return !node(gone)?.matches(".sb-card, .pane-card") && Math.abs(r.y - from) >= r.height && b; // seen to move
        });
      }, [`${list} > *`, quiet.pane_id, asking.pane_id, from]);
      await pause(100);
      assert.deepEqual([sent, new URL(page.url()).hash], [[], hash], "a tap on a moving answer was taken");
      await pause(600);
      await page.mouse.click(...await middle());
      await pause(150);
      assert.equal(sent.length, 1, "at rest it answers");
    } finally { await api.close(); }
  });

for (const reducedMotion of ["no-preference", "reduce"]) {
  test(`${reducedMotion}: what stays put takes a tap at any moment while the list keeps changing under it`, { skip: !demo && "no Playwright" }, async () => {
    // Every state swaps the last panes, so something slides on nearly every one.
    const { api, page, sent, answer, middle } = await open({ ...demo.WIDE, height: 1600 }, "", reducedMotion, (panes, { idle, n }) => panes.map((p) => p === idle[0] ? { ...p, state_since: p.state_since + (n % 2 ? 1e6 : -1e6), activity: n % 2 ? "running" : "idle" } : p));
    try {
      await answer.waitFor(); await pause(3500); // well past loading
      assert.ok(await page.evaluate(() => window.ran.length) > (reducedMotion === "reduce" ? 0 : 5), "the list does keep changing");
      const reply = page.locator("#side-list .sb-card").first().getByRole("button", { name: "Snooze" }), at = await middle(reply);
      let taken = 0;
      await page.exposeFunction("took", () => { taken++; });
      await reply.evaluate((el) => el.addEventListener("click", (e) => { e.stopPropagation(); window.took(); }, true));
      for (let i = 0; i < 12; i++) { await page.mouse.click(...at); await pause(70); }
      assert.equal(taken, 12);
      assert.deepEqual(sent, []);
    } finally { await api.close(); }
  });

  test(`${reducedMotion}: scrolled as the list changes, what is still there takes a tap`, { skip: !demo && "no Playwright" }, async () => {
    let gone;
    const { api, page } = await open({ ...demo.WIDE, height: 1200 }, "", reducedMotion, (panes) => panes.filter((p) => p.pane_id !== gone));
    try {
      await page.locator("#side-list .sb-row").first().waitFor(); await pause(3500);
      const [id, under] = await page.locator("#side-list .sb-row").evaluateAll((rows) => rows.slice(0, 2).map((n) => n._p.pane_id));
      await page.evaluate(() => { document.querySelector("#sb-scroll").scrollTop = 600; });
      gone = under; // everything below the first row moves up
      await page.waitForFunction((id) => ![...document.querySelectorAll("#side-list > *")].some((n) => n._p?.pane_id === id), under, { polling: "raf" });
      await page.evaluate(() => { document.querySelector("#sb-scroll").scrollTop += 60; });
      await page.mouse.click(...await page.evaluate((id) => { const r = [...document.querySelectorAll("#side-list > *")].find((n) => n._p?.pane_id === id).getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; }, id));
      await page.waitForFunction((id) => location.hash.includes(encodeURIComponent(id)), id, { timeout: 2000 });
    } finally { await api.close(); }
  });
}

test("just loaded, a target its page is still pushing about takes the first tap", { skip: !demo && "no Playwright" }, async () => {
  let ready = false;
  const { api, page, sent, answer, asking } = await open({ ...demo.PHONE, height: 1600 }, "#filter=attention", "no-preference",
    (panes, { asking }) => panes.map((p) => p === asking && !ready ? { ...p, asked_prs: [], prs: [], pr_links: [], question: { ...p.question, prompt: "Merge?" } } : p === asking ? { ...p, question: { ...p.question, prompt: "Merge? ".repeat(60) } } : p));
  try {
    // Still loading however slow the machine: past its 3 s the full hold is due.
    await page.route("**/live-lists.js", async (route) => { const response = await route.fetch(), body = await response.text(); assert.match(body, /LOAD_MS = 3000/); await route.fulfill({ response, body: body.replace("LOAD_MS = 3000", "LOAD_MS = 60000") }); });
    await page.reload();
    await answer.waitFor();
    const taps = page.evaluate((id) => {
      const answer = () => [...document.querySelectorAll("#pane-list > *")].find((n) => n._p?.pane_id === id)?.querySelector(".sb-replies button"), y = () => answer()?.getBoundingClientRect().y;
      let at = y(), since;
      return tapWhen(() => y() > at + 20 && answer()).then((early) => { // as it is pushed down, then at rest 260 ms: other rows arrive above it too
        at = 0;
        return tapWhen(() => { const now = performance.now(); if (y() !== at) [at, since] = [y(), now]; return now - since > 260 && answer(); }).then((later) => [early, later]);
      });
    }, asking.pane_id);
    await page.evaluate(() => {}); // it is watching
    ready = true; // its question's text comes in, and pushes the answers down
    assert.deepEqual(await taps, [false, true], "the first was too soon to be aimed at what is there now; the second is a normal tap, seconds before the page is done loading");
    await pause(200);
    assert.equal(sent.length, 1);
  } finally { await api.close(); }
});

test("the next question's answer in the same words and place is not the one tapped, and a search ends the hold", { skip: !demo && "no Playwright" }, async () => {
  let prompt = "Ship the red one?", ask, link = "https://example.com/tan-1";
  const { api, page, state, sent, answer, asking } = await open({ ...demo.PHONE, height: 1600 }, "#filter=attention", "no-preference",
    (panes, { asking }) => panes.map((p) => p === asking ? { ...p, links: [{ href: link, text: "Preview" }], question: { ...p.question, prompt, ask, link } } : p));
  // Its answer is tapped the moment `ready` says so; whether a press on it got through to the page.
  const tap = (ready, click = true) => page.evaluate(([id, ready, click]) => {
    let from; // where it stood, for a tap that waits for it to move up
    return tapWhen(() => {
      const card = [...document.querySelectorAll("#pane-list > *")].find((n) => n._p?.pane_id === id), b = [...card?.querySelectorAll(".sb-replies button") || []].find((b) => b._asks), y = b?.getBoundingClientRect().y;
      from ??= y;
      return b && (ready ? b._asks.includes(ready) : y < from - 20) && b;
    }, click);
  }, [asking.pane_id, ready, click]);
  try {
    await answer.waitFor(); await pause(3500);
    prompt = "Ship the tan one?";
    assert.equal(await tap("the tan one"), false, "a long press would have begun");
    assert.equal(sent.length, 0, "the answer to one question went to the next");
    await pause(600);
    link = "https://example.com/tan-2"; // only what it is about is another
    assert.equal(await tap("tan-2"), false, "another link's question took the tap");
    await pause(600);
    ask = "Is the fox one ready?"; // the wording its card shows, over the same prompt
    assert.equal(await tap("fox"), false, "a question worded anew took the tap");
    await pause(600);
    prompt = "Ship the elk one?"; // the card still says fox
    assert.equal(await tap("elk"), false, "another question in the same wording took the tap");
    ask = undefined;
    await pause(600);
    await page.route("**/api/restore", (route) => route.fulfill({ json: { candidate: null } })); // spent in another tab
    assert.ok(await page.evaluate(() => !document.querySelector("#restore").hidden), "an offer stands above the list");
    let up = tap(""); // it watches from here on
    await page.evaluate(() => { const now = Date.now; Date.now = () => now() + 61000; }); // it is asked about again after a minute
    assert.equal(await up, false, "what the restore offer had pushed down took the tap");
    await pause(600);
    await page.route("**/api/side-by-side", async (route) => { const response = await route.fetch(), data = await response.json(); await route.fulfill({ response, json: { ...data, runs: data.runs.map((r) => ({ ...r, pick: r.pick ?? 0 })) } }); });
    assert.ok(await page.evaluate(() => !document.querySelector("#side-by-side").hidden), "a comparison waits above the list");
    up = tap("");
    await page.evaluate(() => {}); // it is watching
    state.side_by_side = "picked in another tab";
    assert.equal(await up, false, "what the comparison had pushed down took the tap");
    await pause(600);
    await finger(page.locator("#nudge b"), "pointerdown");
    state.nudge = { ...state.nudge, url: "https://github.com/example-org/docs/pull/81" }; // the finger is still down
    await page.waitForFunction((url) => document.querySelector("#nudge")._asks === url, state.nudge.url);
    await finger(page.locator("#nudge b"), "click");
    assert.equal(new URL(page.url()).hash, "#filter=attention", "a tap on one reminder opened the next one's");
    prompt = "Ship the sky one?";
    await page.waitForFunction(() => document.querySelector("#pane-list").innerText.includes("sky"), null, { polling: "raf" });
    await page.evaluate(() => document.querySelector("#search").dispatchEvent(new Event("input", { bubbles: true })));
    assert.equal(await tap("sky", false), true);
    await pause(600);
    ask = prompt; // says the same: nothing the reader sees has changed
    await page.waitForFunction(([id, ask]) => [...document.querySelectorAll("#pane-list > *")].some((n) => n._p?.pane_id === id && n._p.question.ask === ask), [asking.pane_id, ask], { polling: "raf" });
    assert.equal(await tap("sky"), true);
    await pause(150);
    assert.equal(sent.length, 1);
  } finally { await api.close(); }
});

test("a held press is for its own session, and an answer's for its question, but a command's outlasts a new question", { skip: !demo && "no Playwright" }, async () => {
  let birth = "first", ask = "Is it ready?", since = 0, plan = "the plan";
  const events = [{ ts: 1000, text: "See https://example.com/one" }];
  const { api, page, asking } = await open({ ...demo.PHONE, height: 1600 }, "#filter=attention", "no-preference",
    (panes, { asking }) => panes.map((p) => p === asking ? { ...p, birth, state_since: p.state_since + since, offers: ["! make tea", "push"], copyables: [{ label: "Plan", text: plan }], events_seq: 1000 + events.length, question: { ...p.question, ask } } : p));
  const posts = [];
  page.on("request", (r) => { if (r.method() === "POST" && r.url().includes("/api/panes/") && !r.url().endsWith("/select")) posts.push([decodeURIComponent(new URL(r.url()).pathname), r.postDataJSON()]); });
  await page.route("**/events", (route) => route.fulfill({ json: events }));
  // What is sent by a press on it, held while `change` comes in and lifted once the hold is over.
  const held = async (button, change, came) => {
    await finger(button, "pointerdown");
    change();
    for (let i = 0; !await came(); i++) { assert.ok(i < 100, "never came"); await pause(50); }
    await pause(600);
    await finger(button, "click"); await pause(300);
    return posts.splice(0);
  };
  try {
    const card = page.locator("#pane-list > *").filter({ has: page.locator(`a[href*="${encodeURIComponent(asking.pane_id)}"]`) });
    for (const place of [card, page.locator("#overview")]) {
      if (place !== card) await page.evaluate((id) => { location.hash = `#pane=${encodeURIComponent(id)}`; }, asking.pane_id);
      since++; // no longer waiting on what the other place sent
      const button = (hasText) => place.locator("button", { hasText }), send = button(/^Send it$/), reply = button(/^push$/);
      await reply.waitFor(); await pause(3500);
      const option = place.getByRole("button", { name: "Merge both", exact: true });
      const another = (b) => [b, () => { birth += "+"; }, () => b.evaluate((el, birth) => el._asks.includes(`"${birth}"`), birth)]; // tmux gives the pane's id to another session
      const reworded = (b) => [b, () => { ask += "?"; }, async () => (await place.textContent()).includes(ask)];
      for (const b of [option, reply, send]) assert.deepEqual(await held(...another(b)), [], `${await b.textContent()}, to another session`);
      for (const b of [option, reply]) assert.deepEqual(await held(...reworded(b)), [], `${await b.textContent()}, to another question`);
      assert.deepEqual(await held(...reworded(send)), [[`/api/panes/${asking.pane_id}/send`, { keys: "! make tea", literal: true, enter: true }]], "the command, the question reworded");
    }
    await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { value: { writeText: async (text) => { window.tookCopy = text; } } }));
    const copy = page.locator("#copyables button");
    await pause(600); // what that send moved is at rest
    await held(copy, () => { plan = "another plan"; }, async () => (await page.textContent("#copyables")).includes(plan));
    assert.equal(await page.evaluate(() => window.tookCopy), undefined, "a press on one text copied the next");
    await finger(copy, "pointerdown"); await finger(copy, "click");
    assert.equal(await page.evaluate(() => window.tookCopy), plan);
    await page.locator('#events a[href$="/one"]').waitFor(); await pause(600);
    const early = page.evaluate(() => tapWhen(() => [...document.querySelectorAll("#events a")].find((a) => a.href.endsWith("/two"))));
    await page.evaluate(() => {}); // it is watching
    events.push({ ts: 2000, text: "See https://example.com/two" }); // newest first: where the other link was
    assert.equal(await early, false, "a link that took another's place took its tap");
  } finally { await api.close(); }
});

test("pins and recent pages that come or change places take no tap meant for what was there, a control or each other", { skip: !demo && "no Playwright" }, async () => {
  const page = (name) => ({ title: name, name, href: `${name}/`, at: 1781623500, pending: false, updating: "", icon: "" });
  let pins = [], recent = ["ant", "bee"].map(page);
  const { api, page: tab } = await open({ ...demo.WIDE, height: 1600 }, "", "no-preference", (panes) => panes);
  // A tap where `what` stands, once `change` has put a page's link there; whether it got through.
  const taps = async (what, change) => {
    const early = tab.evaluate((what) => {
      const was = document.querySelector(what), r = was.getBoundingClientRect(), spot = [r.x + r.width / 2, r.y + r.height / 2], href = was.getAttribute("href");
      return tapWhen(() => { const a = document.elementFromPoint(...spot)?.closest("a[href^='/scratch/']"); return a?.getAttribute("href") !== href && a; }, true, spot);
    }, what);
    await tab.evaluate(() => {}); // it is watching
    change();
    await tab.evaluate(() => dispatchEvent(new Event("focus"))); // both are asked for again
    const taken = await early;
    await pause(600);
    return taken || new URL(tab.url()).hash !== ""; // or its page opened
  };
  try {
    await tab.route("**/api/pins", (route) => route.fulfill({ json: pins }));
    await tab.route("**/api/recent", (route) => route.fulfill({ json: { panes: [], scratch: recent } }));
    await tab.evaluate(() => dispatchEvent(new Event("focus")));
    await tab.locator("#sb-recent a[href*=bee]").waitFor(); await pause(3500);
    assert.equal(await taps("#sb-recent a", () => { recent = [...recent].reverse(); }), false, "two recent pages changed places");
    const more = ["cat", "dog", "eel", "fox"].map(page);
    for (const control of ["#new-window", "#search"]) {
      assert.equal(await taps(control, () => { recent = [...recent, ...more]; }), false, `a recent page took the place of ${control}`);
      recent = recent.slice(0, 2); await tab.evaluate(() => dispatchEvent(new Event("focus"))); await pause(1000);
    }
    recent = [...recent, ...more]; await tab.evaluate(() => dispatchEvent(new Event("focus"))); await pause(1000);
    const field = await tab.locator("#search").boundingBox(), spot = [field.x + 40, field.y + field.height / 2 - 4 * 32]; // on a link, until four of them go
    recent = recent.slice(0, 2); await tab.evaluate(() => dispatchEvent(new Event("focus")));
    await tab.waitForFunction((spot) => {
      if (document.elementFromPoint(...spot)?.id !== "search") return false;
      const now = performance.now();
      window.realNow = performance.now;
      performance.now = () => now; // the hold lasts until the click is in, however slow the machine
      return true;
    }, spot, { polling: "raf" });
    await tab.mouse.click(...spot);
    await tab.evaluate(() => { performance.now = window.realNow; });
    assert.notEqual(await tab.evaluate(() => document.activeElement.id), "search", "the search field took the focus from under a press on a link");
    await pause(600);
    assert.equal(await taps("#settings-open", () => { pins = recent; }), false, "a pin took the place of Settings");
    assert.equal(await taps("#sb-pins a", () => { pins = pins.slice(1); }), false, "a pin, in Recent too, took another's place");
  } finally { await api.close(); }
});

test("what a pull request's hold moves, saved or lifted, takes no tap meant for what was there", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let board; // its next reading, held back: what moves is the answer's own doing
    const page = await api.open({ ...demo.PHONE, height: 1600 }, "light", "#view=prs", undefined, async (page) => {
      await page.addInitScript(watch);
      await page.route("**/api/prs", async (route) => { await board; await route.fallback().catch(() => {}); });
    });
    const line = page.locator(".prs-view article", { hasText: "#388" }), button = (name) => line.getByRole("button", { name, exact: true });
    await line.locator("[data-pr-open]").click();
    await button("Not yet").click();
    await line.locator(".pr-hold textarea").fill("Waits on another team's release");
    for (const name of ["Hold", "Unhold"]) {
      await button(name).waitFor(); await pause(3500);
      // Taps the line or heading under it as soon as that moves, on the part of it that is new there.
      const early = page.evaluate(() => {
        const rows = () => [...document.querySelectorAll(".prs-view :is(article, .pr-group > summary)")].filter((el) => el.offsetHeight), id = (el) => el._pr?.number ?? el.parentElement.dataset.group;
        const all = rows(), next = id(all[all.findIndex((el) => id(el) === 388) + 1]);
        const at = () => { const el = rows().find((el) => id(el) === next); return el.querySelector("[data-pr-open]") || el; }, y = at().getBoundingClientRect().y, spot = [];
        return tapWhen(() => {
          const el = at(), r = el.getBoundingClientRect();
          spot.splice(0, 2, r.x + r.width / 2, r.y > y ? r.bottom - 2 : r.y + 2);
          return Math.abs(r.y - y) >= 4 && el;
        }, true, spot);
      });
      await page.evaluate(() => {}); // it is watching
      let go;
      board = new Promise((r) => { go = r; });
      await button(name).click();
      assert.equal(await early, false, name);
      go();
    }
  } finally { await api.close(); }
});

test("an account renamed elsewhere, its filter's chip now a line taller, takes no tap meant for the list under it", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let name = "Work";
    const page = await api.open({ ...demo.WIDE, height: 1600 }, "light", "#acct=claude,claude-home", undefined, async (page) => {
      await page.addInitScript(watch);
      await page.route("**/api/accounts", async (route) => { const response = await route.fetch(), data = await response.json(); await route.fulfill({ response, json: { ...data, profiles: data.profiles.flatMap((p) => p.name === "Work" ? [{ ...p, name }, { ...p, name: "Home", dir: `${p.dir}-home`, tilde: "~/.claude-home", default: false }] : p) } }); }); // two of one provider: there is a filter
    });
    await page.locator("#sb-sticky .acct-badge").first().waitFor(); await pause(3500);
    const early = page.evaluate(() => {
      const at = () => document.querySelector("#side-list .sb-replies button"), from = at().getBoundingClientRect();
      return tapWhen(() => Math.abs(at().getBoundingClientRect().y - from.y) > from.height / 2 + 1 && at());
    });
    await page.evaluate(() => {}); // it is watching
    name = "Work for the harbour museum";
    await page.evaluate(() => { const now = Date.now; Date.now = () => now() + 61000; document.dispatchEvent(new Event("visibilitychange")); }); // asked about again after a minute
    assert.equal(await early, false);
  } finally { await api.close(); }
});

test("phone: a live screen that goes idle under a finger lends its tap to none that slides in", { skip: !demo && "no Playwright" }, async () => {
  let gone = null; // the last screen's pane, once it has gone idle: the strip shrinks and scrolls back
  const { api, page } = await open({ ...demo.PHONE, height: 1600 }, "", "no-preference", (panes) =>
    panes.map((p) => p.pane_id === gone ? { ...p, activity: "idle", waiting_on: null, question: null, agents: 0, subagents: [] } : p));
  try {
    const strip = page.locator("#screens-strip .sw-grid");
    await strip.locator(".sw-tile").first().waitFor(); await pause(3500);
    const last = await strip.evaluate((s) => { s.scrollLeft = s.scrollWidth; return s.lastElementChild._key; });
    await pause(600);
    const hash = new URL(page.url()).hash;
    const early = page.evaluate((last) => {
      const r = [...document.querySelectorAll("#screens-strip .sw-tile")].find((t) => t._key === last).getBoundingClientRect(), spot = [r.x + r.width / 2, r.y + 20];
      return tapWhen(() => { const t = document.elementFromPoint(...spot)?.closest(".sw-tile"); return t?._key !== last && t; }, true, spot);
    }, last);
    await page.evaluate(() => {}); gone = last; // it is watching
    assert.equal(await early, false);
    await pause(300);
    assert.equal(new URL(page.url()).hash, hash, "the screen that slid in was opened");
  } finally { await api.close(); }
});

test("phone: the live screens a long swipe lands on are read, one read at a time", { skip: !demo && "no Playwright" }, async () => {
  const asked = [];
  let hold = null;
  const { api, page } = await open({ ...demo.PHONE, width: 320, height: 1600 }, "", "no-preference", (panes) =>
    panes.map((p) => p.activity === "idle" ? { ...p, activity: "running" } : p), // every pane at work: a long strip, of narrow tiles
  (page) => page.route("**/api/screens", async (route) => { asked.push(JSON.parse(route.request().postData()).panes); await hold; await route.fallback(); }));
  try {
    const strip = page.locator("#screens-strip .sw-grid"), to = (i) => strip.evaluate((s, i) => { s.children[i].scrollIntoView({ inline: "start", block: "nearest" }); return s.children[i]._key; }, i);
    await strip.locator(".sw-tile pre:not(.sw-none)").first().waitFor();
    assert.deepEqual(asked[0], await strip.evaluate((s) => [0, 1].map((i) => s.children[i]._key)), "the first read asks for the first tile and its neighbour, no more");
    await page.evaluate(() => { const later = setTimeout; window.setTimeout = (f, ms, ...a) => later(f, ms === 4000 ? 6e5 : ms, ...a); }); // no timed refresh: only swipes ask
    await pause(4500); // the refresh already set comes and goes
    let release;
    hold = new Promise((r) => { release = r; });
    asked.length = 0;
    await to(37); await pause(300); // its read is out, and held
    for (const i of [38, 42]) { await to(i); await pause(300); }
    await to(40); await pause(300); // width alone, without the gaps, is two tiles off here
    const near = await strip.evaluate((s) => [39, 40, 41].map((i) => s.children[i]._key)); // in view, and its neighbours
    assert.equal(asked.length, 1, "a second read went out while one was held");
    release();
    await pause(600);
    assert.equal(asked.length, 2, "the swipes meanwhile make exactly one more read");
    assert.deepEqual(asked[1], near, "the read asks for the tile in view and its neighbours, no more");
  } finally { await api.close(); }
});

test("wide: the dashboard's live screens ask for every tile on the card, each showing its last rows from the top", { skip: !demo && "no Playwright" }, async () => {
  const asked = [], rows = Array.from({ length: 60 }, (_, i) => `row ${i + 1}`);
  const { api, page } = await open(demo.WIDE, "", "no-preference", (panes) => panes,
    (page) => page.route("**/api/screens", (route) => { // the first tile's screen is short, under blank rows; the rest are long
      const ask = JSON.parse(route.request().postData()), long = rows.slice(-ask.rows).join("\n"); // as many rows as asked, as the server does
      asked.push(ask);
      route.fulfill({ json: Object.fromEntries(ask.panes.map((id, i) => [id, { id: "1", text: i ? long : "\n\n  short" }])) });
    }));
  try {
    await page.locator("#screens-card .sw-tile pre:not(.sw-none)").first().waitFor();
    const tiles = page.locator("#screens-card .sw-tile");
    assert.deepEqual(asked[0].panes, await tiles.evaluateAll((tiles) => tiles.map((t) => t._key)));
    // [shown text, the rows its tile holds] of the short screen, a tall tile, and a shorter one
    const [[short], [tall, tallFits], [low, lowFits]] = await tiles.evaluateAll((tiles) => [tiles[0], tiles[1], tiles.at(-1)].map((t) => {
      const pre = t.querySelector("pre"), css = getComputedStyle(pre);
      return [pre.textContent, Math.floor((pre.parentNode.clientHeight - 2 * parseFloat(css.paddingTop)) / parseFloat(css.lineHeight))];
    }));
    assert.equal(short, "  short");
    assert.equal(asked[0].rows, tallFits, "the read asks for the rows the tallest tile holds");
    assert.equal(tall, rows.slice(-tallFits).join("\n"));
    assert.ok(lowFits < tallFits);
    assert.equal(low, rows.slice(-lowFits).join("\n"), "a shorter tile shows its last rows");
    await page.setViewportSize({ width: 1100, height: 900 }); // a wide sidebar and docked Chat can squeeze the card below a tile's width
    const fits = await page.evaluate(() => { const g = document.querySelector("#screens-card .sw-grid"); g.style.width = "200px"; return [g.scrollWidth, g.clientWidth]; });
    assert.equal(fits[0], fits[1], "a narrow card's tiles shrink to fit it");
  } finally { await api.close(); }
});

test("the usage meters take no tap meant for what stood where they appear", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let go;
    const ready = new Promise((r) => { go = r; });
    const page = await api.open({ ...demo.PHONE, height: 1600 }, "light", "#filter=attention", undefined, async (page) => {
      await page.addInitScript(watch);
      await page.route("**/api/usage*", async (route) => { await ready; await route.fallback().catch(() => {}); });
    });
    await page.locator("#screens-strip").waitFor(); await pause(3500);
    const early = page.evaluate(() => { // the live screens' first tile, which the meters come down over
      const r = document.querySelector("#screens-strip .sw-head").getBoundingClientRect(), spot = [r.x + r.width / 2, r.y + r.height / 2];
      return tapWhen(() => document.elementFromPoint(...spot)?.closest("#usage"), true, spot);
    });
    await page.evaluate(() => {}); go(); // it is watching
    assert.equal(await early, false);
    await pause(300);
    assert.equal(new URL(page.url()).hash, "#filter=attention", "Plan usage opened");
  } finally { await api.close(); }
});

test("a pull request's line that took the place of another, or of a heading, is not picked by a long press there", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const left = [];
    const page = await api.open(demo.PHONE, "light", "#view=prs", undefined, (page) => page.route("**/api/prs", async (route) => {
      const response = await route.fetch(), data = await response.json();
      await route.fulfill({ response, json: { ...data, prs: data.prs.filter((pr) => !left.includes(pr.number)).map((pr) => pr.state === "ready" ? { ...pr, pane: null } : pr) } }); // no session open: its disc is no link
    }));
    await page.locator(".prs-view article", { hasText: "#414" }).waitFor();
    // Presses the disc that stands where `was` does: at once, or as soon as #`gone` has left.
    const press = (was, gone) => page.evaluate(([was, gone]) => new Promise((done, failed) => {
      setTimeout(() => failed(new Error("no disc came there")), 8000);
      const lines = () => [...document.querySelectorAll(".prs-view article")], line = (n) => lines().find((a) => a._pr.number === n);
      const r = (was === "heading" ? [...document.querySelectorAll(".prs-view .pr-group > summary")][1] : line(was)).getBoundingClientRect();
      const look = () => {
        const spot = !(gone && line(gone)) && [...document.querySelectorAll(".prs-view article span.pr-disc")].map((d) => d.getBoundingClientRect()).map((d) => [d.x + d.width / 2, d.y + d.height / 2]).find(([, y]) => y > r.top && y < r.bottom);
        const at = spot && document.elementFromPoint(...spot);
        if (!at || !at.closest("span.pr-disc")) return requestAnimationFrame(look);
        at.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, clientX: spot[0], clientY: spot[1] }));
        setTimeout(() => { at.dispatchEvent(new PointerEvent("pointerup", { bubbles: true })); done(document.querySelectorAll('.pr-tick[aria-pressed="true"]').length); }, 700);
      };
      look();
      if (gone) document.dispatchEvent(new Event("visibilitychange")); // asks for the list again
    }), [was, gone]);
    left.push(398); // the one line above the Ready heading: this tall, a disc comes where that was
    await page.evaluate((n) => { [...document.querySelectorAll(".prs-view article")].find((a) => a._pr.number === n).style.cssText = "height: 50px; overflow: hidden"; }, 398);
    await pause(300);
    assert.equal(await press("heading", 398), 0); // while it loads: later, that the line moved is enough
    await pause(3000);
    const [first, second] = await page.evaluate(() => [...document.querySelectorAll(".prs-view article")].filter((n) => n._pr.state === "ready").map((n) => n._pr.number));
    left.push(first);
    assert.equal(await press(first, first), 0);
    assert.equal(await press(second), 1, "at rest it is picked");
  } finally { await api.close(); }
});

for (const [what, viewport, hash, url, start, below] of [
  ["a file's changes", "PHONE", "#view=prs", "**/api/prs/diff*", async (page) => {
    const line = page.locator(".prs-view article", { hasText: "#414" });
    await line.locator("[data-pr-open]").click(); await line.locator(".pr-file summary").first().click();
  }, '.prs-view article:has(a[href$="/377"]) [data-pr-open]'],
  ["the dashboard's history", "WIDE", "#view=dashboard", "**/api/history?*", () => {}, '.atlas-multiple[data-key="session:misc"] .atlas-dot'], // asked for on opening
  ["the usage meters", "PHONE", "#filter=attention", "**/api/usage*", () => {}, "#pane-list .sb-replies button"],
  ["a recent page", "WIDE", "", "**/api/recent", () => {}, "#side-list .sb-replies button"],
  ["a session report", "PHONE", "#pane=%2548", "**/report?*", (page) => page.click(".report-open"), '#pr-links [data-act="send"]'],
]) test(`${what}, come late: nothing pushed down takes a tap meant for what was there`, { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let go, asked;
    const ready = new Promise((r) => { go = r; });
    const page = await api.open({ ...demo[viewport], height: 3200 }, "light", hash, undefined, async (page) => {
      await page.emulateMedia({ reducedMotion: "no-preference" });
      await page.addInitScript(watch);
      asked = page.waitForRequest(url, { timeout: 20000 });
      asked.catch(() => {}); // told of below, unless something else fails first
      await page.route(url, async (route) => { await ready; await route.fallback().catch(() => {}); });
    });
    await page.locator(below).first().waitFor(); await pause(3500);
    await start(page); await asked; await pause(600); // asked for, not yet answered
    // Presses what is below, at once or as it is pushed down; whether it got through.
    const press = (moved) => page.evaluate(([below, moved]) => {
      const box = () => document.querySelector(below).getBoundingClientRect(), from = box();
      return tapWhen(() => (!moved || box().y > from.y + from.height / 2 + 1) && document.querySelector(below), moved); // its middle is off where it stood; at rest a press alone, so nothing is sent
    }, [below, moved]);
    await page.evaluate(() => window.ran.splice(0));
    const early = press(true);
    await page.evaluate(() => {}); go(); // it is watching
    assert.equal(await early, false);
    await pause(600);
    const slid = (await page.evaluate(() => window.ran)).map((r) => r.from).filter((from) => from !== "translate(-24px, 0px)"); // that is a new one
    assert.ok(slid.length && slid.every((from) => from.startsWith("translate(0px")), `what was pushed down came from above: ${slid}`);
    assert.equal(await press(false), true, "at rest it takes one");
  } finally { await api.close(); }
});
