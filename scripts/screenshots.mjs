// Deterministic screenshots of /m against the demo fleet (scripts/demo_fleet.py).
//
//   node scripts/screenshots.mjs <out-dir> [tree]     (or: make screenshots)
//
// Boots scripts/demo_server.py from `tree` (default: this checkout) and shoots SHOTS below.
// Same tree, same machine => same bytes: scripts/demo_browser.mjs pins everything a render
// could vary on.
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { PHONE, STILL, WIDE, chat, pace, servePins, settle, start, startDemo } from "./demo_browser.mjs";

const [out = ".screenshots", tree = process.cwd()] = process.argv.slice(2);
const IS_BASE = process.env.TMUXRC_SHOT_SIDE === "base";
const HD = { width: 1920, height: 1080 };
// A wait a shot requires: its failure fails the run (the runner shoots past any other step error).
const SKIP = Symbol("no such view in this tree");
const loud = (wait, what) => wait.catch((e) => { throw Object.assign(new Error(`${what}: ${e.message}`), { loud: true }); });

// name, viewport, colour scheme, URL hash, and an optional step before the shot.
const SHOTS = [
  // One-tap answers from the Needs you list, and the question's pane.
  ["one-tap-list", PHONE, "light", "", (page) => page.click("#attention-tab")],
  ["one-tap-pane", PHONE, "light", "#pane=%2548"],
  ["hero", WIDE, "light", "#pane=%259"],
  ["website-desktop", WIDE, "light", "#pane=%259"],
  ["website-chat", WIDE, "light", "#pane=%259", chat("Tell e2e triage to rerun it headed", "#voice-log .propose .open")],
  ["website-chat-phone", PHONE, "light", "", chat("Tell e2e triage to rerun it headed", "#voice-log .propose .open")],
  ["mobile-ask", PHONE, "light", "", chat("What are my agents doing?")],
  ["website-voice", WIDE, "light", "#pane=%259", voice],
  ["website-voice-phone", PHONE, "light", "", voice],
  ["website-usage-detail", WIDE, "light", "#view=usage"],
  ["website-usage-phone", PHONE, "light", "#view=usage"], // docs/big-fleet.md: every plan on one screen
  ["website-dashboard", WIDE, "light", "#view=dashboard"],
  ["website-restore", WIDE, "light", "#view=restore", afterReboot],
  ["website-restore-phone", PHONE, "light", "#view=restore", async (page) => { await afterReboot(page); await page.locator('details:has([data-session="shop-api"])').evaluate((d) => { d.open = false; }); }], // folded, so heading, rows and the floating Restore all fit
  ["website-stale-phone", PHONE, "light", "#view=stale"], // docs/big-fleet.md: the Idle tab, nothing ticked
  // Old sessions (docs/design/stale-sessions.md): the dashboard's memory warning, the list's
  // row and group, the view to stop them in, two ticked, and its reader.
  ["wide-stale-dashboard", WIDE, "light", "#view=dashboard"],
  ["mobile-stale-list", PHONE, "light", ""],
  ["wide-stale", WIDE, "light", "#view=stale", tickStale],
  ["mobile-stale", PHONE, "light", "#view=stale", tickStale],
  ["mobile-stale-open", PHONE, "light", "#view=stale", readStale("idle")], // the reader on an idle one
  ["mobile-stale-stopped", PHONE, "light", "#view=stale", readStale("stopped")], // and on a stopped one
  // The session report, open in a pane's overview: PRs with one replaced, and none to go by.
  ["mobile-report", PHONE, "light", "#pane=%258", openReport],
  ["wide-report", WIDE, "light", "#pane=%2518", openReport],
  ["wide-pane-dark", WIDE, "dark", "#pane=%259"],
  ["wide-overview-folded", WIDE, "light", "#pane=%259", (page) => page.click("#overview-toggle")],
  ["wide-overview-folded-dark", WIDE, "dark", "#pane=%259", (page) => page.click("#overview-toggle")],
  ["wide-needs-you", WIDE, "light", "#pane=%2548"],
  // A quota-blocked agy pane: why (its pool spent, its credits off) and the restart on gcloud ADC.
  ["mobile-agy-blocked", PHONE, "light", "#pane=%2524"],
  ["wide-layout-menu", WIDE, "light", "#pane=%259", (page) => page.click("#review-layout-picker summary")],
  ["wide-dashboard", WIDE, "light", "#view=dashboard"],
  ["wide-dashboard-dark", WIDE, "dark", "#view=dashboard"],
  ["wide-heatmap", WIDE, "light", "#view=dashboard", heatCard],
  ["wide-heatmap-view", WIDE, "dark", "#view=heat", heatCell],
  ["wide-usage-detail", WIDE, "dark", "#view=usage"],
  ["wide-usage-7d", WIDE, "light", "#view=usage", pickRange("7d")],
  ["wide-chat", WIDE, "light", "#pane=%259", chat("Which panes need me?")],
  ["wide-chat-full", WIDE, "light", "#pane=%259", async (page) => { await chat("Which panes need me?")(page); await page.click("#voice-max"); }],
  ["wide-subagents", WIDE, "dark", "#pane=%259", showSubagents],
  ["wide-sessions", WIDE, "light", "#view=dashboard", reach(".atlas-multiples")],
  // The Fleet graph (docs/design/fleet-graph.md): the Worktree lens wide, the default on a phone, under its bar.
  ["wide-graph", WIDE, "light", "#view=graph", (page) => page.click('.fg-lenses [data-lens="worktree"]')],
  ["mobile-graph", PHONE, "dark", "#view=graph"],
  ["wide-prs", WIDE, "light", "#view=prs", prsView],
  ["mobile-prs", PHONE, "light", "#view=prs", prsView],
  ["wide-prs-select", WIDE, "light", "#view=prs", prsSelect], // select mode: two Ready lines ticked, and Merge 2
  ["mobile-prs-outstanding", PHONE, "light", "#view=prs", prsOutstanding, ".prs-view article:has(.pr-body)"], // what is left before a merge
  ["mobile-sessions", PHONE, "dark", "#view=dashboard", reach(".atlas-multiples")],
  ["wide-activity", WIDE, "light", "#view=dashboard", reach(".atlas-pulse", true)],
  ["mobile-activity", PHONE, "dark", "#view=dashboard", reach(".atlas-pulse", true)],
  ["mobile-list", PHONE, "light", ""],
  ["mobile-list-dark", PHONE, "dark", ""],
  // Two sessions pinned (docs/design/sidebar.md): a shell first, whose place its idleness doesn't move.
  ["mobile-pinned", PHONE, "light", "", twoPinned("#pane-list")],
  ["wide-pinned", WIDE, "light", "#pane=%259", twoPinned("#side-list")],
  ["mobile-settings", PHONE, "light", "", phoneSettings],
  ["mobile-usage", PHONE, "light", "", (page) => page.click("#usage")],
  ["mobile-usage-detail", PHONE, "dark", "#view=usage"],
  ["mobile-usage-30d", PHONE, "light", "#view=usage", pickRange("30d")],
  ["mobile-heatmap", PHONE, "light", "#view=dashboard", heatCard],
  // A card's own view: its head is the phone's bar (Back, icon, title, filter).
  ["mobile-heatmap-view", PHONE, "dark", "#view=heat", heatCell],
  ["mobile-activity-by-pane", PHONE, "light", "#view=panes", byPane],
  ["wide-activity-by-pane", WIDE, "light", "#view=panes", byPane],
  ["mobile-pane", PHONE, "light", "#pane=%259"],
  ["mobile-terminal", PHONE, "light", "#pane=%259&view=terminal"],
  ["mobile-password", PHONE, "dark", "#pane=%2529&view=terminal"],
  ["mobile-pane-menu", PHONE, "dark", "#pane=%259", (page) => page.click("#pane-menu-button")],
  ["mobile-offers", PHONE, "light", "#pane=%255"],
  ["mobile-offers-terminal", PHONE, "dark", "#pane=%255&view=terminal"],
  ["mobile-expunge", PHONE, "light", "#pane=%259", confirmExpunge],
  ["mobile-shell-menu", PHONE, "dark", "#pane=%256", (page) => page.click("#pane-menu-button")],
  ["mobile-chat-open", PHONE, "light", "", chat("Let's go back to window 1", "#voice-log .voice-open button")],
  ["mobile-chat-typed", PHONE, "light", "", chat("Ask e2e triage to rerun it headed", "#voice-log .voice-open button")],
  ["mobile-chat-consent", PHONE, "light", "", chat("Tell e2e triage to rerun it headed", "#voice-log .propose .open")],
  ["mobile-chat-resume", PHONE, "light", "", chat("Resume the checkout session")],
  ["mobile-chat-minimized", PHONE, "light", "", async (page) => { await chat("Which panes need me?")(page); await page.click("#voice-close"); }],
  ["mobile-no-tmux", PHONE, "light", "", noTmux],
  // The sidebar (docs/design/sidebar.md): Chat open from the head, Settings beside it, and the rail.
  ["wide-places", WIDE, "light", "#pane=%259", (page) => page.click("#chat")],
  ["wide-settings", WIDE, "dark", "#view=dashboard", (page) => page.click("#settings-open")],
  ["wide-rail", WIDE, "light", "#pane=%259", async (page) => { await page.click("#collapse"); await page.hover("#side-list .sb-rail >> nth=2"); await page.locator("#side-hover").waitFor(); }],
  ["wide-new-session", WIDE, "light", "", async (page) => { await noTmux(page); await page.click(".start-session:not([hidden])"); }],
  // New session's Start row rides into the Chat sheet and back; a head that loses it fails the
  // run. A base keeps the row in New session and, on a phone, records no opener: shot as is.
  ["mobile-new-session-chat", PHONE, "light", "", async (page) => {
    await page.locator("#chat").waitFor(); // the chat capability, which the row is gated on
    await page.click("#new-window");
    if (!await page.evaluate(() => !!document.getElementById("launch-dialog")._opener)) return;
    await loud((async () => { // every click and wait: a control gone is a failure, not a skipped check
      await page.click("#launch-kind [data-start=chat]");
      await page.waitForSelector("#voice-dialog[open] #launch-kind [data-start=chat][aria-pressed=true]");
      await page.click("#launch-kind button:not([data-start])");
      await page.waitForSelector("#launch-dialog[open] #launch-kind");
      await page.click("#launch-kind [data-start=chat]");
      await page.waitForSelector("#voice-dialog[open] #launch-kind");
    })(), "the Start row did not go with Chat and back");
  }],
  // The scratch gallery (openbus/scratch.py) in the app's Scratch tab, a page open in the
  // app's viewer with the message box to its maker, and the daemon's own page.
  ["mobile-scratch", PHONE, "light", "#view=scratch", stillFrame],
  ["mobile-scratch-page", PHONE, "light", "#view=scratch", openScratch("ab-sweep-interim")],
  ["mobile-scratch-no-pane", PHONE, "light", "#view=scratch", openScratch("cost-breakdown")], // its pane closed: Choose a pane, the box still there
  ["mobile-scratch-stopped", PHONE, "light", "#view=scratch", openScratch("cost-breakdown", "#viewer-resume")], // its maker's pane closed: Resume
  ["mobile-scratch-quote", PHONE, "light", "#view=scratch", openScratch("ab-sweep-interim", "#viewer-quote", "article p")], // a sentence selected: its Quote chip
  ["mobile-scratch-dark", PHONE, "dark", "", scratch],
  ["wide-scratch", WIDE, "light", "#view=scratch", stillFrame],
  // New session's sheet, a file on the pane's composer, and a reply's code blocks with Copy.
  ["mobile-new-session", PHONE, "light", "", (page) => page.click("#new-window")],
  // Side by side (docs/design/side-by-side.md): New session's compare mode, its row in the
  // list, the runs waiting on a pick, and one of them with two reports in.
  ["mobile-compare-new", PHONE, "light", "", composeRun],
  ["mobile-compare-list", PHONE, "light", ""],
  ["mobile-compare-runs", PHONE, "light", "#view=compare", async (page) => { await page.click('[data-act="runs"]'); await page.waitForSelector(".sbs-run"); }],
  ["mobile-compare", PHONE, "light", "#view=compare", compareRun],
  ["wide-compare", WIDE, "light", "#view=compare", compareRun],
  ["mobile-compare-read", PHONE, "light", "#view=compare", readRun], // Compare these, once it is read
  ["mobile-compare-send", PHONE, "light", "#view=compare", async (page) => { if (await readRun(page) === SKIP) return SKIP; await loud(page.click('.cmp [data-act="review"]').then(() => page.waitForSelector(".sbs-pick select")), "the sheet to send an agent did not open"); }],
  ["wide-compare-read", WIDE, "light", "#view=compare", readRun],
  ["mobile-attach", PHONE, "light", "#pane=%259", attachFile],
  ["mobile-copy-block", PHONE, "light", "#pane=%2510"],
  // Snooze for Needs you: duration sheet on phone, snoozed pane overview, and desktop Snoozed group.
  ["mobile-snooze-sheet", PHONE, "light", "#pane=%2548", openSnoozeSheet],
  ["mobile-snoozed-pane", PHONE, "light", "#pane=%2548", snoozePane],
  ["wide-snoozed", WIDE, "light", "#pane=%2548", snoozePane],
];

