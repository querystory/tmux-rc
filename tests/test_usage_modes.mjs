import assert from "node:assert/strict";
import { test } from "node:test";
import { renderUsage, renderStrip, staleUsage, byUrgency, shownUsage, moreUsage, quotaNext, HIGH_PCT, logo, clock, percent, times, readingClock, READING_FRESH_MS } from "../web/m/usage.js";
import { badge } from "../web/m/accounts.js";
import { LOGOS } from "../web/m/pane-model.js";

const w = (window, pct, limit_at = null) => ({ window, pct, limit_at });
const ACCOUNTS = [
  { provider: "claude", windows: [w("5h", 16), w("7d", HIGH_PCT), w("7d Fable", 52, 1)] },
  { provider: "codex", windows: [w("7d", 40)] },
  { provider: "claude", label: "b", error: "unavailable", windows: [] },
];
const name = (a) => `${a.label ?? a.provider} ${a.windows[0]?.window ?? ""}`;

test("every meter in one order, most urgent first, whatever its account", () => {
  const list = byUrgency([
    { provider: "claude", label: "Work", windows: [{ ...w("5h", 20), projected: 30 }, { ...w("7d", 60), projected: 95 }] },
    { provider: "codex", label: "Spare", windows: [w("7d", 40, 5), w("5h", 100)] },
    { provider: "claude", label: "Gone", error: "unavailable", windows: [] },
  ]);
  assert.deepEqual(list.map(name), ["Spare 5h", "Spare 7d", "Work 7d", "Work 5h", "Gone "]);
});

test("on shows every meter, off none, neither folds", () => {
  const list = byUrgency(ACCOUNTS);
  assert.deepEqual(shownUsage(list, "on"), { shown: list, quiet: [] });
  assert.deepEqual(shownUsage(list, "off"), { shown: [], quiet: [] });
});

test("auto shows meters filling before the reset or at the threshold, folding the rest into +N", () => {
  const { shown, quiet } = shownUsage(byUrgency(ACCOUNTS), "auto");
  assert.deepEqual(shown.map(name), ["claude 7d Fable", "claude 7d"]);
  assert.deepEqual(quiet.map(name), ["codex 7d", "claude 5h", "b "]);
  assert.match(moreUsage(quiet), /title="Quiet: Codex 7d 40%, Claude 5h 16%, Claude b">\+3</);
  assert.equal(moreUsage([]), "");
});

test("auto with nothing worth a glance still shows the most urgent meter", () => {
  const { shown, quiet } = shownUsage(byUrgency([{ provider: "codex", windows: [w("7d", HIGH_PCT - 1), w("5h", 10)] }]), "auto");
  assert.deepEqual([shown.map(name), quiet.map(name)], [["codex 7d"], ["codex 5h"]]);
});

