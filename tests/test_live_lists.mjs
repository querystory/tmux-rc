// A list that changes on its own: what moved slides there, what is new slides in, and a tap on
// something that just moved under the finger does nothing. Needs the Makefile's Playwright.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

// Every slide of an item, as it starts.
const watch = () => {
  const animate = Element.prototype.animate;
  window.ran = [];
  Element.prototype.animate = function (frames, options) {
    window.ran.push({ pane: this._p?.pane_id, id: this.id, from: frames[0]?.transform, outline: !!frames.outline });
    return animate.call(this, frames, options);
  };
};

for (const [name, viewport, hash, list, reducedMotion] of [["wide", "WIDE", "", "#side-list", "no-preference"],
  ["phone", "PHONE", "#filter=attention", "#pane-list", "no-preference"], ["reduced motion", "WIDE", "", "#side-list", "reduce"]])
  test(`${name}: a pane that starts asking is seen to move, and what it displaced takes no tap`, { skip: !demo && "no Playwright" }, async () => {
    const api = await demo.startDemo();
    try {
      const state = await (await fetch(`${api.base}/api/state`)).json();
      const asking = state.panes.find((p) => p.question?.options?.length > 1 && p.activity === "waiting"), quiet = state.panes.find((p) => p.activity === "idle" && !p.question);
      const ask = { ...asking, pane_id: quiet.pane_id, birth: quiet.birth, title: quiet.title, state_since: Date.now() / 1000 + 1e6 }; // newest: above the other
      const show = (on) => { panes = state.panes.map((p) => on && p === quiet ? ask : p); };
      let panes, version = 100;
      const sent = [];
      show(false);
      const page = await api.open({ ...demo[viewport], height: 1600 }, "light", hash, undefined, async (page) => {
        await page.emulateMedia({ reducedMotion });
        await page.addInitScript(watch);
        await page.route("**/api/state*", async (route) => { await pause(60); await route.fulfill({ json: { ...state, version: version++, panes } }).catch(() => {}); });
        page.on("request", (r) => { if (r.method() === "POST" && r.url().includes("/api/panes/")) sent.push(r.url()); });
      });
      const answer = page.locator(`${list} > *`).filter({ has: page.locator(`a[href*="${encodeURIComponent(asking.pane_id)}"]`) }).locator(".sb-replies button").first();
      const shifted = () => page.waitForFunction(() => window.ran.length, null, { polling: "raf" });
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
      show(true);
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
      show(false);
      // In the page, so that it lands within the hold however slow the machine.
      const tapped = await page.evaluate(([sel, gone, id, from]) => new Promise((done, failed) => {
        setTimeout(() => failed(new Error("the answer never moved back")), 8000);
        const node = (id) => [...document.querySelectorAll(sel)].find((n) => n._p?.pane_id === id);
        const look = () => {
          if (node(gone)?.matches(".sb-card, .pane-card")) return requestAnimationFrame(look);
          const b = node(id).querySelector(".sb-replies button").getBoundingClientRect();
          if (Math.abs(b.y - from) < b.height) return requestAnimationFrame(look); // not yet seen to move
          const x = b.x + b.width / 2, y = b.y + b.height / 2, el = document.elementFromPoint(x, y);
          for (const type of ["pointerdown", "click"]) el.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, detail: 1, clientX: x, clientY: y }));
          done(!!el.closest(".sb-replies button"));
        };
        look();
      }), [`${list} > *`, quiet.pane_id, asking.pane_id, from]);
      assert.ok(tapped, "the tap was on an answer");
      await pause(100);
      assert.deepEqual([sent, new URL(page.url()).hash], [[], hash], "a tap on a moving answer was taken");
      await pause(600);
      await page.mouse.click(...await middle());
      await pause(150);
      assert.equal(sent.length, 1, "at rest it answers");
    } finally { await api.close(); }
  });

