// A pull request's entry on the demo server: Merge where no session is known to take it, and
// the same entry in a pane and on its question.
// Needs the Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import test from "node:test";
import { demo as browser, edit, shared } from "./helpers/demo.mjs";

test("a ready PR with no session open sends nothing until one is chosen, which is kept for its repository", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    const page = await demo.open(browser.PHONE, "light", "#view=prs", undefined, (p) => p.route("**/api/prs", async (route) => {
      const response = await route.fetch(), data = await response.json();
      Object.assign(data.prs.find((p) => p.number === 377), { pane: null });
      Object.assign(data.prs.find((p) => p.number === 398), { repo: "example-org/shop-web" }); // 412's too
      await route.fulfill({ json: data });
    }));
    const line = (n) => page.locator("article", { hasText: `#${n}` }), what = () => page.textContent("#send-what");
    const tone = { "rgb(129, 86, 0)": "orange", "rgb(20, 107, 70)": "green", "rgb(83, 101, 91)": "grey", "rgb(27, 40, 33)": "plain" }; // light mode's --amber, --accent, --muted, --fg
    await line(377).waitFor();
    const reviewers = async (n) => (await line(n).locator(".pr-chips .pr-rv").evaluateAll((rvs) => rvs.map((r) => [r.checkVisibility() && r.textContent, getComputedStyle(r).color, getComputedStyle(r.querySelector("i")).color]))).map(([who, c, mark]) => `${who} ${tone[c] || c} ${tone[mark] || mark}`);
    assert.deepEqual(await reviewers(377), ["mara plain green", "qs-review plain grey"]); // shut, GitHub's reviewer list: plain logins, only the approval's check green
    const off = await line(377).locator(".pr-chips .pr-rv").evaluateAll((rvs) => rvs.map((r) => { const range = document.createRange(), at = (b) => b.top + b.height / 2; range.selectNodeContents(r.firstChild); return Math.abs(at(r.querySelector("svg").getBoundingClientRect()) - at(range.getBoundingClientRect())); }));
    assert.ok(off.every((d) => d < 1), `each icon centred on its login, off by ${off}`);
    for (const n of [377, 412, 81, 398]) await line(n).locator("[data-pr-open]").click(); // its Merge is in the opened line
    assert.equal(await line(377).locator(".pr-body .pr-rvs").textContent(), "maraqs-review"); // opened, above its checks
    assert.match(await line(412).locator(".pr-decided").textContent(), /^Deleted the old step pages/); // what its agent decided alone
    const tones = async (n) => (await line(n).locator(".pr-chips > span:not(.pr-rv)").evaluateAll((spans) => spans.map((s) => [getComputedStyle(s).color, s.textContent]))).map(([c, said]) => `${tone[c] || c} ${said}`);
    assert.deepEqual([await tones(412), await tones(388)], [["green Simpler", "green Faster", "grey Held: Split the address step into its own PR"], ["orange Can't be undone", "grey Workflow changed"]]); // orange only for a downside
    await line(377).getByRole("button", { name: "Merge" }).click();
    await page.waitForTimeout(700); // past the half second Send always waits
    assert.match(await what(), /to which session\?$/);
    assert.ok(await page.isDisabled("#send-go") && await page.isDisabled("#send-edit"));
    await page.click("#send-to-picker summary");
    await page.locator("#send-to-picker label", { hasText: "eval harness" }).click();
    assert.match(await what(), /to eval harness\?$/);
    await page.waitForFunction(() => !document.querySelector("#send-go").disabled);
    await page.click("#send-cancel");
    // Merges of its repository, and of another; asking for a review goes to the PR's own session.
    for (const [n, to, act] of [[412, "eval harness"], [81, "screenshot refresher"], [398, "flaky test hunter", "Ask again"]]) {
      await line(n).getByRole("button", { name: act || "Merge" }).click();
      assert.ok((await what()).endsWith(`to ${to}?`), await what());
      await page.click("#send-cancel");
    }
    assert.equal(await line(377).getByRole("button", { name: "Resume its session" }).count(), 1);
    await line(377).locator(".pr-name b").evaluate((el) => el.scrollIntoView({ block: "center" })); // clear of the tab bar: opened lines are tall
    await line(377).locator(".pr-name b").click({ force: true }); // a tap on the title: the row's cover button takes it, shutting the line
    assert.equal(await line(377).getByRole("button", { name: "Resume its session" }).count(), 0);
  } finally { await demo.close(); }
});

