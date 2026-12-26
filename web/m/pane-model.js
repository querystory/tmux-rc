import { AGENTS } from "./agents.js";
import { parseHash } from "./url-state.js";
import { bareSession } from "./machines.js";
// Pure pane predicates for the mobile UI: no DOM, no clock of their own (time is injected),
// so tests/test_mobile_pane_model.py can run them under node against fixture panes.

export const AGENT_TOOLS = new Set(Object.keys(AGENTS));
export const LOGOS = { ...Object.fromEntries(Object.entries(AGENTS).map(([name, a]) => [name, a.icon])), shell: "/bash.png" };
// A scratch page's ask to send a line (app.js askSend), checked before the app shows its sheet.
// The page is agent-written, so: one line of at most 500 characters with nothing hidden in it
// (no control or format character: no Enter, escape or bidi override), to a pane in the feed
// that runs an agent. A plain shell would run the text as a command. Null for anything else.
// `changed` is why to look first (movedOn), as the line may answer neither now. The app's own
// lines pass a higher `most`: a hold's task carries the user's whole reason.
export function sendIntent({ intent, pane, text, asked, birth } = {}, panes = [], most = 500) {
  const target = panes.find((p) => p.pane_id === pane);
  const ok = intent === "send" && typeof text === "string" && text.trim() && [...text].length <= most && !/[\p{Cc}\p{Cf}]/u.test(text);
  return ok && AGENT_TOOLS.has(target?.tool) ? { pane: target, text: text.trim(), asked, birth, changed: movedOn(target, { asked, birth }) } : null;
}
// How a pane moved on since a page was made for it, if the page says what it saw: its process
// (`birth`) and the question it showed (`asked`, "" for none). "" while it is as the page saw it.
export const movedOn = (pane, { asked, birth } = {}) => !pane ? "It is gone." : birth && birth !== pane.birth ? "Another session is in this pane now."
  : typeof asked !== "string" || asked === (pane.question?.prompt ?? "") ? "" : rawNeedsYou(pane) ? "Its question has changed since this page was made." : "It has stopped asking since this page was made.";
// Has a page's pane moved on (the Catch up page, app.js tellMoved)? One not yet read since the
// daemon started, or whose read failed, has no question to compare, so only its process counts;
// one missing has, once `listed` (its machine has listed its panes). The watcher's id for what
// it waited on (`ask`) tells a new question in the same words apart, and is gone once it stops
// waiting, an offer with no question too.
// A page's Snooze (Catch up): the pane, while it still asks what the page showed, or null, so a
// tap never silences a question the person has not seen.
export const snoozeIntent = ({ snooze, asked, birth, ask } = {}, panes = []) => {
  const pane = panes.find((p) => p.pane_id === snooze);
  return pane && rawNeedsYou(pane) && typeof asked === "string" && !!ask && ask === pane.ask_id
    && !movedOn(pane, { asked, birth }) ? pane : null;
};
export const pageMoved = ({ asked, birth, ask }, pane, listed) => !pane ? listed
  : panePending(pane) || pane.activity === "unknown" ? !!movedOn(pane, { birth })
  : !!movedOn(pane, { asked, birth }) || !!ask && ask !== pane.ask_id;