// What the guard lets through. `fleet` gives the panes of each state, `t` ms into the page.
async function open(viewport, hash, reducedMotion, fleet) {
  const api = await demo.startDemo();
  try { return { api, ...await opened(api, viewport, hash, reducedMotion, fleet) }; } catch (e) { await api.close(); throw e; }
}
async function opened(api, viewport, hash, reducedMotion, fleet) {
  const state = await (await fetch(`${api.base}/api/state`)).json(), sent = [];
  let version = 100;
  const asking = state.panes.filter((p) => p.question?.options?.length > 1 && p.activity === "waiting"), idle = state.panes.filter((p) => p.activity === "idle" && !p.question);
  const page = await api.open(viewport, "light", hash, undefined, async (page) => {
    await page.emulateMedia({ reducedMotion });
    await page.addInitScript(watch);
    await page.route("**/api/state*", async (route) => { await pause(60); version++; await route.fulfill({ json: { ...state, version, panes: fleet(state.panes, { asking: asking[0], idle, n: version }) } }).catch(() => {}); });
    page.on("request", (r) => { if (r.method() === "POST" && r.url().includes("/api/panes/")) sent.push(r.url()); });
  });
  const card = (id) => page.locator("#side-list > *, #pane-list > *").filter({ has: page.locator(`a[href*="${encodeURIComponent(id)}"]`) });
  const middle = async (what) => { const b = await what.boundingBox(); return [b.x + b.width / 2, b.y + b.height / 2]; };
  return { page, sent, asking: asking[0], idle, answer: card(asking[0].pane_id).locator(".sb-replies button").first(), middle };
}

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
  const { api, page, sent, answer, asking, middle } = await open({ ...demo.PHONE, height: 1600 }, "#filter=attention", "no-preference",
    (panes, { asking }) => panes.map((p) => p === asking && !ready ? { ...p, asked_prs: [], prs: [], pr_links: [], question: { ...p.question, prompt: "Merge?" } } : p === asking ? { ...p, question: { ...p.question, prompt: "Merge? ".repeat(60) } } : p));
  try {
    await answer.waitFor();
    const y = (await middle(answer))[1];
    ready = true; // its question's text comes in, and pushes the answers down
    await page.waitForFunction(([id, y]) => { const b = [...document.querySelectorAll("#pane-list > *")].find((n) => n._p?.pane_id === id)?.querySelector(".sb-replies button"); const r = b?.getBoundingClientRect(); return r && r.y + r.height / 2 > y + 20; }, [asking.pane_id, y], { polling: "raf" });
    await page.mouse.click(...await middle(answer));
    assert.equal(sent.length, 0, "too soon to have been aimed at what is there now");
    await answer.evaluate((b) => new Promise((done) => { // at rest 260 ms: other rows arrive above it too
      let at = 0, since = 0;
      const look = (now) => { const y = b.getBoundingClientRect().y; if (y !== at) [at, since] = [y, now]; if (now - since > 260) done(); else requestAnimationFrame(look); };
      requestAnimationFrame(look);
    }));
    await page.mouse.click(...await middle(answer));
    await pause(200);
    assert.equal(sent.length, 1, "a normal tap, seconds before the page is done loading");
  } finally { await api.close(); }
});