test("a long press selects Ready lines, and Merge sends each to its own session after a confirm by session", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    const sent = [];
    const page = await demo.open(browser.PHONE, "light", "#view=prs", undefined, (p) => p.on("request", (r) => r.url().endsWith("/compose") && sent.push([r.url(), r.postData(), r.headers()["content-type"]])));
    const line = (n) => page.locator(".prs-view article", { hasText: `#${n}` }), bar = page.locator(".pr-pick");
    await line(414).waitFor();
    assert.deepEqual([await line(414).locator(".pr-s, .pr-do button, .pr-from a").count(), await line(398).locator(".pr-s").count()], [0, 0]); // a disc, not the pill, Merge or the session; nor a pill that says Your call under its heading
    await page.waitForTimeout(500); // its line has just been drawn anew, the disc over what opened it (live-lists.js)
    await line(414).locator("a.pr-disc").click(); // the disc opens its session
    await page.waitForFunction(() => location.hash.includes("pane=%2548"));
    await page.goBack();
    const at = await line(414).locator(".pr-name").boundingBox();
    await page.mouse.move(at.x + 40, at.y + 8); await page.mouse.down(); await page.waitForTimeout(700); await page.mouse.up();
    assert.equal(await page.locator(".prs-view .pr-body").count(), 0); // the press picked it, opened nothing
    await line(413).locator(".pr-name").click();
    await line(412).locator("a.pr-disc").click(); // in select mode the disc is a tick
    await line(398).locator(".pr-name").click(); // not Ready: dimmed, and not picked
    assert.deepEqual([await bar.locator("span").textContent(), await bar.locator("[data-pick=merge]").textContent(), await page.locator(".pr-picked").count()], ["3 selected", "Merge 3", 3]);
    await bar.locator("[data-pick=merge]").click();
    const groups = await page.locator(".pr-confirm section").evaluateAll((all) => all.map((s) => [s.querySelector("h3").textContent, [...s.querySelectorAll("p")].map((p) => p.textContent.match(/#\d+/)[0]).sort()]));
    assert.deepEqual(groups.toSorted(), [["e2e triage", ["#412"]], ["refunds", ["#413", "#414"]]].toSorted()); // #413 and #414 are both refunds'
    await page.click(".pr-confirm [data-pick=go]");
    await page.waitForFunction(() => document.querySelectorAll(".pr-picked").length === 0);
    assert.ok(await bar.isHidden());
    for (let i = 0; sent.length < 3 && i < 100; i++) await page.waitForTimeout(100); // sent one after another
    const prs = (await page.evaluate(() => fetch("/api/prs").then((r) => r.json()))).prs.filter((p) => [412, 413, 414].includes(p.number));
    const got = await Promise.all(sent.map(async ([url, body, type]) => `${decodeURIComponent(url).match(/%\d+/)[0]} ${(await new Response(body, { headers: { "content-type": type } }).formData()).getAll("text")}`));
    const link = (n) => prs.find((p) => p.number === n).url;
    assert.deepEqual(got.sort(), [`%48 merge ${link(413)}`, `%48 merge ${link(414)}`, `%9 merge ${link(412)}`]); // each to its own session, its own PR and nothing else
  } finally { await demo.close(); }
});

test("with a mouse, a Ready line's tick shows on hover and starts select mode; a click or shift-click then picks", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    const page = await demo.open(browser.WIDE, "light", "#view=prs", undefined, (p) => edit(p, "**/api/prs", (data) => { data.prs.find((p) => p.number === 414).reviewers = [{ login: "platformreleaseengineeringmaintainer", state: "APPROVED", older: true }]; data.prs.find((p) => p.number === 412).reviewers = []; data.prs.find((p) => p.number === 413).reviewers = [{ login: "bo", state: "APPROVED", older: null }, { login: "cy", state: "DISMISSED" }]; }));
    const line = (n) => page.locator(".prs-view article", { hasText: `#${n}` }), bar = page.locator(".pr-pick");
    await line(414).waitFor();
    assert.ok(await line(414).locator(".pr-tick").isHidden());
    await line(414).locator("[data-pr-open]").click();
    assert.deepEqual(await page.locator(".pr-head span").evaluateAll((s) => s.slice(0, 2).map((x) => x.textContent)), ["State", "Reviewers"]); // wide, reviewers have their own column
    assert.deepEqual([await line(414).locator(".pr-rvs.pr-wide").textContent(), await line(377).locator(".pr-rvs.pr-wide").textContent(), await line(412).locator(".pr-rvs.pr-wide").textContent()], ["platformreleaseengineeringmaintainerearlier version", "maraqs-review", "—"]);
    assert.ok(await line(414).locator(".pr-chips .pr-rv").isHidden()); // and not again among the chips
    assert.ok(await line(414).locator(".pr-rvs.pr-wide").evaluate((s) => s.clientWidth > 0 && s.scrollWidth <= s.clientWidth && s.checkVisibility())); // shown, a long login wrapping whole
    assert.equal(await line(414).locator(".pr-rvs.pr-wide small").textContent(), "earlier version"); // opened, an approval of an older version says so
    assert.equal(await line(414).locator(".pr-rvs.pr-wide [role=img]").getAttribute("aria-label"), "Approved, earlier version");
    const notes = () => line(413).locator(".pr-rvs.pr-wide small").evaluateAll((s) => s.map((n) => n.checkVisibility() && n.textContent));
    assert.deepEqual(await notes(), [false, false]); // shut, the icons alone
    await line(413).locator("[data-pr-open]").click();
    assert.deepEqual(await notes(), ["version unchecked", "dismissed"]);
    await line(413).locator("[data-pr-open]").click();
    await line(414).hover();
    await line(414).locator(".pr-tick").click();
    await line(414).locator(".pr-file summary").first().click(); // reading a file draws the line anew
    await line(414).locator(".pr-file[open] > :not(summary)").first().waitFor();
    assert.deepEqual([await line(414).locator(".pr-tick").getAttribute("aria-pressed"), await bar.locator("span").textContent()], ["true", "1 selected"]); // before a poll paints the picks again
    assert.ok(await line(412).locator(".pr-tick").isVisible()); // every Ready line's tick, hovered or not
    await line(412).locator(".pr-name").click();
    assert.equal(await bar.locator("[data-pick=merge]").textContent(), "Merge 2");
    await bar.locator("[data-pick=cancel]").click();
    await line(413).locator(".pr-name").click({ modifiers: ["Shift"] }); // a shift-click starts it too
    assert.deepEqual([await bar.locator("span").textContent(), await line(413).locator(".pr-body").count()], ["1 selected", 0]);
  } finally { await demo.close(); }
});

test("a merge sent shows its line as Merging at once, with no Merge and nothing to pick; the select bar leaves the last line in reach", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    let sent = false; // the demo answers sends without a daemon: this stands for the one noting the merge
    const page = await demo.open(browser.PHONE, "light", "#view=prs", undefined, async (p) => {
      p.on("request", (r) => { if (r.url().endsWith("/compose")) sent = true; });
      await p.route("**/api/prs", async (route) => {
        const data = await (await route.fetch()).json();
        if (sent) Object.assign(data.prs.find((p) => p.number === 414), { state: "merging", why: "merge sent to its session, not on its base yet" });
        await route.fulfill({ json: data });
      });
    });
    const line = (n) => page.locator(".prs-view article", { hasText: `#${n}` });
    await line(414).locator("[data-pr-open]").click();
    await line(414).getByRole("button", { name: "Merge" }).click();
    await page.waitForFunction(() => !document.querySelector("#send-go").disabled);
    await page.click("#send-go");
    await line(414).locator(".pr-s", { hasText: "Merging" }).waitFor({ timeout: 5000 }); // not at the next poll, 30 s on
    assert.equal(await line(414).locator("a.pr-disc, button", { hasText: "Merge" }).count(), 0);
    // A long press on a line's title, scrolled clear of the tab bar: opened lines are tall.
    const press = async (n) => { await line(n).locator(".pr-name").evaluate((el) => el.scrollIntoView({ block: "center" })); const at = await line(n).locator(".pr-name").boundingBox(); await page.mouse.move(at.x + 40, at.y + 8); await page.mouse.down(); await page.waitForTimeout(700); await page.mouse.up(); };
    await press(414); // Merging: no select mode
    assert.ok(await page.locator(".pr-pick").isHidden());
    await press(377); // a Ready one starts it
    await line(414).locator(".pr-name").click(); // Merging: not picked
    assert.equal(await page.textContent(".pr-pick span"), "1 selected");
    await page.evaluate(() => { document.querySelector(".pr-group[data-group=more]").open = true; });
    await page.locator(".pr-group[data-group=more] article").first().waitFor(); // drawn on its toggle, later
    await page.evaluate(() => { const l = document.querySelector("#landing"); l.scrollTop = l.scrollHeight; });
    const [last, bar] = await page.evaluate(() => [[...document.querySelectorAll(".pr-group[data-group=more] article")].at(-1), document.querySelector(".pr-pick")].map((n) => n.getBoundingClientRect().toJSON()));
    assert.ok(last.bottom <= bar.top, `${last.bottom} > ${bar.top}`);
  } finally { await demo.close(); }
});