function twoPinned(list) {
  return async (page) => {
    if (!await page.locator("#pin-pane").count()) return; // a base without pins
    await servePins(page, new Map([["%6", 1], ["%9", 2]]));
    await page.reload();
    await page.addStyleTag({ content: STILL });
    await loud(page.locator(list).getByText("Pinned", { exact: true }).waitFor(), "no Pinned group");
  };
}
async function openSnoozeSheet(page) {
  if (IS_BASE && !await page.locator("#snooze-dialog").count()) return; // base tree predates snooze
  await loud(page.click("#question-snooze"), "could not click Snooze button");
  await loud(page.waitForSelector("#snooze-dialog[open]"), "snooze sheet did not open");
}
async function snoozePane(page) {
  if (IS_BASE && !await page.locator("#snooze-dialog").count()) return; // base tree predates snooze
  if (!await page.locator("#snooze-bar").isVisible()) {
    await loud(page.click("#question-snooze"), "could not click Snooze button");
    await loud(page.waitForSelector("#snooze-dialog[open]"), "snooze sheet did not open");
    await loud(page.locator("#snooze-choices button", { hasText: "2 hours" }).click(), "could not pick 2 hours");
  }
  await loud(page.waitForSelector("#snooze-bar:not([hidden])"), "snooze bar did not appear");
}