test("the next question's answer in the same words and place is not the one tapped, and a search ends the hold", { skip: !demo && "no Playwright" }, async () => {
  let prompt = "Ship the red one?", ask, link = "https://example.com/tan-1";
  const { api, page, sent, answer, asking, middle } = await open({ ...demo.PHONE, height: 1600 }, "#filter=attention", "no-preference",
    (panes, { asking }) => panes.map((p) => p === asking ? { ...p, links: [{ href: link, text: "Preview" }], question: { ...p.question, prompt, ask, link } } : p));
  // Its answer is tapped the moment `ready` says so; whether a press on it got through to the page.
  const tap = (ready) => page.evaluate(([id, ready]) => new Promise((done, failed) => {
    setTimeout(() => failed(new Error("never ready")), 8000);
    const look = () => {
      const card = [...document.querySelectorAll("#pane-list > *")].find((n) => n._p?.pane_id === id), b = [...card?.querySelectorAll(".sb-replies button") || []].find((b) => b._asks);
      if (!b || !card.innerText.includes(ready)) return requestAnimationFrame(look);
      let pressed = false;
      document.addEventListener("pointerdown", () => { pressed = true; }, { once: true });
      const r = b.getBoundingClientRect(), at = { bubbles: true, cancelable: true, detail: 1, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2 };
      for (const type of ["pointerdown", "click"]) b.dispatchEvent(new PointerEvent(type, at));
      done(pressed);
    };
    look();
  }), [asking.pane_id, ready]);
  try {
    await answer.waitFor(); await pause(3500);
    prompt = "Ship the tan one?";
    assert.equal(await tap("tan"), false, "a long press would have begun");
    assert.equal(sent.length, 0, "the answer to one question went to the next");
    await pause(600);
    link = "https://example.com/tan-2"; // only what it is about is another
    await page.waitForFunction(() => [...document.querySelectorAll("#pane-list .sb-replies button")].some((b) => b._asks?.includes("tan-2")), null, { polling: "raf" });
    assert.equal(await tap("tan"), false, "another link's question took the tap");
    await pause(600);
    ask = "Is the fox one ready?"; // the wording its card shows, over the same prompt
    assert.equal(await tap("fox"), false, "a question worded anew took the tap");
    ask = undefined;
    prompt = "Ship the sky one?";
    await page.waitForFunction(() => document.querySelector("#pane-list").innerText.includes("sky"), null, { polling: "raf" });
    await page.evaluate(() => document.querySelector("#search").dispatchEvent(new Event("input", { bubbles: true })));
    assert.equal(await tap("sky"), true);
    await pause(150);
    assert.equal(sent.length, 1);
  } finally { await api.close(); }
});

test("a pull request's line that took the place of another, or of a heading, is not picked by a long press there", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let gone;
    const page = await api.open(demo.PHONE, "light", "#view=prs", undefined, (page) => page.route("**/api/prs", async (route) => {
      const response = await route.fetch(), data = await response.json();
      await route.fulfill({ response, json: { ...data, prs: data.prs.filter((pr) => pr.number !== gone) } });
    }));
    await page.locator(".prs-view article", { hasText: "#414" }).waitFor(); await pause(3500);
    const lines = () => page.evaluate(() => [...document.querySelectorAll(".prs-view article")].filter((n) => n._pr.state === "ready").map((n) => n._pr.number));
    const press = (now, heading) => page.evaluate(([gone, now, heading]) => new Promise((done, failed) => {
      setTimeout(() => failed(new Error("no line came")), 8000);
      const line = (n) => [...document.querySelectorAll(".prs-view article")].find((a) => a._pr.number === n), r = (heading ? [...document.querySelectorAll(".prs-view .pr-group > summary")][1] : line(gone)).getBoundingClientRect(), x = r.x + 4, y = r.y + r.height / 2;
      const look = () => {
        if (!now && line(gone)) return requestAnimationFrame(look);
        const at = document.elementFromPoint(x, y);
        if (!at?.closest(".prs-view article")) return requestAnimationFrame(look);
        at.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, clientX: x, clientY: y }));
        setTimeout(() => { at.dispatchEvent(new PointerEvent("pointerup", { bubbles: true })); done(document.querySelectorAll('.pr-tick[aria-pressed="true"]').length); }, 700);
      };
      look();
      if (!now) document.dispatchEvent(new Event("visibilitychange")); // asks for the list again
    }), [now ?? gone, !!now, heading]);
    gone = 398; // the one line above the Ready heading
    assert.equal(await press(null, true), 0);
    await pause(3500);
    gone = (await lines())[0];
    assert.equal(await press(), 0);
    assert.equal(await press((await lines())[0]), 1, "at rest it is picked");
  } finally { await api.close(); }
});