test("each line says under its title what it changes, on a phone and wide; wide, the title reads whole under headers that stay", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    for (const size of [browser.PHONE, { ...browser.WIDE, height: 640 }]) {
      const page = await demo.open(size, "light", "#view=prs", undefined, (p) => edit(p, "**/api/prs", (data) => { data.prs.find((p) => p.number === 414).title = "Refund button on the order page, with the reason the shopper gave, test_refund_keeps_the_reason_and_the_amount_left_to_refund_after_a_partial_one"; data.prs.find((p) => p.number === 412).reviewers.push({ login: "ana", state: "APPROVED", older: true }); }));
      const entry = page.locator(".prs-view .pr-entry", { hasText: "#414" }).first();
      await entry.waitFor();
      assert.equal(await page.locator('.pr-group[data-group="call"] .pr-s').count(), 0); // no pill that says its group's heading again
      if (size.width > 1000) {
        assert.ok(await entry.locator(".pr-name").evaluate((n) => n.scrollHeight <= n.clientHeight + 1 && n.scrollWidth <= n.clientWidth && n.getBoundingClientRect().width > 300)); // never cut to "…"
        await page.locator('.pr-group[data-group="more"] summary').click();
        await page.locator("#landing").evaluate((l) => { l.scrollTop += 400; });
        const [search, head] = await Promise.all([".prs-view .search", ".pr-head"].map((s) => page.locator(s).boundingBox()));
        assert.ok(head.y >= search.y + search.height && head.y < search.y + search.height + 12, JSON.stringify([search, head])); // right under the search
      }
      const [title, said] = await Promise.all([".pr-name", ".pr-sum"].map((s) => entry.locator(s).boundingBox()));
      assert.match(await entry.locator(".pr-sum").textContent(), /^The order page gets a Refund button/);
      assert.ok(said.y >= title.y + title.height - 1 && Math.abs(said.x - title.x) < 2, JSON.stringify([size, title, said]));
      const other = page.locator(".prs-view .pr-entry", { hasText: "#412" }).first();
      const notes = (s) => other.locator(s).evaluateAll((n) => n.map((x) => x.checkVisibility() && x.textContent));
      if (size.width < 1000) assert.deepEqual(await notes(".pr-chips small"), [false]); // shut, the icons alone
      await other.locator("[data-pr-open]").click();
      assert.equal(await other.locator(".pr-body .pr-rvs").textContent(), "qs-reviewanaearlier version"); // and an opened line lists its reviewers
      assert.deepEqual(await notes(size.width < 1000 ? ".pr-body small" : ".pr-rvs.pr-wide small"), ["earlier version"]); // with what an icon can't say
      assert.equal(await other.locator(".pr-chips .pr-rv").evaluateAll((r) => r.filter((x) => x.checkVisibility()).length), 0); // and once
      await page.close();
    }
  } finally { await demo.close(); }
});