// The gallery's badge and an updating page's bar spin: STILL again for the daemon's own page,
// and for the app's frames of them (sandboxed, so the app's copy does not reach them).
async function scratch(page) {
  await page.goto(new URL("/scratch/", page.url()).href);
  await page.addStyleTag({ content: STILL });
}
async function stillFrame(page, selector = ".scratch-frame") {
  const frame = await (await page.waitForSelector(selector)).contentFrame();
  await frame.waitForLoadState();
  await frame.addStyleTag({ content: STILL });
  return frame;
}
// A run being set up: one harness twice with two models.
// The agents arrive late and push its toggle down the sheet: clicked after them, the toggle
// is always scrolled to, and the form that replaces them opens at its top.
async function composeRun(page) {
  if (IS_BASE && !await page.locator("#launch-several").count()) return SKIP; // a base from before compare
  await loud((async () => { // a step that fails leaves a half-set-up run: fail, don't shoot it
    await page.click("#new-window");
    await page.locator("#launch-choices button").first().waitFor();
    await page.click("#launch-several");
    await page.locator("#launch-dialog .panel-body").evaluate((body) => { body.scrollTop = 0; });
    await page.fill("#compare-dir", "/work/shop-api");
    await page.fill("#compare-prompt", "Importing an empty CSV throws. Make it import zero rows, and add a test.");
    for (const n of [0, 1]) {
      await page.click('#launch-choices button:has-text("OpenCode")');
      await page.selectOption(`#compare-picks [data-model="${n}"]`, { index: n + 1 });
    }
    await page.locator("#compare-prompt").blur();
  })(), "the comparison was not set up");
}
async function compareRun(page) {
  await page.waitForSelector(".sbs-pages img:not([hidden])"); // the one run waiting opens at once
}
// A small invented file picked through the composer's Attach button (its chooser).
async function attachFile(page) {
  const chooser = page.waitForEvent("filechooser");
  await page.click("#attach");
  await (await chooser).setFiles({ name: "checkout-trace.zip", mimeType: "application/zip", buffer: Buffer.from("demo") });
}
// A card's page in the app's viewer, its message box shown once the maker's pane is found.
// With `shows`, that control must show where the tree has it; `select`, that text selected first.
function openScratch(name, shows, select) {
  return async (page) => {
    await (await stillFrame(page)).locator(`article[data-name="${name}"] h2 a`).click();
    const shown = await stillFrame(page, "#scratch-viewer iframe");
    await page.waitForSelector("#viewer-form:not([hidden])") // the shot is the reply box: no gallery in its place
      .catch((e) => { throw Object.assign(new Error(`no reply box: ${e.message}`), { loud: true }); });
    if (select) await shown.locator(select).first().selectText();
    if (shows && await page.$(shows)) await loud(page.waitForSelector(`${shows}:not([hidden])`), `no ${shows}`); // a base without it still shoots
  };
}

