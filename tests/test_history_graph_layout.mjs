import assert from "node:assert/strict";
import { test } from "node:test";

const { layout, picture } = await import("../web/m/history-graph.js");

// An invented month: one busy repository of 300 sessions and two quiet ones.
const areas = [["widgets", "#4e79a7"], ["gadgets", "#f28e2b"], ["garden-planner", "#59a14f"]];
const sessions = [300, 20, 6].flatMap((n, a) => Array.from({ length: n }, (_, i) => ({
  title: i % 3 ? "" : `Task ${i}`, area: areas[a][0], size: 1e4 * (1 + (i * 7919) % 500), steered: i % 3 === 0,
  runs: 1, messages: 1, last: 0, tool: "claude", parent: i % 3 ? i - (i % 3) + (a ? [0, 300, 320][a] : 0) : -1, branch: "" })));

test("a busy repository shrinks every circle to fit, and no two circles overlap", () => {
  const W = 358, L = layout({ areas, sessions, links: [[0, 1]] }, W, W * W * 0.14);
  assert.equal(L.nodes.length, sessions.length);
  assert.ok(L.nodes.every((n) => n.x - n.r >= 0 && n.x + n.r <= W), "every circle inside the width");
  for (const [i, a] of L.nodes.entries()) for (const b of L.nodes.slice(i + 1)) assert.ok(Math.hypot(a.x - b.x, a.y - b.y) >= a.r + b.r, "circles overlap");
  assert.ok(L.H < 2.5 * W, `a card-sized picture, not ${L.H}px tall`);
  assert.deepEqual(L.labels.map((l) => l.text), ["widgets", "gadgets", "garden-planner"]);
});

test("an empty range lays out a finite picture, and a folded loop counts each of its runs", async () => {
  const L = layout({ areas: [], sessions: [], links: [] }, 358, 1000);
  assert.ok(Number.isFinite(L.H) && L.H > 0);
  const { summary } = await import("../web/m/history-graph.js");
  assert.equal(summary({ areas, sessions: [], links: [] }, "1d"), "No agent sessions in the last 1 day");
  const loop = { ...sessions[1], runs: 20 };
  assert.match(summary({ areas, sessions: [sessions[0], loop], links: [] }, "7d"), /^21 sessions in the last 7 days · you typed into 1$/);
});

test("ten thousand sessions in one repository draw quickly, every circle inside the card's view box", () => {
  const many = Array.from({ length: 10000 }, (_, i) => ({ ...sessions[i % 300], area: "widgets", parent: -1, size: 2000 }));
  const t = performance.now(), { svg } = picture({ areas, sessions: many, links: [] }, 358);
  assert.ok(performance.now() - t < 3000, `${Math.round(performance.now() - t)}ms`);
  const [x0, , w] = svg.match(/viewBox="([^"]+)"/)[1].split(" ").map(Number);
  const circles = [...svg.matchAll(/<circle data-i="\d+" cx="([-\d.]+)" cy="[-\d.]+" r="([\d.]+)"/g)].map((m) => [+m[1], +m[2]]);
  assert.equal(circles.length, 10000);
  assert.ok(circles.every(([x, r]) => x - r >= x0 - 0.1 && x + r <= x0 + w + 0.1), "a circle outside the view box");
});

