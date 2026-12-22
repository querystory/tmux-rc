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
    const page = await api.open(demo.PHONE, "light", "#view=usage", undefined, (p) => demo.editAccounts(p));
    const weekly = page.locator(".uv-card", { has: page.locator("h3", { hasText: /^Weekly 7d$/ }) });
    await weekly.locator(".uv-chart canvas").waitFor();
    assert.deepEqual(await page.locator(".uv-card h3").allTextContents(), ["5-hour 5h", "Weekly 7d"]); // no Weekly Fable
    const rows = weekly.locator(".uv-pick");
    assert.deepEqual((await rows.allTextContents()).map((t) => t.trim()).sort(),
      ["Claude", "Codex", "Gemini", "· Claude & GPT", "· Fable"]); // each provider's only account: its quota, or the provider
    // An account's other quotas tucked under its row, their line and name only, without its chip again.
    assert.deepEqual(await weekly.locator(".uv-read").evaluateAll((els) => els.map((e) => [e.classList.contains("uv-sub"), !!e.querySelector(".acct-badge")])),
      [[false, true], [true, false], [false, true], [true, false], [false, true]]);
    // On a desktop too narrow for one line, the legend wraps whole accounts: a quota stays on its account's line.
    const wide = await api.open({ width: 760, height: 900 }, "light", "#view=usage");
    const lines5h = await wide.locator(".uv-card").first().locator(".uv-head").evaluate(async (head) => {
      while (!head.querySelector(".uv-sub")) await new Promise((r) => setTimeout(r, 50));
      const top = (e) => Math.round(e.getBoundingClientRect().top);
      return { lines: new Set([...head.querySelectorAll(".uv-read")].map(top)).size,
        split: [...head.querySelectorAll(".uv-sub")].filter((e) => top(e) !== top(e.previousElementSibling)).length };
    });
    assert.ok(lines5h.lines > 1 && lines5h.split === 0, JSON.stringify(lines5h));
    await wide.context().close();
    // One account, one colour; its quotas by their lines, the primary one solid (Antigravity's Gemini pool).
    // Each one's lines: its earlier windows, its current one, its forecast.
    const lines = () => weekly.locator(".uv-chart").evaluate((el) => window.echarts.getInstanceByDom(el).getOption().series
      .filter((s) => s.type === "line" && s.name).reduce((o, s) => ({ ...o, [s.name]: [...o[s.name] || [], s.lineStyle] }), {}));
    let style = await lines();
    assert.equal(style.Fable[0].color, style.Claude[0].color);
    assert.equal(style.Gemini[0].color, style["Claude & GPT"][0].color);
    assert.equal(style.Claude[0].type, "solid");
    assert.equal(style.Gemini[0].type, "solid");
    for (const i of [0, 2]) { // the line and its forecast, each its own
      assert.notDeepEqual(style.Fable[i].type, style.Claude[i].type);
      assert.notDeepEqual(style.Gemini[i].type, style["Claude & GPT"][i].type);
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
    assert.ok(style.Claude[0].opacity < style.Fable[0].opacity / 2, JSON.stringify(style));
    assert.deepEqual(await touch(), ["Fable"]);
    await fable.click(); // a second tap lets go
    assert.equal(await fable.getAttribute("aria-pressed"), "false");
    assert.equal((await touch()).length, 5);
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
    // A filter saved when a Google login's id carried its family, beside a Codex pick: both still picked.
    const old = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
      await demo.editAccounts(p);
      await p.addInitScript(() => localStorage.setItem("tmuxrc-usage-accounts", JSON.stringify(["codex ~/.codex", "antigravity ~/.gemini/antigravity-cli Gemini"])));
    });
    await old.click(".uv-filter summary");
    assert.deepEqual(await old.locator(".uv-filter .acct-opt[aria-pressed=true]").evaluateAll((els) => els.map((e) => e.dataset.id)),
      ["antigravity ~/.gemini/antigravity-cli", "codex ~/.codex"]);
    assert.deepEqual(await old.evaluate(() => JSON.parse(localStorage.getItem("tmuxrc-usage-accounts"))), // as it was: nothing migrated
      ["codex ~/.codex", "antigravity ~/.gemini/antigravity-cli Gemini"]);
    await old.click(".uv-filter .acct-opt[data-id='antigravity ~/.gemini/antigravity-cli']"); // drops the login, both its rows
    assert.deepEqual(await old.evaluate(() => JSON.parse(localStorage.getItem("tmuxrc-usage-accounts"))), ["codex ~/.codex"]);
    await old.click(".uv-filter .acct-opt[data-id='antigravity ~/.gemini/antigravity-cli']"); // and picks it: its id and both its rows
    assert.deepEqual((await old.evaluate(() => JSON.parse(localStorage.getItem("tmuxrc-usage-accounts")))).sort(),
      ["antigravity ~/.gemini/antigravity-cli", "antigravity ~/.gemini/antigravity-cli Claude & GPT", "antigravity ~/.gemini/antigravity-cli Gemini", "codex ~/.codex"]);
    // A login picked by a family it no longer reports, or by nothing but an error, stays picked; and
    // dropping it drops that family's key too, so it does not come back when the family does.
    const agy = "antigravity ~/.gemini/antigravity-cli";
    for (const change of [(list) => list.filter((a) => a.family !== "Gemini"),
      (list) => [...list.filter((a) => a.provider !== "antigravity"), { ...list.find((a) => a.provider === "antigravity"), family: undefined, windows: [], error: "unavailable" }]]) {
      const p = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
        await demo.editAccounts(p);
        await p.addInitScript((agy) => localStorage.setItem("tmuxrc-usage-accounts", JSON.stringify(["codex ~/.codex", `${agy} Gemini`])), agy);
        await p.route("**/api/usage*", async (route) => {
          const response = await route.fetch(), data = await response.json();
          await route.fulfill({ response, json: { ...data, accounts: change(data.accounts) } });
        });
      });
      await p.click(".uv-filter summary");
      assert.deepEqual(await p.locator(".uv-filter .acct-opt[aria-pressed=true]").evaluateAll((els) => els.map((e) => e.dataset.id).sort()), [agy, "codex ~/.codex"]);
      await p.click(`.uv-filter .acct-opt[data-id='${agy}']`);
      assert.deepEqual(await p.evaluate(() => JSON.parse(localStorage.getItem("tmuxrc-usage-accounts"))), ["codex ~/.codex"]);
    }
    // A Gemini CLI login offline, its dir inside a reporting one's name: its saved pick is not the other's,
    // survives that one being picked and dropped, and is picked again when it reports again.
    const LONG = "gemini /srv/cli/.gemini work/.gemini";
    let back = false;
    const nested = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
      await demo.editAccounts(p);
      await p.addInitScript((k) => localStorage.getItem("tmuxrc-usage-accounts") || localStorage.setItem("tmuxrc-usage-accounts", JSON.stringify(["codex ~/.codex", `${k} Pro`])), LONG);
      await p.route("**/api/usage*", async (route) => {
        const response = await route.fetch(), data = await response.json(), codex = data.accounts.find((a) => a.provider === "codex");
        const gemini = (back ? ["/srv/cli/.gemini", "/srv/cli/.gemini work/.gemini"] : ["/srv/cli/.gemini"]).map((d) => ({ ...codex, provider: "gemini", family: "Pro", dirs: [d] }));
        await route.fulfill({ response, json: { ...data, accounts: [...data.accounts, ...gemini] } });
      });
    });
    const pressed = () => nested.locator(".uv-filter .acct-opt[aria-pressed=true]").evaluateAll((els) => els.map((e) => e.dataset.id).sort());
    await nested.click(".uv-filter summary");
    assert.deepEqual(await pressed(), ["codex ~/.codex"]);
    for (let i = 0; i < 2; i++) await nested.click(".uv-filter .acct-opt[data-id='gemini /srv/cli/.gemini']"); // picked, then dropped
    assert.deepEqual(await pressed(), ["codex ~/.codex"]);
    back = true;
    await nested.reload();
    await nested.click(".uv-filter summary");
    assert.deepEqual(await pressed(), ["codex ~/.codex", LONG]);
    // A Gemini CLI login named by email with a resource-style quota: its reading wraps on the screen,
    // and a saved pick of it holds when that quota stops reporting.
    const RES = "Publishers/Google/Models/Gemini Pro Preview With A Long Name";
    let res = true;
    const named = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
      await demo.editAccounts(p);
      await p.addInitScript((r) => localStorage.getItem("tmuxrc-usage-accounts") || localStorage.setItem("tmuxrc-usage-accounts", JSON.stringify(["codex ~/.codex", `gemini sam@example.com ${r}`])), RES);
      await p.route("**/api/usage*", async (route) => {
        const response = await route.fetch(), data = await response.json(), codex = data.accounts.find((a) => a.provider === "codex");
        const gemini = { ...codex, provider: "gemini", name: "sam@example.com", family: res ? RES : "Flash", dirs: [] };
        await route.fulfill({ response, json: { ...data, accounts: [...data.accounts, gemini] } });
      });
    });
    await named.locator(".uv-card").nth(1).locator(".uv-pick", { hasText: "Publishers" }).click();
    await touch(named);
    assert.ok(await named.locator(".uv-card").nth(1).locator(".uv-tip span").last().evaluate((el) => el.getBoundingClientRect().right <= innerWidth), "the reading stays on the screen");
    res = false;
    await named.reload();
    await named.click(".uv-filter summary");
    assert.deepEqual(await named.locator(".uv-filter .acct-opt[aria-pressed=true]").evaluateAll((els) => els.map((e) => e.dataset.id).sort()), ["codex ~/.codex", "gemini sam@example.com"]);
    // Three Gemini CLI logins. One named by its dir with five quotas (one resource-style and long):
    // five lines and five forecasts all their own, and each row's quota inside its column. One whose
    // only quota is resource-style: a pick of it holds after a reload where only its error is left,
    // and dropping it then keeps its quota from picking it again. One named by email, so the names show.
    const FIVE = ["Pro", "Flash", "Flash Lite", "Nano", RES], DIR = "/srv/cli/.gemini", ONE = "/srv/one/.gemini";
    let gone = false;
    const five = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
      await demo.editAccounts(p);
      await p.route("**/api/usage*", async (route) => {
        const response = await route.fetch(), data = await response.json(), codex = data.accounts.find((a) => a.provider === "codex");
        const login = [...FIVE.map((family) => ({ ...codex, provider: "gemini", family, dirs: [DIR] })), // and one with a resource-style quota alone, or its error
          gone ? { ...codex, provider: "gemini", dirs: [ONE], windows: [], error: "unavailable" } : { ...codex, provider: "gemini", family: RES, dirs: [ONE] }];
        await route.fulfill({ response, json: { ...data, accounts: [...data.accounts, ...login, { ...codex, provider: "gemini", name: "sam@example.com", family: "Pro", dirs: [] }] } });
      });
    });
    const fiveWeekly = five.locator(".uv-card").nth(1);
    await fiveWeekly.locator(".uv-chart canvas").waitFor();
    const fiveStyles = await fiveWeekly.locator(".uv-chart").evaluate((el, dir) => window.echarts.getInstanceByDom(el).getOption().series
      .filter((s) => s.type === "line" && s.name?.startsWith(`Gemini CLI ${dir} · `)).reduce((o, s) => ({ ...o, [s.name]: [...o[s.name] || [], JSON.stringify(s.lineStyle.type)] }), {}), DIR); // the dir login, named by its dir beside the others
    for (const i of [0, 2]) assert.equal(new Set(Object.values(fiveStyles).map((l) => l[i])).size, 5, JSON.stringify(fiveStyles));
    const longRow = fiveWeekly.locator(".uv-read", { hasText: "Publishers" }).first(); // its quota shows, and ends before the %
    assert.ok(await longRow.evaluate((el) => { const q = el.querySelector(".uv-q").getBoundingClientRect(); return q.width > 20 && q.right <= el.querySelector("b").getBoundingClientRect().left; }), "the quota stays in its column");
    await five.click(".uv-filter summary");
    await five.click(`.uv-filter .acct-opt[data-id='gemini ${ONE}']`);
    gone = true;
    await five.reload();
    await five.click(".uv-filter summary");
    assert.deepEqual(await five.locator(".uv-filter .acct-opt[aria-pressed=true]").evaluateAll((els) => els.map((e) => e.dataset.id)), [`gemini ${ONE}`]);
    await five.click(`.uv-filter .acct-opt[data-id='gemini ${ONE}']`); // dropped while only its error shows: its quota does not pick it again
    gone = false;
    await five.reload();
    await five.click(".uv-filter summary");
    assert.deepEqual(await five.locator(".uv-filter .acct-opt[aria-pressed=true]").evaluateAll((els) => els.map((e) => e.dataset.id)), [""]);
    // A long account name, beside a second Claude account so the names show: its row truncates the
    // name, never the quota or the reset, and so does its touch reading.
    const long = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
      await demo.editAccounts(p, (data) => {
        const work = data.profiles.find((a) => a.provider === "claude");
        data.profiles.push({ ...work, dir: "~/.claude-two", tilde: "~/.claude-two", name: "Two", label: "Two", color: 4, default: false });
        work.name = "a-rather-long-account-name@example.com";
      });
      await p.route("**/api/usage*", async (route) => {
        const response = await route.fetch(), data = await response.json(), work = data.accounts.find((a) => a.provider === "claude");
        await route.fulfill({ response, json: { ...data, accounts: [...data.accounts, { ...work, dirs: ["~/.claude-two"] }] } });
      });
    });
    const row = long.locator(".uv-card").nth(1).locator(".uv-read:has-text('a-rather') + .uv-sub", { hasText: "Fable" });
    await row.locator(".uv-pick").click();
    await touch(long);
    const shown = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.right <= innerWidth && el.scrollWidth <= el.clientWidth + 1; };
    assert.ok(await row.locator(".uv-q").evaluate(shown), "the quota label shows whole");
    assert.match(await long.locator(".uv-card").nth(1).locator(".uv-read", { hasText: "Codex" }).locator(".uv-status").textContent(), /full .* · resets /);
    for (const status of await long.locator(".uv-card").nth(1).locator(".uv-status").all()) // Codex's too, "full … · resets …", in the same narrow column
      assert.ok(await status.evaluate((el) => /resets/.test(el.textContent) && el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth), "the reset shows whole");
    const reading = long.locator(".uv-card").nth(1).locator(".uv-tip span").first();
    assert.equal(await reading.locator("em").textContent(), "a-rather-long-account-name@example.com"); // the part that truncates
    assert.ok(await reading.locator("em").evaluate((el) => el.getBoundingClientRect().height < 24), "the name on one line");
    assert.match(await reading.evaluate((el) => [...el.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join("")), /· Fable/);
  } finally { await api.close(); }
});