// The website's Fleet graph, close up on the tmux-rc session that only its demo has
// (TMUXRC_DEMO_GRAPH=1, demo_fleet.py): every label a node carries, readable. And its
// comparison, three agents' prototypes of one prompt (demo_fleet.showcase_run).
const GRAPH = [["website-graph", WIDE, "light", "#view=graph", closeUp("tmux-rc")],
  ["website-compare", WIDE, "light", "#view=compare", showcase],
  ["website-compare-read", WIDE, "light", "#view=compare", (page) => showcase(page, true)],
  ["website-compare-phone", PHONE, "light", "#view=compare", (page) => showcase(page, true)]];
// The showcase run itself with a page on each of its three cards, and `read`, its quick read. The
// published shots (`make screenshots`, no diff side) need each card's thumbnail loaded; a diff
// needs only those shown, as CI's demo shoots none. A base tree from before it has no such shot.
async function showcase(page, read = false) {
  const run = () => document.querySelector(".sbs-card h2")?.textContent === "Service map prototype";
  if (IS_BASE && !await page.waitForFunction(run, null, { timeout: 5000 }).catch(() => false)) return SKIP;
  await loud(page.waitForFunction((side) => document.querySelector(".sbs-card h2")?.textContent === "Service map prototype"
    && [...document.querySelectorAll(".sbs-entry")].filter((e) => e.querySelector(".sbs-pages a")).length === 3
    && [...document.querySelectorAll(".sbs-pages img:not([hidden])")].every((i) => i.complete && i.naturalWidth)
    && (side || [...document.querySelectorAll(".sbs-entry")].every((e) => e.querySelector(".sbs-pages img:not([hidden])"))),
  process.env.TMUXRC_SHOT_SIDE || ""),
  "the showcase run, a page on each card, with its thumbnail when published");
  if (read && await readRun(page) === SKIP) return SKIP;
  // Its three groups, as the phone or the wide table names them, and both splits, in the
  // layout on screen (the other is hidden).
  if (read) await loud(page.waitForFunction(() => {
    const groups = [...document.querySelectorAll(".cmp h4")].filter((h) => h.checkVisibility()).map((h) => h.textContent).join("|");
    return ["They agree|They differ|Only some noticed", "They split on|They agree on|Only some noticed"].includes(groups)
      && ["How does the map show a service's health?", "Does it show the last deploy?"].every((q) => document.querySelector(".cmp").innerText.includes(q));
  }), "the quick read's three groups and two splits");
}
// Full screen, its neighbours folded, then Jump to the longest-waiting pane (the session's question), which flies
// to it; Zoom in twice (x1.35 about the centre) passes 2, where each pane adds its
// numbers. Then drag the session's hub, panes and sub-agents to the middle of the room the HUD
// leaves, and tap an empty spot so nothing stays selected (a selection dims the rest).
function closeUp(session) {
  return async (page) => {
    const tool = (name) => page.locator(`.fg-tools button[aria-label="${name}"]`).click();
    await tool("Full screen");
    // Fold the sessions either side (a tap on a ring, here its button), so none of their panes
    // is cut by the frame's edges.
    const others = page.locator(".fg-nodes button").filter({ hasText: /^(misc|shop-api): .*panes, unfolded$/ });
    while (await others.count()) await others.first().evaluate((b) => b.click()); // off screen, for the keyboard
    const jump = page.locator(".fg-call button.need");
    await loud(jump.waitFor(), "no Longest waiting callout");
    await jump.click();
    await page.locator(".fg-pop .fg-x").click(); // focus() opens the pane's popover
    for (let i = 0; i < 2; i++) await tool("Zoom in");
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))); // the zoom lands on a frame
    const plan = await page.evaluate(([session, id]) => {
      const nodes = [...document.querySelectorAll(".fg-nodes button")].map((b) => b._n), fb = document.querySelector(".fg-box"), at = nodes.find((n) => n.p?.pane_id === id);
      // A base from before view() had focus() centre the pane at zoom 1.4.
      const k = 1.4 * 1.35 ** 2, v = fb.parentElement._g.view?.() || { k, x: fb.clientWidth / 2 - at.tx * k, y: fb.clientHeight / 2 - at.ty * k };
      const hub = nodes.find((n) => n.kind === "group" && n.label === session);
      const mine = nodes.filter((n) => n === hub || n.up === hub || n.up?.up === hub), xs = mine.map((n) => n.tx), ys = mine.map((n) => n.ty);
      const r = (e) => document.querySelector(e).getBoundingClientRect(), box = r(".fg-box");
      const top = Math.max(r(".fg-lenses").bottom, r(".fg-call").bottom), left = r(".fg-stats").right, bottom = r(".fg-legend").top, right = box.right - 52;
      const screen = (x, y) => ({ x: box.left + v.x + x * v.k, y: box.top + v.y + y * v.k });
      const from = screen((Math.min(...xs) + Math.max(...xs)) / 2, (Math.min(...ys) + Math.max(...ys)) / 2), to = { x: (left + right) / 2 + 20, y: (top + bottom) / 2 }; // a little right: the left side's words run out leftward
      // The emptiest point of the room once dragged: the farthest from every node.
      const placed = nodes.map((n) => screen(n.tx, n.ty)).map((p) => ({ x: p.x + to.x - from.x, y: p.y + to.y - from.y }));
      let empty = to, best = 0;
      for (let x = left + 20; x < right; x += 20) for (let y = top + 20; y < bottom; y += 20) {
        const d = Math.min(...placed.map((p) => Math.hypot(p.x - x, p.y - y)));
        if (d > best) { best = d; empty = { x, y }; }
      }
      return { from, to, empty };
    }, [session, await jump.getAttribute("data-id")]);
    // The drag starts mid-room: the session's middle may lie under the HUD, which takes no pan.
    await page.mouse.move(plan.to.x, plan.to.y); await page.mouse.down();
    await page.mouse.move(2 * plan.to.x - plan.from.x, 2 * plan.to.y - plan.from.y, { steps: 8 }); await page.mouse.up();
    await page.mouse.click(plan.empty.x, plan.empty.y);
    await page.mouse.move(1, 1); // off the canvas: a hovered node would light only itself
  };
}