test("times and the trend run from the real clock unless told otherwise", () => {
  const now = Date.now(), H = 3600e3, el = {};
  const win = { window: "5h", pct: 40, projected: 80, start: now - 2 * H, resets_at: now + 3 * H, samples: [[now - H, 20]] };
  renderUsage(el, [{ provider: "claude", windows: [win] }], { wide: true });
  assert.ok(el.innerHTML.includes(`<small>resets ${clock(win.resets_at, now)}</small>`));
  // The held point sits at now, 40% of the way across the 120-wide trend, not back at its start.
  assert.match(el.innerHTML, /<polyline class="proj" points="48\.0,/);
});

test("a reading kept through a failed read says how old it is", () => {
  const now = Date.now(), el = {};
  const win = { window: "5h", pct: 40, start: now - 3600e3, resets_at: now + 3600e3, samples: [] };
  renderUsage(el, [{ provider: "claude", as_of: now - 6 * 60e3, windows: [win] }], { now });
  assert.match(el.innerHTML, /<small>as of 6m ago<\/small>/);
  renderUsage(el, [{ provider: "claude", windows: [win] }], { now });
  assert.doesNotMatch(el.innerHTML, /as of/);
});

test("a reading from before its window reset says neither time", () => {
  const now = Date.now(), el = {};
  renderUsage(el, [{ provider: "claude", windows: [{ window: "5h", pct: 90, start: now - 6 * 3600e3, resets_at: now - 60e3, limit_at: now - 120e3, samples: [] }] }], { now });
  assert.doesNotMatch(el.innerHTML, /resets|may fill/);
});

test("a window not yet opened (no reset) draws a bar, not a trend", () => {
  const el = {};
  renderUsage(el, [{ provider: "claude", windows: [{ window: "7d Fable", pct: 0, resets_at: null, samples: [] }] }], { wide: true });
  assert.doesNotMatch(el.innerHTML, /usage-spark|Invalid|resets/);
});

test("each meter is named by its account and window", () => {
  const el = {};
  renderUsage(el, [{ provider: "claude", acct: { name: "Work" }, windows: [{ window: "5h", pct: 3, resets_at: null, samples: [] }] }]);
  assert.match(el.innerHTML, /role="meter" aria-label="Claude Work 5h"/);
});

test("the session list's strip draws a ring card per window, the account by its chip", () => {
  const now = Date.now(), H = 3600e3, el = {};
  const win = { window: "7d", pct: 40, projected: 80, start: now - 2 * H, resets_at: now + 3 * H, samples: [] };
  renderStrip(el, [{ provider: "claude", label: "Work", chip: '<span class="acct-badge">Work</span>', windows: [win] }], { now });
  assert.match(el.innerHTML, /class="usage-card " [^>]*style="--p:40"><i class="usage-ring">/);
  assert.ok(el.innerHTML.includes(`<small>· resets ${clock(win.resets_at, now)}</small>`));
  assert.match(el.innerHTML, /<span><span class="acct-badge">Work<\/span> · 7d<\/span>/);
  renderStrip(el, [{ provider: "claude", windows: [{ ...win, limit_at: now + H }] }], { now });
  const fill = `may fill ~${clock(now + H, now)}`, reset = `resets ${clock(win.resets_at, now)}`;
  assert.ok(el.innerHTML.includes(`<small class="out">· ${fill}</small>`)); // the forecast, and the reset still beside the window
  assert.ok(el.innerHTML.includes(`alt="" width="12" height="12">Claude · 7d · ${reset}</span>`)); // one account: the provider, by its logo
  assert.ok(el.innerHTML.includes(`40% used, ${fill}, ${reset};`)); // and to a screen reader, in the same words
});

test("a time has its day, and its date a week on; a window reads full or may fill, never both", () => {
  const at = (day, h) => new Date(2026, 5, day, h).getTime(), now = at(16, 21); // a Tuesday evening
  assert.notEqual(clock(at(17, 20), now), clock(at(18, 20), now)); // the day, in any locale
  assert.notEqual(clock(at(23, 20), now), clock(at(16, 20), now)); // and the date: under 7 x 24h on, but Tuesday again
  assert.deepEqual([99.6, 100].map((pct) => [percent(pct), !!times({ pct, limit_at: at(17, 1), resets_at: at(22, 20) }, now).fill]), [[99, true], [100, false]]); // full, or may fill, never both
});

test("a kept reading's age is said once for the strip, by the oldest", () => {
  const now = Date.now();
  assert.equal(staleUsage([{ as_of: now - 6 * 60e3 }, {}, { as_of: now - 20 * 60e3 }], now), '<small class="usage-stale">as of 20m ago</small>');
  assert.equal(staleUsage([{}], now), "");
});

test("a Google login's model pool is a series named by its family, on the plain window", () => {
  const quiet = [{ provider: "antigravity", family: "Gemini", windows: [w("5h", 30)] },
    { provider: "antigravity", family: "Claude", windows: [w("5h", 5)] }];
  assert.match(moreUsage(quiet), /title="Quiet: Antigravity · Gemini 5h 30%, Antigravity · Claude 5h 5%">\+2</);
});

test("two logins of one Google CLI are labelled by email, a lone one and profiles are not", async () => {
  const { bareNames } = await import("../web/m/accounts.js");
  const rows = bareNames([{ provider: "gemini", name: "a@example.com", family: "Pro" },
    { provider: "gemini", name: "b@example.com", family: "Pro" },
    { provider: "antigravity", name: "a@example.com" }, { provider: "claude" }]);
  // Antigravity's logins are profiles (openbus/antigravity.py), named as Claude's are.
  assert.deepEqual(rows.map((a) => a.label), ["a@example.com", "b@example.com", undefined, undefined]);
  assert.match(rows[0].chip, /title="a@example.com"/); // the ungrouped meters' only identity
  assert.equal(rows[2].chip, undefined);
});

test("one profile's model families get chips named apart", async () => {
  const { familied } = await import("../web/m/accounts.js");
  const acct = { name: "Work", color: 1 };
  assert.deepEqual(["Gemini", "Claude & GPT", undefined].map((family) => familied(acct, family).name),
    ["Work · Gemini", "Work · Claude & GPT", "Work"]);
});

test("Plan usage's chip leads with its provider's logo, so two accounts on one email tell apart", () => {
  const p = { provider: "codex", name: "sam@example.com", tilde: "~/.codex", color: 2 };
  const [claude, codex] = ["claude", "codex"].map((provider) => badge({ ...p, provider }, "", logo(provider)));
  assert.notEqual(claude, codex);
  assert.match(codex, new RegExp(`^<span class="acct-badge"[^>]*><img src="${LOGOS.codex}"[^>]*><i class="acct-dot"[^>]*></i><span>sam@example\\.com</span></span>$`));
  assert.doesNotMatch(badge(p), /<img/); // the chip elsewhere is unchanged
});

test("an agy login with its credits off says so on its meter and strip card", () => {
  // One login in two dirs, its credits off in /w: said on the row that shows /w, or no dir.
  const agy = { provider: "antigravity", family: "Gemini", panes: [], windows: [w("5h", 100)] };
  const says = (render, acct) => { const el = {}; render(el, [{ ...agy, acct }]); return [/credits off</, /aria-valuetext="[^"]*credits off/].map((re) => re.test(el.innerHTML)); };
  for (const render of [renderUsage, renderStrip]) // its note, and to a screen reader, on its own profile alone
    assert.deepEqual([{ dir: "/w", credits_off: true }, { dir: "/p" }, undefined].map((acct) => says(render, acct)),
      [[true, true], [false, false], [false, false]]);
});