test("a search finds a folded pull request by its number, and clearing it puts the page back", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    const page = await demo.open(browser.PHONE, "light", "#view=prs"), box = page.getByLabel("Find a pull request");
    const lines = page.locator(".prs-view .pr-entry:visible");
    await lines.first().waitFor();
    const before = await lines.count(), first = () => page.locator('[data-group="ready"] .pr-name').first().textContent();
    const latest = await first();
    await page.click("#prs-sort-picker summary");
    await page.locator("#prs-sort-picker label", { hasText: "Waiting longest" }).click();
    assert.notEqual(await first(), latest);
    assert.equal(await page.evaluate(() => localStorage.getItem("tmuxrc-prs-sort")), "waiting");
    await box.fill("#401"); // no pane has it: it is in the folded line
    assert.deepEqual([await lines.count(), /#401/.test(await lines.first().textContent())], [1, true]);
    await box.fill("zzz");
    assert.match(await page.locator(".pr-none").textContent(), /^Nothing matches "zzz"/);
    await page.click(".prs-view .search-clear");
    assert.equal(await lines.count(), before);
  } finally { await demo.close(); }
});

test("a repository that can't be fetched is named on the page and in its entry, until it can", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    let ago = 10800;
    const page = await demo.open(browser.PHONE, "light", "#view=prs", undefined, (p) => p.route("**/api/prs", async (route) => {
      const response = await route.fetch(), data = await response.json(), now = await p.evaluate(() => Date.now() / 1000);
      for (const pr of data.prs) pr.stale = ago && pr.repo.endsWith("/shop-api") ? now - ago : null;
      await route.fulfill({ json: data });
    }));
    const line = page.locator(".prs-view article", { hasText: "#398" }), said = line.locator(".pr-late"), again = () => page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await line.locator(".pr-name b").click({ force: true });
    assert.equal(await page.textContent(".pr-behind"), "Lines may be old. Can't update from GitHub: example-org/shop-api (last 3 h ago).");
    assert.equal(await said.textContent(), "These lines may be old. Can't update example-org/shop-api from GitHub (last 3 h ago).");
    const link = line.getByRole("link", { name: "on GitHub" });
    await link.focus();
    ago = 14400;
    await again();
    await said.filter({ hasText: "4 h" }).waitFor();
    assert.ok(await link.evaluate((a) => a === document.activeElement)); // an older age redraws nothing else
    ago = 0;
    await again();
    await said.waitFor({ state: "hidden" });
    assert.ok(await link.evaluate((a) => a === document.activeElement));
    assert.ok(await page.locator(".pr-behind").isHidden());
  } finally { await demo.close(); }
});

