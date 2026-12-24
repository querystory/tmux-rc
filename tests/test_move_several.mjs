// Moving several sessions (web/m/move.js): the line of moves and its requests, then the sheet
// itself over the demo fleet, whose moves this file answers.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const model = new URL("../web/m/pane-model.js", import.meta.url).href;
const source = readFileSync(new URL("../web/m/move.js", import.meta.url), "utf8").replace("/m/pane-model.js", model).replace("/m/composer.js", new URL("../web/m/composer.js", import.meta.url).href);
const { bound, moveAll, mover } = await import(`data:text/javascript,${encodeURIComponent(source)}`);
const refuse = (fields) => Object.assign(new Error("Request failed"), fields);

test("moves run one at a time, and a failure stays on its row", async () => {
  let running = 0, most = 0;
  const rows = ["a", "older", "lost", "unread", "b"].map((id) => ({ id, ...id === "unread" && { why: "Not moved: no" } })), asked = [];
  await moveAll(rows, async ({ id }) => {
    asked.push(id); most = Math.max(most, ++running);
    await new Promise((r) => setTimeout(r)); running--;
    if (id === "older") throw refuse({ status: 409, detail: "older", copied: Date.now() / 1000 - 7200, resumable: true });
    if (id === "lost") throw refuse({});
    return { pane_id: `new-${id}` };
  }, "Personal", () => false, () => {});
  assert.equal(most, 1);
  assert.deepEqual(asked, ["a", "older", "lost", "b"]); // one that could not be read is never asked for
  assert.deepEqual(rows.map((r) => r.now), ["moved", "refused", "refused", "refused", "moved"]);
  assert.match(rows[1].why, /^Not moved: Personal already has an older copy, from 2h ago\. .* replace or resume/);
  assert.match(rows[2].why, /^Connection lost; the move may have completed/); // no answer is not a "no"
  assert.equal(rows[4].opened, "new-b");
});

test("Stop lets the running move finish and starts no other", async () => {
  const rows = [{}, {}, { why: "Not moved: no" }], done = [];
  let stop = false;
  await moveAll(rows, async (r) => { stop = true; await null; done.push(r); return { pane_id: "%1" }; }, "Personal", () => stop, () => {});
  assert.deepEqual([done.length, ...rows.map((r) => r.now)], [1, "moved", undefined, "refused"]);
});

test("a move names the other agent only when it changes agents", async () => {
  const sent = [], agent = mover({ post: (url, body) => sent.push(body), paneUrl: () => "", slow: 0 });
  agent.move({ tool: "claude", birth: "1" }, "s", { dir: "~/.claude-b", provider: "claude" });
  agent.move({ tool: "claude", birth: "1" }, "s", { dir: "~/.codex", provider: "codex" });
  agent.exit({ birth: "1" }, "s");
  assert.deepEqual(sent.pop(), { birth: "1", session_id: "s" }); // /exit is held to the pane and session that moved
  assert.deepEqual(sent, [{ dir: "~/.claude-b", birth: "1", session_id: "s" }, { dir: "~/.codex", birth: "1", session_id: "s", agent: "codex" }]);
});

