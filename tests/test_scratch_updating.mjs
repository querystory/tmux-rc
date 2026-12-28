// A page open in the scratch viewer says, for as long as its agent is updating it, that it is, over
// the real routes: an HTML page can't say so itself, and once looked merely old. Needs the
// Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { mkdirSync, readdirSync, renameSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("an open page says it is being updated until it is done, its agent stops or nothing answers", { skip: !demo && "no Playwright" }, async (t) => {
  const api = await demo.startDemo();
  t.after(() => api.close());
  const run = path.resolve(tmpdir(), `tmux-rc-demo-${process.pid}-${new URL(api.base).port}`);
  const root = path.join(run, readdirSync(run).find((name) => name.startsWith("scratch-")));
  const write = (name, file, body) => { // whole, as an agent's json.dump nearly is
    mkdirSync(path.join(root, name), { recursive: true });
    writeFileSync(path.join(root, name, ".new"), body); renameSync(path.join(root, name, ".new"), path.join(root, name, file));
  };
  const meta = (name, fields) => write(name, "meta.json", JSON.stringify({ title: "Garden plan", pane: "%5", ...fields }));
  for (const [size, viewport] of [["desktop", demo.WIDE], ["phone", demo.PHONE]]) await t.test(size, async () => {
    write("garden", "index.html", "<p>Beds as of March"); meta("garden", { updating: "Adding the spring beds" });
    write("notes", "index.md", "# Notes"); meta("notes", { title: "Notes", updating: "More notes" });
    const page = await api.open(viewport, "light", "#view=scratch&open=/scratch/garden/", undefined, (p) => p.clock.install());
    const line = page.locator("#viewer-updating"), ask = () => page.clock.fastForward(5000);
    const reads = (words) => line.filter({ hasText: words }).waitFor({ timeout: 10000 });
    const spins = () => line.evaluate((node) => getComputedStyle(node, "::before").animationName);
    await reads(/^Updating: Adding the spring beds$/);
    assert.equal(await line.getAttribute("role"), "status");
    assert.ok(await line.evaluate((node) => node.getBoundingClientRect().bottom <= document.querySelector("#scratch-viewer iframe").getBoundingClientRect().top && node.scrollWidth <= node.clientWidth), "above the page, all of it in view");
    await page.evaluate(() => [...document.querySelectorAll("style")].find((s) => s.textContent.includes("demo-still")).remove());
    assert.equal(await spins(), "none"); // reduced motion: the ring stands still beside the words
    await page.emulateMedia({ reducedMotion: "no-preference" });
    assert.equal(await spins(), "logo-spin");
    writeFileSync(path.join(root, "garden", "meta.json"), "{"); // half-written: no news
    await ask(); await page.waitForTimeout(300);
    await reads(/^Updating: Adding/);
    // Nothing answers: it stops spinning and says so, then picks up again.
    meta("garden", { updating: "Adding the spring beds" });
    await page.route("**/api/scratch/garden/version", (route) => route.abort());
    await ask(); await page.waitForTimeout(200); await ask();
    await reads("trying again");
    assert.equal(await line.evaluate((node) => getComputedStyle(node, "::before").content), "none");
    await page.unroute("**/api/scratch/garden/version"); await ask();
    await reads(/^Updating: Adding the spring beds$/);
    assert.equal(await spins(), "logo-spin");
    meta("garden", { updating: "Adding the spring beds", pane: "%999" }); await ask(); // its agent's pane has closed
    await reads(/^Update stopped: /);
    assert.equal(await line.evaluate((node) => getComputedStyle(node, "::before").content), "none");
    // Done: the line goes and the page is offered afresh, though its files' times say nothing new.
    const offer = page.locator("#viewer-reload"), opens = async (name, act) => { const first = page.waitForResponse(`**/api/scratch/${name}/version`); await act(); await first; };
    const go = (name) => opens(name, () => page.evaluate((to) => { location.hash = `#view=scratch&open=/scratch/${to}/`; }, name));
    meta("garden", { updating: "Adding the spring beds" }); await ask(); await reads(/^Updating/);
    meta("garden", {}); await ask(); await offer.waitFor();
    assert.equal(await line.isVisible(), false);
    await opens("garden", () => offer.click()); await offer.waitFor({ state: "hidden" });
    // A Markdown page opened during its update leaves the saying to the line; one opened before has no bar of its own.
    await go("notes"); await reads("Updating: More notes");
    const inner = page.frameLocator("#scratch-viewer iframe").locator("body > nav > .updating");
    await inner.waitFor({ state: "attached" }); await inner.waitFor({ state: "hidden" });
    // Its own check offers an edit the folder's version does not show, and with Auto-reload off
    // takes nothing. An author's words and links in the bar's class are left alone.
    const text = page.frameLocator("#scratch-viewer iframe").locator("article");
    // One image never arrives: the viewer has spoken all the same.
    write("notes", "index.md", "# Notes\n\n![Plan](/scratch/notes/stalled.png)");
    await page.route("**/stalled.png", () => {});
    const same = { version: "same", update: { label: "Updating", what: "More notes", stopped: false } };
    await page.route("**/api/scratch/notes/version", (route) => route.fulfill({ json: same }));
    await go("garden"); await go("notes"); await inner.waitFor({ state: "attached" }); await inner.waitFor({ state: "hidden" });
    write("notes", "index.md", '# Edited\n\n## Update Bar\n\n<nav><a class="updating" href="plan.md">Provisional</a></nav>');
    const loads = []; page.on("request", (r) => { if (r.isNavigationRequest() && r.url().includes("/notes/")) loads.push(r.url()); });
    await ask(); await offer.waitFor(); await page.waitForTimeout(300);
    const asks = []; page.on("request", (r) => { if (r.url().includes("/notes/?seen=")) asks.push(r.url()); });
    await ask(); await page.waitForTimeout(300); // handed over: it asks no more
    assert.deepEqual([loads, asks], [[], []]);
    await opens("notes", () => offer.click()); await text.getByText("Provisional").waitFor();
    await inner.waitFor({ state: "hidden" }); for (const own of ["Provisional", "Update Bar"]) assert.ok(await text.getByText(own).isVisible());
    await page.unroute("**/api/scratch/notes/version");
    // Embedded in another page it has no viewer: it reloads itself, its image still on the way.
    write("notes", "index.md", "# Notes\n\n![Plan](/scratch/notes/stalled.png)");
    write("album", "index.html", '<iframe src="/scratch/notes/"></iframe>'); meta("album", { title: "Album" });
    await go("album");
    const nested = page.frameLocator("#scratch-viewer iframe").frameLocator("iframe").locator("article");
    await nested.getByText("Notes").waitFor(); write("notes", "index.md", "# Nested edit"); await ask();
    await nested.getByText("Nested edit").waitFor();
    write("plain", "index.md", "# Plain"); meta("plain", { title: "Plain" });
    await go("plain"); await line.waitFor({ state: "hidden" });
    meta("plain", { title: "Plain", updating: "Less plain" }); await ask(); await reads("Updating: Less plain");
    await go("garden"); await line.waitFor({ state: "hidden" });
    // Answers out of order: the later ask's stands.
    let release, n = 0; const held = new Promise((r) => { release = r; });
    await page.route("**/api/scratch/garden/version", async (route) => {
      const what = ++n === 1 ? "older" : "newer";
      if (n === 1) await held;
      await route.fulfill({ json: { version: "v", update: { label: "Updating", what, stopped: false } } });
    });
    await ask(); await ask(); await reads("Updating: newer");
    const late = page.waitForResponse("**/api/scratch/garden/version"); release(); await late; await page.waitForTimeout(200);
    assert.equal(await line.textContent(), "Updating: newer");
    await page.unroute("**/api/scratch/garden/version");
    // A long note scrolls in its line; another page opened inside the frame is not this one.
    write("garden", "index.html", '<a href="/scratch/release-notes-draft/">Next</a>');
    meta("garden", { updating: "beds and paths ".repeat(60) });
    await page.evaluate(() => { location.hash = "#view=scratch"; });
    await page.locator("#scratch-viewer").waitFor({ state: "hidden" });
    await page.evaluate(() => { location.hash = "#view=scratch&open=/scratch/garden/"; });
    await reads("beds and paths");
    assert.ok(await line.evaluate((node) => node.clientHeight <= 72 && node.scrollHeight > node.clientHeight));
    await page.frameLocator("#scratch-viewer iframe").locator("a").click();
    await line.waitFor({ state: "hidden" }); await ask(); await page.waitForTimeout(300);
    assert.equal(await line.isVisible(), false);
    await page.close();
  });
});