// The same fleet on a hub with peers (TMUXRC_DEMO_PEERS=1, demo_fleet.PEER_ROWS): lab's panes
// wear its chip, gpu is offline, and the filter menu and the graph's lens add Machine.
const PEERS = [
  ["machines-wide-list", WIDE, "light", "#pane=%2509"],
  ["machines-wide-filter", WIDE, "dark", "", (page) => page.click("#side-filter-picker summary")],
  ["machines-wide-filtered", WIDE, "light", "#mach=lab"],
  ["machines-wide-graph", WIDE, "light", "#view=graph", (page) => page.click('.fg-lenses [data-lens="machine"]')],
  ["machines-mobile-list", PHONE, "light", ""],
  ["machines-mobile-list-dark", PHONE, "dark", ""],
];
// Three agents missing (TMUXRC_DEMO_MISSING): New session's Try another agent, folded, then open on
// one agent's install command.
const MISSING = [
  ["mobile-more-agents", PHONE, "light", "", moreAgents()],
  ["mobile-more-agents-open", PHONE, "light", "", moreAgents("Gemini")],
];
function moreAgents(agent) {
  return async (page) => {
    await page.click("#new-window");
    if (!await page.locator("#launch-more").count()) return; // a base without it
    await loud(page.waitForSelector("#launch-more:not([hidden])"), "Try another agent did not appear");
    if (agent) {
      await page.click("#launch-more > summary");
      await page.locator("#launch-more details summary", { hasText: agent }).click();
    }
    await page.locator(agent ? "#launch-more > details[open] > button" : "#launch-more").scrollIntoViewIfNeeded();
  };
}

// The same fleet with a second Claude account (TMUXRC_DEMO_ACCOUNTS=2, demo_fleet.PERSONAL):
// badges, the strip by urgency, grouped Plan usage, the picker, the filter and Accounts….
// Everything above is the one-account state, which must look as it did before accounts.
const TWO_ACCOUNTS = [
  ["accounts-wide-dashboard", WIDE, "light", "#view=dashboard", two()],
  ["accounts-hd-dashboard", HD, "dark", "#view=dashboard", two()],
  ["accounts-wide-pane", WIDE, "light", "#pane=%2513", two()],
  ["accounts-wide-new-window", WIDE, "dark", "", two(async (page) => { await accountStep(page); await page.click('.acct-pick [data-dir="~/.claude-personal"]'); })],
  ["accounts-wide-usage-tall", WIDE, "dark", "#pane=%2513", two(async (page) => { // the sidebar strip dragged to two rows
    const handle = page.locator("#usage-handle");
    if (!await handle.count()) return; // a base without the seam (boundingBox would wait for it)
    await handle.waitFor(); // visible: shown with the meters, which may follow the badges
    const r = await handle.boundingBox();
    await page.mouse.move(r.x + 100, r.y + 4); await page.mouse.down(); await page.mouse.move(r.x + 100, r.y - 110, { steps: 4 }); await page.mouse.up();
  })],
  ["accounts-mobile-list", PHONE, "light", "", two()],
  ["accounts-mobile-list-dark", PHONE, "dark", "", two()],
  ["accounts-mobile-settings", PHONE, "light", "", two(phoneSettings)],
  ["accounts-mobile-filtered", PHONE, "dark", "", two(async (page) => { const tab = page.locator('#list-nav [data-filter="working"]'), base = await tab.count(); if (base) await tab.click(); await page.click("#side-filter-picker summary"); if (!base) await page.click('#side-filter-picker [data-v="working"]'); await page.click('#acct-filter [data-acct="claude-personal"]'); await page.click("#side-filter-picker summary"); })],
  ["accounts-wide-filter", WIDE, "light", "", two((page) => page.click("#side-filter-picker summary"))],
  ["accounts-wide-rail", WIDE, "dark", "#pane=%2513", two((page) => page.click("#collapse"))],
  ["accounts-wide-filtered", WIDE, "dark", "", two(async (page) => { await page.click("#side-filter-picker summary"); await page.click('#side-filter-picker [data-v="working"]'); await page.click('#acct-filter [data-acct="claude"]'); await page.click("#side-filter-picker summary"); })],
  ["accounts-mobile-dashboard", PHONE, "light", "#view=dashboard", two((page) => page.locator("#usage-panel").scrollIntoViewIfNeeded())],
  ["accounts-mobile-pane", PHONE, "light", "#pane=%2513", two()],
  ["accounts-mobile-pane-menu", PHONE, "dark", "#pane=%2513", moveMenu()],
  ["accounts-mobile-move", PHONE, "light", "#pane=%2513", moveMenu("#move-pane"), "#move-dialog"],
  ["accounts-mobile-moved", PHONE, "light", "#pane=%2513", moveMenu("#move-pane", "Exit the old pane"), "#move-dialog"],
  ["accounts-mobile-new-window", PHONE, "light", "", two(accountStep)],
  ["accounts-mobile-compare-new", PHONE, "light", "", two(accountRun)],
  ["accounts-mobile-consent", PHONE, "light", "", two(chat("Tell e2e triage to rerun it headed", "#voice-log .propose .acct-badge"))],
  ["accounts-mobile-accounts", PHONE, "dark", "", two(async (page) => { await phoneSettings(page); await page.click("#accounts-open"); })],
  ["accounts-mobile-add", PHONE, "light", "", two(async (page) => { await phoneSettings(page); await page.click("#accounts-open"); await page.click("#acct-dialog [data-add]"); await page.fill("#acct-name", "Side project"); })],
  // Adding "Demo", step by step, each cropped to its sheet (docs/design/agent-accounts.md).
  // Last, and in this order: opening the sign-in window changes the demo server's state.
  ["accounts-add-1-new-window", PHONE, "light", "", two(accountStep), "#launch-dialog"],
  ["accounts-add-2-name", PHONE, "light", "", two(addFlow("name")), "#acct-dialog"],
  ["accounts-add-3-share", PHONE, "light", "", two(addFlow("share")), "#acct-dialog"],
  ["accounts-add-4-sign-in", PHONE, "light", "", two(addFlow("login")), "#acct-dialog"],
  ["accounts-add-5-waiting", PHONE, "light", "", two(addFlow("wait")), "#acct-dialog"],
  ["accounts-add-5-sign-in-pane", PHONE, "dark", "#pane=%2590&view=terminal", two()],
  ["accounts-add-6-done", PHONE, "light", "", two(addFlow("done")), "#acct-dialog"],
  ["accounts-add-7-list", PHONE, "light", "", two((page) => page.fill("#search", "sign in"))],
];
// New session's account step: a step after picking Claude here; a base shows the grid at once,
// and its Claude row would start a window instead.
async function accountStep(page) {
  await page.click("#new-window");
  const claude = page.locator('#launch-choices [data-provider="claude"]');
  await claude.waitFor(); // the agents and the picker render together
  if (!await page.locator(".acct-pick").count()) await claude.click();
  await page.waitForSelector(".acct-pick");
}
// A phone opens Settings from the ☰ drawer, its own button being a wide screen's.
async function phoneSettings(page) {
  await page.click("#menu-open"); await page.click('#drawer-nav [data-via="settings-open"]');
  await page.waitForSelector("#settings[open]");
}
// The add flow up to `until`: name, share, login (its step before the window opens), wait
// (the window open, signing in) or done.
function addFlow(until) {
  return async (page) => {
    await phoneSettings(page); await page.click("#accounts-open");
    const added = page.locator('#acct-dialog [data-remove="~/.claude-demo"]'); // by an earlier shot
    if (await added.count()) { // remove it, and wait for the list to come back without it
      await added.click(); await page.click("#acct-dialog [data-remove-ok]");
      await page.locator("#acct-dialog [data-remove-ok]").waitFor({ state: "detached" });
    }
    await page.click("#acct-dialog [data-add]");
    await page.fill("#acct-name", "Demo");
    if (until === "name") return;
    await page.click('#acct-dialog [data-goto="share"]');
    if (until === "share") return;
    await page.click('#acct-dialog [data-create="link"]'); await page.waitForSelector("#acct-session");
    if (until === "login") return;
    await page.click("#acct-dialog [data-login]"); await page.waitForSelector(".acct-wait");
    if (until === "wait") return;
    await page.waitForSelector("#acct-make-default", { timeout: 20000 });
  };
}
// The pane's "…" menu once the pane's account has loaded (the list's badges are hidden
// behind the pane on a phone, so two() can't wait on those), then `item` in it. A base
// from before accounts, or before the item, is shot as it is.
function moveMenu(item, done) {
  return async (page) => {
    if (!await page.locator('link[href$="/m/accounts.js"]').count() || (item && !await page.locator(item).count())) return;
    await page.locator("#pane-location .acct-badge").waitFor();
    await page.click("#pane-menu-button");
    if (item) { await page.click(item); await page.waitForSelector("#move-dialog[open]"); }
    if (done) { await page.click("#move-choices button"); await page.getByText(done).waitFor(); } // the demo's move succeeds
  };
}