test("only a look for another vendor reads the agent and account the move is held to", async () => {
  const asked = [], agent = mover({ request: (url) => asked.push(url), paneUrl: (id, what) => what });
  agent.look({ birth: "1" }, 0); agent.look({ birth: "1" }, 0, true);
  assert.deepEqual(asked, ["expunge?birth=1", "handoff/options?birth=1"]);
  assert.deepEqual(bound({ agent_token: "t", source_account: "/a", size: 1 }), { agent_token: "t", source_account: "/a" });
});

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("the sheet, from a full account's card to its old panes", { skip: !demo && "no Playwright", timeout: 120000 }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" }), sent = [], exits = [];
  const paneOf = (r) => decodeURIComponent(r.request().url().match(/panes\/([^/]+)/)[1]);
  let hold = null;
  try {
    const page = await api.open(demo.PHONE, "light", "", undefined, async (page) => {
      await page.route("**/api/usage*", async (r) => {
        const response = await r.fetch(), json = await response.json();
        for (const a of json.accounts) if (a.windows?.some((w) => w.pct === 89)) a.dirs.unshift("~/.claude-empty"), a.windows.forEach((w) => { w.pct = { "5h": 95, "7d": 100 }[w.window] ?? w.pct; }); // Work's week is out
        const personal = json.accounts.find((a) => a.provider === "claude" && !a.dirs.includes("~/.claude"));
        json.accounts.push({ ...personal, family: "Fable", windows: [{ window: "7d", pct: 80, samples: [] }] }); // a second quota row, its fuller one
        await r.fulfill({ response, json });
      });
      await page.route("**/api/accounts", async (r) => { // Work's login is also in a folder with no sessions, listed first
        const response = await r.fetch(), json = await response.json(), work = json.profiles.find((p) => p.dir === "~/.claude");
        json.profiles.push({ ...work, dir: "~/.claude-empty", tilde: "~/.claude-empty", name: "Empty", panes: [], same_as: [work.dir] }); work.same_as = ["~/.claude-empty"];
        await r.fulfill({ response, json });
      });
      await page.route("**/api/state*", async (r) => {
        const response = await r.fetch().catch(() => null), json = await response?.json(); // a long poll the close cuts
        for (const p of json?.panes || []) {
          p.birth = `born-${p.pane_id}`;
          if (p.window_name === "pager rota sync") Object.assign(p, { activity: "quota_blocked", resets: "4:10pm" }); // a blocked pane of Work's own, whatever the fleet's is on
        }
        if (json) await r.fulfill({ response, json });
      });
      await page.route("**/api/panes/*/expunge*", (r) => r.fulfill({ json: { session_id: `s-${paneOf(r)}` } }));
      await page.route("**/api/panes/*/handoff/options*", (r) => r.fulfill({ json: { session_id: `s-${paneOf(r)}`, size: 2e6, agent_token: `t-${paneOf(r)}`, source_account: "/work" } }));
      await page.route("**/api/panes/*/move", async (r) => { sent.push([paneOf(r), r.request().postDataJSON()]); await hold; await r.fulfill({ json: { pane_id: "%9" } }); });
      await page.route("**/api/panes/*/exit", async (r) => {
        exits.push([paneOf(r), r.request().postDataJSON()]); await hold;
        await r.fulfill(exits.length === 2 ? { json: { ok: true } } : { status: 409, json: { detail: "this pane is running a different session now" } });
      });
    });
    const tap = (selector) => page.locator(`#moves-dialog ${selector}`).first().click({ force: true }), foot = (text) => page.locator(".mv-foot p", { hasText: text }).waitFor();
    await page.locator(".mv-go").nth(1).waitFor(); assert.equal(await page.locator(".mv-go").count(), 2); // only the full meters'
    const move = await page.locator(".mv-go").nth(1).elementHandle(), meter = (b) => ({ ...b.dataset }), was = await move.evaluate(meter);
    await move.focus();
    await page.evaluate(() => { document.getElementById("usage")._html = ""; }); // redrawn as by a countdown
    await page.setViewportSize(demo.WIDE); await page.waitForFunction((b) => !b.isConnected, move); await page.setViewportSize(demo.PHONE);
    assert.deepEqual(await page.evaluate(() => ({ ...document.activeElement.dataset })), was);
    assert.notDeepEqual(await page.locator(".mv-go").first().evaluate(meter), was);
    await page.locator(".mv-go").first().click();
    await page.waitForSelector("#moves-dialog[open]");
    const work = (await (await fetch(`${api.base}/api/accounts`)).json()).profiles.find((p) => p.dir === "~/.claude");
    assert.equal(await page.locator("#moves-dialog input").count(), work.panes.length); // whatever its state, each is listed
    assert.equal(await page.locator("#moves-dialog input:checked").count(), 0); // nothing is ticked for you
    await tap('[data-act="move"]'); await foot("Tick the sessions to move first."); // greyed, it says why
    await tap('[data-all="attention"]'); await tap('[data-all="blocked"]');
    const n = await page.locator("#moves-dialog input:checked").count();
    assert.ok(n > 2);
    await tap('[data-act="move"]'); await foot("Choose Personal, Empty, or Codex first.");

    assert.match(await page.textContent('[data-to="1"]'), /Same login as Work/);
    assert.match(await page.textContent('[data-to="0"]'), /80% used/); // the fullest of its quotas
    await tap('[data-to="2"]'); await tap('[data-act="move"]'); // to the other vendor: the consent first
    await page.waitForSelector('[data-act="send"]');
    assert.match(await page.textContent("#moves-title"), /^Send \d sessions to OpenAI\?$/);
    assert.match(await page.locator(".mv-s time").first().textContent(), /MB/);
    assert.deepEqual(sent, []);
    await tap("#moves-back");
    assert.equal(await page.locator("#moves-dialog input:checked").count(), n); // the picks are kept

    const held = () => { let go; hold = new Promise((r) => { go = r; }); return go; };
    let release = held();
    await tap('[data-to="0"]'); await tap('[data-act="move"]');
    for (let i = 0; i < 250 && !sent.length; i++) await page.waitForTimeout(20);
    assert.equal(sent.length, 1); // the first move is at its gate
    await tap("#close-moves"); await foot("One is being moved."); // it stays open
    await page.keyboard.press("Escape"); assert.ok(await page.locator("#moves-dialog[open]").count());
    await page.setViewportSize({ width: 640, height: 260 }); // a phone on its side: Stop stays in reach as the line advances
    const first = release; release = held(); first();
    await page.waitForSelector(".mv-s.moved + .mv-s .mv-spin");
    const stop = await page.locator('[data-act="stop"]').boundingBox();
    assert.ok(stop.y > 0 && stop.y + stop.height <= 260);
    await page.mouse.click(stop.x + stop.width / 2, stop.y + stop.height / 2); await page.getByText("Stopping after this one").waitFor();
    await page.setViewportSize(demo.PHONE);
    release();
    await page.waitForSelector('[data-act="done"]');
    assert.equal(await page.textContent("#moves-title"), `2 of ${n} moved to Personal`);
    assert.equal(sent.length, 2);
    assert.equal(sent[0][1].session_id, `s-${sent[0][0]}`);
    assert.deepEqual(exits, []); // the old pane is left alone until its own button

    await tap("[data-exit]"); await page.locator(".mv-old").getByText("Old pane not exited: this pane is running a different session now").waitFor();
    await tap("[data-exit]"); await page.getByText("Typed /exit in the old pane").waitFor();
    const [[old]] = sent;
    assert.deepEqual(exits, Array(2).fill([old, { birth: `born-${old}`, session_id: `s-${old}` }])); // the old pane's, not the new one's

    // While an exit is out the sheet stays, so its row can say how it went; focus stays put too.
    // Filtered on both of Work's folders, the button is still for the one with sessions.
    await tap('[data-act="done"]'); await page.evaluate(() => { location.hash = "acct=claude-empty,claude"; });
    await page.waitForFunction(() => !/Codex/.test(document.getElementById("usage").textContent));
    assert.equal((await page.locator(".mv-go").first().evaluate(meter)).move, "~/.claude");
    await page.locator(".mv-go").first().click(); await page.waitForSelector("#moves-dialog[open] label input");
    await page.locator("#moves-dialog input").first().check(); await tap('[data-to="0"]'); await tap('[data-act="move"]');
    await page.waitForSelector("[data-exit]");
    release = held();
    await tap("[data-exit]"); await tap("[data-open]"); await foot("Still typing /exit");
    for (const leave of [() => tap("#close-moves"), () => tap('[data-act="done"]'), () => page.keyboard.press("Escape")]) {
      await leave(); assert.ok(await page.locator("#moves-dialog[open] [data-open]").count());
    }
    await page.locator('[data-act="done"]').focus();
    const status = await page.evaluateHandle(() => document.querySelector(".mv-foot [data-why-line]"));
    assert.notEqual(await status.evaluate((p) => { p.textContent = ""; return getComputedStyle(p).display; }), "none"); // live before it is filled
    release();
    await page.locator(".mv-old", { hasText: "Old pane not exited" }).waitFor(); // on its row, and announced
    assert.match(await status.evaluate((p) => p.isConnected && p.textContent), /Old pane not exited/);
    assert.equal(await page.evaluate(() => document.activeElement.dataset.act), "done");
    assert.ok(sent.every(([, body]) => !("agent_token" in body))); // to the same agent, though Codex was looked at first

    await tap('[data-act="done"]'); await page.locator(".mv-go").first().click(); await page.waitForSelector("#moves-dialog[open] label input");
    await page.locator("#moves-dialog input").first().check(); await tap('[data-to="2"]'); await tap('[data-act="move"]');
    await page.waitForSelector('[data-act="send"]'); await tap('[data-act="send"]'); await page.waitForSelector("[data-exit]");
    const [id, body] = sent.at(-1);
    assert.deepEqual([body.agent, body.session_id, body.agent_token, body.source_account], ["codex", `s-${id}`, `t-${id}`, "/work"]);
  } finally { await api.close(); }
});