test("a question's pull request opens where it is asked, and reads a file's changes only on a tap", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    const asked = [], diffs = [];
    const page = await demo.open(browser.PHONE, "light", "#pane=%2548", undefined, async (p) => {
      await p.route("**/api/prs?**", async (route) => { // the export doesn't know #414
        asked.push(route.request().url());
        const response = await route.fetch(), data = await response.json();
        await route.fulfill({ json: { ...data, prs: data.prs.filter((pr) => pr.number !== 414) } });
      });
      p.on("request", (r) => r.url().includes("/api/prs/diff") && diffs.push(r.url()));
    });
    const entry = page.locator("#ask-link .pr-entry");
    await entry.waitFor();
    assert.equal(await entry.count(), 1);
    assert.match(await page.locator("#ask-link > a").textContent(), /Refund button/); // still its link, with nothing to open
    assert.match(await page.locator("#pr-links > *").first().textContent(), /Refund button|Partial refunds/);
    assert.equal(await page.locator("#ask-link .pr-do button").count(), 0); // the question has its own answers
    await page.waitForTimeout(500); // its link was there until just now: it takes no tap at first (live-lists.js)
    await entry.locator(".pr-name b").click({ force: true });
    assert.equal(await page.locator("#pr-links .pr-body").count(), 0); // open there, not in the list under it
    assert.equal(diffs.length, 0);
    const file = entry.locator(".pr-file").first();
    for (let i = 0; i < 3; i++) await file.locator("summary").click(); // opened, shut, opened
    await entry.locator(".pr-diff").waitFor();
    assert.equal(diffs.length, 1);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), 0);
    assert.deepEqual(await page.locator("#pr-links .pr-from").allTextContents(), ["", "Merge"]); // a ready one in the pane's list has it; #414 has only its lines
    await page.locator("#pr-links").getByRole("button", { name: "Merge" }).click();
    assert.match(await page.textContent("#send-what"), /^Send "merge https:\S*\/413" to refunds\?$/); // the pane you are in
    assert.ok(!await page.isVisible("#send-to-picker")); // whoever its repository's merges go to from the list
    await page.click("#send-cancel");
    assert.equal(await page.locator("#pr-links .pr-body").count(), 0); // and that opened nothing
    for (const open of [1, 0]) { // its arrow opens it, and shuts it
      const arrow = page.locator("#pr-links .pr-do").first();
      await arrow.evaluate((el) => el.scrollIntoView({ block: "center" }));
      const at = await arrow.boundingBox();
      await page.mouse.click(at.x + at.width - 10, at.y + at.height / 2);
      assert.equal(await page.locator("#pr-links .pr-body").count(), open);
    }
    const ready = page.locator("#pr-links .pr-entry", { hasText: "#413" });
    assert.ok(await ready.locator(".pr-sum").isHidden()); // shut, a card stays short
    await ready.locator(".pr-name b").click({ force: true });
    assert.match(await ready.locator(".pr-sum").textContent(), /^Support can refund part of an order/); // opened, what it changes
    assert.ok(await ready.locator(".pr-sum").isVisible());
    assert.equal(await ready.locator(".pr-body .pr-rvs").textContent(), "maraqs-review"); // and who reviewed it
    await ready.locator(".pr-name b").click({ force: true });
    await page.evaluate(() => { location.hash = "#pane=%259"; });
    await page.locator("#pr-links .pr-entry", { hasText: "#412" }).waitFor();
    await page.evaluate(() => { location.hash = "#pane=%2548"; });
    await entry.waitFor();
    await entry.locator(".pr-diff").waitFor(); // drawn anew, the file being read is still open
    assert.equal(diffs.length, 1);
    await file.locator("summary").click();
    await page.evaluate(() => { document.querySelector("#ask-link .pr-entry")._paint(); });
    assert.equal(await file.evaluate((d) => d.open), false); // and one shut stays shut
    await page.evaluate(() => { window.drawn = document.querySelector("#ask-link .pr-entry"); });
    for (const view of ["terminal", "summary"]) await page.click(`#view-${view}`);
    assert.ok(await page.evaluate(() => drawn.isConnected)); // drawn again in place: a tap or an answer under way isn't lost
    assert.equal(asked.filter((url) => url.includes("pull%2F413")).length, 1); // a minute's answer, however often it is opened
  } finally { await demo.close(); }
});