// A path under a home directory, as ~/…
export const home = (d) => d.replace(/^\/home\/[^/]+/, "~");
// Markup-escaped text, for every module that builds HTML from strings.
export const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
// An idle pane older than this is parked, so it drops out of "Recent".
export const PARKED_IDLE_SECS = 600;
const ACTIVITIES = ["running", "waiting", "idle", "compacting", "quota_blocked", "unknown"];
const actOf = (pane) => ACTIVITIES.includes(pane.activity) ? pane.activity : "unknown";
export const rawNeedsYou = (pane) => pane.activity === "waiting" && pane.waiting_on !== "external";
export const isSnoozed = (pane, nowMs = Date.now()) => {
  if (!rawNeedsYou(pane) || !pane?.snooze) return false;
  const until = pane.snooze.until;
  return until == null || Number(until) * 1000 > nowMs;
};
export const needsYou = (pane, nowMs = Date.now()) => rawNeedsYou(pane) && !isSnoozed(pane, nowMs);
export function snoozeRemaining(pane, nowMs = Date.now()) {
  if (!isSnoozed(pane, nowMs)) return "";
  const until = pane.snooze.until;
  if (until == null) return "";
  const s = Math.max(0, Number(until) - nowMs / 1000);
  if (s < 60) return "<1m";
  if (s < 3600) return `${Math.ceil(s / 60)}m`;
  if (s < 86400) {
    const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
    return m >= 15 && m < 60 ? `${h}h ${m}m` : `${m === 60 ? h + 1 : h}h`;
  }
  return `${Math.ceil(s / 86400)}d`;
}
export function snoozeLabel(pane, nowMs = Date.now()) {
  if (!isSnoozed(pane, nowMs)) return "";
  const rem = snoozeRemaining(pane, nowMs);
  return rem ? `Snoozed · ${rem}` : "Snoozed";
}
export function snoozeUntilText(until, nowMs = Date.now()) {
  if (until == null) return "Snoozed until new ask";
  const d = new Date(Number(until) * 1000), now = new Date(nowMs);
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
  if (sameDay) return `Snoozed until ${time}`;
  const tmrw = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  if (d.getFullYear() === tmrw.getFullYear() && d.getMonth() === tmrw.getMonth() && d.getDate() === tmrw.getDate()) {
    return `Snoozed until tomorrow ${time}`;
  }
  return `Snoozed until ${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
}
// Its own turn is over but the subagents it started are still at work: busy, as a pane
// waiting on them is (a coordinator idle at its prompt with background agents running).
const delegating = (pane) => actOf(pane) === "idle" && subagentCount(pane) > 0;
// What the pane is shown doing: such a pane reads as the external wait it is.
const shownAct = (pane) => delegating(pane) ? "waiting" : actOf(pane);
// A blocked pane says why its tool turns messages away; a quota resumes by itself at its reset time.
const BLOCKED = { signed_out: "Signed out", no_credit: "Out of credit" };
export const activityLabel = (pane, nowMs = Date.now()) => pane.ending || (isSnoozed(pane, nowMs) ? snoozeLabel(pane, nowMs) : needsYou(pane, nowMs) ? "Needs you" : actOf(pane) === "quota_blocked" ? [BLOCKED[pane.block] || "Quota blocked", !BLOCKED[pane.block] && pane.resets && `resets ${pane.resets}`].filter(Boolean).join(" · ") : ({ running: "Running", waiting: "Working", idle: "Idle", compacting: "Compacting", unknown: "Unknown" }[shownAct(pane)]));
// A pane whose window this page is closing (app.js sets pane.ending while the request runs):
// greyed under a spinner, and inert, so no answer or action on it can be sent meanwhile.
export const markEnding = (node, pane) => { node.inert = !!pane?.ending; node.classList.toggle("ending", !!pane?.ending); };
// "waiting" on something external (a tool, a subagent) is shown as running: the pane is
// busy, it just isn't our turn. A snoozed pane is quiet, not running.
export const activityClass = (pane, nowMs = Date.now()) => isSnoozed(pane, nowMs) ? "snoozed" : shownAct(pane) === "waiting" && !rawNeedsYou(pane) ? "running" : actOf(pane);
export const isRunning = (pane, nowMs = Date.now()) => ["running", "compacting"].includes(activityClass(pane, nowMs));
// A tool whose working motion is its own animated image rather than a CSS transform. It is
// swapped in as the src because SMIL in a CSS content:url() image does not reliably animate;
// reduced motion is CSS's job (style.css shows the still logo over it, live as the setting flips).
const WORKING_LOGOS = { omp: "/omp-working.svg", claude: "/claude-working.svg" };
const has = (map, key) => Object.prototype.hasOwnProperty.call(map, key);
// omp and OpenCode drive any vendor's model, so their own logo can't say whose is running.
// The families match how the parsers emit pane.model ("GPT-6.1-Sol", "Claude Opus 5.5",
// "Opus 4.8"); anything else gets no badge rather than a guess.
const PROVIDERS = [[/\b(claude|opus|sonnet|haiku|fable)\b/i, "Anthropic", "/claude.png"], [/\b(gpt|o\d|codex)/i, "OpenAI", "/openai.svg"], [/\bgemini\b/i, "Google", "/gemini.svg"]];
export const modelProvider = (pane) => (AGENTS[pane.tool]?.multiVendor && PROVIDERS.find(([re]) => re.test(pane.model || ""))?.slice(1)) || null;
// Set a pane's logo and animate it while it works; CSS keys the motion off .working and data-tool.
// The provider badge is the logo's sibling, so the working motion and crop never touch it.
export function markWorking(img, pane, logos) {
  const working = isRunning(pane);
  img.classList.toggle("working", working);
  img.dataset.tool = pane.tool || "";
  const src = working && has(WORKING_LOGOS, pane.tool) ? WORKING_LOGOS[pane.tool] : has(logos, pane.tool) ? logos[pane.tool] : "/tmux-logomark.svg";
  if (img.getAttribute("src") !== src) img.src = src;
  const provider = modelProvider(pane);
  let badge = img.parentElement.querySelector(".model-badge");
  if (!provider) return badge?.remove();
  if (!badge) img.after(badge = Object.assign(document.createElement("img"), { className: "model-badge" }));
  if (badge.getAttribute("src") !== provider[1]) Object.assign(badge, { src: provider[1], alt: provider[0] });
}
// The time a row's age label counts from.
export const shownAt = (p) => Number(p.stale?.since) || Number(p.state_since) || lastActivity(p);
// List order matches the ages shown: "now" rows first, then the youngest age.
export const newestFirst = (a, b) => isRunning(b) - isRunning(a) || shownAt(b) - shownAt(a);
// The list's Pinned group, in the order pinned (the daemon's `pinned`, when each was:
// session_pins.py).
export const pinnedOf = (panes) => panes.filter((p) => p.pinned).sort((a, b) => a.pinned - b.pinned);
// How long the pane has been in its current state; a row shows "now" while it works.
// No timestamp at all reads as no age, not as time since the epoch.
export const since = (p, nowMs = Date.now()) => {
  const t = shownAt(p);
  if (!(t > 0)) return "";
  const s = Math.max(0, nowMs / 1000 - t);
  return s < 60 ? `${Math.floor(s)}s` : s < 3600 ? `${Math.floor(s / 60)}m` : s < 86400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86400)}d`;
};
// A Recent scratch row (GET /api/recent): a page still being made, or being updated, spins
// in place of its glyph, and its update's words are its tooltip.
export const scratchRow = (s, glyph) => `<a href="/scratch/${esc(s.href)}" title="${esc(s.updating ? `${s.title}: ${s.updating}` : s.title)}">${s.pending || s.updating ? '<span class="pane-icon pending"></span>' : glyph}<span>${esc(s.title)}</span><time>${since({ state_since: s.at })}</time></a>`;
// Keeps Recent scratch up with the version /api/state names (push.py recent_rev): `seen`
// reads it again each time the state names one not yet read whole, one read per version at
// a time, so a failed read goes again on the next state. Only the latest read paints: an
// older answer may predate an edit.
export function liveRecent(read, paint) {
  let latest = 0, done, asking;
  const load = (rev) => {
    const ask = ++latest; asking = rev;
    return read().then((r) => { if (ask === latest) { done = rev ?? done; paint(r); } }, () => {})
      .finally(() => { if (ask === latest) asking = undefined; });
  };
  return { load: () => load(), seen: (rev) => {
    if (rev === undefined || rev === asking) return null;
    if (rev !== done) return load(rev);
    if (asking !== undefined) { latest++; asking = undefined; } // back to what is shown: a read for another version is stale
    return null;
  } };
}
export const bytes = (n) => n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.round(n / 1e6)} MB`;
// A stale pane's age is how long nothing has used it, and beside it what keeping it costs.
export const age = (p, nowMs) => isRunning(p) ? "now" : [since(p, nowMs), p.stale && bytes(p.stale.rss)].filter(Boolean).join(" · ");
export function isRecent(pane, nowMs = Date.now(), within = PARKED_IDLE_SECS) {
  const since = pane.state_since == null ? NaN : Number(pane.state_since);
  const idle = Number.isFinite(since) ? Math.max(0, nowMs / 1000 - since) : pane.idle_seconds || 0;
  return pane.activity !== "idle" || idle < within;
}
// The list's sections, each its own pane set, so a filter shows exactly one section's panes:
// Needs you, then Working, Blocked, Stale (the daemon's call: stale.py, whatever its
// state_since says), and Just finished or Idle among the rest.
const working = (pane, nowMs) => !rawNeedsYou(pane) && isRunning(pane, nowMs), blocked = (pane) => !rawNeedsYou(pane) && pane.activity === "quota_blocked";
const rest = (pane, nowMs) => !rawNeedsYou(pane) && !isRunning(pane, nowMs) && !blocked(pane), quiet = (pane, nowMs) => rest(pane, nowMs) && !pane.stale;
const finished = (pane, nowMs) => quiet(pane, nowMs) && pane.activity === "idle" && isRecent(pane, nowMs); // not one still unread, whose activity is unknown
export const FILTERS = { attention: needsYou, working, blocked, snoozed: isSnoozed, finished, stale: (pane, nowMs) => rest(pane, nowMs) && !!pane.stale, idle: (pane, nowMs) => quiet(pane, nowMs) && !finished(pane, nowMs) };
// `filters` is a list of FILTERS' names: a pane shows if it matches any; none (or only
// unknown names) shows every pane.
export function matchesFilter(pane, filters, nowMs = Date.now()) {
  const known = filters.filter((f) => Object.prototype.hasOwnProperty.call(FILTERS, f));
  return !known.length || known.some((f) => FILTERS[f](pane, nowMs));
}
// The tmux session the app's own agents run in (live.INTERNAL), on any machine ("lab:" its
// prefix): left out of the list unless picked, or asking you something, so the list stays
// yours. A link to one still opens it.
export const INTERNAL = "openbus-internal";
export const internal = (pane) => String(pane.session).split(":").pop() === INTERNAL;
export const listed = (pane, session) => !internal(pane) || session === pane.session || needsYou(pane);
// Catch up's button through one run (docs/design/help.md). `run` is the tap's: { t, at } (ms, the
// tap), then its { pane } and `at` when that run was asked for, { ready } once its page landed
// (push.py's news names it), or { error }. Its `birth` is its process's: the card of the one it
// replaced reads as not listed yet. Stopped is its session closing (past the launch grace
// from `t`: a new pane takes a tick to show), or going quiet since `at` with no page: after
// CATCH_UP_GRACE, as a landed page is seen on scratch's next scan, up to ten seconds later.
export const CATCH_UP_PAGE = "/scratch/help/", CATCH_UP_GRACE = 20;
export function catchUp(run, panes, nowMs = Date.now()) {
  const stopped = (why) => ({ state: "stopped", label: "Catch up stopped", why });
  if (!run) return { state: "idle", label: "Catch up" };
  if (run.ready) return { state: "ready", label: "Catch up ready" };
  if (run.error) return stopped(run.error);
  const pane = run.pane && panes.find((p) => p.pane_id === run.pane && (!run.birth || p.birth === run.birth)); // not the process it replaced
  if (run.pane && !pane && nowMs - run.t > LAUNCH_GRACE_MS) return stopped("Its session closed before its page was ready.");
  if (pane && rawNeedsYou(pane)) return { state: "asks", label: "Catch up needs you", why: "Its session is asking you something." };
  const quiet = Number(pane?.state_since) || 0;
  if (pane && !isRunning(pane, nowMs) && quiet * 1000 > run.at && nowMs / 1000 - quiet > CATCH_UP_GRACE) return stopped("Its session stopped without a page. Open it to see why.");
  return { state: "working", label: "Catching up…" };
}
// Is the URL still on pane `id`? Nothing may pull the user out of a pane on the strength of
// the app's own `active` alone: the involuntary exits (a state poll that no longer lists the
// pane, its live stream or /select taking a 404) fire asynchronously, by which time the user
// may have tapped to another pane. Each would then replace the URL of the pane they just
// chose and dump them on the list. The URL changes the instant they tap, so it, not the
// pane the caller captured, is the authority on where they want to be.
export const stillOnPane = (hash, id) => !!id && parseHash(hash).pane === id;

// How long a pane the app just created is allowed to be absent from /api/state before it
// counts as gone. POST /api/windows returns the id the moment tmux has the window, which
// is necessarily BEFORE the watcher has published it — so the app navigates to a pane
// that, for a beat, no state response mentions. Without an exemption the missing-pane
// eviction above fires on that beat and throws the user straight back to the list: the
// jump to the new window never happens. A deadline rather than "until it appears"
// because the other reason a launched pane never shows up is that it died on its own
// (bad auth, an instant crash — a command that RESOLVES and then exits, which the
// daemon's pre-flight check deliberately does not try to predict). That has to end at
// "no longer available", not on a screen that loads forever. Generous next to the
// watcher's sub-second wake, because the cost of being wrong is asymmetric: a beat too
// long is a spinner, a beat too short is being bounced out of the window you just asked
// for. Hence a number this large: /api/windows wakes the watcher, but the wake is not an
// interrupt — it only lets the loop start ANOTHER tick, so a tick already in flight runs
// to completion first, and with classification on that is bounded by the per-request LLM
// timeout (TMUXRC_LLM_TIMEOUT_MS, 20s by default) rather than by anything quick. Waiting
// past that costs nothing on the happy path, where the pane is published in milliseconds
// and simply found; the deadline only decides how long the pathological case — a command
// that resolves and then dies on its own — spends loading before it says so.
//
// Reviewed and kept at a fixed number, deliberately: a tick classifies panes SERIALLY,
// so two panes that each burn the whole 20s timeout in one tick outlast even this. That
// is an LLM outage, not a busy host — a pane is only re-classified when its screen
// changed, and a 20s timeout means the call hung. Every alternative costs more than the
// case is worth. A deck version can't replace the clock: a window that opens and dies
// before any tick sees it never enters a deck at all, so no published inventory ever
// disagrees with us and a version-gated grace would hold forever — which leaves a
// two-clock state machine that is worse than this one number. The only fix that removes
// the guess is server-side: publish the pane INVENTORY on its own cadence, independent of
// classification, so a hung parse can't hold identity hostage. That is a watcher change
// (a second publisher racing _publish_states from another thread), not a client one, and
// it belongs in its own PR — not bolted onto a launcher fix.
//
// The clock stays at 30s so a launched command that exits on its own reaches "no
// longer available" quickly, instead of a loading screen that sits for minutes. A
// watcher that has stopped is the other case, and the stale hold covers it: while
// the latest /api/state is stale, awaitingLaunch keeps the launch past this clock.
// Stale also covers a tick whose pane collection failed, so a pane that keeps failing
// can hold a dead launch on the loading screen until that collection recovers.
export const LAUNCH_GRACE_MS = 30000;
export const awaitingLaunch = (launched, id, nowMs = Date.now(), stale = false) =>
  !!id && launched?.id === id && (stale || nowMs - launched.at < LAUNCH_GRACE_MS);

export const paneDeliverable = (panes, id, launched, nowMs = Date.now(), stale = false) =>
  panes.some((pane) => pane.pane_id === id) || awaitingLaunch(launched, id, nowMs, stale);

// Version token in this module's own URL (/v/<version>/m/...), so a page loaded
// during a deploy can tell that its bundle is stale. Null when the URL has none
// (a dev server, or a module URL that does not parse).
export const loadedAssetVersion = (url) => {
  try { return /\/v\/([^/]+)\//.exec(new URL(url, "https://tmux-rc.invalid").pathname)?.[1] || null; }
  catch { return null; }
};

// shownAt's fallback without state_since: the parser's timestamp when it has one, else the moment
// the pane's state last changed, never later than when an idle pane went idle.
export function lastActivity(pane) {
  if (Number.isFinite(pane.last_activity_at)) return pane.last_activity_at;
  const changed = (Number(pane.updated_at) || 0) - (Number(pane.idle_seconds) || 0);
  const since = Number(pane.state_since);
  return pane.activity === "idle" && since > 0 ? Math.min(changed, since) : changed;
}

// Card heading: title, label, window name, then pane ID. Like the desktop, prefer
// the agent's title; mobile also accepts window_name when no label is available.
// `title` is the agent's OWN name for what it is doing — the terminal title it sets, else
// the session title parsed off the screen — so it is the only rung that describes the WORK.
// `label` is a tmux fallback for panes that never named themselves; it identifies a window
// ("misc-5:1") and nothing about what is in it, which is useless as a heading when a
// session holds five unrelated projects. The phone used to render `label` alone and threw
// the agent's name away.
// With one tmux session its name tells no row apart, so its tmux label ("misc-0:4") reads
// as the window it is ("Window 4"), the same words search uses.
export function paneName(pane) {
  const label = pane.label && !sessionOf(pane) && pane.label === `${pane.session}:${pane.window_index}` ? `Window ${pane.window_index}` : pane.label;
  return pane.title || label || pane.window_name || pane.pane_id;
}
// "Window 3", only for a pane another one reads the same as: all that tells the two apart
// (the daemon's live._pane_name, by the same rule).
export const twinWindow = (pane, panes) => panes.some((p) => p.pane_id !== pane.pane_id && p.tool === pane.tool
  && p.session === pane.session && paneName(p) === paneName(pane)) ? `Window ${pane.window_index}` : "";
// The tab's title (docs/design/tab-icons.md): the Needs-you count, the most specific subject,
// then the host, the order a narrow tab keeps them in as it cuts from the right. Dialogs
// (Settings, Chat) sit over a view and leave its title alone, but for the scratch viewer
// (`viewing`): its page is the subject, by its title and its meta.json icon.
const PAGE_TITLES = { heat: "Running by hour", usage: "Plan usage", restore: "Restore", stale: "Stale sessions", compare: "Side by side", scratch: "Scratch", graph: "Graph", prs: "Pull requests", panes: "Activity by pane" };
export function tabTitle({ pane, page, dashboard, filter, viewing }, panes, count, host) {
  const open = pane && panes.find((p) => p.pane_id === pane);
  const subject = viewing?.title || (pane ? (open ? paneName(open) : "Loading pane") : PAGE_TITLES[page] || (dashboard ? "Dashboard" : String(filter) === "attention" ? "Needs you" : "Sessions"));
  return [count ? `(${count}) ${subject}` : subject, host].filter(Boolean).join(" · ");
}
// The tab's icon, as "glyph:state" (docs/design/tab-icons.md): the surface's Lucide glyph (the
// app's own mark for the sessions home), and the state of the tab's own subject. A pane shows
// its own, "done" while it finished with the tab hidden (`away`); the home a dot while anything
// needs you; a view of the fleet none, the title's count covers it.
const PAGE_GLYPHS = { heat: "activity", usage: "gauge", restore: "history", scratch: "files", graph: "network", prs: "pullRequest", panes: "activity" };
export function tabIconKey({ pane, page, dashboard, viewing }, panes, asks, away) {
  const open = pane && panes.find((p) => p.pane_id === pane);
  if (viewing) return `${viewing.glyph}:`;
  if (pane) return `terminal:${!open ? "" : asks(open) ? "needs" : isRunning(open) ? "working" : away ? "done" : ""}`;
  return page || dashboard ? `${PAGE_GLYPHS[page] || "dashboard"}:` : `home:${panes.some(asks) ? "needs" : ""}`;
}
// The session a pane is in, where that tells it apart: "" when every pane shares one, so a
// single-session user never sees tmux plumbing. Every surface that names a session asks
// here; app.js notes the panes on each poll (noteSessions).
let solo = null;
export const noteSessions = (panes) => { const s = new Set(panes.map((p) => p.session)); solo = s.size === 1 ? [...s][0] : null; };
export const oneSession = () => solo !== null;
// A peer's pane names its session without the machine: its machine chip says that (machines.js).
export const sessionOf = (pane) => pane?.session === solo ? "" : bareSession(pane);
// What a question decides, then the list rows it names ("do 1 now?", "A or B?"), one per
// line, so it reads alone.
// `said`: answer labels on buttons beside it, whose rows (numbered or not) it leaves to them.
const bare = (row) => String(row).trim().replace(/^\(?\w{1,2}[.)]\s+/, "");
// The answer to lead with: the agent's pick, else the one it marks "(Recommended)", else the first.
export const recommended = (label) => /\(recommended\)$/i.test(label.trim());
export const leadAnswer = (options) => options.find((o) => o.pick) ?? options.find((o) => recommended(o.option)) ?? options[0];
// An ask's kind as its card names it, and the reply Your call sends (docs/design/ask-kinds.md).
export const ASK_KINDS = { merge: "Merge", hands: "Your hands", outside: "Outside", undo: "Can't undo", fact: "Fact", taste: "Taste", other: "Could decide" };
// The agent's pick among a card's answers: black, and said so to a screen reader.
export const markPick = (el, on) => { el.classList.toggle("default", on); if (on) el.setAttribute("aria-description", "Recommended"); else el.removeAttribute("aria-description"); };
export const YOUR_CALL = "Your call: do what you'd recommend, and list it under Decided without asking (in the PR description, if there is one).";
export const questionItems = (question, said = []) => Array.isArray(question?.items)
  ? [question.subject, ...question.items.filter((row) => !said.some((label) => bare(label) === bare(row)))].filter(Boolean).join("\n") : "";
// The line a list shows under the name: the question it is stuck on, else what it is doing,
// else the headline (a daemon restart regenerates session_summary lazily).
// A held widget's question reads as its plain restatement (`ask`, classify._restate): a bare
// "Do you want to proceed?" says nothing on a card.
export const paneActivity = (pane) => pane.question?.ask || pane.question?.prompt || pane.status_line || pane.session_summary || pane.headline || "";
// The pane overview's headline and its stats line (model / context / cost / elapsed); the
// sidebar's hover card shows the same two, so they are defined once.
export const paneHeadline = (pane) => pane?.headline || pane?.status_line || pane?.session_summary || "";
// A card the daemon has not read since it started is a placeholder (no parsed_at): its
// silence means "not yet", not "nothing", so a blank line spins "Summarizing…" instead.
export const panePending = (pane) => !!pane && !pane.parsed_at;
export const markLine = (node, line, pane, empty = "No recent activity") => {
  const pending = !line && panePending(pane), value = line || (pending ? "Summarizing…" : empty);
  node.classList.toggle("pending", pending);
  node.dataset.kind = pane && needsYou(pane) && ASK_KINDS[pane.question?.kind] || ""; // drawn before an ask's line (style.css)
  if (node.textContent !== value) node.textContent = value;
};
// A list field (tasks, subagents) as its object entries: what the model emits can be junk.
export const records = (items) => Array.isArray(items) ? items.filter((item) => item && typeof item === "object" && !Array.isArray(item)) : [];
export const itemDone = (item) => !!item.done || item.state === "done";
// The sub-agents at work (busy as the backend counts it, models.py), listed under a sidebar
// row. `agents` is the backend's count, which can exceed the roster (omp's own counter).
export const liveSubagents = (pane) => records(pane?.subagents).filter((a) => ["running", "compacting"].includes(a.state));
export const subagentCount = (pane) => Math.max(Number(pane?.agents) || 0, liveSubagents(pane).length);
export const paneMeta = (pane) => [pane?.model, pane?.context_pct != null ? `${pane.context_pct}% context` : "", pane?.cost, pane?.working?.elapsed ?? pane?.elapsed].filter(Boolean).join(" / ");

// Search the accumulated associations, not just this frame's headline. A PR may
// have scrolled away hours ago while its agent still owns the useful context.
export function matchesSearch(pane, query) {
  const refs = (Array.isArray(pane.prs) ? pane.prs : []).flatMap((pr) => {
    if (!pr || typeof pr.repo !== "string" || !Number.isSafeInteger(pr.number) || pr.number <= 0) return [];
    const names = [pr.repo, pr.repo.split("/").pop()];
    return [`PR #${pr.number}`, `PR ${pr.number}`, `https://github.com/${pr.repo}/pull/${pr.number}`,
      ...names.flatMap((repo) => [`${repo}#${pr.number}`, `${repo} #${pr.number}`,
        `${repo} ${pr.number}`, `${repo} PR ${pr.number}`, `${repo} PR #${pr.number}`])];
  });
  const text = [pane.session, pane.title, pane.label, pane.window_name, pane.pane_id, pane.tool, pane.model,
    pane.question?.prompt, pane.question?.ask, pane.question?.context, questionItems(pane.question), pane.headline, pane.status_line, pane.session_summary, activityLabel(pane),
    pane.window_index !== "" && pane.window_index != null ? `Window ${pane.window_index}` : "", ...refs]
    .filter(Boolean).join(" ").toLowerCase().replace(/\s+/g, " "); // context keeps its rows and runs of spaces
  return text.includes(String(query).trim().toLowerCase().replace(/\s+/g, " "));
}