// A reload the page asks for (a placeholder's, again and again; an updating page's offer, once) waits
// while a message is being written in the viewer's box: a fresh frame took the box's focus mid-word.
// Once the box is left empty, it reloads.
for (const [kind, ask] of [["placeholder", "setInterval(() => parent.postMessage({ reload: true }, '*'), 500)"],
  ["offer", "setTimeout(() => parent.postMessage({ reload: 'offer' }, '*'), 300)"]]) {
  test(`a ${kind} reload waits for the message being written`, { skip: !demo && "no Playwright" }, async (t) => {
    const api = await demo.startDemo();
    t.after(() => api.close());
    const page = await api.open(demo.WIDE, "light", "#view=scratch&open=/scratch/t/r.html", undefined, async (p) => {
      await p.route("**/scratch/t/r.html", (route) => route.fulfill({ contentType: "text/html", body: `<script>${ask}</script>R`,
        headers: { "content-security-policy": "sandbox allow-scripts; connect-src 'none'" } })); // as openbus/scratch.py serves it
      await p.route("**/api/scratch/t/pane*", (route) => route.fulfill({ json: { pane: "%1", birth: null, about: "From t:" } })); // the demo fleet's first claude pane
      await p.route("**/api/scratch/t/version*", (route) => route.fulfill({ json: { version: "same" } })); // its files unchanged
    });
    await page.evaluate(() => { const auto = document.getElementById("viewer-auto"); auto.checked = true; auto.dispatchEvent(new Event("change")); });
    const box = page.locator("#viewer-reply");
    await box.waitFor();
    const frame = () => page.evaluate(() => { const f = document.querySelector("#scratch-viewer iframe"); return (f.tag ??= Math.random()); });
    await box.click(); await page.keyboard.type("hel");
    const typing = await frame();
    await page.waitForTimeout(1500);
    await page.keyboard.type("lo");
    assert.equal(await frame(), typing);
    assert.equal(await box.textContent(), "hello");
    assert.equal(await page.evaluate(() => document.activeElement.id), "viewer-reply");
    await page.keyboard.press("ControlOrMeta+a"); await page.keyboard.press("Backspace");
    await page.evaluate(() => document.activeElement.blur());
    await page.waitForFunction((tag) => document.querySelector("#scratch-viewer iframe").tag !== tag, typing, { timeout: 15000 });
  });
}