test("the top row shows who started, each account or each tool, folding the smallest into Other", () => {
  const mixed = sessions.map((s, i) => ({ ...s, tool: ["claude", "codex", "omp", "opencode", "freehand"][i % 5], account: ["claude", "claude-work", "codex", "codex-lab", "omp", "opencode"][i % 6] }));
  const names = (top) => [...layout({ areas, sessions: mixed, links: [] }, 358, 358 * 358 * 0.14, 18, 30, top).svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)].map((m) => m[1]);
  assert.deepEqual(names("who"), ["You", "Your agents"]);
  assert.deepEqual(names("tool").slice(0, 3), ["Claude", "Codex", "omp"]);
  assert.ok(names("tool").length <= 5, "four and Other at most on a phone");
  assert.ok(names("account").includes("claude-work") || names("account").includes("work"), "an account reads as its config dir");
  const twins = mixed.map((s, i) => ({ ...s, account: i % 2 ? "claude-work" : "codex-work" }));
  const twinNames = [...layout({ areas, sessions: twins, links: [] }, 358, 1e4, 18, 30, "account").svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)].map((m) => m[1]);
  assert.deepEqual(twinNames.sort(), ["claude-work", "codex-work"], "two accounts that would read alike keep their full names");
  const loop = [{ ...mixed[1], tool: "codex", runs: 50 }, ...mixed.filter((s) => s.tool === "claude").slice(0, 3)];
  assert.equal(names.call(null, "tool") && [...layout({ areas, sessions: loop, links: [] }, 358, 1e4, 18, 30, "tool").svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)][0][1], "Codex", "a box ranks by sessions, a loop's runs each counted");
  assert.ok(names("account").length <= 5, "no more boxes than hold a name at phone width");
});

test("accounts that fit to the same few letters keep their distinct ends", () => {
  const four = sessions.map((s, i) => ({ ...s, account: i % 10 ? "claude" : ["codex-company-north", "codex-company-south", "claude-lab", "codex"][(i / 10) % 4] }));
  const shown = [...layout({ areas, sessions: four, links: [] }, 358, 1e4, 18, 30, "account").svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)].map((m) => m[1]);
  assert.equal(new Set(shown).size, shown.length, `two boxes read alike: ${shown}`);
});

test("numbered badges keep clear of each other", () => {
  const few = [0, 1, 2].flatMap((a) => [0, 1].map((j) => ({ ...sessions[0], area: areas[a][0], title: `Task ${a}${j}`, steered: true, parent: -1, size: 2000 })));
  const { svg } = picture({ areas, sessions: few, links: [] }, 358);
  const badges = [...svg.matchAll(/<circle cx="([-\d.]+)" cy="([-\d.]+)" r="7"/g)].map((m) => [+m[1], +m[2]]);
  for (const [i, a] of badges.entries()) for (const b of badges.slice(i + 1)) assert.ok(Math.hypot(a[0] - b[0], a[1] - b[1]) >= 16, "badges overlap");
});

test("the app's filters scope History: accounts by config dir, agents by tool, parents and links renumbered", async () => {
  const { scoped, regroup } = await import("../web/m/history-graph.js");
  const S = [{ ...sessions[0], tool: "claude", account_dir: "/cfg/.claude-work", parent: -1 }, { ...sessions[1], tool: "codex", account_dir: "/cfg/.codex", parent: -1 },
    { ...sessions[2], tool: "claude", account_dir: "/cfg/.claude-work", parent: 0 }];
  const data = { areas, sessions: S, links: [[0, 1], [0, 2]] };
  const work = scoped(data, { dirs: ["/cfg/.claude-work"] });
  assert.deepEqual(work.sessions.map((s) => s.id), ["hist:0", "hist:2"]);
  assert.equal(work.sessions[1].parent, 0);
  assert.deepEqual(work.links, [[0, 1]]);
  assert.equal(scoped(data, { dirs: ["/cfg/.claude-work"] }), work, "the same answer and filter give the same object: a poll redraws nothing");
  assert.deepEqual(scoped(data, { tools: ["codex"] }).sessions.map((s) => s.tool), ["codex"]);
  assert.deepEqual(regroup(data, "tool").areas.map((a) => a[0]).sort(), ["Claude", "Codex"]);
  assert.equal(regroup(data, "tool"), regroup(data, "tool"));
});

