// Plan usage draws every quota of a window on one chart: Claude's Fable on Weekly, and an
// Antigravity login's two model families as one account, each told apart by its row's words and
// its line. A tap on a row picks that quota out, and a second lets go. Needs the Makefile's
// Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Plan usage folds each quota into its window's chart, and a row picks one out", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=usage");
    const weekly = page.locator(".uv-card", { has: page.locator("h3", { hasText: /^Weekly 7d$/ }) });
    await weekly.locator(".uv-chart canvas").waitFor();
    assert.deepEqual(await page.locator(".uv-card h3").allTextContents(), ["5-hour 5h", "Weekly 7d"]); // no Weekly Fable
    const rows = weekly.locator(".uv-pick");
    assert.deepEqual((await rows.allTextContents()).map((t) => t.trim()).sort(),
      ["Antigravity · Claude & GPT", "Antigravity · Gemini", "Codex", "Work", "Work · Fable"]);
    // One account, one colour; its quotas by their lines, the plain one solid.
    // Each one's lines: its earlier windows, its current one, its forecast.
    const lines = () => weekly.locator(".uv-chart").evaluate((el) => window.echarts.getInstanceByDom(el).getOption().series
      .filter((s) => s.type === "line" && s.name).reduce((o, s) => ({ ...o, [s.name]: [...o[s.name] || [], s.lineStyle] }), {}));
    let style = await lines();
    assert.equal(style["Work · Fable"][0].color, style.Work[0].color);
    assert.equal(style["Antigravity · Gemini"][0].color, style["Antigravity · Claude & GPT"][0].color);
    assert.equal(style.Work[0].type, "solid");
    for (const i of [0, 2]) { // the line and its forecast, each its own
      assert.notDeepEqual(style["Work · Fable"][i].type, style.Work[i].type);
      assert.notDeepEqual(style["Antigravity · Gemini"][i].type, style["Antigravity · Claude & GPT"][i].type);
    }
    // Picked out: pressed, the rest dimmed, and the touch reading is its alone.
    const fable = rows.filter({ hasText: "Fable" }), touch = async (on = page) => {
      const chart = on.locator(".uv-card").nth(1).locator(".uv-chart"), tip = on.locator(".uv-card").nth(1).locator(".uv-tip span");
      await chart.locator("canvas").waitFor(); // echarts loads late: a touch before it lands reads nothing
      await chart.scrollIntoViewIfNeeded();
      const box = await chart.boundingBox();
      await on.mouse.click(box.x + box.width * 0.6, box.y + box.height / 2);
      await tip.first().waitFor();
      return (await tip.allTextContents()).map((t) => t.trim().replace(/ \d+%$/, "")).sort();
    };
    await fable.click();
    assert.equal(await fable.getAttribute("aria-pressed"), "true");
    style = await lines();
    assert.ok(style.Work[0].opacity < style["Work · Fable"][0].opacity / 2, JSON.stringify(style));
    assert.deepEqual(await touch(), ["Work · Fable"]);
    await fable.click(); // a second tap lets go
    assert.equal(await fable.getAttribute("aria-pressed"), "false");
    assert.equal((await touch()).length, 5);
    // Filters a browser saved when a Google login's family was part of its id: still those logins.
    // Antigravity's Gemini, with only Claude & GPT reported; then only its error, as when its reads fail.
    // And of two Gemini CLI logins, one dir inside the other's name, the second's.
    const DIRS = ["/srv/cli/.gemini", "/srv/cli/.gemini work/.gemini"], SAVED = ["antigravity ~/.gemini/antigravity-cli Gemini", `gemini ${DIRS[1]} Pro`];
    const picked = async (change, dirs = DIRS, [key, saved] = ["tmuxrc-usage-accounts", SAVED]) => {
      const p = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
        await p.addInitScript(([k, v]) => localStorage.setItem(k, JSON.stringify(v)), [key, saved]);
        await p.route("**/api/usage*", async (route) => {
          const response = await route.fetch(), data = await response.json(), codex = data.accounts.find((a) => a.provider === "codex");
          data.accounts = change(data.accounts).concat(dirs.map((d) => ({ ...codex, provider: "gemini", family: "Pro", dirs: [d] })));
          await route.fulfill({ response, json: data });
        });
      });
      await p.click(".uv-filter summary");
      return p.locator(".uv-filter .acct-opt[aria-pressed=true]").evaluateAll((els) => els.map((e) => e.dataset.id));
    };
    const ids = ["antigravity ~/.gemini/antigravity-cli", `gemini ${DIRS[1]}`];
    assert.deepEqual(await picked((list) => list.filter((a) => a.family !== "Gemini")), ids);
    assert.deepEqual(await picked((list) => [...list.filter((a) => a.provider !== "antigravity"),
      { ...list.find((a) => a.provider === "antigravity"), family: undefined, windows: [], error: "unavailable" }]), ids);
    // A pick saved by this version is never read as an old one: the longer login, offline, is not the shorter.
    assert.deepEqual(await picked((list) => list, DIRS.slice(0, 1), ["tmuxrc-usage-accounts-2", [`gemini ${DIRS[1]}`]]), [""]); // "All accounts"
    // A quota row keeps focus over redraws that change nothing ("All accounts" again, clicked without
    // moving focus), before a pick and after one made by keyboard, so a second Enter lets go.
    const redraw = () => page.locator(".uv-filter .acct-opt[data-id='']").evaluate((el) => el.click());
    await rows.first().focus();
    await redraw();
    assert.ok(await rows.first().evaluate((el) => el === document.activeElement), "focus kept");
    await page.keyboard.press("Enter");
    await redraw();
    assert.ok(await rows.first().evaluate((el) => el === document.activeElement && el.ariaPressed === "true"), "focus kept after a pick");
    await page.keyboard.press("Enter");
    assert.equal(await rows.first().getAttribute("aria-pressed"), "false");
    // A long account name: its row truncates the name, never the quota or the reset, and so does its touch reading.
    const long = await api.open(demo.PHONE, "light", "#view=usage", undefined, (p) => p.route("**/api/accounts", async (route) => {
      const response = await route.fetch(), data = await response.json();
      for (const a of data.profiles) if (a.provider === "claude") a.name = "a-rather-long-account-name@example.com";
      await route.fulfill({ response, json: data });
    }));
    const row = long.locator(".uv-card").nth(1).locator(".uv-read", { hasText: "Fable" });
    await row.locator(".uv-pick").click();
    await touch(long);
    const shown = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.right <= innerWidth && el.scrollWidth <= el.clientWidth + 1; };
    assert.ok(await row.locator(".uv-q").evaluate(shown), "the quota label shows whole");
    assert.match(await long.locator(".uv-card").nth(1).locator(".uv-read", { hasText: "Codex" }).locator(".uv-status").textContent(), /full .* · resets /);
    for (const status of await long.locator(".uv-card").nth(1).locator(".uv-status").all()) // Codex's too, "full … · resets …", in the same narrow column
      assert.ok(await status.evaluate((el) => /resets/.test(el.textContent) && el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth), "the reset shows whole");
    const reading = long.locator(".uv-card").nth(1).locator(".uv-tip span").first();
    assert.equal(await reading.locator("em").textContent(), "a-rather-long-account-name@example.com"); // the part that truncates
    assert.match(await reading.evaluate((el) => [...el.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join("")), /· Fable/);
  } finally { await api.close(); }
});