test("a quota-blocked agy pane names why from its own login's meters and offers the ADC launcher", () => {
  const pane = { tool: "antigravity", activity: "quota_blocked", pane_id: "%7" };
  const later = Date.now() + 3600e3, spent = { ...w("5h", 100), resets_at: later };
  const login = { provider: "antigravity", family: "Gemini", panes: ["%7"], adc: "Antigravity (gcloud)", windows: [spent, w("7d", 40)] };
  assert.deepEqual(quotaNext({ ...pane, credits_off: true }, [login, { ...login, family: "Claude & GPT", windows: [w("5h", 20)] }]),
    { why: "5h Gemini pool spent · Google One AI credits off", launcher: "Antigravity (gcloud)" });
  assert.equal(quotaNext({ ...pane, credits_off: false }, [login]).why, "5h Gemini pool spent"); // its own dir has them on
  assert.deepEqual(quotaNext(pane, [{ ...login, adc: undefined, windows: [] }]), { why: "", launcher: undefined });
  assert.equal(quotaNext(pane, [login], later + 1).why, ""); // a cached reading past its reset is spent no more
  assert.equal(quotaNext(pane, [{ ...login, panes: ["%8"] }]), null); // on ADC already: no metered login
  assert.equal(quotaNext({ ...pane, activity: "running" }, [login]), null);
  assert.equal(quotaNext({ ...pane, tool: "claude" }, [login]), null);
});

test("a reading is charted at its own instant while fresh, then moves on, never back", () => {
  const AT = 1_000_000, MIN = 60000;
  let mono = 0, wall = 5 * MIN; // the phone's wall clock is five minutes off the server's
  const clock = readingClock(AT, () => [mono, wall]);
  assert.equal(clock(), AT);
  mono += MIN; wall += MIN;
  assert.equal(clock(), AT); // fresh: the same instant, the same pixels
  mono += 2 * MIN; wall += 2 * MIN;
  assert.equal(clock(), AT + 3 * MIN);
  wall += 10 * MIN; // asleep: the monotonic clock paused
  assert.equal(clock(), AT + 13 * MIN);
  wall -= 6 * MIN; // the phone sets its clock back
  assert.equal(clock(), AT + 13 * MIN);
  mono += 3 * MIN; wall += 3 * MIN;
  assert.equal(clock(), AT + 16 * MIN); // and it keeps moving
  wall += 5 * MIN; // asleep again
  assert.equal(clock(), AT + 21 * MIN);
  assert.ok(READING_FRESH_MS > MIN);
  assert.equal(readingClock(undefined, () => [mono, wall])(), wall); // an older server: the phone's
});

test("a move names the account it went to, unless that is only the agent's own name", async () => {
  const { onAccount } = await import("../web/m/accounts.js");
  assert.equal(onAccount({ provider: "codex", name: "Codex", default: true, label: null, who: "" }), "");
  assert.equal(onAccount({ provider: "codex", name: "Codex", default: false, label: "Codex", who: "" }), " on Codex");
  assert.equal(onAccount({ provider: "codex", name: "ada@example.org", default: true, who: "ada@example.org" }), " on ada@example.org");
});