test("regrouping starts from each session's own repository and draws Other once", async () => {
  const { regroup } = await import("../web/m/history-graph.js");
  // A repository genuinely named Other with the most work, ten more, and one the server folded into Other.
  const many = [{ ...sessions[0], area: "Other", repo: "Other", branch: "main", size: 1e9 },
    ...Array.from({ length: 10 }, (_, i) => ({ ...sessions[0], area: `r${i}`, repo: `r${i}`, branch: "main", size: 1000 * (12 - i) })),
    { ...sessions[0], area: "Other", repo: "zeta", branch: "review", size: 10 }];
  const byRepo = regroup({ areas: [["Other", "#bab0ac"]], sessions: many, links: [] }, "repo");
  assert.equal(byRepo.areas.filter(([a]) => a === "Other").length, 1, "one Other bucket");
  assert.equal(byRepo.areas.at(-1)[0], "Other");
  const byTree = regroup({ areas: [["Other", "#bab0ac"]], sessions: many.filter((s) => s.repo === "zeta" || s.repo === "r0"), links: [] }, "worktree");
  assert.ok(byTree.areas.some(([a]) => a === "zeta @ review"), "a session the server folded into Other keeps its own repository's name");
  // An account whose only repository the server folded into Other: filtered to it, the repository is named.
  const alone = regroup({ areas: [["Other", "#bab0ac"]], sessions: [many.at(-1)], links: [] }, "repo");
  assert.deepEqual(alone.areas.map(([a]) => a), ["zeta"]);
  assert.equal(alone.sessions[0].area, "zeta");
});

test("a malformed refresh keeps the last good chart and offers Try again", async () => {
  const { load, retry, retryButton } = await import("../web/m/history-graph.js");
  const good = { areas, sessions: [{ ...sessions[0], parent: -1 }], links: [] };
  let body = JSON.stringify(good);
  globalThis.fetch = async () => ({ ok: true, text: async () => body });
  const landed = () => new Promise((resolve) => load("3d", resolve));
  await landed();
  const kept = load("3d", () => {});
  assert.equal(kept.sessions.length, 1);
  for (const bad of [{ repo: 12 }, { branch: 7 }, { account_dir: 3 }, { size: -1 }, { tool: {} }]) {
    body = JSON.stringify({ ...good, sessions: [{ ...good.sessions[0], ...bad }] });
    retry("3d");
    await landed();
    assert.equal(load("3d", () => {}), kept, `a refresh with ${JSON.stringify(bad)} replaced the chart`);
    assert.match(retryButton("3d"), /Try again/);
  }
});

test("radial History's pane carries its session's cost for its card, or says there is none", async () => {
  const { asPanes } = await import("../web/m/history-graph.js");
  const [priced, unpriced] = asPanes({ areas, links: [], sessions: [{ ...sessions[0], id: "hist:a", steered: true, cost: 7 }, { ...sessions[0], id: "hist:b", steered: true }] });
  assert.equal(priced.cost, "$7.00");
  assert.equal(unpriced.cost, "no cost data");
});

test("ticked together, who and tool break the top row into combined boxes, a line each, four and Other at most", () => {
  const mixed = sessions.map((s, i) => ({ ...s, tool: ["claude", "codex", "omp"][i % 3] }));
  const L = layout({ areas, sessions: mixed, links: [] }, 358, 358 * 358 * 0.14, 18, 30, ["who", "tool"]);
  const boxes = [...L.svg.matchAll(/<rect [^>]*height="(\d+)"[^>]*\/>((?:<text[^>]*>[^<]*<\/text>)+)/g)].map((m) => [+m[1], [...m[2].matchAll(/>([^<]+)</g)].map((t) => t[1])]);
  assert.ok(boxes.length >= 2 && boxes.length <= 5, `${boxes.length} boxes`);
  assert.ok(boxes.every(([h]) => h === L.BOX && h === 54), "a taller box for two lines and the count");
  const named = boxes.map(([, t]) => t.slice(0, 2).join(" · "));
  assert.ok(named.includes("You · Claude") || named.includes("Agents · Claude"), named.join(", "));
  const many = mixed.map((s, i) => ({ ...s, steered: i % 2 === 0, tool: ["claude", "codex", "omp", "opencode", "freehand"][i % 5] }));
  const top = [...layout({ areas, sessions: many, links: [] }, 358, 1e4, 18, 30, ["who", "tool"]).svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)].map((m) => m[1]);
  assert.ok(top.length <= 5 && top.at(-1) === "Other", `the rest fold into Other: ${top}`);
});