test("Not yet and Later open a form on a Ready line, and Later holds it until the time typed", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    const held = [], sent = [];
    let release, gates = [];
    const saved = { 388: { kind: "held", reason: "Rename it first", until: null, at: 1 } }; // the board: an older Not yet, readings held open across the saves, then one that has them
    const delivered = new Promise((done) => { release = done; }); // a session slow to take the task
    const page = await demo.open(browser.PHONE, "light", "#view=prs", undefined, async (p) => {
      p.on("request", (r) => r.url().endsWith("/compose") && sent.push(r.postData()));
      await p.route("**/compose", async (route) => { await delivered; await route.continue(); });
      await p.route("**/api/prs", async (route) => {
        const has = { ...saved };
        await gates.shift()?.promise;
        try {
          const response = await route.fetch(), data = await response.json();
          for (const p of data.prs) if (p.number in has) p.held = has[p.number];
          await route.fulfill({ response, json: data });
        } catch { /* the page dropped it, or closed */ }
      });
      await p.route("**/api/prs/hold", async (route) => {
        const body = route.request().postDataJSON();
        saved[body.number] = { ...body, kind: body.until ? "later" : "held", at: Date.now() / 1000 }; // as the route answers
        held.push(body); await route.fulfill({ json: saved[body.number] });
      });
    });
    const line = page.locator(".prs-view article", { hasText: "#412" });
    await line.locator("[data-pr-open]").click();
    await line.getByRole("button", { name: "Not yet" }).click();
    assert.ok(await line.locator("textarea").evaluate((t) => t === document.activeElement));
    // A tap on Cancel at the screen's foot, where the tab bar comes back once the typing ends, is Cancel's.
    const cancel = line.getByRole("button", { name: "Cancel" });
    await cancel.evaluate((b) => b.scrollIntoView({ block: "end" }));
    const at = await cancel.boundingBox();
    await page.touchscreen.tap(at.x + at.width / 2, at.y + at.height / 2);
    await line.locator(".pr-hold").waitFor({ state: "detached", timeout: 2000 });
    await page.locator("#list-nav").waitFor({ timeout: 2000 }); // and the typing is over: the tabs are back
    // Typing in its box, a tap on Later at the screen's foot switches the form: the line above opened, to put it there.
    const above = page.locator(".prs-view article", { hasText: "#413" }).locator("[data-pr-open]");
    await above.click();
    await line.getByRole("button", { name: "Not yet" }).click();
    const switcher = line.getByRole("button", { name: "Later" });
    await switcher.evaluate((b) => b.scrollIntoView({ block: "end" }));
    const to = await switcher.boundingBox();
    await page.touchscreen.tap(to.x + to.width / 2, to.y + to.height / 2);
    await line.locator("input[name=when]").waitFor({ timeout: 2000 });
    await line.getByRole("button", { name: "Cancel" }).click();
    await above.click();
    await line.getByRole("button", { name: "Later" }).click();
    await line.locator("input[name=when]").fill("tonight");
    // Its reason, up to the server's 2,000 characters (not UTF-16 units), reaches the PR's session on
    // one line; one longer stays in the box, unsent.
    await line.locator("textarea").fill("\u{1F600}".repeat(2001));
    await line.locator(".pr-hold [type=submit]").click();
    await page.waitForFunction(() => document.querySelector("#notice")?.textContent.includes("2,000"));
    assert.equal(await line.locator("textarea").inputValue(), "\u{1F600}".repeat(2001));
    const again = `${" again".repeat(330)}${"\u{1F600}".repeat(6)}`; // 2,000 characters in all
    await line.locator("textarea").fill(`Split it.\nThen${again}`);
    gates = [Promise.withResolvers(), Promise.withResolvers()];
    const [late, next] = gates, asked = page.waitForRequest((r) => r.url().endsWith("/api/prs"));
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange"))); // a reading begun before the save
    await asked;
    await line.locator(".pr-hold [type=submit]").click();
    const until = () => held[0].until, shown = async () => line.locator(".pr-held").textContent(), want = async () => `Later: after ${await page.evaluate((u) => new Date(u * 1000).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }), until())}: Split it.\nThen${again}`;
    await line.locator(".pr-held", { hasText: "Later: after" }).waitFor({ timeout: 5000 }); // over the demo's own hold: shown while the task waits, and after the board is read again
    assert.equal(await shown(), await want());
    // A second, short Later on another line, over by the time the old reading lands: it shows no
    // hold then, and the first keeps its own.
    const other = page.locator(".prs-view article", { hasText: "#388" });
    await other.locator("[data-pr-open]").click();
    assert.equal(await other.locator(".pr-held").textContent(), "Held: Rename it first");
    await other.getByRole("button", { name: "Later" }).click();
    await other.locator("input[name=when]").fill("in 5m");
    await other.locator(".pr-hold [type=submit]").click();
    await other.locator(".pr-held", { hasText: "Later: after" }).waitFor({ timeout: 5000 });
    await page.getByRole("searchbox", { name: "Find a pull request" }).dispatchEvent("input"); // redrawn
    assert.equal(await shown(), await want());
    await page.clock.setSystemTime(await page.evaluate(() => Date.now()) + 600000);
    saved[388] = null; // over: the board reads no hold on it now, nor the one it replaced
    const asks = page.waitForRequest((r) => r.url().endsWith("/api/prs"));
    late.resolve(); // the reading from before the saves, drawn once the next is asked for
    await asks;
    assert.equal(await shown(), await want());
    assert.equal(await other.locator(".pr-held").count(), 0);
    const drawn = page.waitForResponse((r) => r.url().endsWith("/api/prs")).then(() => page.waitForTimeout(300));
    next.resolve(); // then one that has them
    await drawn;
    assert.equal(await shown(), await want());
    assert.equal(await other.locator(".pr-held").count(), 0);
    release();
    await page.waitForFunction(() => document.querySelector("#notice")?.textContent.includes("Sent to"));
    assert.equal(held.length, 2);
    assert.deepEqual([held[0].number, held[0].head, held[0].reason], [412, (412).toString(16).padStart(40, "0"), `Split it.\nThen${again}`]);
    assert.ok(sent.length === 1 && sent[0].includes(`: Split it. Then${again}.\r\n`));
    assert.equal(new Date(held[0].until * 1000).getUTCHours(), 22); // tonight, in the browser's UTC
  } finally { await demo.close(); }
});