test("Plan usage bands follow whichever quota is fullest now, and a refresh keeps the focused row", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let codexPct = null; // set, Codex's week overtakes Claude's 89%
    const page = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (p) => {
      await demo.editAccounts(p);
      await p.route("**/api/usage*", async (route) => {
        const response = await route.fetch(), data = await response.json();
        if (codexPct != null) for (const w of data.accounts.find((a) => a.provider === "codex").windows) w.pct = codexPct;
        await route.fulfill({ response, json: data });
      });
    });
    const weekly = page.locator(".uv-card").nth(1), codex = weekly.locator(".uv-pick", { hasText: "Codex" });
    await weekly.locator(".uv-chart canvas").waitFor();
    const bold = () => weekly.locator(".uv-chart").evaluate((el) => window.echarts.getInstanceByDom(el).getOption().series
      .filter((s) => s.type === "line" && s.lineStyle?.width === 3.5).map((s) => s.name));
    assert.deepEqual(await bold(), ["Claude"]);
    await codex.focus();
    codexPct = 99;
    await page.locator(".uv-bar button", { hasText: "All" }).evaluate((el) => el.click()); // a longer range refetches, focus left where it is
    await weekly.locator(".uv-read", { hasText: "99%" }).waitFor();
    assert.deepEqual(await bold(), ["Codex"]);
    assert.ok(await codex.evaluate((el) => el === document.activeElement), "focus kept over a changed reading");
    await page.keyboard.press("Enter");
    assert.equal(await codex.getAttribute("aria-pressed"), "true");
  } finally {
    await api.close();
  }
});