// Compare agents with one agent on two accounts. A base from before the choice is shot as it is.
async function accountRun(page) {
  if (await composeRun(page) === SKIP) return SKIP;
  for (const n of [0, 1]) await page.click(`#compare-picks [data-drop="0"]`);
  for (const n of [0, 1]) await page.click('#launch-choices button:has-text("Claude")');
  const accounts = page.locator("#compare-picks [data-account]");
  if (await accounts.count()) await accounts.nth(1).selectOption({ label: "Personal" });
  for (const n of [0, 1]) await page.selectOption(`#compare-picks [data-model="${n}"]`, { index: 1 });
  await page.locator("#compare-prompt").blur();
}

// Once the accounts have arrived (after the panes), the step. A base from before accounts
// (no accounts.js preload) is shot as it is; on any other, a missing badge fails the shot.
function two(step) {
  return async (page) => {
    if (!await page.locator('link[href$="/m/accounts.js"]').count()) return;
    // Attached, not visible: a phone's dashboard has its badged rows hidden.
    await loud(page.locator(".acct-badge").first().waitFor({ state: "attached" }), "no account badge");
    return step?.(page);
  };
}

// A host after a reboot, with no tmux server at all. The demo fleet always has panes, so
// its state is emptied on the way to the page.
async function noTmux(page, ready = ".start-session:not([hidden])") {
  // No timeout: the fetch may be a 25s long poll. A failure (the context closing under a
  // held poll) is dropped, not thrown — an unhandled one would end the whole run.
  await page.route(/\/api\/state/, async (route) => {
    try {
      const state = await (await route.fetch({ timeout: 0 })).json();
      await route.fulfill({ json: { ...state, panes: [], tmux_running: false } });
    } catch { /* page gone */ }
  });
  await page.reload();
  await page.waitForSelector(ready);
}
// Just after a reboot: no tmux, and the demo fleet's dead server on offer.
async function tickStale(page) { for (const box of await page.locator(".restore-card [data-pane]").all()) if (!(await box.getAttribute("data-pane")).startsWith("%17 ")) await box.check(); await page.locator('[data-act="stop"]').scrollIntoViewIfNeeded(); } // a pick is "pane birth session"; the Stop button stays in the shot
// A row's reader, once its turns are in. A base without the tabs shoots as is; with them, a reader
// that never draws fails the shot rather than passing off the list as it.
function readStale(tab) {
  return async (page) => {
    const pick = page.locator(`[data-tab=${tab}]`);
    await pick.waitFor({ timeout: 5000 });
    await loud((async () => { await pick.click(); await page.click(".stale-row .stale-go"); await page.waitForSelector(".stale-turns"); })(), "Old sessions reader");
  };
}
async function openReport(page) { // a base without it shoots the overview as it is
  if (!(await page.locator("#report-section").count())) return;
  await loud((async () => { await page.click(".report-open"); await page.waitForSelector("#report-body .stale-over"); })(), "Session report");
  await page.locator("#report-section").evaluate((el) => el.scrollIntoView());
}
function afterReboot(page) { return noTmux(page, ".restore-pane"); }