test("combined accounts that fit alike keep the distinguishing ends on the account line", () => {
  const acc = sessions.map((s, i) => ({ ...s, tool: "codex", account: i % 10 ? "codex" : ["codex-company-reviewalpha-northern", "codex-company-reviewbravo-northeastorganization", "codex-lab"][(i / 10) % 3], account_dir: "" }));
  const L = layout({ areas, sessions: acc, links: [] }, 358, 1e4, 18, 30, ["account", "tool"]);
  const first = [...L.svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)].map((m) => m[1]);
  assert.equal(new Set(first).size, first.length, `alike: ${first}`);
  assert.ok(new Set(first).size === first.length && !first.some((t) => /\d$/.test(t)), `the word that tells them apart: ${first}`);
});

test("the top row's boxes never run past the picture's width", () => {
  for (const top of [["who"], ["tool"], ["who", "tool"], ["account", "tool"]]) {
    const mixed = sessions.map((s, i) => ({ ...s, tool: ["claude", "codex", "omp", "opencode", "freehand"][i % 5], account: `acct-${i % 7}`, runs: i % 50 ? 1 : 400 }));
    const L = layout({ areas, sessions: mixed, links: [] }, 358, 1e4, 18, 30, top);
    const last = L.boxes.at(-1);
    assert.ok(last[0] + last[1] <= 358 + 0.5, `${top}: ends at ${last[0] + last[1]}`);
  }
});

test("an account named after an address never shows it, and the busiest box keeps its share on a phone", () => {
  const twin = sessions.map((s, i) => ({ ...s, tool: "claude", account: i % 2 ? "claude-alex@example.com" : "claude-alex@example.net", account_dir: `d${i % 2}` }));
  const L = layout({ areas, sessions: twin, links: [] }, 720, 1e4, 18, 30, ["account"]);
  assert.ok(!/@/.test(L.svg), "no address in the top row");
  const skew = sessions.map((s, i) => ({ ...s, account: i < 5 ? `acct-${i}` : "acct-busy", account_dir: i < 5 ? `x${i}` : "busy", runs: 1 }));
  const B = layout({ areas, sessions: skew, links: [] }, 358, 1e4, 18, 30, ["account"]).boxes;
  assert.ok(B[0][1] > B.at(-1)[1] * 1.5, `the busiest box is wider: ${B.map((b) => Math.round(b[1]))}`);
});

test("accounts that start alike show from where they first differ", () => {
  for (const pair of [["codex-company-northamerica-southamerica-production", "codex-company-southamerican-northamerican-production"],
    ["codex-company-reviewalpha-northern", "codex-company-reviewbravo-northeastorganization"]]) {
    const acc = sessions.map((s, i) => ({ ...s, tool: "codex", account: i % 10 ? "codex" : [...pair, "codex-lab"][(i / 10) % 3], account_dir: "" }));
    const first = [...layout({ areas, sessions: acc, links: [] }, 358, 1e4, 18, 30, ["account", "tool"]).svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)].map((m) => m[1]);
    assert.ok(new Set(first).size === first.length && !first.some((t) => /\d$/.test(t)), `${pair}: ${first}`);
  }
});

test("one account in two boxes (yours and your agents') keeps its name", () => {
  const acc = sessions.map((s, i) => ({ ...s, account: i % 3 ? "codex-production" : "codex-staging", account_dir: i % 3 ? "p" : "s" }));
  const lines = [...layout({ areas, sessions: acc, links: [] }, 358, 1e4, 18, 30, ["who", "account"]).svg.matchAll(/font-size="12" font-weight="600">([^<]+)</g)].map((m) => m[1]);
  assert.ok(lines.length && lines.every((t) => t.replace("…", "").length > 1), `bare cuts: ${lines}`);
});

test("an account whose name is all prefix of another's keeps its cut name", () => {
  const acc = sessions.map((s, i) => ({ ...s, tool: "codex", account: ["codex", "codex-production", "codex-production-east", "codex-lab"][i % 4], account_dir: String(i % 4) }));
  const first = [...layout({ areas, sessions: acc, links: [] }, 358, 1e4, 18, 30, ["account", "tool"]).svg.matchAll(/font-size="13" font-weight="700">([^<]+)</g)].map((m) => m[1]);
  assert.ok(first.every((t) => t.replace("…", "").length > 1), `bare cuts: ${first}`);
});