test("the folded sidebar shows the merge nudge as an icon that fits, with its words as the label", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared({ TMUXRC_MERGE_NUDGE_HOURS: "12", TMUXRC_WORK_CAP: "10" }); // the demo's PRs are older than that, whatever this shell sets
  try {
    const page = await demo.open(browser.WIDE, "light", "#pane=%259"), nudge = page.locator("#nudge");
    await nudge.locator("b").waitFor();
    assert.equal(await nudge.locator("svg").isVisible(), false);
    await page.click("#collapse");
    await nudge.locator("svg").waitFor();
    assert.equal(await nudge.locator("b").isVisible(), false);
    assert.match(await nudge.getAttribute("aria-label"), /ready: merge or say why not: #\d+/);
    const { x, width } = await nudge.boundingBox();
    assert.ok(x >= 0 && x + width <= 60, `${x} + ${width}`);
  } finally { await demo.close(); }
});

test("with anything outstanding, Merge anyway lists it above and sends what the user saw", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await shared();
  try {
    const sent = []; // the demo answers sends without a daemon: what reached it
    const page = await demo.open(browser.PHONE, "light", "#view=prs", undefined, async (p) => {
      p.on("request", (r) => { if (r.url().endsWith("/compose")) sent.push(`${decodeURIComponent(r.url())} ${r.postData()}`); });
      await p.route(/\/api\/prs(\?|$)/, async (route) => { // #409's own session is another pane than the one that lists it
        const response = await route.fetch(), json = await response.json();
        for (const pr of json.prs || []) if (pr.number === 409) pr.pane = "%9";
        await route.fulfill({ response, json });
      });
    });
    await page.click('.prs-view [data-group="more"] summary');
    const line = page.locator(".prs-view article", { hasText: "#409" });
    await line.locator("[data-pr-open]").click();
    assert.match(await line.locator(".pr-checks.out").textContent(), /4 unresolved threads.*qs-review found 4 to fix \(4 P2\), but hasn't seen the last 2 commits/);
    await line.locator(".pr-finding summary").first().click();
    assert.match(await line.locator(".pr-finding[open]").textContent(), /units it reserved stay held.*the thread on GitHub/);
    assert.equal(await line.getByRole("button", { name: "Merge", exact: true }).count(), 0);
    await line.getByRole("button", { name: "Merge anyway" }).click();
    const override = /merge https:\S*\/409 anyway: I have seen what is outstanding \(4 unresolved threads; qs-review found 4 to fix \(4 P2\), but hasn't seen the last 2 commits\) and want it merged as it is/;
    assert.match(await page.textContent("#send-what"), override);
    await page.waitForTimeout(700); // past the half second Send always waits
    assert.deepEqual(sent, []); // nothing goes before the sheet's Send
    await page.waitForFunction(() => !document.querySelector("#send-go").disabled);
    await page.click("#send-go");
    for (let i = 0; i < 50 && !sent.length; i++) await page.waitForTimeout(100);
    assert.equal(sent.length, 1);
    assert.match(sent[0], override); // the form the daemon types into the pane
    await page.evaluate(() => { location.hash = "#pane=%4"; }); // the pane that lists it offers it too
    const entry = page.locator("#pr-links .pr-entry", { hasText: "#409" });
    assert.equal(await entry.locator(".pr-body").count(), 0);
    await entry.getByRole("button", { name: "Merge anyway" }).click(); // its first tap opens it on what is outstanding
    await entry.locator(".pr-checks.out").waitFor();
    assert.ok(!await page.isVisible("#send-go") && sent.length === 1); // and drafts nothing
    await entry.locator(".pr-body > .pr-checks.out + .pr-acts .pr-anyway").click(); // then the button is under it, not atop
    assert.equal(await entry.locator(".pr-from button").count(), 0);
    assert.match(await page.textContent("#send-what"), override);
    await page.waitForFunction(() => !document.querySelector("#send-go").disabled);
    await page.click("#send-go");
    for (let i = 0; i < 50 && sent.length < 2; i++) await page.waitForTimeout(100);
    assert.ok(sent.length === 2 && override.test(sent[1]) && sent[1].includes("/%4/compose"), sent[1]); // to the pane on screen, not its own (%9)
  } finally { await demo.close(); }
});

test("a tap on the merge nudge lands on its first PR's Not yet, and a hold there takes it out of the count", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo(undefined, { TMUXRC_MERGE_NUDGE_HOURS: "12", TMUXRC_WORK_CAP: "10" });
  try {
    const page = await demo.open(browser.PHONE, "light", "#view=prs"), nudge = page.locator("#nudge");
    await page.locator(".prs-view article").first().waitFor();
    await page.locator('[data-group="ready"] > summary').click(); // Ready folded, then a search left behind, and the list kept
    await page.getByRole("searchbox", { name: "Find a pull request" }).fill("nothing like it");
    await page.goto(page.url().replace(/#.*/, "#filter=attention"));
    await nudge.locator("b").waitFor();
    const before = await nudge.locator("b").textContent(), first = (await nudge.locator("span").textContent()).match(/^#(\d+)/)[1];
    await nudge.click();
    const line = page.locator("article", { hasText: `#${first}` }), box = line.locator(".pr-hold textarea");
    await box.waitFor();
    await page.waitForTimeout(300); // past the frame it scrolls in
    const { y, height } = await box.boundingBox();
    assert.ok(y >= 0 && y + height <= browser.PHONE.height, `${y} + ${height}`); // in view, not only shown
    assert.ok(await line.locator(".pr-hold").getByRole("button", { name: "Hold" }).isVisible());
    await box.fill("Waits on another team's release");
    await line.locator(".pr-hold").getByRole("button", { name: "Hold" }).click();
    await line.locator(".pr-chips", { hasText: "Held: Waits on another team's release" }).waitFor();
    await page.goto(page.url().replace(/#.*/, "#filter=attention"));
    await page.waitForFunction((was) => { const b = document.querySelector("#nudge b"); return b && b.textContent !== was; }, before);
    assert.equal(Number((await nudge.locator("b").textContent()).match(/^\d+/)?.[0] ?? 1), Number(before.match(/^\d+/)?.[0] ?? 1) - 1);
    assert.ok(!(await nudge.locator("span").textContent()).includes(`#${first} `));
    await page.goto(page.url().replace(/#.*/, "#view=prs")); // the line still open
    await line.getByRole("button", { name: "Unhold" }).click();
    await line.locator(".pr-chips", { hasText: "Held:" }).waitFor({ state: "detached" }); // the daemon's next look tells it again
  } finally { await demo.close(); }
});

test("a tap on the merge nudge keeps its PR through a reading that failed, and opens it on the next", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo(undefined, { TMUXRC_MERGE_NUDGE_HOURS: "12", TMUXRC_WORK_CAP: "10" });
  try {
    let fail = false;
    const page = await demo.open(browser.PHONE, "light", "#filter=attention", undefined, (p) => p.route("**/api/prs", async (route) => {
      const response = await route.fetch(), data = await response.json();
      if (fail) Object.assign(data, { failed: "unreachable", prs: data.prs.filter((q) => q.number !== 388) });
      fail = false; // one reading only
      await route.fulfill({ response, json: data });
    })), nudge = page.locator("#nudge");
    await nudge.locator("b").waitFor();
    assert.match(await nudge.locator("span").textContent(), /^#388 /);
    fail = true;
    const failed = page.waitForResponse((r) => r.url().endsWith("/api/prs"));
    await page.waitForTimeout(500); // a pane's card was there as the list loaded (live-lists.js)
    await nudge.click();
    await failed;
    await page.waitForTimeout(300);
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange"))); // the next reading, sooner than its poll
    await page.locator("article", { hasText: "#388" }).locator(".pr-hold textarea").waitFor();
  } finally { await demo.close(); }
});

test("a Later with no reason says when it ends", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const page = await demo.open(browser.PHONE, "light", "#view=prs"), line = page.locator(".prs-view article", { hasText: "#388" });
    await line.locator("[data-pr-open]").click();
    await line.getByRole("button", { name: "Later" }).click();
    await line.locator("input[name=when]").fill("tonight");
    await line.locator(".pr-hold [type=submit]").click();
    await page.waitForFunction(() => /^Held until /.test(document.querySelector("#notice")?.textContent || ""));
  } finally { await demo.close(); }
});