// Bring a dashboard node to the top once it has drawn; a base that predates it shoots the
// page as it is. `end`
// scrolls to the page's foot instead (Activity, which grows from its strip there).
function reach(selector, end = false) {
  return async (page) => {
    await page.locator(selector).first().waitFor({ timeout: 5000 }).catch(() => {});
    await settle(page, "reach"); // the panels above settle their height first
    await page.locator(selector).first().evaluate((el, end) => {
      const pane = document.getElementById("landing"); // scroll the dashboard, never the page
      pane.scrollTop = end ? pane.scrollHeight : pane.scrollTop + el.getBoundingClientRect().top - pane.getBoundingClientRect().top - 16;
    }, end).catch(() => {});
    if (!end) return;
    // The strip grows into the chart, which lengthens the page: follow the foot until it holds.
    for (let last = -1, i = 0; i < 10; i++) {
      await page.waitForTimeout(300);
      const top = await page.evaluate(() => { const pane = document.getElementById("landing"); pane.scrollTop = pane.scrollHeight; return pane.scrollTop; });
      if (top === last) break;
      last = top;
    }
  };
}
// The sub-agents count's switch is on by default; show their lines under activity cards too.
// The usage strip arrives later and shortens the list, so it is waited for before scrolling:
// otherwise the card is centred in whichever height the list had at that moment.
async function showSubagents(page) {
  await page.locator("#usage").waitFor();
  await page.locator(".sb-group", { hasText: "Working" }).locator(".sb-icon").click();
  await page.locator(".sb-card", { hasText: "terraform plan review" }).scrollIntoViewIfNeeded();
}

// The heatmap card at the dashboard's foot, once the page above it has its height.
async function heatCard(page) {
  // The word cloud above lays out at random, and at the page's foot it is in frame.
  await page.addStyleTag({ content: ".atlas-cloud { visibility: hidden; }" });
  await page.waitForSelector(".atlas-heat-card .heat-grid");
  await settle(page, "heatCard"); // the panels above settle their height first
  await page.locator(".atlas-heat-card").scrollIntoViewIfNeeded();
}
// Older days page in while the foot is near; a shot waits until the day count holds still.
async function heatSettled(page) {
  let days;
  for (let i = 0; i < 20; i++) {
    await page.waitForSelector("#dash-page .heat-foot:not([aria-busy])");
    await page.waitForTimeout(400);
    const now = await page.locator("#dash-page .heat-day").count();
    if (now === days) return;
    days = now;
  }
}
// Activity by pane, a stretch's tip open. A base tree from before it has no such view.
async function byPane(page) {
  const rows = page.waitForSelector("#dash-page .af-row");
  if (IS_BASE && !await rows.catch(() => false)) return SKIP;
  await loud(rows, "Activity by pane drew no rows");
  await loud((async () => {
    // The middle of the second row's last Running stretch: its tip must name it.
    const { x, y } = await page.evaluate(() => {
      const box = [...document.querySelectorAll("#dash-page .af-row")[1].querySelectorAll('rect[fill="var(--chart-s1)"]')].at(-1).getBoundingClientRect();
      return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
    });
    await page.mouse.click(x, y);
    await page.locator("#dash-page .af-tip").filter({ hasText: /\sRunning \d/ }).waitFor({ state: "visible" });
  })(), "tapping a Running stretch did not read it");
}
// The heatmap's own view, one cell's tip open.
async function heatCell(page) {
  await heatSettled(page);
  await page.locator("#dash-page .heat-grid .heat-cell").nth(24 + 14).click(); // yesterday, 14:00
}

async function confirmExpunge(page) {
  await page.click("#pane-menu-button");
  await page.click("#expunge-pane");
  await page.waitForSelector("#expunge-dialog[open]");
}

// The usage view at another range, picked once it holds still: a click while it is still
// laying out can find the chip lower down and scroll the view to reach it.
function pickRange(label) {
  const chip = (page, on = "") => page.locator(`.usage-view .fleet-seg button${on}`, { hasText: label }).first();
  return (page) => loud(settle(page, "pickRange") // else the default range is saved under this name
    .then(() => chip(page).click()).then(() => chip(page, '[aria-pressed="true"]').waitFor()), `the usage view did not settle on ${label}`);
}

async function voice(page) {
  await start(page, "voice");
  await page.locator("#voice-models button").click();
  await page.waitForFunction(() => document.getElementById("voice-status")?.textContent.startsWith("Listening /"));
  await page.waitForSelector("#voice-log .voice-open button");
}

// Fictional speech and a follow-up about work the user just directed. The browser's
// synthetic microphone stays active; no recording, provider, or real pane is involved.
function stubVoice(socket) {
  socket.send(JSON.stringify({ type: "status", status: "listening" }));
  let spoken = false;
  socket.onMessage((raw) => {
    if (spoken || JSON.parse(raw).action !== "audio") return;
    spoken = true;
    pace(socket, [
      { type: "transcript", role: "user", text: "Tell e2e triage to rerun the checkout test with tracing.", new_segment: true },
      { type: "transcript", role: "model", text: "Sent. I'll keep an eye on that rerun.", new_segment: true },
      { type: "typed", label: "e2e triage", pane_id: "%9", text: "Rerun the checkout test with tracing.", submitted: true },
      { type: "turn_complete" },
      { type: "transcript", role: "model", text: "The rerun reproduced the checkout failure. e2e triage is tracing the iframe timing now.", new_segment: true },
      { type: "open_pane", pane_id: "%9", label: "e2e triage" },
      { type: "turn_complete" },
    ]);
  });
}

