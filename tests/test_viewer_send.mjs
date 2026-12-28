// Send spins while its message is out (a sidebar Reply, the scratch viewer); the viewer's Send
// greyed with no pane says why when tapped, and its To chip names the pick before its save lands.
// Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Send spins in the sidebar and viewer; viewer: no-pane reason, instant To chip", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  let maker = {}, moved, sent, sentTo, checked, holdCheck;
  try {
    const until = async (ready, what) => { for (let i = 0; !ready(); i++) { assert.ok(i < 200, `no ${what} request`); await page.waitForTimeout(50); } };
    const page = await api.open(demo.WIDE, "light", "", undefined, async (page) => {
      await page.route("**/scratch/t/a.html", (route) => route.fulfill({ contentType: "text/html", body: "A page" }));
      await page.route("**/api/scratch/t/pane", async (route) => {
        if (route.request().method() !== "PUT") { if (holdCheck) await new Promise((r) => { checked = r; }); return route.fulfill({ json: maker }); } // Send's check of where the page goes
        const ok = await new Promise((r) => { moved = r; }); // the save is slow; moved(false) fails it
        if (ok === false) return route.fulfill({ status: 500, json: { detail: "no" } });
        route.fulfill({ json: maker = { ...maker, ...JSON.parse(route.request().postData()) } });
      });
      await page.route("**/api/panes/*/compose", async (route) => { sentTo = new URL(route.request().url()).pathname; await new Promise((r) => { sent = r; }); route.fulfill({ json: { ok: true } }); });
    });
    const panes = (await page.evaluate(() => fetch("/api/state").then((r) => r.json()))).panes.filter((p) => p.tool === "claude");
    const look = () => page.evaluate(() => { const b = document.getElementById("viewer-send");
      return { chip: document.querySelector("#viewer-move-picker summary").textContent, disabled: b.getAttribute("aria-disabled"), busy: b.getAttribute("aria-busy"),
        label: b.getAttribute("aria-label"), spin: getComputedStyle(b, "::before").content !== "none", status: document.getElementById("viewer-status").textContent }; });

    // A sidebar Reply's own Send spins while its message is out.
    await page.locator("#side-list").getByRole("button", { name: "Reply", exact: true }).first().click();
    await page.click("#side-reply"); await page.keyboard.type("hello");
    const side = page.locator("form:has(#side-reply) button[type=submit]");
    await side.click({ force: true });
    await until(() => sent, "sidebar send");
    assert.equal(await side.getAttribute("aria-busy"), "true");
    assert.deepEqual(await side.evaluate((b) => [getComputedStyle(b, "::before").content !== "none", getComputedStyle(b.querySelector("svg")).display]), [true, "none"]); // the ring drawn, the arrow hidden
    sent(); sent = undefined;
    await page.waitForFunction(() => !document.querySelector('button[aria-busy="true"]')); // and stops when it lands

    // No pane: the chip asks for one, and a tap on the greyed Send says so.
    maker = { about: "Re scratch t:", folder: "t" };
    await page.evaluate(() => { location.hash = "#view=scratch&open=/scratch/t/a.html"; });
    await page.waitForFunction(() => !document.getElementById("viewer-form").hidden);
    assert.equal((await look()).chip, "Choose a pane");
    assert.equal((await look()).disabled, "true");
    await page.click("#viewer-send", { force: true }); // a greyed Send still takes the tap
    assert.match((await look()).status, /Choose a pane in the To chip/);
    assert.equal((await look()).spin, false); // grey, not busy
    assert.equal(await page.evaluate(() => getComputedStyle(document.getElementById("viewer-send")).opacity), "0.45");

    // The pick shows in the chip at once, while its save is still in flight.
    const [p] = panes;
    // Picks `q`; the chip must name exactly that pane at once (the select's value, and its caption).
    const pickPane = async (q) => { moved = undefined; const key = `${q.pane_id}@${q.birth}`;
      const [value, caption, named] = await page.evaluate((key) => { const s = document.getElementById("viewer-move"); s.value = key; s.dispatchEvent(new Event("change"));
        return [s.value, document.querySelector("#viewer-move-picker summary").textContent, [...s.options].find((o) => o.value === key).textContent]; }, key);
      assert.equal(value, key); assert.equal(caption, named); return caption; };
    const chip = await pickPane(p);
    assert.notEqual(chip, "Choose a pane");
    assert.match(chip, new RegExp(p.session));
    await until(() => moved, "save"); // the save reaches the server
    moved();
    await page.waitForFunction(() => !document.getElementById("viewer-to").hidden);

    // Sending: the button spins and says so, then goes back to its arrow.
    await page.click("#viewer-reply"); await page.keyboard.type("hello");
    await page.click("#viewer-send", { force: true }); // a greyed Send still takes the tap
    await page.waitForFunction(() => document.getElementById("viewer-send").getAttribute("aria-busy") === "true");
    const busy = await look();
    assert.equal(busy.spin, true); assert.equal(busy.label, "Sending");
    const turns = () => page.evaluate(() => getComputedStyle(document.getElementById("viewer-send"), "::before").animationName);
    await page.evaluate(() => [...document.querySelectorAll("style")].find((s) => s.textContent.includes("demo-still")).remove());
    assert.equal(await turns(), "none"); // reduced motion: the ring stands still
    await page.emulateMedia({ reducedMotion: "no-preference" });
    assert.equal(await turns(), "logo-spin");
    assert.equal(await page.evaluate(() => getComputedStyle(document.getElementById("viewer-send")).opacity), "1"); // spinning, not greyed
    assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector("#viewer-send svg")).display), "none");
    await page.screenshot({ path: process.env.VIEWER_SHOT || "/dev/null", clip: await page.locator("#viewer-form").boundingBox() }).catch(() => {});
    // Moving on while that message is still sending: the new pane names the chip, and the old
    // one's box, link and result hide; a failed save brings the old one back.
    await until(() => sent, "send"); // delivery has started: a pick now no longer stops it
    assert.equal(sentTo, `/api/panes/${encodeURIComponent(p.pane_id)}/compose`);
    const q = panes.find((x) => x.pane_id !== p.pane_id);
    const other = await pickPane(q);
    assert.notEqual(other, chip);
    await page.evaluate(() => { window.said = []; new MutationObserver(() => said.push(document.getElementById("viewer-status").textContent)).observe(document.getElementById("viewer-status"), { childList: true, subtree: true, characterData: true }); });
    assert.deepEqual(await page.evaluate(() => [document.getElementById("viewer-to").hidden, !document.getElementById("viewer-reply")]), [true, true]);
    await until(() => moved, "second save");
    moved(false);
    await page.waitForFunction(() => /Could not move/.test(document.getElementById("viewer-status").textContent));
    assert.equal((await look()).chip, chip);
    assert.equal(await page.evaluate(() => document.getElementById("viewer-to").hidden), false);
    sent(); sent = undefined; // delivered only after the failed move
    await page.waitForFunction(() => !/Still sending/.test(document.getElementById("viewer-send").dataset.why)); // the send's handler has run
    assert.ok(!(await page.evaluate(() => said)).includes("Sent"), "a result from before the pick stays off");
    assert.match((await look()).status, /Could not move/);

    // A send with no move: its Send spins, then gets its arrow and label back.
    await page.click("#viewer-reply"); await page.keyboard.type("again");
    holdCheck = true; await page.click("#viewer-send", { force: true });
    await until(() => checked, "check");
    assert.equal((await look()).busy, "true"); // from the tap, while it checks where the page goes
    holdCheck = false; checked();
    await until(() => sent, "plain send");
    assert.equal((await look()).busy, "true");
    sent();
    await page.waitForFunction(() => document.getElementById("viewer-send").getAttribute("aria-busy") === "false");
    const done = await look();
    assert.equal(done.spin, false); assert.equal(done.label, "Send message"); assert.equal(done.status, "Sent");
    await pickPane(q); // a pick clears that "Sent" at once, while its save is still out
    assert.equal((await look()).status, "");
  } finally { moved?.(); sent?.(); checked?.(); await api.close(); }
});