mkdirSync(out, { recursive: true });
// Whether this tree serves the view `file` draws (`text` in it): the base may predate it.
const hasView = (page, file, text = "") => !IS_BASE || loud(page.request.get(new URL(file, page.url()).href).then(async (r) => {
  if (!r.ok() && r.status() !== 404) throw new Error(`HTTP ${r.status()}`);
  return r.ok() && (await r.text()).includes(text);
}), "the base's view could not be read");
async function prsView(page) {
  if (!await hasView(page, "/m/prs.js")) return SKIP; // a new shot, not a changed one
  await loud(page.waitForSelector(".prs-view .pr-entry"), "no pull requests");
}
// The line of a PR with review findings open and commits no review has seen (#409), opened on them.
async function prsOutstanding(page) {
  if (await prsView(page) === SKIP) return SKIP;
  await loud((async () => {
    await page.click('.prs-view [data-group="more"] summary');
    await page.locator(".prs-view article", { hasText: "#409" }).locator("[data-pr-open]").click();
    await page.locator(".prs-view article .pr-body").waitFor();
  })(), "#409 did not open");
}
// A long press on one Ready line, which every select mode has, then a tap on the next.
async function prsSelect(page) {
  if (await prsView(page) === SKIP) return SKIP;
  const ready = page.locator('.prs-view [data-group="ready"] article');
  await loud((async () => {
    for (const n of [0, 1]) {
      const box = await ready.nth(n).boundingBox();
      await page.mouse.move(box.x + box.width - 30, box.y + box.height / 2); // its age, off every link
      await page.mouse.down(); if (!n) await page.waitForTimeout(600); await page.mouse.up();
    }
    await page.locator(".prs-view .pr-picked").nth(1).waitFor();
    await page.getByRole("button", { name: "Merge 2", exact: true }).waitFor();
  })(), "two Ready lines did not pick");
}
async function readRun(page) {
  if (!await hasView(page, "/m/side-by-side.js", "Compare these")) return SKIP; // a new shot, not a changed one
  await loud(page.waitForSelector(".cmp"), "no comparison"); // not its thumbnails: CI's demo has none
  await loud(readThese(page), "no quick read");
}
async function readThese(page) {
  if (await page.locator('.cmp [data-act="read"]').count()) await page.click('.cmp [data-act="read"]'); // the demo keeps it for the next shot
  await page.waitForSelector(".cmp-pick");
  await page.evaluate(() => document.querySelector(".cmp").scrollIntoView());
}
// One demo per account state: the demo fleet's accounts are fixed when it starts.
const demos = [];
try {
  demos.push([SHOTS, await startDemo(tree)]); // each pushed as it starts, so a later failure closes it
  demos.push([TWO_ACCOUNTS, await startDemo(tree, { TMUXRC_DEMO_ACCOUNTS: "2" })]);
  demos.push([GRAPH, await startDemo(tree, { TMUXRC_DEMO_GRAPH: "1" })]);
  demos.push([PEERS, await startDemo(tree, { TMUXRC_DEMO_PEERS: "1" })]);
  demos.push([MISSING, await startDemo(tree, { TMUXRC_DEMO_MISSING: "omp,freehand,gemini" })]);
  for (const [shots, demo] of demos) for (const [name, viewport, colorScheme, hash, step, crop] of shots) {
    const speaking = name === "website-voice" || name === "website-voice-phone";
    const page = await demo.open(viewport, colorScheme, hash, speaking ? stubVoice : undefined, async (page) => {
      if (speaking) await page.route("**/api/version", async (route) => {
        const response = await route.fetch(), data = await response.json();
        data.live_models.push({ label: "Demo voice", hint: "Fictional conversation", text: false });
        await route.fulfill({ response, json: data });
      });
      // The fleet's dead server is on offer in its own shots only: elsewhere its row would
      // head every list, and a shot without tmux would open the offer instead.
      if (!name.startsWith("website-restore")) await page.route("**/api/restore", (route) => route.fulfill({ json: { candidate: null } }));
      // The landing page shows a quieter fictional fleet so the compact session and
      // sub-agent rows fit below one actionable card. Other shots keep all states. As in
      // noTmux: no timeout on what may be a long poll, and a page gone under it is dropped.
      // Stale sessions and the memory warning likewise show in their own shots only.
      // So does the comparison waiting on a pick.
      if (!name.includes("compare")) await page.route("**/api/side-by-side", (route) => route.fulfill({ json: { runs: [], most: 4 } }));
      await page.route("**/api/state*", async (route) => {
        try {
          const response = await route.fetch({ timeout: 0 }), data = await response.json();
          if (name.startsWith("website-")) data.panes = data.panes.filter((p) => p.waiting_on !== "user" || p.title === "refunds" || p.session === "tmux-rc");
          if (!name.includes("stale")) Object.assign(data, { memory: {}, stopped: [], panes: data.panes.map(({ stale, ...p }) => p) });
          await route.fulfill({ response, json: data });
        } catch { /* page gone */ }
      });
    });
    // A step written against one UI may not fit another; shoot what is there, unless it says otherwise.
    const got = await step?.(page).catch((e) => { if (e.loud) throw e; console.warn(`${name}: step failed, shooting as is: ${e.message}`); });
    if (got === SKIP) { await page.unrouteAll({ behavior: "ignoreErrors" }); await page.context().close(); continue; }
    await page.evaluate(() => document.fonts.ready);
    // `crop`: just that sheet, when it is open (a base without it is shot whole).
    const target = crop && await page.locator(crop).isVisible() ? page.locator(crop) : page;
    writeFileSync(path.join(out, `${name}.png`), await settle(page, name, () => target.screenshot()));
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await page.context().close();
    console.log(`shot ${name}`);
  }
} finally {
  for (const [, demo] of demos) await demo.close();
}
