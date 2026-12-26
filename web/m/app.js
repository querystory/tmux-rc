import { AGENTS } from "/m/agents.js";
import { headerPicker, dismissable } from "/m/header-picker.js";
import { renderAtlas, renderFleet, refreshAtlasHistory, renderHeatView, detailCard, pageHead } from '/m/atlas.js';
import { renderPanesView } from '/m/field.js';
import { renderCaptureLines, linkifyText, besideHeld, keptRows, plainRow } from "/terminal.js";
import { setupLiveMode } from "/m/live.js";
import { Composer, bindAttach, draftForm, randomHex, enterSubmits, sendBlock, block, quoteOf, tooBig, tooManyFiles, uploads } from "/m/composer.js";
import { answerBody, pickCursorRow, chordTap, STALE, UNTAKEN } from "/cursor-pick.js";
import { setupPush, tappedPush } from "/push.js";
import { linkGroups, askLink, askPrs } from "/pr-links.js";
import { rawNeedsYou, isSnoozed, needsYou, snoozeUntilText, activityLabel, activityClass, markWorking, FILTERS, matchesFilter, matchesSearch, listed, internal, INTERNAL, newestFirst, pinnedOf, stillOnPane, paneName, twinWindow, AGENT_TOOLS, LOGOS, paneActivity, paneHeadline, panePending, markLine, paneMeta, questionItems, ASK_KINDS, YOUR_CALL, markPick, records, itemDone, awaitingLaunch, paneDeliverable, LAUNCH_GRACE_MS, age, since, esc, scratchRow, liveRecent, markEnding, noteSessions, oneSession, sessionOf, tabTitle, tabIconKey, isRunning, sendIntent, pageMoved, catchUp, CATCH_UP_PAGE, snoozeIntent, loadedAssetVersion, recommended } from "/m/pane-model.js";
import { tabIcon } from "/tab-icon.js";
import { digestHtml } from "/m/digest.js";
import { parseHash, formatHash, dropOneShots, historyMode, PAGES, scratchUrl } from "/m/url-state.js";
import { overscroll, overscrollState, RESIST_PX, IDLE_MS } from "/m/overscroll.js";
import { dragToDismiss } from "/m/drag-dismiss.js";
import { tmuxKey, inputQueue } from "/m/keys.js";
import { setupSidebar, SHOW, SORTS } from "/m/sidebar.js";
import { renderUsage, renderStrip, quotaNext, byUrgency, shownUsage, moreUsage, staleUsage, bareChip, readingClock, logo as providerLogo } from "/m/usage.js";
import { renderUsageView, usageDays } from "/m/usage-view.js";
import { setupAccounts, bareNames } from "/m/accounts.js";
import { setupHandoff } from "/m/handoff.js";
import { setupRestore } from "/m/restore.js";
import { setupStale } from "/m/stale.js";
import { setupSideBySide } from "/m/side-by-side.js";
import { setupReport } from "/m/report.js";
import { setupPrs } from "/m/prs.js";
import { setupPrEntries, plain, needsLines } from "/m/pr-entry.js";
import { setupMoves, mover, failure, AGENT, MAYBE_MOVED } from "/m/move.js";
import { renderGraphView, renderGraphCard, idleWithin, IDLE_PICKS } from "/m/graph.js";
import { noteMachines, hasPeers, hubName, machineNames, machineChip, peerOf, onMachines, accountOnMachines, dirsOnMachines } from "/m/machines.js";

const refreshViewPicker = headerPicker(document.getElementById("review-layout"));

// Ordinary API calls: long enough for a slow tmux host, short enough that a dead link
// surfaces as an error before the user retries by hand.
const REQUEST_TIMEOUT_MS = 8000;
// Long polls (/api/state, /live) must outlast the server's 25s hold, or every idle poll
// would abort just before the server answers.
const LONG_POLL_TIMEOUT_MS = 35000;
// No client timeout (setTimeout's largest delay), for a request whose server run an abort
// would not stop: the answer must be its own outcome, never a failure while it runs on.
const NO_TIMEOUT = 2 ** 31 - 1;
// How long a delivered answer holds its card (spinner, options disabled) when the pane's
// question never changes — an ignored key — before we trust the pane's own state again.
// Past it the hold lasts until the card has been read off another screen (its `frame`
// moves), up to ANSWER_GIVE_UP_MS: a watcher tick over many panes can
// outlast 15s, and letting go before that read put the answered menu back on the card.
const ANSWER_PENDING_MS = 15000;
const ANSWER_GIVE_UP_MS = 60000;
// Being this close to the bottom of the terminal counts as following it, so a frame
// keeps the view pinned to the tail; further up, the user is reading and we leave it.
const FOLLOW_SLACK_PX = 48;
const VERSION_POLL_MS = 5000;

// Inline Lucide paths, matching the existing UI; no external assets behind IAP.
const LUCIDE = {
  terminal: '<path d="m4 17 6-5-6-5M12 19h8"/>',
  layers: '<path d="m12 3 10 6-10 6L2 9l10-6ZM2 15l10 6 10-6M2 12l10 6 10-6"/>',
  alert: '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4M12 17h.01"/>',
  chevron: '<path d="m9 18 6-6-6-6"/>',
  pullRequest: '<circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><path d="M6 9v12"/>',
  upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m17 8-5-5-5 5"/><path d="M12 3v12"/>',
  external: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
  chevronUp: '<path d="m18 15-6-6-6 6"/>',
  chevronDown: '<path d="m6 9 6 6 6-6"/>',
  target: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/>',
  info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/>',
  pencil: '<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497zM15 5l4 4"/>',
  back: '<path d="m12 19-7-7 7-7M5 12h14"/>',
  up: '<path d="m5 12 7-7 7 7M12 19V5"/>',
  down: '<path d="m5 12 7 7 7-7M12 5v14"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  minus: '<path d="M5 12h14"/>',
  search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
  check: '<path d="m20 6-11 11-5-5"/>',
  circleCheck: '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
  circleHelp: '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><path d="M12 17h.01"/>',
  circleAlert: '<circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
  columns: '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M12 3v18"/>',
  gitMerge: '<circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M6 21V9a9 9 0 0 0 9 9"/>',
  circle: '<circle cx="12" cy="12" r="9"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>',
  history: '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l4 2"/>',
  x: '<path d="m18 6-12 12M6 6l12 12"/>',
  ellipsis: '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>',
  menu: '<path d="M4 5h16M4 12h16M4 19h16"/>',
  play: '<polygon points="6 3 20 12 6 21 6 3"/>',
  pause: '<rect x="14" y="4" width="4" height="16" rx="1"/><rect x="6" y="4" width="4" height="16" rx="1"/>',
  power: '<path d="M12 2v10M18.4 6.6a9 9 0 1 1-12.77.04"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/>',
  trash: '<path d="M10 11v6M14 11v6M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
  bell: '<path d="M10.3 21h3.4M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9"/>',
  mic: '<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" x2="12" y1="19" y2="22"/>',
  message: '<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z"/>',
  copy: '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
  clipboard: '<rect width="8" height="4" x="8" y="2" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/>',
  paperclip: '<path d="m21.44 11.05-9.19 9.19a6 6 0 0 1-8.49-8.49l8.57-8.57A4 4 0 1 1 18 8.84l-8.59 8.57a2 2 0 0 1-2.83-2.83l8.49-8.48"/>',
  keyboard: '<rect width="20" height="12" x="2" y="6" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M6 14h.01M18 14h.01M9 14h6"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
  book: '<path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/>',
  pointer: '<path d="M4.037 4.688a.495.495 0 0 1 .651-.651l16 6.5a.5.5 0 0 1-.063.947l-6.124 1.58a2 2 0 0 0-1.438 1.435l-1.579 6.126a.5.5 0 0 1-.947.063z"/>',
  cursor: '<path d="M17 22h-1a4 4 0 0 1-4-4V6a4 4 0 0 1 4-4h1M7 22h1a4 4 0 0 0 4-4v-1M7 2h1a4 4 0 0 1 4 4v1"/>',
  chevronDown: '<path d="m6 9 6 6 6-6"/>',
  panel: '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M9 3v18"/>',
  panelRightClose: '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M15 3v18M8 9l3 3-3 3"/>',
  panelRightOpen: '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M15 3v18M10 15l-3-3 3-3"/>',
  dashboard: '<rect width="7" height="9" x="3" y="3" rx="1"/><rect width="7" height="5" x="14" y="3" rx="1"/><rect width="7" height="9" x="14" y="12" rx="1"/><rect width="7" height="5" x="3" y="16" rx="1"/>',
  rows: '<rect width="7" height="7" x="3" y="3" rx="1"/><rect width="7" height="7" x="3" y="14" rx="1"/><path d="M14 4h7M14 9h7M14 15h7M14 20h7"/>',
  unfold: '<path d="m7 15 5 5 5-5M7 9l5-5 5 5"/>',
  fold: '<path d="m7 20 5-5 5 5M7 4l5 5 5-5"/>',
  pie: '<path d="M21 12c.55 0 1-.45.95-1a10 10 0 0 0-8.95-8.95c-.55-.05-1 .4-1 .95v8a1 1 0 0 0 1 1z"/><path d="M21.21 15.89A10 10 0 1 1 8 2.83"/>',
  gauge: '<path d="m12 14 4-4M3.34 19a10 10 0 1 1 17.32 0"/>',
  images: '<path d="M18 22H4a2 2 0 0 1-2-2V6"/><path d="m22 13-1.296-1.296a2.41 2.41 0 0 0-3.408 0L11 18"/><circle cx="12" cy="8" r="2"/><rect width="16" height="16" x="6" y="2" rx="2"/>',
  arrowUpDown: '<path d="m21 16-4 4-4-4M17 20V4M3 8l4-4 4 4M7 4v16"/>',
  users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
  filter: '<path d="M22 3H2l8 9.46V19l4 2v-8.54L22 3z"/>',
  eye: '<path d="M2.06 12.35a1 1 0 0 1 0-.7 10.75 10.75 0 0 1 19.88 0 1 1 0 0 1 0 .7 10.75 10.75 0 0 1-19.88 0"/><circle cx="12" cy="12" r="3"/>',
  eyeOff: '<path d="M10.73 5.08a10.74 10.74 0 0 1 11.2 6.57 1 1 0 0 1 0 .7 10.75 10.75 0 0 1-1.44 2.49M14.08 14.16a3 3 0 0 1-4.24-4.24M17.48 17.5a10.75 10.75 0 0 1-15.42-5.15 1 1 0 0 1 0-.7 10.75 10.75 0 0 1 4.45-5.14M2 2l20 20"/>',
  settings: '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
  server: '<rect width="20" height="8" x="2" y="2" rx="2" ry="2"/><rect width="20" height="8" x="2" y="14" rx="2" ry="2"/><path d="M6 6h.01M6 18h.01"/>',
  serverOff: '<rect width="20" height="8" x="2" y="2" rx="2" ry="2"/><rect width="20" height="8" x="2" y="14" rx="2" ry="2"/><path d="M6 6h.01M6 18h.01m-4-16 20 20"/>',
  locate: '<path d="M2 12h3M19 12h3M12 2v3M12 19v3"/><circle cx="12" cy="12" r="7"/><circle cx="12" cy="12" r="3"/>',
  fullscreen: '<path d="M3 7V5a2 2 0 0 1 2-2h2M17 3h2a2 2 0 0 1 2 2v2M21 17v2a2 2 0 0 1-2 2h-2M7 21H5a2 2 0 0 1-2-2v-2"/><rect width="10" height="8" x="7" y="8" rx="1"/>',
  minimize: '<path d="M8 3v3a2 2 0 0 1-2 2H3M21 8h-3a2 2 0 0 1-2-2V3M3 16h3a2 2 0 0 1 2 2v3M16 21v-3a2 2 0 0 1 2-2h3"/>',
  network: '<rect x="16" y="16" width="6" height="6" rx="1"/><rect x="2" y="16" width="6" height="6" rx="1"/><rect x="9" y="2" width="6" height="6" rx="1"/><path d="M5 16v-3a1 1 0 0 1 1-1h12a1 1 0 0 1 1 1v3M12 12V8"/>',
  fileText: '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4M10 9H8M16 13H8M16 17H8"/>',
  pin: '<path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>',
  download: '<path d="M12 15V3M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/>',
  activity: '<path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2"/>',
  files: '<path d="M20 7h-3a2 2 0 0 1-2-2V2"/><path d="M9 18a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h7l4 4v10a2 2 0 0 1-2 2Z"/><path d="M3 7.6v12.8A1.6 1.6 0 0 0 4.6 22h9.8"/>',
  bot: '<path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M2 14h2M20 14h2M15 13v2M9 13v2"/>',
};
// The tab's icon follows the view (tabIconKey), drawn once per key on the brand tiles.
const tiles = {}, tabIcons = {};
let awayPane = null, tabKey = "home:", painted; // awayPane: worked while the tab was hidden, "done" until seen
let viewerIcon = null; // the viewer's page's meta.json icon (findMaker), for the tab
for (const t of ["scratch", "icon"]) fetch(`/${t}.svg`).then((r) => r.text()).then((svg) => { tiles[t] = svg; paintTabIcon(); });
function paintTabIcon(key = tabKey) {
  tabKey = key;
  const [glyph, state] = key.split(":"), tile = tiles[glyph === "home" ? "icon" : "scratch"];
  if (!tile || painted === key) return;
  painted = key;
  document.querySelector("link[rel=icon]").href = tabIcons[key] ??= tabIcon(tile, { glyph: LUCIDE[glyph], state });
}
const licon = (name, size = 20) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${LUCIDE[name]}</svg>`;
const $ = (id) => document.getElementById(id);
const text = (node, value = "") => { if (node.textContent !== String(value)) node.textContent = value; };
const html = (node, value) => { if (node._html !== value) { node.innerHTML = value; node._html = value; } };
const show = (id, visible) => { $(id).hidden = !visible; };
const icon = (id, name) => html($(id), licon(name));
const paneUrl = (id, path) => `/api/panes/${encodeURIComponent(id)}/${path}`;
// Another machine's panes and sessions arrive named "<machine>:<id>" (openbus/peers.py), and
// the hub sends a call that names one to its machine. A call that names neither, like the
// launchers, says which with ?machine=; "" is the hub's own.
const machineOf = (session) => { const [m, rest] = String(session || "").split(":"); return rest !== undefined && machines.some((x, i) => i && x.name === m) ? m : ""; };
const peerAt = (id) => machines.find((m, i) => i && m.name === machineOf(id)); // the peer a pane id is on
// A launch's grace waits out a stalled watcher: the hub's, or for a peer's pane, that peer's (awaitingLaunch).
const staleFor = (id) => stateStale || !!peerAt(id)?.stale;
const keyPrefix = () => panes.find((p) => p.pane_id === active)?.prefix ?? prefix; // the active pane's machine's
// Accounts (accounts.js) and Scratch are each machine's own: a peer's pane gets neither from the hub.
const onPeer = (p) => String(p?.pane_id || "").includes(":");
const onMachine = (url, machine) => machine ? `${url}?machine=${encodeURIComponent(machine)}` : url;
// A peer's pane uploads to that machine, under its own cap (its /api/version), not the hub's.
// Until its answer is in, none is presumed: the peer still refuses an oversized send with a 413.
// Seen offline, its answer is forgotten: it may come back restarted under another cap. An ask
// in flight holds its own token, so an answer from before the peer went offline is dropped.
const peerLimits = new Map();
const uploadLimit = (id) => { const peer = peerOf(id), cap = peer && peerLimits.get(peer.name); return !peer ? uploads.limit : typeof cap === "number" ? cap : Infinity; };
function askPeerLimits() {
  for (const { name, online } of machines.slice(1)) {
    if (!online) { peerLimits.delete(name); continue; }
    if (peerLimits.has(name)) continue;
    const ask = {}, current = () => peerLimits.get(name) === ask;
    peerLimits.set(name, ask);
    request(onMachine("/api/version", name)).then((data) => {
      if (current() && Number.isFinite(data.upload_max_bytes)) { peerLimits.set(name, data.upload_max_bytes); updateComposer(); }
    }, () => { if (current()) peerLimits.delete(name); }); // asked again on the next state
  }
}
const NO_TMUX = "tmux is not running on this host (it does not survive a reboot).";
// What an empty list says was filtered: "No Personal panes are working."
const STATE_VERB = { attention: "need you", working: "are working", blocked: "are blocked", snoozed: "are snoozed", finished: "just finished", stale: "are stale", idle: "are idle" };
// The desktop workspace shows context alongside the live terminal; phones retain tabs.
// The Layout menu's wireframes, in a 38×24 box: a terminal panel is dark, with a prompt and
// output lines; an overview panel is tinted, with a title bar and lines of text.
const strokes = (x, y, room, widths) => widths.filter((_, i) => 3 * i + 2 < room).map((w, i) => `M${x} ${y + 3 * i}h${w}`).join("");
const box = (x, y, w, h) => `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="1.5"/>`;
const term = (x, y, w, h) => `<g class="term">${box(x, y, w, h)}<path class="prompt" d="M${x + 2.5} ${y + 2.5}l2 1.5-2 1.5M${x + 5.5} ${y + 5.5}h2.5"/><path d="${strokes(x + 2.5, y + 9, h - 9, [Math.min(w - 5, 12), Math.min(w - 5, 7)])}"/></g>`;
const over = (x, y, w, h) => `<g class="over">${box(x, y, w, h)}${box(x, y, w, 3)}<path d="${strokes(x + 2.5, y + 6, h - 6, [w - 5, w - 9, w - 7])}"/></g>`;
const svgThumb = (body) => `<svg viewBox="0 0 38 24">${body}</svg>`;
const LAYOUT_THUMBS = { auto: "✦", side: svgThumb(term(0, 0, 23, 24) + over(25, 0, 13, 24)),
  stack: svgThumb(over(0, 0, 38, 9) + term(0, 11, 38, 13)), summary: svgThumb(over(0, 0, 38, 24)), terminal: svgThumb(term(0, 0, 38, 24)) };
const WIDE = matchMedia("(min-width: 1100px)");
// The wide Layout picker's choice, global across panes and reloads: a split, or the one tab
// the focus layout shows. "focus" is what the Overview choice was saved as before the tab was.
let reviewLayout = "auto";
try { const saved = localStorage.getItem("tmuxrc-review-layout"); if (["auto", "side", "stack", "summary", "terminal"].includes(saved)) reviewLayout = saved; else if (saved === "focus") reviewLayout = "summary"; } catch {}
// Folding the side-by-side overview to a strip is a view of that layout, not a layout of its
// own: the picker and Auto still resolve to "side", so nothing restarts the streams (the
// terminal is captured at tmux's size, not ours) and the overview stays current underneath.
let overviewFolded = false;
try { overviewFolded = localStorage.getItem("tmuxrc-overview-folded") === "on"; } catch {}
const focusChoice = () => ["summary", "terminal"].includes(reviewLayout);
// The tab a pane opens on when its URL names none: the chosen one, so it survives pane switches.
const defaultView = () => WIDE.matches && reviewLayout === "terminal" ? "terminal" : "summary";
// The detail's size, measured once a pass: render() asks for the layout a dozen times between
// its writes, and each measuring made the browser lay the whole page out again.
let detailRect = null;
const detailSize = () => { if (!detailRect) { detailRect = $("detail").getBoundingClientRect(); queueMicrotask(() => { detailRect = null; }); } return detailRect; };
function effectiveLayout() {
  if (!WIDE.matches || focusChoice()) return "focus";
  if (reviewLayout !== "auto") return reviewLayout;
  if (view === "terminal") return "focus"; // Honor an explicit terminal deep link.
  const { width, height } = detailSize();
  if (width >= 900 && height >= 480) return "side";
  if (width >= 480 && height >= 720) return "stack";
  return "focus";
}
const reviewing = () => effectiveLayout() !== "focus";
const terminalVisible = () => reviewing() || view === "terminal";
const overviewVisible = () => reviewing() || view === "summary";
const drafts = new Map();
let viewerTo = null, viewerSent = null; const viewerDrafts = new Map(), viewerShown = new Map(); // the scratch viewer's maker and composers: see findMaker
// page: a dashboard card's own view (url-state.js PAGES), which replaces the page; leaving
// it lands on its card (CARDS).
let dashboard = false, page = null;
const CARDS = { heat: "heat-card", usage: "usage-panel", graph: "graph-card", panes: "activity-card" };
const dashboardVisible = () => !active && (WIDE.matches || dashboard);
let panes = [], statePanes = [], paneIds = null, accountsAt = 0, active = null, view = "summary", filter = [], loaded = false, booted = false, tmuxRunning = true, nudged = null;
let stateStale = false;
let focusPushComposer = false, linked = null; // linked: a link's draft, offered once its pane's state is in (offerDraft)
// The sort is a per-browser preference, as the sidebar's grouping is: how you like to read the
// list, not what a link should show. A phone's Settings and the wide filter menu share it.
let sort = "updated";
try { if (localStorage.getItem("tmuxrc-sort") === "session") sort = "session"; } catch {}
// The tmux sessions a window of yours can open in: not the app's own (INTERNAL).
const yourSessions = (only = () => true) => [...new Set(panes.filter((p) => !internal(p) && only(p)).map((p) => p.session).filter(Boolean))];
// Whether panes that need you show outside the filters (renderList): per browser, on by default.
let pinNeeds = true, outside = new Set();
// The agent filter (the URL's agent=) and the dashboard's tmux session: one scope that the
// list, its filter menu and the dashboard's chips and charts (atlas.js) all read and set.
const scope = $("session-atlas")._scope = { tools: [], session: "", pick: (tools) => { scope.tools = tools; stayPut(); }, pickSession: (session) => { scope.session = session; stayPut(); } };
const ofAgent = (p) => !scope.tools.length || scope.tools.includes(p.tool || "other");
// The machine filter (the URL's mach=, machines.js): with peers only, beside the accounts'.
// A link's mach= on a hub without peers narrows nothing, so it neither counts nor shows.
let machFilter = [], usageMach = ""; // usageMach: the filter the meters were last drawn for
const machOn = () => hasPeers() ? machFilter : [];
const inScope = (p) => accounts.matches(p) && onMachines(p, machFilter); // the account and machine filters
// A peer pane's chip, by its id ("lab:%3"); the hub's panes have none.
const machineChipOf = (id) => { const [m, rest] = String(id).split(":"); return rest === undefined ? "" : machineChip(m, licon); };
const chipsOf = (id) => machineChipOf(id) + accounts.badge(id);
// "Machine" in the filter menu, just before Account: every machine, the hub first, several at once.
const machGroup = Object.assign(document.createElement("div"), { id: "mach-filter", hidden: true, ariaLabel: "Machine" });
machGroup.setAttribute("role", "group");
function paintMachines() {
  const names = machineNames(), markup = !names.length ? "" : '<hr><div class="menu-sec">Machine</div>'
    // Each peer as its chip (dimmed while offline), the hub as "this machine", each with its panes.
    + [["", '<i class="acct-dot none"></i><span>All<span class="acct-all"> machines</span></span>'], ...names.map((m) => [m, (machineChip(m, licon, { tap: false })
      || `<span class="mach-ico">${licon("server", 12)}</span><span>${esc(m)}</span><span class="mach-this">this machine</span>`) + `<small class="mach-n">${panes.filter((p) => (p.machine || hubName()) === m).length}</small>`])]
      .map(([m, label]) => `<button type="button" class="acct-opt" data-mach="${esc(m)}" aria-pressed="${m ? machFilter.includes(m) : !machFilter.length}">${label}</button>`).join("");
  machGroup.hidden = !names.length;
  // A redraw replaces the pressed button: keep keyboard focus on it, as Account's filter does.
  const was = machGroup.contains(document.activeElement) && document.activeElement.dataset.mach;
  html(machGroup, markup);
  if (typeof was === "string") machGroup.querySelector(`[data-mach="${CSS.escape(was)}"]`)?.focus({ preventScroll: true });
}
// One machine in or out of the filter; "" (All) clears it. The menu stays open, as Account's.
const pickMachine = (m) => { machFilter = !m ? [] : machFilter.includes(m) ? machFilter.filter((x) => x !== m) : [...machFilter, m]; stayPut(); };
machGroup.onclick = (e) => { const b = e.target.closest("[data-mach]"); if (b) pickMachine(b.dataset.mach); };
// A chip tapped where it sits in a pane's row (a link) filters to its machine instead of opening
// the pane; so do Enter and Space on a focused one, the keyboard's tap.
const chipFilter = (e) => {
  const chip = e.target.closest?.(".mach-chip[data-machine]");
  if (!chip || e.type === "keydown" && (e.target !== chip || !["Enter", " "].includes(e.key))) return;
  e.preventDefault(); e.stopPropagation();
  if (String(machFilter) !== chip.dataset.machine) { machFilter = [chip.dataset.machine]; stayPut(); } // only its panes
};
document.addEventListener("click", chipFilter, true);
document.addEventListener("keydown", chipFilter, true);
try { pinNeeds = localStorage.getItem("tmuxrc-pin-needs") !== "off"; } catch {}
const setPinNeeds = (v) => { pinNeeds = v === "on"; try { localStorage.setItem("tmuxrc-pin-needs", v); } catch {} renderList(); paintSettings(); };
const setSort = (v) => { sort = v; try { localStorage.setItem("tmuxrc-sort", v); } catch {} renderList(); paintSettings(); };
let machines = [], offline = ""; // the fleet's machines, this one first ([] alone), and those not answering
let sending = false, prefix = "C-b", host = "", stateController, detailController, detailId = null, fitCols = 0, fitAlt; // see fitTo; fitAlt: is the streamed app full screen
let streamedLayout = null;
let eventsKey = null, latestCapture = "", fontSize = 13;
// Answers tapped and not yet reflected, per pane (pane id -> { key, option, index, note }): the
// sidebar can answer several panes inside one hold, and each keeps its own.
const pendingAnswers = new Map();
// Per-line nodes under #capture, in document order; each caches the markup last written
// to it (_html). Set when a frame was held back for a selection, so selectionchange
// knows there is something to catch up on.
let captureLines = [], captureDirty = false;
let latestFrame = "", paintedFrame = "", shown = { kept: [], count: 0 }; // the painted frame's rows (frameLines)
// The token of the key question this stream's latest frame shows (server _live),
// "" until it says: a chord goes only while it is its card's (chordTap).
let liveQuestion = "";
let seenChord = ["", ""]; // [pane, token]: the last token painted beside its frame (chordTap)
// Earlier history (docs/design/live-view.md): tmux rows above the live frame, fetched as you
// near the top and kept, since a history row never changes. Rows are counted from the
// oldest one tmux keeps, so new output (which only adds rows below) never renumbers a row
// already here. #earlier holds rows [top, end); while it is empty both follow the frame's
// own first row. `latestGeometry` is the newest frame's first row and `screen` (how its
// rows are numbered: the width and which screen is up; a change renumbers every row).
const EARLIER_LINES = 500;
let earlier = { top: 0, end: 0, screen: "" }, latestGeometry = [0, ""], shownTop = 0; // shownTop: the painted frame's first row
let wheel = overscrollState(), wheelQueued = 0, wheelInFlight = 0, wheelSpring = 0, touchY = null, wheelLine = Promise.resolve();
// CSPRNG-random or omitted, never guessed: a reconnecting chat finds its parked cards by this id.
const liveSession = (() => {
  try { return randomHex(); }
  catch { return ""; }
})();

function draft(id = active) {
  if (!drafts.has(id)) drafts.set(id, new Composer(() => { text($("draft-status"), "Draft"); updateComposer(); }, notice, { limit: () => uploadLimit(id) }));
  return drafts.get(id);
}

// Keep interactive nodes in place while long-polls repaint: a mobile tap may span a poll.
function reconcile(parent, values, keyOf, build, update) {
  const previous = new Map([...parent.children].map((node) => [node._key, node]));
  values.forEach((value, index) => {
    const key = keyOf(value, index);
    const node = previous.get(key) || build(value);
    previous.delete(key);
    node._key = key;
    update(node, value, index);
    if (parent.children[index] !== node) parent.insertBefore(node, parent.children[index] || null);
  });
  previous.forEach((node) => node.remove());
}

async function request(url, options = {}, timeout = REQUEST_TIMEOUT_MS) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  const external = options.signal;
  if (external?.aborted) controller.abort();
  external?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(abort, timeout);
  try {
    const response = await fetch(url, { ...options, signal: controller.signal });
    if (!response.ok) {
      // Carry the server's own explanation (FastAPI puts it in `detail`) on the error.
      // Without it a caller can only say something generic, which is how a launcher
      // that isn't on the daemon's PATH used to surface as an unrelated focus error.
      const detail = await response.json().then((body) => body?.detail, () => null);
      const error = new Error(`Request failed (${response.status})`);
      error.status = response.status;
      if (typeof detail === "string" && detail) error.detail = detail;
      else if (typeof detail?.message === "string") Object.assign(error, detail, { detail: detail.message }); // a refusal with data (the move's older copy)
      throw error;
    }
    return await response.json();
  } finally {
    clearTimeout(timer);
    external?.removeEventListener("abort", abort);
  }
}
const post = (url, body, timeout) => request(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }, timeout);
// Browser failures -> /api/client-error -> OTel (#57): a phone has no devtools, so a swallowed
// mic denial or uncaught exception is otherwise invisible. Best-effort, deduped and capped, and
// a failed report is never itself reported (no recursion).
const reported = new Set();
function reportError(kind, detail) {
  const message = String(detail?.message ?? detail ?? ""), key = `${kind}|${message}`;
  if (reported.has(key) || reported.size >= 50) return;
  reported.add(key);
  fetch("/api/client-error", { method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ kind, name: detail?.name, message: message || undefined, session: liveSession || undefined }) }).catch(() => {});
}
window.addEventListener("error", (e) => reportError("onerror", e.error || e.message));
window.addEventListener("unhandledrejection", (e) => reportError("unhandledrejection", e.reason));
function pause(ms, signal) {
  return new Promise((resolve) => {
    const finish = () => { clearTimeout(timer); signal?.removeEventListener("abort", finish); resolve(); };
    const timer = setTimeout(finish, ms);
    if (signal?.aborted) finish();
    else signal?.addEventListener("abort", finish, { once: true });
  });
}
// A notice stays until replaced or cleared; with `ms` it also clears itself, for a short
// result. `action`, a [label, fn] pair, adds one button (an Undo) that clears it and runs fn;
// with an href too, [label, fn, href], a link, so the browser opens it in a tab of its own.
let noticeTimer;
// Restore is a view of its own, so the dashboard behind it stays whole. An offer that turns up
// on the bare app (no pane, no view chosen) opens it; a spent one leaves it.
const restore = setupRestore({ mount: $("restore"), request, slow: NO_TIMEOUT, logos: LOGOS, licon, notice: (...a) => notice(...a), running: () => tmuxRunning,
  open: () => openPage("restore"),
  opened: () => { if (!active && !page && !dashboard) navigate(null, "restore", { mode: "replace" }); },
  closed: () => { if (page === "restore") closePage(); } });
const report = setupReport({ mount: $("report-section"), request, slow: NO_TIMEOUT, licon,
  blocked: (p) => sendBlock({ sending, available: paneDeliverable(panes, p.pane_id, launched, Date.now(), staleFor(p.pane_id)), online: online() }),
  rename: (p, title, session) => sendKeys({ keys: `/rename ${title}`, birth: p.birth ?? "", session }, p.pane_id),
  name: (p, title) => post(paneUrl(p.pane_id, "rename"), { name: title, birth: p.birth ?? "" }).then(() => true, (e) => { notice(`Could not rename: ${e.detail || e.message}`); return false; }) });
const stale = setupStale({ mount: $("stale"), warning: $("memory-warning"), request, slow: NO_TIMEOUT, licon, logos: LOGOS, notice: (...a) => notice(...a), open: () => openPage("stale"), link: (...a) => paneLink(...a) }); // paneLink is defined below
const sideBySide = setupSideBySide({ row: $("side-by-side"), dialog: $("launch-dialog"), choices: $("launch-choices"), toggle: $("launch-several"), request, slow: NO_TIMEOUT, licon, logos: LOGOS, accounts: () => accounts, states: SHOW, notice: (...a) => notice(...a), open: () => openPage("compare"), close: () => closePage(), link: (...a) => paneLink(...a), pages: (el, list) => renderLinks(el, list.map((p) => ({ ...pageLink(p), ...(p.description && { detail: p.description }) }))),
  copy: (el, value) => copyHere(el, value, "copy"), go: (id, draft) => { openLaunched(id, Date.now(), draft || undefined); if (!draft) requestAnimationFrame(() => $("reply").focus()); }, launch: (opener) => openLaunch(true, opener) }); // a new session's agents: this machine's, not a peer's
// shared: a link shared to the app (boot, below), pending while its notice asks for a pane.
// Any other notice replaces that ask, and so drops the link: nothing pending goes unseen.
let shared = null;
function askShare(link) { notice(`Pick a pane for ${link.length > 80 ? `${link.slice(0, 80)}…` : link}`, 0, ["Cancel", renderList]); shared = link; }
// Over a scratch page in the viewer (a modal, so the app's own bar is hidden), the viewer's bar.
function notice(message = "", ms = 0, action = null) {
  shared = null; clearTimeout(noticeTimer); for (const id of ["notice", "viewer-notice"]) show(id, false);
  const box = $($("scratch-viewer").open ? "viewer-notice" : "notice");
  text(box, message); box.hidden = !message;
  if (action) { const [label, go, href] = action, run = () => { notice(); go(); };
    box.append(" ", Object.assign(document.createElement(href ? "a" : "button"), { textContent: label, onclick: href ? inApp(run) : run }, href ? { href } : { type: "button" })); }
  if (message && ms) noticeTimer = setTimeout(() => notice(), ms);
}

const accounts = setupAccounts({ request, post, licon, notice, repaint: () => { paintUsage(); render(); paintSettings(); },
  // An account picked: this very screen, in a URL that names it (or none, for All).
  navigate: (acct) => navigate(active, active ? view : dashboard ? page || "dashboard" : "summary", { acct }),
  sessions: () => yourSessions((p) => !onPeer(p)), // a sign-in is this machine's
  paneAlive: (id) => panes.some((p) => p.pane_id === id), openPane: (id) => { $("settings").close(); openLaunched(id); }, // a phone's Settings sheet would cover the pane
  // A phone's list says its search and states on the filter button and at the list's foot: those chips are wide only.
  query: () => WIDE.matches ? $("search").value.trim() : "", clearQuery: () => $("clear-search").click(),
  // The wide list's state filters and, in both layouts, the agents, each a chip that clears it
  // (focus to the filter button), as [kind, key, label].
  chips: () => [...WIDE.matches ? filter.map((f) => ["State", f, SHOW[f]]) : [], ...scope.tools.map((t) => ["Agent", `agent:${t}`, t]), ...machOn().map((m) => ["Machine", `mach:${m}`, m])],
  clearChip: (k) => { filter = filter.filter((f) => f !== k); scope.tools = scope.tools.filter((t) => `agent:${t}` !== k); machFilter = machFilter.filter((m) => `mach:${m}` !== k); stayPut(); renderSidebar.picker.firstChild.focus(); }, clearAll: clearFilters });

// Moving sessions (move.js): the requests, which the pane menu's sheet shares, and the sheet a full usage card opens.
const sessionMover = mover({ request, post, paneUrl, slow: NO_TIMEOUT });
const moves = setupMoves({ dialog: $("moves-dialog"), agent: sessionMover, accounts, panes: () => panes, usage: () => usage, states: SHOW, licon, logos: LOGOS, bytes: (n) => bytes(n), slow: LONG_POLL_TIMEOUT_MS, notice: (...a) => notice(...a), go: (id) => openLaunched(id) });
const writeHash = (next, how = "replace", state = history.state) => history[`${how}State`](state, "", next ? `#${next}` : location.pathname + location.search);
// The hash a move writes, so a row's or a nav item's href is the view it opens: a middle or
// modified click (new tab, new window) is the browser's, and lands on the same view.
const hashFor = (id = null, nextView = "summary", acct = accounts.key()) => {
  const nextPage = PAGES.includes(nextView) ? nextView : null;
  return formatHash({ pane: id, view: nextView, dashboard: nextView === "dashboard" || !!nextPage, page: nextPage, filter, acct, agent: scope.tools, mach: machFilter, q: $("search").value });
};
// Such a link's plain click routes in place instead.
const plainClick = (e) => !(e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey); // a modified click opens a tab
const inApp = (go) => (e) => { if (!plainClick(e)) return; e.preventDefault(); go(); };
// A pane's row (either layout's) or rail icon, as its link.
const paneLink = (a, id) => { a.href = `#${hashFor(id)}`; a.onclick = inApp(() => { leaveChatFull(); navigate(id); }); };
// A full-screen chat (live.js) covers the work column: going somewhere, even the pane under it, leaves it.
const leaveChatFull = () => $("voice-dialog").classList.contains("max") && $("voice-max").click();
// Every user-driven move goes through here: the URL is written first, then the view is
// routed synchronously (pushState/replaceState fire no hashchange). Back/Forward and edits
// by hand reach route() through hashchange instead. Never call this from a poll.
// `draft`: a scratch page's suggested reply, offered by route() as a link's would be.
function navigate(id = null, nextView = "summary", { mode, acct = accounts.key(), draft } = {}) {
  let next = hashFor(id, nextView, acct) + (typeof draft === "string" ? `&draft=${encodeURIComponent(draft)}` : "");
  const current = location.hash.slice(1);
  // Replaced, it is the app's move (a pane closed, an offer came): the page being read over it stays
  // open, and closing it shows this view, not the entry it was opened from.
  const reading = mode === "replace" && parseHash(current).open;
  if (reading) next = formatHash({ ...parseHash(next), open: reading });
  if (next !== current) {
    // A replaced entry keeps its state (a card's view stays "from its card"); a new screen starts bare.
    const how = mode || historyMode(current, next);
    writeHash(next, how, how === "replace" && !reading ? history.state : null);
  }
  route();
}

const prEntries = setupPrEntries({ request, html, text, repaint: () => { renderRichContent(panes.find((p) => p.pane_id === active)); renderList(); } });
const prs = setupPrs({ licon, picker: headerPicker, entries: prEntries, request, post, text, paneName, paneLink, notice: (...a) => notice(...a), opened: (id) => openLaunched(id),
  deliver, mergeTo: (repo) => mergeTo(repo), logo: (img, pane) => markWorking(img, pane, LOGOS),
  pane: (id) => panes.find((p) => p.pane_id === id && AGENT_TOOLS.has(p.tool)), send: (pane, line, repo, here) => askSend({ pane: !here && mergeTo(repo) || pane, text: line }, "the pull request's button",
    here ? null : (p) => { if (!repo) return; mergeTos[repo] = viewerKey(p); try { localStorage.setItem(MERGE_KEY, JSON.stringify(mergeTos)); } catch {} }) });
// Who a repository's merges go to, once picked in the sheet: one coordinator, say. It holds while
// that pane lives; after, they go to the PR's own session again.
const MERGE_KEY = "tmuxrc-merge-to";
let mergeTos = {};
try { mergeTos = JSON.parse(localStorage.getItem(MERGE_KEY)) || {}; } catch {}
const mergeTo = (repo) => panes.find((p) => AGENT_TOOLS.has(p.tool) && viewerKey(p) === mergeTos[repo]);

// Filters change the list, not the screen: with the sidebar beside an open pane
// (wide layout) the pane, its tab and a dashboard view must survive them; on a phone a
// filter tap is a request for the list.
// Opened from its card, a view's entry says so in history.state, which survives a reload and
// Back/Forward; its Back then steps back rather than stacking a second dashboard entry.
// Not the view already open: that adds no entry, so its Back would leave the app.
// The dashboard's views with a place of their own: the sidebar's rows and the phone's tabs.
const PLACES = ["scratch-nav", "graph-nav", "prs-nav", "scratch-tab", "usage-tab", "prs-tab"];
const openPage = (name) => { if (page !== name) { navigate(null, name); history.replaceState({ fromCard: true }, ""); } };
const closePage = () => history.state?.fromCard && !viewer.open ? history.back() : navigate(null, "dashboard", { mode: "replace" });
// A phone's view whose head only named it (Pull requests, Old sessions, Scratch's frame) shows none
// (style.css): its filter pill leads with the Back the head had, as the Sessions pill leads with ☰.
for (const bar of [prs.card, stale.card].map((c) => c.querySelector(".find-bar")))
  bar.prepend(Object.assign(document.createElement("button"), { type: "button", className: "icon-button find-back", ariaLabel: "Back", title: "Back", innerHTML: licon("back", 18), onclick: closePage }));
const stayPut = (opts) => navigate(active, active ? view : dashboard ? page || "dashboard" : "summary", opts);
// Clear all: every filter (the states, the accounts and the search), not the grouping or the
// sort, which are not filters; focus goes to the search box, else (a phone's dashboard or
// pane, where it is hidden) the tab bar's pressed tab or Back; in the rail, to the filter
// button, since focusing search would expand it; under the graph's full screen, which leaves
// the page inert, to that button seated in the graph (placePill).
function clearFilters() {
  filter = []; scope.tools = []; machFilter = []; scope.session = ""; $("search").value = ""; renderSidebar.picker.open = false; stayPut({ acct: [] });
  ($("app").classList.contains("rail") ? [renderSidebar.picker.firstChild] : [$("search"), document.querySelector('#list-nav [aria-pressed="true"]'), $("back"), renderSidebar.picker.firstChild])
    .find((el) => el?.getClientRects().length && !el.closest("[inert]"))?.focus();
}

// Leaving a pane the user did not choose to leave: it closed under them, or a deep link
// named one that is gone. Replace, never push: Back would land on the dead deep link and
// bounce straight out again. `id` is the pane the caller believes is on screen; stillOnPane
// rejects the call when the user has already moved on and only the queued hashchange is late
// (see pane-model.js). A pane this page is still closing is endPane's to leave, once its
// request answers: the live stream 404s on it as soon as the window dies.
function leaveMissingPane(id) {
  if (launched?.id === id) launched = null;
  if (!stillOnPane(location.hash, id) || (ending.has(id) && !ending.get(id).done)) return;
  navigate(null, "summary", { mode: "replace" });
  notice("That pane isn't running.");
}
// A link's draft (url-state.js linkDraft), once its pane's state is in (render): into the
// composer, never sent. One the user is already writing stays; the link's waits in the notice.
// A password prompt hides the composer (and pruneDrafts would empty it): the notice only shows it.
function offerDraft(id, value, replace = false) {
  if (active !== id) return;
  const composer = draft(id), offer = `Draft ready: "${value}".`;
  if (panes.find((p) => p.pane_id === id)?.secret) notice(`${offer} This pane is at a password prompt.`);
  else if (composer.segments().length && !replace) notice(`${offer} Yours is kept.`, 0, ["Use this one", () => offerDraft(id, value, true)]);
  else { composer.replace([{ text: value }]); requestAnimationFrame(() => composer.editor.focus()); notice("Draft ready: check it, then Send."); }
}

function route() {
  // A shared link (boot, below) rides on the pane picked as a draft link's would: never sent.
  const to = parseHash(location.hash); // formatHash drops any other draft: the shared link is the one
  if (shared && to.pane) { history.replaceState(history.state, "", `#${formatHash(to)}&draft=${encodeURIComponent(shared)}`); shared = null; }
  const wasDashboardVisible = dashboardVisible(), wasPage = page;
  const state = parseHash(location.hash, defaultView());
  const changed = state.pane !== active;
  dropGesture();
  if (drawer.open) settle(false); // a move the drawer did not make (the browser's own Back) must not carry it over the next screen
  active = state.pane;
  focusPushComposer = state.compose || (!changed && focusPushComposer); // as `linked`: a resize's reroute keeps it
  linked = state.draft || (changed ? null : linked); // a reroute on the same pane (a resize) keeps it
  ({ dashboard, view, filter, page } = state);
  scope.tools = state.agent;
  machFilter = state.mach; // a tap set it already, so the meters go by what they last drew
  if (usageMach !== String(machFilter)) { usageMach = String(machFilter); paintUsage(); } // the meters follow it too
  if (state.q !== $("search").value.trim()) $("search").value = state.q; // a reload, a link or Back: typing writes the URL, not this
  if (accounts.follow(state.acct)) paintUsage(); // the strip and meters are filtered too
  if (page !== wasPage) { $("dash-page").replaceChildren(); $("dash-page")._signature = null; } // each view builds afresh
  if (changed || page !== wasPage || state.compose || state.draft) leaveChatFull(); // a push or draft link asks for the pane
  // The viewer shows the URL's page (a link, a reload, a "Ready" push, Forward), over whichever view
  // the URL names: Back, a push or Safari's swipe off it closes the viewer.
  const opening = scratchUrl(state.open, location.href);
  if (!opening) viewer.close(); else if (!viewer.open || viewer.querySelector("iframe")?.src !== opening) viewScratch(opening, "");
  if (page !== "scratch") scratchFrom = null; // and its pane filter
  if (state.draft || state.compose) writeHash(dropOneShots(location.hash)); // offered once: a reload or Back offers nothing
  if (state.compose) startState(); // a poll already out may predate the push's ask, and would spend its focus
  if (changed) {
    if (active) $("reply").replaceWith(draft().editor);
    $("secret").value = ""; // a password is for the pane it was typed at
    foldPrs(false); // another pane's PRs start folded
    $("overview").scrollTop = 0;
    text($("draft-status"), "");
    show("keys", false);
    $("keyboard").setAttribute("aria-expanded", "false");
    notice();
  }
  // restartDetail first: it swaps the detail controller, and render()'s loadEvents keys
  // off it. The other way round the events request left on the old controller and was
  // aborted at once, so every navigation fetched events twice.
  restartDetail();
  render();
  if (page !== "graph" || !dashboardVisible()) graphView._full?.(false); // its full screen left the page inert, and focus goes there next
  // Focus follows: into the view's Back, then back to the card's Details.
  if (wasPage === "panes" && !page) $("session-atlas")._fold?.(false); // hidden, the card folded to an inert strip, which takes no focus
  if (CARDS[wasPage] && !page && dashboardVisible()) { $(CARDS[wasPage]).scrollIntoView({ block: "center" }); $(CARDS[wasPage]).querySelector('[data-key^="details:"]')?.focus({ preventScroll: true }); }
  // Not into Restore: its first button is the Restore itself, which an Enter would press.
  if (page && !wasPage) { $("landing").scrollTop = 0; if (page !== "restore") $("dash-page").querySelector(".landing-head h2")?.focus({ preventScroll: true }); }
  if (dashboardVisible() && !wasDashboardVisible) refreshHistory(); // every poll keeps it fresh; forced, the refetch rebuilt every chart on each visit
  if (active && changed) {
    const id = active;
    // A dead deep link selects before state can say so; a 404 is the gone-pane path, and a
    // rejection after the user moved on must not overwrite whatever notice that left.
    post(paneUrl(id, followPhone === "on" ? "select" : "select?follow=0")).catch((error) => {
      if (error.status === 404) leaveMissingPane(id);
      else if (stillOnPane(location.hash, id)) notice("Could not focus this pane on the host.");
    });
  }
  // Land in the pane, on its name (focusing Back painted its ring on open), or on the terminal
  // when a phone shows that and the name is out of sight in the hidden overview.
  if (changed && active) ($("pane-title").getClientRects().length ? $("pane-title") : $("terminal-scroll")).focus({ preventScroll: true, focusVisible: false });
}

function makeRow(pane) {
  const button = document.createElement("a");
  button.className = "pane-row";
  button.innerHTML = `<span class="pane-icon"><img alt=""></span><span class="row-body"><span class="row-title"><strong></strong><span class="row-age"></span><span class="badge"></span></span><span class="row-line"><span class="row-status"></span><span class="row-where"><span></span><span class="row-twin"></span><span class="row-acct"></span></span></span></span>`;
  return button;
}
function updateRow(button, pane) {
  paneLink(button, pane.pane_id);
  if (pane.pane_id === active) button.setAttribute("aria-current", "true");
  else button.removeAttribute("aria-current");
  const { cls, label } = badgeOf(pane), idle = cls === "idle" && !pane.ending, fresh = FILTERS.finished(pane);
  button.classList.toggle("needs-you", asks(pane));
  button.classList.toggle("fresh", fresh);
  const logo = button.querySelector(".pane-icon img");
  logo.alt = pane.tool || "tmux";
  markWorking(logo, pane, LOGOS);
  text(button.querySelector("strong"), paneName(pane));
  // One slot says the state: nothing while the animated logo does, "Idle 25m" (just "Idle" in the
  // first minute), a Needs-you row's wait, else the state's name. What only a mark says is text for screen readers.
  const ageEl = button.querySelector(".row-age"), badge = button.querySelector(".badge");
  text(ageEl, idle ? `${label} ${age(pane).replace(/^\d+s$/, "")}`.trim() : asks(pane) ? age(pane) : "");
  badge.className = `badge ${cls}`;
  text(badge, !idle ? label : fresh ? "Just finished" : "");
  markLine(button.querySelector(".row-status"), paneActivity(pane), pane);
  // The tmux session and account, each only where there are several (and no session heading says it):
  // after the summary, or by a Needs-you row's time, so its question keeps the full width.
  const where = button.querySelector(".row-where"), home = asks(pane) ? ageEl.parentElement : button.querySelector(".row-line");
  if (where.parentElement !== home) home.insertBefore(where, home === ageEl.parentElement ? ageEl : null);
  text(where.firstChild, sort === "updated" || shared || pane.pinned ? sessionOf(pane) : "");
  text(where.children[1], twinWindow(pane, panes));
  html(where.lastChild, machineChipOf(pane.pane_id) + accounts.dot(pane.pane_id));
}
// Help, beside Needs you once enough waits there: an agent maps it all on one scratch page
// (docs/design/help.md). A tap runs it in the background: the button follows the run
// (catchUp) and its page opens from the button, or the notice or push when it lands.
const piledUp = () => panes.filter(asks).length >= 4;
let catchRun = null;
const catchOpen = () => { catchRun = null; paintHelp(); openPage("scratch"); viewScratch(new URL(CATCH_UP_PAGE, location.href).href, "What needs you"); };
const catchPane = (id = catchRun?.pane) => id && panes.some((p) => p.pane_id === id) && ["Open the session", () => navigate(id)];
const CATCH_ICON = { idle: licon("target", 14), ready: licon("circleCheck", 14), stopped: licon("circleAlert", 14), asks: licon("circleAlert", 14), working: '<span class="pending"></span>' };
function paintHelp() {
  const s = catchUp(catchRun, panes);
  for (const b of document.querySelectorAll(".help-btn")) {
    if (b.dataset.state === s.state) continue;
    b.dataset.state = s.state; b.innerHTML = `${CATCH_ICON[s.state]}${s.label}`;
    b.setAttribute("aria-disabled", String(s.state === "working"));
  }
}
async function tapHelp() {
  const s = catchUp(catchRun, panes), pane = catchPane();
  if (s.state === "ready") return catchOpen();
  if (s.state === "working") return notice("Catch up is reading every session. You will be told when its page is ready.", 6000, pane);
  if (s.state !== "idle") { catchRun = null; paintHelp(); return s.state === "asks" ? pane[1]() : notice(s.why, 8000, pane); }
  const run = catchRun = { t: Date.now(), at: Date.now() }; paintHelp();
  try { // `at` from now on is when its run was asked for, by the daemon's clock, as states and news are
    const { pane: id, birth, ready, asked } = await post("/api/help");
    if (catchRun === run) catchRun = { t: run.t, at: asked * 1000, asked, pane: id, birth, ready: ready || run.landed?.includes(asked) }; // its page may land before this reply
  } catch (err) { catchRun = { error: `It could not start: ${err.detail || err.message}` }; } // the button says so, a tap says why
  paintHelp();
}
function helpButton(button = document.createElement("button")) {
  Object.assign(button, { type: "button", className: "help-btn", title: "Read every session and map what needs you on one page", onclick: tapHelp });
  paintHelp();
  return button;
}
helpButton($("need-head").lastChild);
const catchShown = () => piledUp() || !!catchRun;
const renderSidebar = setupSidebar({ licon, helpButton, piledUp: catchShown, reconcile, text, html, renderItems, logos: LOGOS, navigate, paneLink, leaveChatFull, notice, uploadLimit, badge: chipsOf,
  active: () => active, wide: () => WIDE.matches, sending: () => sending, answers: answerOptions, answered: isAnswered, picked, asks, badgeOf, answer, compose, prEntries, snooze: openSnooze, wake: wakePane, offers: (p) => offersOf(p).filter(isCommand), copy: copyText, linkPair,
  setFilter: (value) => { filter = value; stayPut(); }, setAgents: scope.pick,
  setSession: scope.pickSession, clearAll: clearFilters, outside: (p) => outside.has(p.pane_id), sort: () => sort, setSort, repaint: () => renderList() });
// The Fleet graph's one option in the filter menu, shown on its page (render()): the card's pick too.
const idleOpt = renderSidebar.group("Fleet graph: idle panes within", Object.fromEntries(IDLE_PICKS.map((v) => [v, v === "All" ? "All idle panes" : `${v.slice(0, -1)} day${v === "1d" ? "" : "s"}`])), (v) => { idleWithin(v); render(); });
function emptyMessage(query) {
  if (!loaded) return "Loading sessions...";
  if (!booted) return "Reading terminal sessions...";
  const accts = [...accounts.on(), ...machOn()], q = $("search").value.trim(), verb = filter.map((f) => STATE_VERB[f]).join(" or ");
  if (!filter.length && !accts.length && !q) return !tmuxRunning ? NO_TMUX : panes.length && panes.every(internal) ? `Only the app's own panes are open: pick ${INTERNAL} under Session in the menu.` : "No tmux panes are open.";
  const what = `${accts.length ? `${accts.join(" or ")} ` : ""}panes`;
  return q ? `No ${what}${verb ? ` that ${verb}` : ""} match "${q}".` : `No ${what}${verb ? ` ${verb}` : ""}.`;
}
function renderList() {
  show("clear-search", !!$("search").value);
  accounts.paintFilter(); // the pill names the search
  const query = $("search").value.trim().toLowerCase();
  paintMachines();
  const mine = panes.filter((p) => inScope(p) && ofAgent(p)); // the account, machine and agent filters, else every pane
  // Panes that need you show whatever the account or search filter says (marked as outside
  // it), unless the state filter leaves Needs you out or the setting is off.
  const pin = pinNeeds && (!filter.length || filter.includes("attention"));
  outside = new Set(pin ? panes.filter((p) => needsYou(p) && !(inScope(p) && ofAgent(p) && matchesSearch(p, query))).map((p) => p.pane_id) : []);
  const subset = panes.filter((p) => outside.has(p.pane_id) || inScope(p) && ofAgent(p) && listed(p, scope.session) && matchesFilter(p, filter) && matchesSearch(p, query));
  // The menu's Agent and Session groups: the kinds of pane and the tmux sessions there are.
  const counts = {}; // not Object.groupBy: iOS 16.4–17.3 lack it
  for (const p of panes.filter(inScope)) counts[p.tool || "other"] = (counts[p.tool || "other"] || 0) + 1;
  const tools = [...new Set([...Object.keys(counts), ...scope.tools])].map((t) => [t, counts[t] || 0]); // one picked stays, to be unpicked
  // Sessions as the dashboard offers them (its history's too, and the one picked: atlas.js), else the live ones.
  const more = { agents: tools, agent: scope.tools, sessions: scope.sessions || [...new Set(panes.map((p) => p.session).filter(Boolean))].sort(), session: scope.session };
  // One composer per pane, in either layout: an open pane takes over its sidebar Reply draft.
  const inline = renderSidebar.drafts.get(active);
  if (inline) { renderSidebar.drafts.delete(active); inline.editor.remove(); draft().append(inline); }
  renderSidebar.answers.prune(subset);
  if (WIDE.matches) { renderSidebar(subset, query, filter, more); placeRail(); placePill(); } else { $("app").classList.remove("rail"); placePill(); renderSidebar.marks(filter, more); renderPhoneList(subset, query); } // a folded sidebar's class would hide the chips
  show("need-head", !WIDE.matches && String(filter) === "attention" && catchShown()); paintHelp();
  text($("need-head").firstChild, `${panes.filter(asks).length} need you`);
  show("empty", !subset.length);
  text($("empty"), emptyMessage(query));
  // Empty, while panes the filter hides need you: say so, a click from them.
  const needing = subset.length ? [] : panes.filter((p) => needsYou(p)), hidden = needing.length, accts = accounts.on();
  // A phone's list narrowed by the filter menu says so at its foot too, a tap from all of them.
  const scopedOn = !hidden && !WIDE.matches && accts.length + filter.length + scope.tools.length + machOn().length > 0, scoped = subset.filter((p) => !outside.has(p.pane_id)).length; // not the pinned
  show("empty-needs", hidden > 0 || scopedOn);
  // A search nothing open matches may be work from an earlier session: Chat can look.
  show("empty-history", !subset.length && !!$("search").value.trim() && !$("chat").hidden);
  $("empty-needs").dataset.all = scopedOn ? "filters" : "needs";
  // "On other accounts" only when that is what hides every one of them.
  text($("empty-needs"), scopedOn ? `${scoped} ${[...scope.tools, ...accts, ...machOn()].map((a) => `${a} `).join("or ")}pane${scoped === 1 ? "" : "s"} of ${panes.length} · Show all`
    : `${hidden} pane${hidden === 1 ? "" : "s"} ${needing.some(inScope) || !accts.length || machOn().length ? "outside the filter" : "on other accounts"} need${hidden === 1 ? "s" : ""} you · Show`);
  text($("attention-count"), (pinNeeds ? panes : mine).filter(asks).length + !!nudged || "");
  // The Ready PRs that have waited (merge_nudge.py): one Needs-you item for them all, to the PR view.
  show("nudge", !!nudged && (!filter.length || filter.includes("attention")));
  if (nudged) {
    html($("nudge"), `${licon("pullRequest", 18)}<b>${esc(nudged.title)}</b><span>${esc(nudged.titles.join(" · "))}</span>`);
    $("nudge").title = `${nudged.title}: ${nudged.titles.join(" · ")}`; // all the folded sidebar's icon has to say it
    $("nudge").setAttribute("aria-label", $("nudge").title);
  }
  // Sessions is the list under whatever the filter menu says; Needs you, the list of just those.
  const tab = String(filter) === "attention" ? "attention" : "all";
  $("list-nav").querySelectorAll("[data-filter]").forEach((button) => button.setAttribute("aria-pressed", !dashboard && tab === button.dataset.filter));
  // Restore rides the dashboard's view machinery but is its own screen: its row is the one pressed.
  $("dashboard-tab").setAttribute("aria-pressed", String(dashboard && !["restore", "stale", "compare", "usage", "scratch", "prs"].includes(page)));
  for (const id of PLACES) $(id).setAttribute("aria-pressed", String(page === id.split("-")[0]));
  // The places are links: their hrefs carry the filters, as a click would. The one you are at is
  // pressed (style.css draws it, the drawer reads it) and, as a link, current for assistive tech.
  for (const [id, nav, at] of [["dash-nav", "dashboard", dashboardVisible() && !["restore", "scratch", "graph", "prs"].includes(page)], ["prs-nav", "prs", page === "prs"], ["scratch-nav", "scratch", page === "scratch"], ["graph-nav", "graph", page === "graph"]])
    Object.assign($(id), { href: `#${hashFor(null, nav)}`, ariaCurrent: at ? "page" : null }).setAttribute("aria-pressed", String(at));
  $("restore").setAttribute("aria-pressed", String(page === "restore"));
  $("stale").setAttribute("aria-pressed", String(page === "stale"));
  $("side-by-side").setAttribute("aria-pressed", String(page === "compare"));
  // The filter button counts each filter on, and its tooltip names them.
  const on = [filter.map((f) => SHOW[f]).join(", "), scope.tools.join(", "), accounts.on().join(", "), machOn().join(", "), scope.session, $("search").value.trim() && `"${$("search").value.trim()}"`].filter(Boolean);
  const n = filter.length + scope.tools.length + accounts.on().length + machOn().length + !!scope.session + !!query;
  // Named for screen readers too: in the rail the chips that say it are hidden.
  Object.assign(renderSidebar.picker.firstChild, { title: on.join(" · ") || "No filters", ariaLabel: on.length ? `Filter panes: ${on.join(" · ")}` : "Filter panes" }).dataset.n = n || "";
  renderSidebar.clearAll.disabled = !n;
  idleOpt.hidden = page !== "graph"; idleOpt.mark((v) => v === idleWithin()); // a view's preference, uncounted as Group by
  // No panes means no session to open a window in: offer to start one instead — the
  // only way back after a reboot, when no tmux server is running at all.
  // Not before boot: an empty `panes` then would open the dialog in New session mode.
  $("new-window").disabled = !booted;
  const startable = booted && !panes.length;
  show("list-start", startable && !WIDE.matches); // wide: the dashboard's button says it
  show("landing-start", startable);
}
// Needs-you rows are cards answerable in place (the sidebar's answers and Reply), left in their
// sorted place: pinning them on top shoved the list around whenever a pane started asking.
// Picking a pane for a shared link (boot) is the exception: Needs you first, as the sidebar has
// it, then the newest, whatever the saved sort. Pinned sessions lead the list, in the order
// pinned, and one that starts asking becomes a card in its place there. Only a list that is about
// who needs you (their tab, a shared link's) has no such group.
function renderPhoneList(subset, query) {
  const pinned = shared || String(filter) === "attention" ? [] : pinnedOf(subset.filter((p) => !outside.has(p.pane_id))); // a pin brings none past the filter
  subset = subset.filter((p) => !pinned.includes(p));
  const rest = sort === "updated" || shared ? subset.sort((a, b) => (shared ? needsYou(b) - needsYou(a) : 0) || newestFirst(a, b)) : oneSession() ? subset
    // Sessions as the watcher lists them: tmux's own order.
    : [...new Set(subset.map((p) => p.session))].flatMap((session) => [{ heading: session || "Session", key: `session:${session}` }, ...subset.filter((p) => p.session === session)]);
  // Headings tell the pinned from the rest, which may have its own (its sessions').
  const rows = pinned.length ? [{ heading: "Pinned", key: "pinned" }, ...pinned, ...(rest.length && !rest[0].heading ? [{ heading: "Other sessions", key: "others" }] : []), ...rest] : rest;
  // A card for answers to tap: a question's, or a finished turn's offers.
  // Searching, a Needs-you pane the search misses is a row, as in the sidebar.
  const carded = (p) => !(query && outside.has(p.pane_id)) && (needsYou(p) || offersOf(p).length > 0);
  reconcile($("pane-list"), rows, (p) => p.heading ? p.key : carded(p) ? `ask:${p.pane_id}` : p.pane_id, (p) => {
    if (p.heading) { const node = document.createElement("h2"); node.className = "session-label"; return node; }
    if (!carded(p)) return makeRow(p);
    const card = document.createElement("div");
    card.className = "pane-card";
    card.append(makeRow(p));
    renderSidebar.answers.add(card);
    return card;
  }, (node, p) => {
    if (p.heading) return text(node, p.heading);
    node._p = p;
    markEnding(node, p);
    node.classList.toggle("outside", outside.has(p.pane_id));
    updateRow(node.querySelector(".pane-row") || node, p);
    if (node.matches(".pane-card")) renderSidebar.answers.update(node, p);
  });
}

// WebKit lays the dashboard out short for a moment when a repaint swaps nodes under its
// container query (#landing-main), and that clamps the scroll: a phone at the bottom of the
// page lands near the top on every poll. A repaint keeps the position it found, and puts the
// filter back in a view's head it may have rebuilt (placePill).
const steady = (paint) => (...args) => {
  const landing = $("landing"), top = landing.scrollTop;
  try { return paint(...args); } finally { placePill(); if (landing.scrollTop !== top) landing.scrollTop = top; }
};
const renderLanding = steady(() => {
  const own = { restore: restore.card, stale: stale.card, compare: sideBySide.card }[page]; // a view that keeps its own body
  if (own) { if (!$("dash-page").contains(own)) $("dash-page").replaceChildren(own); return own; }
  if (page === "heat") return renderHeatView($("dash-page"), $("session-atlas")._scope || {}, licon, closePage);
  if (page === "usage") return paintUsage();
  if (page === "panes") return renderPanesView($("dash-page"), panes, { request, icon: licon, logos: LOGOS, back: closePage, scope, changed: renderLanding });
  if (page === "scratch") return scratchPage();
  if (page === "prs") { const shown = prs.card.isConnected; cardView("Pull requests", prs.card); if (!shown) prs.refresh(); return prs.render(); }
  if (page === "graph") return renderGraphView(cardView("Fleet graph", graphView), panes.filter(inScope), graphCtx); // the account and machine filters scope it, as the atlas
  paintUsage(); // follows the tool chips
  // With panes, the atlas speaks for itself (its filter row is labelled); the heading is
  // only for the loading and empty states, and hides itself when blank (style.css).
  text($("landing-title"), !booted ? "Reading sessions…" : panes.length ? "" : "No panes yet");
  text($("landing-sub"), !booted ? "Saved history is available while the current inventory loads." : panes.length
    ? "" : tmuxRunning ? "No tmux panes are open. Start a session and it will appear here."
      : `${NO_TMUX} Start a session to bring it back.`);
  // The atlas's history is the hub's own: its sessions have no cards while the hub is filtered out.
  $("session-atlas")._hubHistory = onMachines({}, machFilter);
  renderAtlas($("session-atlas"), panes.filter(inScope), navigate, LOGOS, term => {
    $("search").value = term;
    filter = [];
    renderList();
    navigate();
    $("sessions").scrollTop = $("sb-scroll").scrollTop = $("side-list").scrollTop = 0;
  }, licon, [$("landing-cards")], $("heat-card"), openPage, $("radar-card"), accounts.sessionBadge);
  renderGraphCard($("graph-card"), panes.filter(inScope), graphCtx);
});

// Drag the seam between the sidebar and the main column. Width is a CSS variable the
// grid clamps, so a stored value from a wider window can never strand the layout, and
// persistence is per browser (localStorage) because it is a per-screen preference, not
// something the daemon should know. Arrow keys move it too: the handle is a focusable
// separator, and a pointer-only affordance would be unreachable from the keyboard.
const SIDEBAR_KEY = "tmuxrc-sidebar", SIDEBAR_DEFAULT = 300;
// Mirrors the CSS clamp() in style.css, which stays the real guard: it holds with JS off
// and against a hand-edited localStorage value. These bounds exist so the separator can
// report a truthful value to assistive tech. MAX can fall BELOW MIN on a narrow window
// (46vw of 390px is 179px), and clamp() resolves that by letting the minimum win — so
// the order here is min-last, matching CSS, not Math.min(Math.max(...)).
const SIDEBAR_MIN = 260, SIDEBAR_MAX = () => window.innerWidth * 0.46;
const clampSidebar = (px) => Math.round(Math.max(Math.min(px, SIDEBAR_MAX()), SIDEBAR_MIN));
// The width the user chose, unclamped. Kept apart from the rendered value because the
// clamp is viewport-dependent: narrowing the window must not erase the desktop width, so
// what we store and replay is always the intent, and the clamp is applied on the way out.
let sidebarWidth = SIDEBAR_DEFAULT;
// `persist` is false for the boot restore and for resize: only a drag or an arrow key is
// the user choosing a width, so a phone visit cannot overwrite the desktop's.
function setSidebar(px, persist = true) {
  const width = clampSidebar(px);
  // A drag or an arrow key records the width the user actually SAW, not the raw pointer
  // position: over-dragging past the ceiling must not bank a width that a later resize
  // would suddenly honour. A replay (persist false) keeps the intent it was handed, which
  // is the whole point of replaying it.
  sidebarWidth = persist ? width : px;
  document.documentElement.style.setProperty("--sidebar", width + "px");
  // A focusable role="separator" is a widget, so it owes screen readers a value.
  const handle = $("divider");
  handle.setAttribute("aria-valuenow", width);
  handle.setAttribute("aria-valuemin", SIDEBAR_MIN);
  handle.setAttribute("aria-valuemax", Math.max(Math.round(SIDEBAR_MAX()), SIDEBAR_MIN));
  if (persist) { try { localStorage.setItem(SIDEBAR_KEY, String(width)); } catch {} }
  return width;
}
let storedSidebar = 0;
try { storedSidebar = Number(localStorage.getItem(SIDEBAR_KEY)); } catch {}
setSidebar(storedSidebar > 0 ? storedSidebar : SIDEBAR_DEFAULT, false);
// The clamp moves with the viewport, so replay the intent whenever it changes: a tab that
// loaded narrow and was widened gets the saved desktop width back rather than the value
// the narrow clamp had squeezed it to, and aria-valuenow follows the seam it describes.
addEventListener("resize", () => setSidebar(sidebarWidth, false));

// Pointer plumbing every seam shares: primary button only (a right-click is a context-menu
// gesture, and preventDefault() would swallow it), capture for the drag, and every ending
// clears the dragging state. pointerup/pointercancel are the ordinary endings (capture
// guarantees one even if the pointer leaves the window); lostpointercapture is the backstop
// for the rest: crossing the wide breakpoint mid-drag hides the seam, which drops capture
// without firing either. `bodyClass` matters for the sidebar: body.resizing kills
// pointer-events on the main column, so it sticking on would deaden the whole pane.
function seam(handle, move, end = () => {}, bodyClass = "") {
  handle.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    handle.classList.add("dragging");
    if (bodyClass) document.body.classList.add(bodyClass);
  });
  handle.addEventListener("pointermove", (e) => { if (handle.hasPointerCapture(e.pointerId)) move(e); });
  const stop = (e) => {
    if (!handle.classList.contains("dragging")) return;
    if (handle.hasPointerCapture(e.pointerId)) handle.releasePointerCapture(e.pointerId);
    handle.classList.remove("dragging");
    if (bodyClass) document.body.classList.remove(bodyClass);
    end(e);
  };
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) handle.addEventListener(type, stop);
}

const divider = $("divider");
// Measured from the app's left edge, not the viewport, so it stays correct if the layout
// ever gains an outer margin.
seam(divider, (e) => setSidebar(e.clientX - $("app").getBoundingClientRect().left), undefined, "resizing");
divider.addEventListener("keydown", (e) => {
  const step = { ArrowLeft: -16, ArrowRight: 16 }[e.key];
  if (!step) return;
  e.preventDefault();
  // From the rendered width, not the stored one: the clamp may already be overriding it,
  // and an arrow press should move the seam the user can actually see.
  setSidebar($("sessions").getBoundingClientRect().width + step);
});

// One seam for both arrangements. Store dimensions separately so rearranging never
// turns a preferred column width into an implausibly tall overview.
const reviewSizes = { side: 360, stack: 280 };
try {
  for (const mode of Object.keys(reviewSizes)) {
    const saved = Number(localStorage.getItem(`tmuxrc-review-${mode}`));
    if (Number.isFinite(saved) && saved > 0) reviewSizes[mode] = saved;
  }
} catch {}
const reviewDivider = $("review-divider");
function sizeReview(persist = false, requested = reviewSizes[effectiveLayout()]) {
  if (!reviewing()) return;
  const mode = effectiveLayout(), side = mode === "side", rect = detailSize();
  const min = side ? 240 : 120;
  const max = Math.max(min, Math.floor(side ? rect.width * .45 : rect.height * .5));
  const size = Math.round(Math.max(min, Math.min(max, requested)));
  $("detail").style.setProperty("--review-size", `${size}px`);
  reviewDivider.setAttribute("aria-orientation", side ? "vertical" : "horizontal");
  for (const [key, value] of Object.entries({ min, max, now: size })) reviewDivider.setAttribute(`aria-value${key}`, value);
  if (persist) {
    reviewSizes[mode] = size;
    try { localStorage.setItem(`tmuxrc-review-${mode}`, String(size)); } catch {}
    sizeFleet(); // a taller overview takes its room from the terminal, which the split's cap protects
  }
}
// The composer and heading too: a multiline draft, the key row or a wrapped title grows them without resizing #detail,
// and the terminal it squeezes is what the split's cap protects.
const detailResize = new ResizeObserver(() => {
  if (active && streamedLayout !== effectiveLayout()) {
    restartDetail(); render();
  } else { sizeReview(); if (WIDE.matches) sizeFleet(); refit(); }
});
detailResize.observe($("detail"));
detailResize.observe($("composer"));
detailResize.observe($("heading"));
// Out of sight: scrolled off the top, or the terminal showing instead (style.css draws it in the bar).
new IntersectionObserver(([e]) => $("detail").toggleAttribute("data-title-away", !e.isIntersecting), { root: $("overview") }).observe($("pane-title"));
$("mobile-view-toggle").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-view]");
  if (!button) return;
  $("review-layout").value = button.dataset.view;
  $("review-layout").dispatchEvent(new Event("change", { bubbles: true }));
});
$("review-layout").onchange = (e) => {
  const choice = e.target.value;
  if (WIDE.matches) {
    reviewLayout = choice;
    try { localStorage.setItem("tmuxrc-review-layout", reviewLayout); } catch {}
  }
  if (choice === "auto") view = "summary";
  if (["summary", "terminal"].includes(choice)) view = choice;
  navigate(active, view);
};
seam(reviewDivider, (e) => {
  const rect = $("detail").getBoundingClientRect();
  sizeReview(true, effectiveLayout() === "side" ? rect.right - e.clientX : e.clientY - $("overview").getBoundingClientRect().top);
});
reviewDivider.onkeydown = (e) => {
  const steps = effectiveLayout() === "side" ? { ArrowLeft: 16, ArrowRight: -16 } : { ArrowUp: -16, ArrowDown: 16 };
  const step = steps[e.key];
  if (!step) return;
  e.preventDefault(); sizeReview(true, Number(reviewDivider.getAttribute("aria-valuenow")) + step);
};
reviewDivider.ondblclick = () => sizeReview(true, effectiveLayout() === "side" ? 360 : 280);
$("overview-toggle").onclick = () => {
  overviewFolded = !overviewFolded;
  try { localStorage.setItem("tmuxrc-overview-folded", overviewFolded ? "on" : "off"); } catch {}
  render();
};

// The fleet chart docks under the pane on a wide screen, behind a seam: drag it to any
// height and release snaps to strip, medium or tall; a double-click or the chevron folds
// and unfolds. `fleetHeight` is the chosen height, persisted per screen; the shown one is
// capped so the pane's flexible row (the terminal, or the overview alone) keeps
// FLEET_ROOM, which a short window or a tall stacked overview would otherwise take.
const FLEET_KEY = "tmuxrc-fleet-height", STRIP = 40, MEDIUM = 300, FLEET_ROOM = 120;
let fleetHeight = STRIP, fleetShown = STRIP;
try { fleetHeight = Number(localStorage.getItem(FLEET_KEY)) || STRIP; } catch {}
const fleetHandle = $("fleet-handle");
function sizeFleet(px = fleetHeight, mode = "") {
  // Hidden, the grid reports unresolved tracks (auto, minmax) that would parse to NaN.
  if (!WIDE.matches || !active) return;
  // From the grid's own tracks, not the flexible row's current height: after a big window
  // shrink that row may already be clamped to zero, and would hide the overflow.
  // The stacked overview's row can itself be squeezed below its chosen size, so count that.
  const tracks = getComputedStyle($("detail")).gridTemplateRows.split(" ").map(parseFloat);
  const stack = $("detail").dataset.layout === "stack", flex = stack ? 3 : 2; // the minmax(0, 1fr) row
  if (stack) tracks[2] = Math.max(tracks[2], parseFloat($("detail").style.getPropertyValue("--review-size")) || 0);
  const fixed = tracks.reduce((total, h, i) => i === flex || i === tracks.length - 1 ? total : total + h, 0);
  const cap = Math.max(STRIP, $("detail").clientHeight - fixed - FLEET_ROOM);
  const snaps = [STRIP, Math.min(MEDIUM, cap), cap];
  if (mode === "snap") px = snaps.reduce((best, snap) => Math.abs(snap - px) < Math.abs(best - px) ? snap : best);
  fleetShown = Math.round(Math.max(STRIP, Math.min(snaps[2], px)));
  if (mode) {
    fleetHeight = fleetShown;
    try { localStorage.setItem(FLEET_KEY, String(fleetHeight)); } catch {}
  }
  $("detail").style.setProperty("--fleet-h", `${fleetShown}px`);
  for (const [key, value] of Object.entries({ min: STRIP, max: snaps[2], now: fleetShown })) fleetHandle.setAttribute(`aria-value${key}`, value);
  renderFleetSplit();
}
const foldFleet = () => sizeFleet(fleetShown > STRIP ? STRIP : MEDIUM, "snap");
seam(fleetHandle, (e) => sizeFleet($("detail").getBoundingClientRect().bottom - e.clientY, "drag"), () => sizeFleet(fleetShown, "snap"));
fleetHandle.ondblclick = foldFleet;
fleetHandle.onkeydown = (e) => {
  const step = { ArrowUp: 16, ArrowDown: -16 }[e.key];
  if (!step) return;
  e.preventDefault(); sizeFleet(fleetShown + step, "drag");
};
// The strip's Dashboard swaps the pane for the dashboard page. The dashboard has no Back to
// the pane: the sidebar and the tab bar reach every pane, and the browser's Back returns to it.
const openDashboard = () => navigate(null, "dashboard");
function renderFleetSplit() {
  if (!WIDE.matches || !active) return;
  renderFleet($("fleet"), panes, { open: fleetShown > STRIP, icon: licon, toggle: foldFleet, dashboard: openDashboard });
}
const refreshHistory = (force) => refreshAtlasHistory(request, () => { if (dashboardVisible()) renderLanding(); renderFleetSplit(); }, force);
// Plan limits move on the daemon's minute poll (Claude's every five), so a minute is plenty.
// Which meters a phone shows is a per-viewer choice (Settings › Plan usage, Auto by default).
// The wide sidebar keeps them all unless the same setting is Off, the one choice Settings
// offers there: someone paying per token has no plan limits to watch.
const USAGE_MODES = { auto: "Auto", on: "On", off: "Off" };
let usage = [], usageAt, usageClock = Date.now, noDigest = false, cachedAt = 0, usageMode = "auto", usagePast = 0, cachedSeq = 0;
try { const saved = localStorage.getItem("tmuxrc-usage"); if (Object.hasOwn(USAGE_MODES, saved)) usageMode = saved; } catch {}
// A strip's last card: the quiet meters' "+N" and, when a reading was kept through failed
// reads, how old, once rather than on every card. Redrawn only when changed or wiped.
function usageEnd(el, list, more = "") {
  const html = el.hidden ? "" : more + staleUsage(list), was = el.querySelector(":scope > .usage-end");
  if (was?._html === html && el.lastElementChild === was) return;
  was?.remove();
  if (html) el.insertAdjacentHTML("beforeend", `<div class="usage-end">${html}</div>`), el.lastElementChild._html = html;
}
const paintUsage = steady(() => {
  // Every meter, most urgent first; Auto folds the quiet ones into a "+N", the
  // strip's last card (usage.js).
  const all = accounts.usage(usage).filter((a) => a.acct ? a.accts.some((p) => accountOnMachines(p, machFilter)) : dirsOnMachines(a.dirs, machFilter)), several = accounts.any();
  const at = document.activeElement, focused = at?.id === "usage-more" ? "#usage-more" : at?.dataset.move && `[data-move="${CSS.escape(at.dataset.move)}"][data-window="${CSS.escape(at.dataset.window)}"]`; // a redrawn strip takes it along
  const { shown, quiet } = shownUsage(byUrgency(all), WIDE.matches && usageMode !== "off" ? "on" : usageMode);
  renderStrip($("usage"), shown.map((a) => ({ ...a, move: a.accts?.find(moves.offered) }))); // off the first of the login's accounts with sessions
  usageEnd($("usage"), shown, moreUsage(quiet)); // a tap on "+N" opens Plan usage, as the strip's does
  if (focused) $("usage").querySelector(focused)?.focus({ preventScroll: true });
  $("usage-handle").hidden = $("usage").hidden;
  // The dashboard's card draws every meter as a trend whatever the mode; its view (#view=usage)
  // draws them over time (usage-view.js). The dashboard's tool chips filter the card, and a
  // tool with no plan meters hides the card. Several accounts: a labelled group each when
  // wide, the strip on a phone.
  const tools = scope.tools, board = tools.length ? all.filter((a) => tools.includes(a.provider)) : all;
  show("usage-panel", board.length > 0);
  const el = $("usage-board"), grouped = several && WIDE.matches, mode = grouped ? "groups" : "board", order = (list) => several ? byUrgency(list) : list;
  if (el._mode !== mode) { el._mode = mode; el._html = el._groups = null; el.className = "usage-board"; }
  if (grouped) accounts.groups(el, board, (cells, one) => renderUsage(cells, one, { wide: true }));
  else renderUsage(el, order(board), { wide: true });
  accounts.strip(el, several); // grouped too: a line too narrow for its charts scrolls rather than wraps
  if (page !== "usage") return;
  if (usagePast !== usageDays()) refreshCached(true); // past windows: only this view asks for them
  // Every account's meters, whatever the list's filters: the view picks its own (usage-view.js).
  // Named and chipped as the list names them, the provider's logo leading: two logins on one email tell apart.
  const list = bareNames(usage).map((a) => {
    const p = (a.dirs || []).map(accounts.profile).find((p) => p?.signed_in);
    return { ...a, acct: p, chip: p ? accounts.chip(p, providerLogo(a.provider, true)) : accounts.profiled(a.provider) ? "" : bareChip({ ...a, family: null }) }; // the view adds the quota
  }).filter((a) => a.acct || !accounts.profiled(a.provider) || !accounts.list().length); // a removed account drops out, as in accounts.usage()
  renderUsageView(cardView("Plan usage", usageView), list, { clock: usageClock, refetch: () => refreshCached(true), icon: licon("filter", 16) });
});
// On that clock once the reading is stale, fetched or not: a window that resets offline says so.
setInterval(() => { if (page === "usage" && !document.hidden && usageClock() !== usageAt) paintUsage(); }, 60000);
const usageView = document.createElement("section");
usageView.className = "atlas-panel usage-view";
usageView.ariaLabel = "Plan usage over time";
detailCard($("usage-panel"), "Plan usage", "", () => openPage("usage"));
$("digest-card").onclick = (e) => { if (!e.target.closest("a")) $("digest-card").querySelector("a").click(); }; // anywhere else opens the daily page
// The Fleet graph (graph.js): the card's at a glance, the view's to pan, zoom and regroup.
const graphView = Object.assign(document.createElement("section"), { className: "fg-view", ariaLabel: "Fleet graph" });
const graphCtx = { icon: licon, logos: LOGOS, open: (id) => navigate(id), owner: accounts.owner, several: accounts.any, peers: hasPeers, machine: peerOf, hub: hubName };
detailCard($("graph-card"), "Fleet graph", "", () => openPage("graph"));
// The scratch gallery, in the content area so the app stays put (the page is sandboxed, so a frame).
const scratchFrame = Object.assign(document.createElement("iframe"), { src: "/scratch/", title: "Scratch", className: "scratch-frame" });
// Its Grid/List sits on its filter's line. The sandboxed page cannot keep the choice, or read
// the app's theme, so the app keeps the one and tells the page both (scratch.html listens).
let scratchView = "grid", scratchAcross = 2; // and its phone grid's cards across, which a pinch sets (1 to 3)
try { scratchView = localStorage.getItem("tmuxrc-scratch-view") || "grid"; scratchAcross = +localStorage.getItem("tmuxrc-scratch-across") || 2; } catch {}
// The open viewer's page hears the theme too: a Markdown page follows it (scratch_markdown.html).
const tellScratch = () => [scratchFrame, viewer.querySelector("iframe")].forEach((f) => f?.contentWindow?.postMessage({ view: scratchView, across: scratchAcross, phone: !WIDE.matches, light: document.documentElement.classList.contains("light") }, "*")); // their origin is opaque
scratchFrame.addEventListener("load", tellScratch);
// The page the viewer opened may name what it was made for, as its send buttons do ({ pane, asked,
// birth }): it hears, now and on each state, which of those panes moved on since (pageMoved) and which are snoozed, and no more.
const tellMoved = () => {
  const f = viewer.querySelector("iframe");
  const of = (w) => panes.find((p) => p.pane_id === w.pane);
  if (loaded && f?.watch) f.contentWindow?.postMessage({ moved: f.watch.map((w) => pageMoved(w, of(w), booted && peerOf(w.pane)?.booted !== false)), snoozed: f.watch.map((w) => !!of(w) && isSnoozed(of(w))) }, "*");
};
// Only the gallery is heard: it opens a pane, keeps its view, or opens one of its pages, a path
// under /scratch/ here and nothing else (url-state.js). A page the viewer shows (a page still
// in progress links the pane making it) may open a pane, with a draft for its composer, or ask to send or snooze (below), and nothing else: its origin is opaque,
// so the placeholder can't be told from another page, and a pane opened is only navigation.
addEventListener("message", (e) => {
  const { pane, view, across, back, open, title, scratch, names, draft: offered, intent, reload } = e.data || {}, href = scratchUrl(open, location.href);
  const shown = viewer.querySelector("iframe");
  if (reload && e.source === shown?.contentWindow) return viewerWriting() || reloadViewer(); // a placeholder or an updating page (viewerFrame), which asks again
  // The page the viewer opened (a pinned one included) may ask to send a line, and only ask
  // (askSend). Only that document runs script in its frame (viewScratch), so an ask from the frame
  // is the page the sheet names. Its origin is opaque, so "null".
  if (typeof e.data?.scrolled === "number" && e.source === viewer.querySelector("iframe")?.contentWindow) viewer.querySelector("iframe").scrolled = e.data.scrolled; // where a reload puts it
  if (typeof e.data?.hash === "string" && e.source === shown?.contentWindow) shown.hash = e.data.hash; // and what it gives back
  if (typeof e.data?.selected === "string" && e.source === shown?.contentWindow) { shown.quote = quoteOf(e.data.selected); paintViewerForm(); } // its Quote chip: that document's
  // It may also ask to snooze one of its panes, only ask: the app's own sheet opens on the pane it
  // showed, and the person picks how long. While a sheet is open, its target stays the one shown.
  if (typeof e.data?.snooze === "string" && e.source === shown?.contentWindow && e.origin === "null" && viewer.open && !$("snooze-dialog").open) {
    const target = snoozeIntent(e.data, panes);
    return target ? openSnooze(target.pane_id) : notice("Its question has changed since this page was made. Open the session to see it.", 6000);
  }
  if (intent) return e.source === viewer.querySelector("iframe")?.contentWindow && e.origin === "null" && !$("send-dialog").open && askSend(sendIntent(e.data, panes));
  if (Array.isArray(e.data?.watch) && e.source === shown?.contentWindow && e.origin === "null") { shown.watch = e.data.watch.slice(0, 1000).map((w) => ({ pane: String(w?.pane), asked: w?.asked, birth: w?.birth, ask: w?.ask })); return tellMoved(); }
  if (/^([\w-]+:)?%\d+$/.test(pane) && [scratchFrame, viewer.querySelector("iframe")].some((f) => f?.contentWindow === e.source)) navigate(pane, "summary", { draft: offered });
  if (e.source !== scratchFrame.contentWindow) return;
  if (["grid", "list"].includes(view)) { scratchView = view; try { localStorage.setItem("tmuxrc-scratch-view", view); } catch {} }
  if ([1, 2, 3].includes(across)) { scratchAcross = across; try { localStorage.setItem("tmuxrc-scratch-across", across); } catch {} }
  if (back) closePage();
  if (href) viewScratch(href, title);
  if (["archive", "unarchive", "delete", "publish", "unpublish"].includes(scratch) && Array.isArray(names)) scratchAct(scratch, names);
});
// The gallery's Archive, Restore, Delete, Publish and Unpublish, which its sandbox can't: Delete (only ever from
// the archive) asks first, here where no page can click it; Archive offers an Undo.
async function scratchAct(action, names) {
  const what = (n) => (n === 1 ? "1 page" : `${n} pages`);
  const idle = () => scratchFrame.contentWindow?.postMessage({ idle: true }, "*"); // its bar, usable again
  if (action === "delete" && !confirm(`Delete ${what(names.length)} for good? This cannot be undone.`)) return idle();
  let done;
  try { ({ done } = await post("/api/scratch", { action, names }, NO_TIMEOUT)); } catch (err) { idle(); return notice(`Could not change Scratch: ${err.detail || err.message}`, 6000); }
  scratchFrame.contentWindow?.postMessage({ reload: true }, "*");
  const left = names.filter((n) => !done.includes(n)); // gone, its name taken, or being written: try again
  notice(`${{ archive: "Archived", unarchive: "Restored", delete: "Deleted", publish: "Published", unpublish: "Unpublished" }[action]} ${what(done.length)}.${left.length ? ` Left as they were: ${left.join(", ")}.` : ""}`, 8000,
    action === "archive" && done.length ? ["Undo", () => scratchAct("unarchive", done)] : null);
}
// The pane whose pages it shows (?pane=, scratch.html), opened from that pane's Links.
let scratchFrom = null;
function scratchPage() {
  const src = scratchFrom ? `/scratch/?pane=${encodeURIComponent(scratchFrom)}` : "/scratch/";
  if (scratchFrame.getAttribute("src") !== src) scratchFrame.src = src;
  return cardView("Scratch", scratchFrame);
}
// A gallery page, full screen over the app in a frame of its own (sandboxed by the daemon's CSP
// like every /scratch/ page), under a bar: Back, its title, and a real link out to a tab.
// A fresh frame each time, so its loads add nothing to the app's history; gone once closed.
const viewer = $("scratch-viewer");
// A page that navigates its frame shows something else: the box is for the page opened, so it goes.
// Nor does what it navigates to (or a reload) run script: from its first load on, the frame is
// sandboxed for every later document, so only the page opened can ask to send (askSend) or post
// at all. A token for the page could be handed on, and the next page can post before its load.
// Not sooner: WebKit (Safari) applies the attribute to the navigation under way, the page's own.
// A page that reloads itself (a placeholder, an updating page: scratch_ask.js says so as it does)
// gets a fresh frame at the page opened, whose first load runs its script again. So does a reload
// for an update (checkUpdate), scrolled as it was and, a page that says its hash (a mock's
// options), named with it.
function viewerFrame(href, title) {
  const old = viewer.querySelector("iframe"), { scrolled, hash } = old?.src === new URL(href, location.href).href ? old : {}; // the same page only
  old?.remove();
  const frame = Object.assign(document.createElement("iframe"), { src: href, title, onload() {
    if (++this.loads > 1) { viewerTo = null; paintViewerForm(); return; }
    this.sandbox = "allow-popups allow-popups-to-escape-sandbox";
    if (typeof scrolled === "number") this.contentWindow.postMessage({ scroll: scrolled }, "*"); // scratch_markdown.OUT
  }, loads: 0, scrolled, hash });
  if (hash) frame.name = hash; // read before its first draw (scripts/mock/harness.js); its src stays the page opened
  frame.addEventListener("load", tellScratch); frame.addEventListener("load", loadRecent); // the visit is in by its load
  $("viewer-form").before(frame); paintViewerForm(); // its Quote chip is the old document's
  viewerVersion = null; paintUpdate(false); checkUpdate(); // its own version, asked as it loads: an edit meanwhile is an update
}
// Back at the page opened, whose composer a page navigated to had put away.
const reloadViewer = () => { const { src, title } = viewer.querySelector("iframe"); viewerFrame(src, title); if (!viewerTo?.about) findMaker(src); }; // a draft shown before its pane was found asks again
// Not on its own while a message is being written below it: the fresh frame takes the box's focus
// (WebKit) and the next keystrokes are lost. The next ask (every few seconds) reloads it once the
// box is left, empty.
const viewerWriting = () => { const box = $("viewer-form").querySelector("#viewer-reply"); return !!box && !$("viewer-form").hidden && (box.contains(document.activeElement) || !!box.textContent); };
// The page open changed on disk (its folder's version, GET /api/scratch/{name}/version, asked
// every 5s while it is seen): the bar says "Update available", a tap on it reloads the page,
// and with Auto-reload checked (remembered on this device) the page reloads at once.
let viewerVersion = null;
try { $("viewer-auto").checked = localStorage.getItem("tmuxrc-scratch-auto-reload") === "1"; } catch {}
function paintUpdate(available) {
  if (available && $("viewer-auto").checked) return viewerWriting() || reloadViewer(); // checkUpdate asks again
  $("viewer-reload").hidden = !available; $("viewer-auto-box").hidden = !available && !$("viewer-auto").checked;
}
async function checkUpdate() {
  const frame = viewer.querySelector("iframe"), [, , top, name] = new URL($("viewer-out").href || location.href).pathname.split("/");
  if ((document.hidden && viewerVersion !== null) || !frame) return; // hidden: its first version only
  const archived = top === ".archive", answer = await request(`/api/scratch/${archived ? name : top}/version${archived ? "?archived=1" : ""}`).catch(() => ({})), { version } = answer;
  if (!version || frame !== viewer.querySelector("iframe")) return; // no answer, or another page meanwhile
  paintPublish(answer);
  if (!$("viewer-reload").hidden) return; // an update already shown
  if (viewerVersion !== null && version !== viewerVersion) paintUpdate(true); else viewerVersion = version;
}
setInterval(checkUpdate, 5000);
// The viewer's Publish, where the host publishes (the answer's `publishing`): the gallery's own
// Publish or Unpublish (scratchAct) for the folder open. Once published, Copy link beside it
// gives its hosted copy, or, where its last copy failed, says why and offers Publish again.
let viewerPub = {}, publishing = ""; // the folder's answer; the Publish or Unpublish under way
function paintPublish(pub = viewerPub) {
  viewerPub = pub;
  const on = !!pub.publish, label = on ? "Unpublish" : "Publish", failed = pub.publish_failed, link = $("viewer-link");
  Object.assign($("viewer-publish"), { hidden: !pub.publishing, title: label, ariaLabel: label }).setAttribute("aria-pressed", on); // lit while published, as Pin
  block($("viewer-publish"), publishing && `Still ${publishing}…`);
  html($("viewer-publish"), licon("upload") + `<span>${label}</span>`); // the label only where it fits (style.css)
  const what = failed ? `Publish failed: ${failed}` : "Copy link";
  Object.assign(link, { hidden: !pub.publishing || !on, title: what, ariaLabel: what });
  link.classList.toggle("failed", !!failed);
  html(link, licon(failed ? "alert" : "copy"));
}
async function viewerPublish(action, folder = viewedFolder()) {
  publishing = `${action}ing`; paintPublish();
  try { await scratchAct(action, [folder]); } finally { publishing = ""; paintPublish(); checkUpdate(); }
}
$("viewer-publish").onclick = () => viewerPublish(viewerPub.publish ? "unpublish" : "publish");
$("viewer-link").onclick = () => viewerPub.publish_failed // the folder shown now, not one opened before the tap
  ? notice(`Publish failed: ${viewerPub.publish_failed}`, 0, ["Publish again", viewerPublish.bind(null, "publish", viewedFolder())])
  : copyHere($("viewer-link"), viewerPub.publish, "copy");
$("viewer-reload").onclick = reloadViewer;
$("viewer-auto").onchange = () => {
  try { localStorage.setItem("tmuxrc-scratch-auto-reload", $("viewer-auto").checked ? "1" : ""); } catch {}
  paintUpdate(!$("viewer-reload").hidden);
};
function viewScratch(href, title) {
  const out = new URL(href, location.href); out.searchParams.set("bare", ""); // a tab, not the viewer again (server.py)
  $("viewer-out").href = out; paintPublish({}); // till its folder's answer (checkUpdate); a "Ready" push's link names no title, a pane's link only its URL: the folder, till findMaker
  title = !title || /^\w+:\/\//.test(title) ? viewedFolder() || "Scratch page" : String(title);
  text($("viewer-title"), title);
  viewerFrame(href, title);
  viewer.showModal(); viewer.focus(); paintPins(pins); loadPins(); findMaker(href); // cached now, then as stored: a slot freed meanwhile
  const { pathname, search, hash } = new URL(href), to = formatHash({ ...parseHash(location.hash), open: pathname + search + hash });
  // The URL bar names the page; Back is the view it was opened from, still there under it. The same page, spelled otherwise (an old push link), is replaced.
  const how = scratchUrl(parseHash(location.hash).open, location.href) === href ? "replace" : historyMode(location.hash, to);
  // `viewer` keys that view's entry (the Navigation API), the way back past any moves in the frame.
  if (to !== location.hash.slice(1)) writeHash(to, how, how === "push" ? { ...history.state, viewer: globalThis.navigation?.currentEntry?.key || true } : history.state); // the view's own way back (fromCard) too
}
// Scratch pages pinned to the menu (GET/PUT /api/pins: the daemon keeps them, so every device
// shows the same): rows after the sidebar's nav, and a Pinned group in the phone's ☰, whose rows
// press the sidebar's as its others do. Each opens in the viewer, as the gallery's cards do. Its
// icon is the meta.json "icon" only when the app ships that Lucide glyph: never a page's markup.
let pins = [];
const pinGlyph = (name) => { name = String(name || "").replace(/-(\w)/g, (_, c) => c.toUpperCase()); return Object.hasOwn(LUCIDE, name) ? name : "fileText"; };
const viewedFolder = () => { try { return decodeURIComponent(new URL($("viewer-out").href).pathname.split("/")[2] || ""); } catch { return ""; } };
function paintPins(list) {
  pins = list;
  html($("sb-pins"), list.map((p) => `<a id="pin-${esc(p.name)}" class="icon-button" href="/scratch/${esc(p.href)}" title="${esc(p.title)}" aria-label="${esc(p.title)}">${licon(pinGlyph(p.icon))}</a>`).join(""));
  html($("drawer-pins"), recentList("Pinned", list.map((p) => `<button type="button" data-via="pin-${esc(p.name)}">${licon(pinGlyph(p.icon))}<span>${esc(p.title)}</span></button>`)));
  // The viewer's Pin: for a folder of scratch (an archived page's link is under .archive/).
  const folder = viewedFolder(), on = list.some((p) => p.name === folder), full = !on && list.length >= 6;
  $("viewer-pin").hidden = !folder || folder.startsWith(".");
  const get = new URL($("viewer-out").href || location.href); get.searchParams.set("download", 1);
  Object.assign($("viewer-get"), { hidden: !folder, href: get.href }); // a navigation, not <a download>: iOS's standalone PWA saves it
  const pinTitle = full ? "Six pins at most: unpin one first" : on ? "Unpin from the menu" : "Pin to the menu";
  Object.assign($("viewer-pin"), { disabled: full, title: pinTitle, ariaLabel: pinTitle }).setAttribute("aria-pressed", on);
  html($("viewer-pin"), licon("pin") + `<span>${on ? "Pinned" : "Pin"}</span>`); // the label only where it fits (style.css)
  html($("viewer-get"), licon("download"));
}
const loadPins = () => request("/api/pins").then(paintPins, () => {});
// Every scratch page's link in the app (a pin, a recent page, a pane's Links, a card's ask) opens
// in the viewer, over the view it is on, as the gallery's own pages do. Not the viewer's own way out to a tab, nor a click handled already (the
// drawer's, which shuts first).
const viewLink = (a) => viewScratch(a.href, a.title || a.firstChild.textContent);
const scratchLink = (a) => !!scratchUrl(a?.href, location.href);
addEventListener("click", (e) => { const a = e.target.closest?.("a"); if (!e.defaultPrevented && !["viewer-out", "viewer-get"].includes(a?.id) && scratchLink(a)) inApp(() => viewLink(a))(e); });
// One save at a time: each reads the list the one before it wrote, so none drops another's pin.
let pinSave = Promise.resolve();
$("viewer-pin").onclick = () => {
  const folder = viewedFolder();
  pinSave = pinSave.then(async () => {
    try { // from the pins as they are now: one deleted since the last read would fail the write
      const names = (await request("/api/pins")).map((p) => p.name);
      await request("/api/pins", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(names.includes(folder) ? names.filter((n) => n !== folder) : [...names, folder]) });
      paintPins(await request("/api/pins"));
    } catch (e) { $("viewer-pin").title = `Could not save the pin: ${e.detail || e.message}`; }
  });
};
const recentScratch = liveRecent(() => request("/api/recent"), (recent) => {
  opened = recent.panes; paintRecent();
  const rows = recentList("Recent scratch", recent.scratch.map((s) => scratchRow(s, licon("images"))));
  for (const id of ["drawer-scratch", "sb-recent"]) html($(id), rows);
}); // the ☰ drawer's Recent (paintRecent, below), defined ahead of its first read here
function loadRecent() { recentScratch.load(); }
for (const load of [loadPins, loadRecent]) { addEventListener("focus", load); load(); } // another device's pin, or a page opened there, shows once this one is back
// The agent that made the page is messaged from the viewer's own footer, never from the
// sandboxed page: its open pane as the server finds it (scratch.maker), that incarnation only,
// or the one the user moved the page to with the To chip. A Composer per pane, sent through
// compose() like the pane's footer and a sidebar Reply.
// Its answer may wait for the search for the page's author (scratch.maker), up to two minutes on a busy machine.
// While its conversation is being reopened the answer is `waking`, each under the tunnel's cap on a request: ask again.
async function makerOf(folder, query = "", timeout = 180000) {
  let to; do to = await request(`/api/scratch/${folder}/pane${query}`, {}, timeout); while (to.waking);
  return to;
}
async function findMaker(href) {
  viewerTo = moving = viewerIcon = null; paintViewerForm(); paintTab(); text($("viewer-status"), ""); const frame = viewer.querySelector("iframe");
  const url = new URL(href), [, , top, ...rest] = url.pathname.split("/"); // the page and query it opened at
  const archived = top === ".archive", [folder, ...view] = archived ? rest : [top, ...rest]; // archived: its title, no pane
  const at = folder ? { folder: decodeURIComponent(folder), view: view.join("/") + url.search + url.hash } : {};
  if (viewerDrafts.get(pageKey(at))?.unsent("")) useMaker(at); // a draft of its own shows now; Send waits for its pane
  // A 503 is a daemon still starting (no panes yet to find the maker in): asked again, not "no pane".
  const ask = () => makerOf(folder, archived ? "?archived=1" : "").catch((e) => e.status === 503 && viewer.querySelector("iframe") === frame ? new Promise((r) => setTimeout(r, 2000)).then(ask) : {});
  const to = folder ? { ...await ask(), ...at } : {};
  if (viewer.querySelector("iframe") !== frame) return; // another visit meanwhile, if to the same page
  if (to.title) text($("viewer-title"), to.title); // the gallery's: meta.json's, or the page's <title>
  const own = folder && viewerDrafts.get(pageKey(at));
  if (own?.page && to.title) own.page.title = to.title; // a draft begun before it came
  viewerIcon = to.icon; paintTab();
  if (frame.loads > 1) return; // it navigated
  if (!to.about) { // it names no pane or no sendable folder; a draft of its own still shows, to copy
    if (viewerDrafts.get(pageKey(to))?.unsent("")) { useMaker({ folder: to.folder, view: to.view }); text($("viewer-status"), TAKES_NONE); }
    return;
  }
  shotChip(true); useMaker(to);
}
// A Composer per pane, and one per folder while it has none (the box stays, to type before
// picking). What this visit's box shows follows where its messages go (a pane picked, or
// closed), unless a draft there has text of its own. A composer mid-send (viewerSent) is empty
// but counts as typed: a failed send puts its message back there (compose), so it is carried
// and never replaced, and the message comes back in the box on screen. Which draft a folder's
// box last showed (viewerShown, the composer itself: folders share a pane's) outlives the visit: a pane that closes while the viewer is shut
// hands its draft over when the page is next opened.
const viewerDraft = (key) => viewerDrafts.get(key) || viewerDrafts.set(key, new Composer(function (typed) { viewerEdited(this, typed); }, (m) => text($("viewer-status"), m), { id: "viewer-reply", limit: () => uploadLimit(viewerTo?.pane) })).get(key);
function viewerCarry(key) {
  const own = `scratch:${viewerTo.folder}`, typed = viewerShown.get(viewerTo.folder), from = [...viewerDrafts].find(([, value]) => value === typed)?.[0]; // under whatever key it went since
  const holds = (value) => value && (value === viewerSent || value.segments().length);
  if (from && from !== key && (from === own || !/^(scratch|page):/.test(from)) /* not another folder's */ && holds(typed) && !holds(viewerDrafts.get(key))) { viewerDrafts.set(key, typed); viewerDrafts.delete(from); }
  viewerShown.set(viewerTo.folder, viewerDraft(key));
  return viewerShown.get(viewerTo.folder);
}
function useMaker(to) {
  viewerTo = to; text($("viewer-prefix"), to.about); paintViewerForm(); // the line the server opens a send with
}
// The To chip: every open agent pane, named as the gallery's cards name them (scratch.where).
// Picking one moves the page there, for every device, until that pane closes. The chip names
// the pick at once; Send waits for the move, and only the latest pick lands, and only on the
// visit it was made from (a failed one puts the chip back). Resume, offered when that pane has
// closed and its conversation is known, reopens it and answers the same way, with the pane it is in now.
let moving = null, moveSave = Promise.resolve(); // saved in the order picked, as pins are
const paintMove = headerPicker($("viewer-move"));
$("viewer-move-picker").ontoggle = (e) => e.target.querySelector(":checked")?.scrollIntoView({ block: "nearest" });
const paneWhere = (p) => { const name = paneName(p); return name.startsWith(`${p.session}:`) ? name : `${p.session}:${name}`; };
// Only binding PUTs queue on moveSave: a lookup or Resume never holds up a pick behind it.
// `key`: the picked pane's, which the chip shows while it saves.
async function moveTo(ask, failure, queued, key) {
  const out = $("viewer-out").href, folder = encodeURIComponent(viewerTo.folder), send = () => ask(folder);
  const move = moving = queued ? (moveSave = moveSave.catch(() => {}).then(send)) : send();
  move.key = key;
  paintViewerForm();
  let failed; const to = await move.catch((e) => { failed = e; });
  // A later pick, another visit, or the page navigated (a page in progress reloading is the same visit: viewerFrame).
  if (moving !== move || !viewer.open || $("viewer-out").href !== out || viewer.querySelector("iframe")?.loads > 1) return;
  moving = null; text($("viewer-status"), to ? "" : `${failure}: ${failed.detail || failed.message}`);
  if (to) useMaker({ ...viewerTo, ...to }); else paintViewerForm();
}
$("viewer-move").onchange = () => {
  const p = panes.find((q) => viewerKey(q) === $("viewer-move").value);
  if (p && viewerTo?.folder) moveTo((folder) => request(`/api/scratch/${folder}/pane`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ pane: p.pane_id, birth: p.birth }) }), "Could not move the page", true, viewerKey(p));
};
$("viewer-resume").onclick = () => {
  text($("viewer-status"), "Resuming its conversation…");
  const { session } = viewerTo;
  if (!moving) moveTo(async (folder) => {
    await request(`/api/scratch/${folder}/resume?session=${encodeURIComponent(session)}`, { method: "POST" }, NO_TIMEOUT);
    const to = await makerOf(folder); // once its agent is at its prompt
    if (!to.pane) throw new Error("it came back in no pane this page can confirm. Choose one.");
    return to;
  }, "Could not resume its conversation");
};
// The page as the user sees it goes with each send unless they take it off: the server draws it
// (the sandboxed frame can't be read from here) at the frame's size (as last seen without the
// keyboard, which shrinks it) for its width, whole, at the screen's pixel ratio, and the
// theme the frame is shown in (its color-scheme, which a page's prefers-color-scheme follows),
// and attaches it as a pasted image.
const shotChip = (on) => { $("viewer-shot").setAttribute("aria-pressed", on); text($("viewer-shot"), on ? "Screenshot attached ✕" : "Attach screenshot"); };
$("viewer-shot").onclick = () => shotChip($("viewer-shot").getAttribute("aria-pressed") !== "true");
let viewerSize = "";
const viewerShot = () => $("viewer-shot").getAttribute("aria-pressed") === "true" && `${viewerSize || `${innerWidth}x${innerHeight}`}@${Math.min(3, Math.round(devicePixelRatio) || 1)}${getComputedStyle(viewer).colorScheme.includes("dark") ? " dark" : ""}`;
const viewerKey = (p) => `${p.pane_id}@${p.birth}`; // a pane recycled under its id is another agent, with no draft
// A draft the Reload sheet was tapped for is its page's own from then on: the box shows it there,
// whatever pane the page goes to now (or none), and it mixes with no other draft. One kept so
// already is put by; the sheet lists it too.
const TAKES_NONE = "This page takes no messages now. Copy your draft to send it elsewhere.";
const viewerEdited = (value, typed) => { // `page`: where it was last typed in, not merely shown, or put back by a failed send
  text($("viewer-status"), "");
  if (typed && viewerTo) value.page = viewedPage();
  paintViewerForm();
};
const pageKey = (to = viewerTo) => `page:${to.folder}/${to.view}`; // the same archived or not
const viewedPage = () => ({ key: pageKey(), href: viewer.querySelector("iframe").src, title: $("viewer-title").textContent });
function bringDraft(value) {
  const { key } = value.page, kept = viewerDrafts.get(key);
  if (kept === value) return;
  for (const [k, v] of viewerDrafts) if (v === value) viewerDrafts.delete(k);
  if (kept) { let by = `${key} `; while (viewerDrafts.has(by)) by += " "; viewerDrafts.set(by, kept); }
  viewerDrafts.set(key, value);
}
// What the box holds: such a draft, till it is emptied and the box shows another, else the pane's.
const viewerValue = (p) => {
  const own = viewerDrafts.get(pageKey());
  return own && (own.unsent("") || $("viewer-form").contains(own.editor)) ? own : viewerCarry(p ? viewerKey(p) : `scratch:${viewerTo.folder}`);
};
const viewerPane = () => panes.find((p) => p.pane_id === viewerTo?.pane && p.birth === viewerTo.birth);
// Why Send can't go now ("" when it can): the greyed look and what a tap on it says.
const NO_PANE = "Choose a pane in the To chip first.";
const viewerWhy = (p) => {
  if (!p) return viewerTo.about ? NO_PANE : TAKES_NONE;
  if (moving) return "Checking where this page goes…";
  if (sending) return "Still sending the last message…";
  if (p.secret) return "This pane is asking for a password: open it to answer.";
  const value = viewerValue(p), segments = value.segments();
  if (value.loading) return "Loading pasted image…";
  return tooManyFiles(segments, value.max) || (!segments.length ? "Nothing to send yet." : "");
};
function paintViewerForm() {
  const p = $("scratch-viewer").open && viewerPane(), form = $("viewer-form"); // render() may run before `viewer` is defined
  form.hidden = !($("scratch-viewer").open && viewerTo); // not a page messages can go from
  if (form.hidden) return;
  for (const id of ["viewer-about", "viewer-shot", "viewer-send"]) $(id).hidden = !viewerTo.about; // a page that takes no messages
  const chip = moving?.key || (p ? viewerKey(p) : "");
  html($("viewer-move"), (chip ? "" : '<option value="">Choose a pane</option>') + panes.filter((q) => (AGENT_TOOLS.has(q.tool) && !onPeer(q)) || q === p).map((q) => `<option value="${esc(viewerKey(q))}">${esc(paneWhere(q))}</option>`).join(""));
  $("viewer-move").value = chip; paintMove();
  $("viewer-to").hidden = !p;
  $("viewer-resume").hidden = !!p || !viewerTo.session;
  if (p) viewerTo.lost = null; // seen: its closing is asked about
  else if (viewerTo.pane && !moving && viewerTo.lost !== viewerTo.pane) { viewerTo.lost = viewerTo.pane; moveTo((folder) => makerOf(folder), "Could not check where this page goes"); } // it closed (a transcript search can take a minute: findMaker): who has the page now, or Resume
  const value = viewerValue(p), { editor } = value, frame = $("scratch-viewer").querySelector("iframe"), quote = p && !p.secret && frame?.quote;
  $("viewer-quote").hidden = !quote; text($("viewer-quote"), `Quote ${quote}`);
  if (frame) value.page ||= viewedPage();
  if (!form.contains(editor)) { form.querySelector("#viewer-reply")?.remove(); $("viewer-send").before(editor); }
  editor.dataset.placeholder = "Message…"; editor.setAttribute("aria-label", p ? `Message ${paneWhere(p)}` : "Message"); // the chip above names it
  editor.contentEditable = String(!p?.secret); // a password goes in the pane's own field, never here
  // No pane found, or it has closed: the chip picks one, and Send says so.
  if (p) $("viewer-to").href = "#" + formatHash({ pane: p.pane_id }); // the pane it goes to, a tap away
  block($("viewer-send"), viewerWhy(p), sending);
  // Last, so the size is the frame's beside the finished box (read now, it lays out).
  if (frame?.clientHeight && !document.documentElement.classList.contains("editing")) viewerSize = `${frame.clientWidth}x${frame.clientHeight}`;
}
// What is selected on the page (scratch_markdown.OUT), quoted into the message at a tap: the
// agent finds the sentence by its words, so nothing else about it is kept.
$("viewer-quote").onclick = () => {
  const frame = viewer.querySelector("iframe"); // a reload since may have dropped it
  if (frame?.quote) viewerValue(viewerPane()).insert(document.createTextNode(frame.quote));
  if (frame) frame.quote = "";
  paintViewerForm();
};
$("viewer-to").onclick = inApp(() => navigate(viewerTo.pane)); // its URL names no page, which closes the viewer (route)
$("viewer-form").onsubmit = async (event) => {
  event.preventDefault();
  const p = viewerPane(), why = viewerWhy(p);
  if (why) return text($("viewer-status"), why);
  // Where the page goes now: another device may have moved it since this visit asked.
  const href = $("viewer-out").href, to = viewerTo, check = moving = makerOf(encodeURIComponent(to.folder), "", REQUEST_TIMEOUT_MS).catch(() => null);
  const now = await check;
  if (moving !== check || viewerTo !== to || !viewer.open) return; // a pick since, or another visit (findMaker and a navigation reset viewerTo)
  moving = null;
  if (!now) return text($("viewer-status"), "Could not check where this page goes. Your message is kept: send again.");
  if (viewerKey({ pane_id: now.pane, birth: now.birth }) !== viewerKey(p)) { useMaker({ ...viewerTo, ...now }); return text($("viewer-status"), "This page was moved: check the To chip, then send again."); }
  const value = viewerSent = viewerValue(p);
  if (value.loading) { viewerSent = null; return text($("viewer-status"), "Loading pasted image…"); }
  const sent = await compose(p.pane_id, value, p.birth, { scratch: viewerTo.folder, ...viewerShot() && { shot: viewerShot(), view: viewerTo.view } });
  viewerSent = null;
  // Only on the visit it was sent from, and "Sent" not over a next draft typed meanwhile.
  if (viewer.open && $("viewer-out").href === href) text($("viewer-status"), sent === null ? "Held" : !sent ? compose.why : value.segments().length || value.loading ? "" : "Sent");
};
enterSubmits($("viewer-form"), (target) => $("viewer-form").contains(target) && target.closest("#viewer-reply"));
$("close-viewer").onclick = () => viewer.close();
// The ask, in the app's own sheet outside the frame, where the page can neither draw nor tap:
// the exact line, the pane by name, agent and session (and window, if another reads the same),
// and the page that asked. Only a tap here sends it, through the composer's path, and the user
// stays on the page. Send waits
// half a second, so a tap already in flight when the sheet appears can't land on it. There is
// no "don't ask again": a silent send is what an injected page would want.
// `picked` offers another pane, for the app's own asks only (a page names its one), and is told it.
let sendReady;
// Choices to pick from take keys, not a line: Enter would act on whichever is selected. Snoozed, they still do.
const takesKeys = (pane) => rawNeedsYou(pane) && (pane.question?.answer_style ?? "text") !== "text";
const paintSendTo = headerPicker($("send-to"));
function askSend(ask, by = new URL($("viewer-out").href).pathname, picked = null) {
  if (!ask) return;
  const { text: line, asked, birth, changed } = ask, go = $("send-go"), to = $("send-to");
  let pane, name, picks;
  // What the page was made for holds of the pane it named, not of another chosen here.
  const made = (p) => p.pane_id === ask.pane?.pane_id ? { asked, birth } : {};
  const aim = (p) => { // at nobody yet, when `picked` is to say who
    pane = p; name = p && paneName(p); picks = !!p && takesKeys(p);
    const why = p && p.pane_id === ask.pane?.pane_id && changed;
    text($("send-what"), p ? `Send "${line}" to ${name}?` : `Send "${line}" to which session?`);
    text($("send-where"), `${p ? `${[`${p.tool} in ${p.session}`, twinWindow(p, panes)].filter(Boolean).join(", ")}. ` : ""}Asked by ${by}.`);
    $("send-edit").disabled = !p;
    text($("send-edit"), picks ? "Open the pane" : "Edit in composer");
    show("send-changed", !!why || picks);
    text($("send-changed"), picks ? "It is showing choices to pick from, which a typed line can't answer. Pick one in the pane." : why ? `${why} Look at the pane before you send.` : "");
    go.disabled = true; clearTimeout(sendReady); if (p && !picks) sendReady = setTimeout(() => { go.disabled = false; }, 500);
  };
  aim(ask.pane);
  $("send-to-picker").hidden = !picked;
  if (picked) {
    html(to, (pane ? "" : '<option value="">Choose a session</option>') + panes.filter((p) => AGENT_TOOLS.has(p.tool)).sort(newestFirst).map((p) => `<option value="${esc(viewerKey(p))}">${esc(paneWhere(p))}</option>`).join(""));
    to.value = pane ? viewerKey(pane) : ""; paintSendTo();
    to.onchange = () => { const p = panes.find((q) => viewerKey(q) === to.value); if (p) { picked(p); aim(p); } };
  }
  go.onclick = async () => { // still the same agent pane it named (the feed moved on meanwhile), and bound to it
    $("send-dialog").close();
    const now = sendIntent({ intent: "send", pane: pane.pane_id, text: line, ...made(pane) }, panes);
    if (!now || now.pane.birth !== pane.birth) return notice(`${name} changed since you were asked. Nothing was sent.`);
    if (takesKeys(now.pane) || questionKey(now.pane.question) !== questionKey(pane.question)) return askSend({ ...now, changed: `${now.changed} What it asks changed after you tapped.`.trim() }, by, picked); // it moved on while the sheet was up: look again
    sent(pane, line);
  };
  $("send-edit").onclick = () => { $("send-dialog").close(); navigate(pane.pane_id, "summary", picks || takesKeys(panes.find((p) => p.pane_id === pane.pane_id) || pane) ? {} : { draft: line }); };
  $("send-dialog").showModal();
}
// Send `line` to `pane`: still the same agent pane it named (the feed moved on meanwhile), and bound to it.
async function deliver(pane, line) {
  const now = sendIntent({ intent: "send", pane: pane.pane_id, text: line }, panes, 4000), name = paneName(pane);
  if (!now || now.pane.birth !== pane.birth) return notice(`${name} changed since you were asked. Nothing was sent.`);
  return sent(pane, line);
}
async function sent(pane, line) {
  if (!await compose(pane.pane_id, { segments: () => [{ text: line }], replace() {} }, pane.birth)) return;
  prs.refresh(); prEntries.forget(); // a merge sent shows as Merging at once, wherever its PR is
  notice(`Sent to ${paneName(pane)}.`, 8000, ["Open the pane", () => navigate(pane.pane_id), `#${hashFor(pane.pane_id)}`]);
}
$("send-cancel").onclick = () => $("send-dialog").close();
// The page leaves the URL: Back to the view it was opened from when the viewer added the entry, else
// replaced. Straight to that view's entry, over the page's own moves in its frame (each adds an entry, unseen from here);
// without the Navigation API a Back may land on one, still naming the page, so it is replaced then.
// Not a close queued before a reopen.
const unview = () => viewer.open || !parseHash(location.hash).open || writeHash(formatHash({ ...parseHash(location.hash), open: null }));
viewer.addEventListener("close", () => {
  if (viewer.open) return; viewer.querySelector("iframe")?.remove(); paintTab(); // the view's again, whether or not a route follows
  const back = parseHash(location.hash).open && history.state?.viewer;
  if (!back) return unview();
  if (globalThis.navigation?.entries().some((e) => e.key === back)) navigation.traverseTo(back); else history.back();
  setTimeout(unview, 300);
});
// A card's view: its head over `node`, built once a visit (route() empties #dash-page).
function cardView(title, node) {
  if (!$("dash-page").contains(node)) $("dash-page").replaceChildren(pageHead(title, licon, closePage), node);
  return node;
}
// Plan usage is cached by the server; a minute is fresh enough. As it is for the Digest's card,
// there once its writer has run. Until then its summary is a 404, which the console logs
// however it is caught: so one that came back is asked for again only by a reload.
async function refreshCached(force) {
  if (!force && Date.now() - cachedAt < 60000) return;
  cachedAt = Date.now(); usagePast = page === "usage" && usageDays();
  const seq = ++cachedSeq;
  // The accounts with the meters, not after: drawn before them, several accounts' meters
  // stand as one tall grid for a moment before folding into their strip.
  const [d, w, u] = await Promise.allSettled([noDigest ? null : request("/scratch/digest-daily/summary.json").then(digestHtml), noDigest ? null : fetch($("digest-weekly").href, { method: "HEAD", signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) }),
    request(usagePast ? `/api/usage?past=${usagePast}` : "/api/usage"), accounts.refresh()]);
  if (seq !== cachedSeq) return; // a forced fetch overlapped this one: only the latest answers land
  noDigest ||= d.reason?.status === 404;
  if (d.value) html($("digest-body"), d.value); // unread or unreadable: no card
  show("digest-card", d.value); show("digest-weekly", w.value?.ok);
  if (u.status === "fulfilled") {
    ({ accounts: usage = [], now: usageAt } = u.value); usageClock = readingClock(usageAt);
  }
  paintUsage(); render();
}

// The tab's title and icon: the view's, or the scratch viewer's page over it.
function paintTab() {
  const viewing = $("scratch-viewer").open && { title: $("viewer-title").textContent, glyph: pinGlyph(viewerIcon) };
  const tab = { pane: active, page, dashboard: dashboardVisible(), filter, viewing };
  document.title = tabTitle(tab, panes, panes.filter(asks).length, host);
  paintTabIcon(tabIconKey(tab, panes, asks, awayPane === active));
}
function render() {
  paintViewerForm(); // its pane may have closed, or a send started or ended
  const pane = panes.find((p) => p.pane_id === active);
  keepSession(document.hidden ? "" : pane?.session || "");
  const inPane = !!active;
  // Once state has shown us the launched pane the grace record is spent — wherever the
  // user happens to be looking. Keyed on the pane list, not on `active`: a launch the
  // user navigated away from before the first poll would otherwise keep its exemption,
  // and coming back to that pane after it had exited would find it still held on screen
  // by its own birth. Presence is imperfect evidence when tmux recycles an id — see the
  // note at the eviction below; it is the only evidence the client has.
  if (launched && panes.some((p) => p.pane_id === launched.id)) launched = null;
  // On a wide screen the list never leaves, so it is not "list OR pane" any more:
  // the sidebar stays up (filters live in it, so the tab bar is phone-only), and Back
  // has nothing to go back TO — the sidebar it would return you to is already there.
  // The brand keeps its slot for the same reason. Narrow is unchanged.
  const wide = WIDE.matches;
  if (document.hidden && pane && isRunning(pane)) awayPane = active;
  paintTab();
  show("sessions", (!inPane && !dashboard) || wide); show("list-nav", !inPane && !wide);
  const list = !inPane && !dashboard; // a phone's list screen: the only one with search and sort
  show("brand", wide || !list); show("find", wide || list);
  const named = !wide && dashboard && !page; // a phone's Dashboard: its pill names the view, as a card's view does (style.css)
  $("brand").classList.toggle("view-name", named); $("brand").lastChild.textContent = named ? "Dashboard" : "tmux-rc";
  // A phone's title heads the overview and scrolls off under the bar, as Gmail's subject does;
  // its terminal has no overview, so the bar carries the title and its line, as a wide header does.
  const head = $("pane-title").parentElement, headTo = wide || view === "terminal" ? $("heading") : $("overview");
  if (head.parentElement !== headTo) headTo === $("heading") ? $("back").after(head) : headTo.prepend(head);
  show("back", inPane && !wide); show("close-pane", wide); show("heading", inPane); show("detail", inPane);
  // The main column is never blank on a wide screen: with no pane chosen it answers the
  // question the sidebar cannot, which is what the whole fleet is doing right now.
  show("landing", dashboardVisible()); show("landing-main", !page); show("dash-page", !!page);
  show("graph-card", panes.length > 0); show("graph-nav", panes.length > 0); // and its ☰ row with it, wherever the app is
  show("divider", wide); show("fleet", wide); show("fleet-handle", wide);
  detailRect = null; // shown or hidden just now
  renderList();
  if (!inPane) { if (dashboardVisible()) renderLanding(); return; }
  // The pane you were looking at is gone (you sent Ctrl-D, or it closed on the host).
  // Leaving you on it is a dead end: the header reads "Pane unavailable", the terminal
  // still shows the last frame, and every key is disabled — nothing to do but hit back.
  // Go back to the list instead, and only once the daemon is authoritative: `booted`
  // false means the inventory is still loading (startup, or a restart), where an absent
  // pane means "not yet", not "gone". Draft text is preserved by pruneDrafts.
  // ...unless the app itself created this pane moments ago and state has yet to catch up,
  // which is "not yet" too — see awaitingLaunch for why that is a deadline. Once the pane
  // HAS been seen the record is spent: a window that opens and then closes inside the
  // grace is an ordinary death, and must not be held on screen by its own birth.
  // Presence is the only evidence the clearing above has, and it is imperfect: tmux
  // recycles pane ids, so a launch that reuses one can match the previous occupant's
  // entry in a state poll that predates it, ending the grace early and showing the dead
  // card for a tick. Telling the two apart needs a birth token in /api/state that the
  // endpoint can echo back — a schema change, not a client fix, and not worth it for a
  // window this narrow: it costs a stale card until the next poll, and the next poll is
  // what it was waiting for anyway.
  // Has the daemon's word on this pane settled? Every "it's gone" wording below turns on
  // this rather than on `booted` alone, so the grace reads as "still loading" throughout
  // instead of announcing the pane unavailable on a screen we are deliberately holding.
  // A peer's pane waits on that machine's inventory too (peers.py machines: booted).
  const settled = booted && peerAt(active)?.booted !== false && !awaitingLaunch(launched, active, Date.now(), staleFor(active));
  if (settled && loaded && !pane) { leaveMissingPane(active); return; }
  text($("pane-title"), (pane && paneName(pane)) || (settled ? "Pane unavailable" : "Loading pane"));
  show("pin-pane", !!pane);
  html($("pin-pane"), `${licon("pin", 18)}<span>${pane?.pinned ? "Unpin" : "Pin"}</span>`);
  // Expunge is offered only where it can work: a Claude Code or Codex pane (the server refuses the rest anyway).
  for (const id of ["expunge-rule", "expunge-pane"]) show(id, ["claude", "codex"].includes(pane?.tool));
  const waitingUser = !!pane && rawNeedsYou(pane), snoozedPane = !!pane && isSnoozed(pane);
  show("snooze-pane", waitingUser);
  html($("snooze-pane"), `${licon("clock", 18)}<span>${snoozedPane ? "Wake" : "Snooze…"}</span>`);
  // Which account it runs on, when that needs saying: first on a phone, which ellipsizes the end.
  const account = pane && accounts.badge(pane.pane_id);
  show("move-pane", !!pane && accounts.moveTargets(pane).length > 0);
  html($("move-pane"), `${licon("users", 18)}<span>Move to another account…${account ? `<small class="acct-on">Now on ${account}</small>` : ""}</span>`);
  show("move-agent", !!pane && !onPeer(pane) && AGENT_TOOLS.has(pane.tool));
  html($("move-agent"), `${licon("bot", 18)}<span>Send to another agent…</span>`);
  markEnding($("detail"), pane);
  text($("pane-location"), pane ? [sessionOf(pane), pane.window_name || pane.pane_id].filter(Boolean).join(" / ") : "Waiting for session state");
  if (account) $("pane-location").insertAdjacentHTML(wide ? "beforeend" : "afterbegin", wide ? ` · ${account}` : `${account} `);
  for (const id of ["pane-title", "pane-location"]) $(id).title = $(id).textContent; // both ellipsize: hover shows the full text
  // Another machine's pane: its chip after the place ("qs / Claude · lab"), the title naming it whole.
  const peer = pane && machineChipOf(pane.pane_id);
  if (peer) { $("pane-location").insertAdjacentHTML("beforeend", ` · ${peer}`); $("pane-location").title = `${pane.session} / ${pane.window_name || pane.pane_id}`; }
  $("heading").dataset.title = $("pane-title").textContent; // a phone's bar shows it once the title is out of sight
  $("detail").dataset.layout = effectiveLayout();
  // Each choice carries a line on what it shows and, wide, a wireframe of it (LAYOUT_THUMBS).
  const layouts = [["summary", "Overview", "The overview alone"], ["terminal", "Terminal", "The terminal alone"]];
  if (wide) layouts.unshift(["auto", "Auto", "Side by side or stacked, to fit"], ["side", "Side by side", "Terminal, overview to its right"], ["stack", "Overview above", "Overview over the terminal"]);
  const picker = $("review-layout");
  if (picker.options.length !== layouts.length) picker.replaceChildren(...layouts.map(([value, label, hint]) => {
    const option = Object.assign(new Option(label, value), { title: hint });
    option.dataset.thumb = LAYOUT_THUMBS[value];
    return option;
  }));
  picker.value = wide && !focusChoice() ? reviewLayout : view;
  refreshViewPicker();
  $("mobile-view-toggle").querySelectorAll("button").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.view === view));
  });
  show("review-divider", reviewing());
  const toggle = $("overview-toggle");
  $("detail").toggleAttribute("data-folded", overviewFolded);
  show("overview-toggle", effectiveLayout() === "side");
  toggle.setAttribute("aria-expanded", String(!overviewFolded));
  toggle.title = toggle.ariaLabel = overviewFolded ? "Show overview" : "Hide overview";
  html(toggle, licon(overviewFolded ? "panelRightOpen" : "panelRightClose", 18));
  show("overview", overviewVisible()); show("terminal", terminalVisible());
  sizeReview(false);
  if (wide) sizeFleet();
  text($("activity"), pane ? badgeOf(pane).label : settled ? "Unavailable" : "Loading");
  $("activity").className = `badge ${pane ? badgeOf(pane).cls : "unknown"}`;
  text($("tool"), pane?.tool || "");
  const missing = loaded && !pane ? (settled ? "This pane is no longer available." : "Reading terminal sessions...") : panePending(pane) ? "Summarizing…" : "Waiting for activity...";
  const headline = paneHeadline(pane) || missing;
  $("status-line").classList.toggle("pending", !paneHeadline(pane) && panePending(pane));
  html($("status-line"), linkifyText(headline));
  const summary = pane?.session_summary && pane.session_summary !== headline ? pane.session_summary : "";
  html($("session-summary"), linkifyText(summary)); show("session-summary", !!summary);
  const elapsed = pane?.working?.elapsed ?? pane?.elapsed;
  const tokens = pane?.working?.tokens ?? pane?.tokens;
  text($("metadata"), paneMeta(pane));
  const chips = [pane?.model, pane?.context_pct != null ? `${pane.context_pct}% context` : "", pane?.cost,
    elapsed, tokens ? `${tokens} tokens` : "",
    ...(Array.isArray(pane?.status_entries) ? pane.status_entries.slice(0, 4) : []),
    ({ "plan mode": "Plan mode", "accept edits": "Accept edits", "bypass permissions": "Bypass permissions" })[pane?.mode],
    pane?.agents ? `${pane.agents} agents` : ""].filter(Boolean);
  reconcile($("session-chips"), chips, (_, i) => i, () => document.createElement("span"), (node, value) => text(node, value));
  // A quota-blocked agy pane's reason, and a restart on gcloud ADC where a launcher sets it up.
  const next = quotaNext(pane && { ...pane, credits_off: accounts.creditsOff(pane.pane_id) }, usage);
  show("quota-next", !!(next?.why || next?.launcher)); show("quota-restart", !!next?.launcher);
  text($("quota-why"), next?.why || "");
  html($("quota-restart"), next?.launcher ? `${licon("power", 18)}<span>Restart on ${esc(next.launcher)}</span>` : "");
  $("quota-restart").onclick = async () => {
    try { await post("/api/windows", { session: pane.session, launcher: next.launcher, replace: [pane.pane_id, pane.birth] }); notice(`Restarting on ${next.launcher}.`, 4000); }
    catch (error) { notice(`Could not restart: ${error.detail || error.message}`, 6000); }
  };
  // The card holds a question's answers and a finished turn's offers alike.
  // A snoozed pane still shows its prompt and options here so you can answer or wake it.
  const asking = !!pane?.question && rawNeedsYou(pane), offers = offersOf(pane).filter(isCommand);
  const question = asking ? pane.question : null, options = answerOptions(question, pane);
  show("question", asking || waitingUser || offers.length > 0 || options.length > 0);
  text($("prompt"), question?.ask || question?.prompt || ""); $("prompt").dataset.kind = ASK_KINDS[question?.kind] || "";
  text($("question-items"), questionItems(question, options.map((o) => o.option)));
  // The widget's own rows, once and folded away: the restatement above is what to read.
  // Folded again for each new pane or command: an expanded one must not carry over.
  const command = $("question-command"), commandKey = `${active}\n${question?.context || ""}`;
  if (command._key !== commandKey) { command._key = commandKey; command.open = false; }
  command.hidden = !question?.context;
  text(command.lastChild, question?.context || "");
  const answered = pane && isAnswered(pane);
  $("question").classList.toggle("answered", !!answered);
  $("question").classList.toggle("snoozed", snoozedPane && !answered);
  show("snooze-bar", snoozedPane && !answered);
  if (snoozedPane && !answered) html($("snooze-text"), `${licon("clock", 15)}<span>${esc(snoozeUntilText(pane.snooze?.until))}</span>`);
  show("question-foot", waitingUser && !snoozedPane && !answered);
  show("answer-status", !!answered);
  text($("answer-status"), answered?.note || "");
  $("options").classList.toggle("stack", options.length > 3 || options.some((o) => o.option.length > 22));
  reconcile($("options"), options, (o) => `${active}:${question?.prompt}:${o.index}:${o.option}`, () => {
    const button = document.createElement("button");
    button.onclick = () => answer(active, button._option.option, button._option.index, !!button._option.offer);
    return button;
  }, (button, option) => {
    button._option = option; text(button, option.label || option.option); block(button, answered?.note || sendBlock({ sending }));
    button.classList.toggle("picked", picked(pane, option));
    markPick(button, !!option.pick || (!question?.pick && recommended(option.option))); // the agent's pick or its own mark, never a picker's cursor
  });
  // A command offer: its exact text once, folded to a row (a tap unfolds it), then Send it and Copy.
  reconcile($("offers"), offers, (o) => `${active}:${o}`, () => {
    const node = document.createElement("div"); node.className = "offer";
    node.innerHTML = `<button type="button" class="offer-text" aria-expanded="false"><code></code>${licon("chevronDown", 16)}</button>
      <div class="offer-choices"><button type="button">${licon("up", 18)}Send it</button><button type="button">${licon("clipboard", 18)}Copy</button></div>`;
    const [fold, send, copy] = node.querySelectorAll("button");
    fold.onclick = () => fold.setAttribute("aria-expanded", fold.getAttribute("aria-expanded") === "false");
    send.onclick = () => answer(active, node._offer, -1, true);
    copy.onclick = () => copyText(node._offer);
    return node;
  }, (node, value) => {
    node._offer = value; text(node.querySelector("code"), value);
    const send = node.querySelector(".offer-choices button"); block(send, answered?.note || sendBlock({ sending })); send.classList.toggle("picked", picked(pane, { option: value, index: -1 }));
  });
  const offerFolds = [...$("offers").querySelectorAll('[aria-expanded="false"]')].map((fold) => [fold, fold.firstChild.scrollWidth <= fold.firstChild.clientWidth]);
  for (const [fold, fits] of offerFolds) fold.classList.toggle("fits", fits);
  renderFresh(pane);
  report(pane, $("pane-summary").hidden);
  renderTasks(pane);
  renderRichContent(pane);
  updateComposer();
  if (pane && linked) { offerDraft(active, linked); linked = null; }
  if (pane && overviewVisible()) loadEvents(pane);
}

// A card's link chip: a real <a>, so a long press offers the system's own link menu, and a
// Copy link button beside it, so a link (a sign-in, say) can be opened in another browser
// even where that menu is missing (a home-screen app). A scratch page's leads with the scratch
// icon, as in Recent scratch; its words go in the <span>.
function linkPair(href) {
  const pair = document.createElement("span"), anchor = document.createElement("a"), copy = document.createElement("button");
  pair.className = "link-pair";
  Object.assign(anchor, { href, target: "_blank", rel: "noopener noreferrer", innerHTML: `${scratchUrl(href, location.href) ? licon("images", 14) : ""}<span></span>` });
  Object.assign(copy, { type: "button", className: "icon-button link-copy", title: "Copy link", innerHTML: licon("copy", 16) });
  copy.setAttribute("aria-label", "Copy link");
  copy.onclick = (event) => { event.stopPropagation(); copyHere(copy, href, "copy"); };
  pair.append(anchor, copy);
  return pair;
}

// Copy `value` and say so in place, not in a banner: `el`'s icon turns to a check a moment.
function copyHere(el, value, icon) {
  const swap = (name) => { el.querySelector("svg").outerHTML = licon(name, 16); };
  copyText(value, () => { swap("check"); text($("copied"), "Copied to clipboard."); setTimeout(() => { swap(icon); text($("copied"), ""); }, 1500); });
}

// One tappable link row: the Links list's, and the one leading a question's card (with a
// chevron). A tap opens it; a long press gives the system's own link menu (Copy Link, Open).
// A page's row leads with its thumbnail; a PR's or a page's ends with its state. A PR there is
// something to open on is its entry instead (pr-entry.js): what is known of it, else the lines
// in `changes` (prChanges). A PR a question asks about is always an entry: a box is an answer.
function renderLinks(el, links, chevron = false, changes = {}) {
  const facts = new Map(links.map((link) => [link, /\/pull\/\d+$/.test(link.href) && prEntries.entry(link, el.id === "ask-link" ? {} : changes[link.href], paneUrl(active, "prs"))]));
  reconcile(el, links, (link) => `${facts.get(link) ? "pr:" : ""}${link.href}`, (link) => {
    if (facts.get(link)) return document.createElement("article");
    const anchor = document.createElement("a");
    anchor.className = "link-row"; anchor.target = "_blank"; anchor.rel = "noopener noreferrer";
    // The title stays first: a scratch row opens in the viewer under it (viewLink).
    anchor.innerHTML = '<span></span><small></small><img alt="" loading="lazy" hidden><b class="link-state" hidden></b>' + (chevron ? licon("chevron", 16) : "");
    return anchor;
  }, (anchor, link) => {
    if (facts.get(link)) return prEntries.paint(anchor, facts.get(link), `${el.id} ${active}`, el.id === "ask-link" ? {} : { from: prs.merge(facts.get(link)), acts: prs.below(facts.get(link)) }); // a question has its own answers
    const host = new URL(link.href).host, img = anchor.querySelector("img"), state = anchor.querySelector(".link-state");
    anchor.href = link.href;
    text(anchor.querySelector("span"), plain(link.text || host));
    text(anchor.querySelector("small"), link.detail || host);
    img.hidden = !link.thumb;
    if (link.thumb && img.getAttribute("src") !== link.thumb) img.src = link.thumb;
    text(state, link.state || ""); state.hidden = !link.state; state.dataset.state = link.state || "";
    state.classList.toggle("pending", !!link.pending);
  });
}

// A scratch page (scratch.thumbed) as a link row: its title, age, state and thumbnail.
const pageLink = (p) => ({ href: new URL(`/scratch/${p.href}`, location.href).href, text: p.title, pending: p.pending,
  detail: `${since({ state_since: p.at })} ago`, state: p.pending ? "In progress" : "",
  thumb: p.thumb && new URL(`/scratch/${p.thumb}`, location.href).href });
// What GET /api/panes/{id}/`path` says, as `shape` has it, asked again at most once a minute
// while the pane's overview shows, or soon if the answer says more is `pending`.
function paneAsk(path, shape) {
  const kept = new Map();
  return (pane) => {
    const id = pane?.pane_id, key = paneKey(id), had = kept.get(key); // a reused id is another pane
    if (id && overviewVisible() && !document.hidden && !(overviewFolded && effectiveLayout() === "side") && !(had?.at > Date.now() - 60000)) {
      kept.set(key, { at: Date.now(), value: had?.value });
      const repaint = () => { if (paneKey(active) === key) renderRichContent(panes.find((p) => p.pane_id === active)); };
      const settle = (value, soon) => { // soon: asked again in 2s
        kept.set(key, { at: Date.now() - (soon ? 58000 : 0), value }); repaint(); if (soon) setTimeout(repaint, 2100);
      };
      // A 503 is a daemon not ready to answer yet (starting): no answer, so asked again soon too.
      request(paneUrl(id, path)).then((answer) => settle(shape(answer), answer.pending), (error) => error.status === 503 && settle(had?.value, true));
    }
    return had?.value;
  };
}
// The scratch pages a pane's session made: they stay in Links as long as they exist.
const scratchPages = paneAsk("scratch?pending=1", (answer) => (answer.pages ?? answer).map(pageLink)); // a bare list from a daemon before
const pageLinks = (pane) => (!onPeer(pane) && scratchPages(pane)) || [];
const prChanges = paneAsk("prs", (answer) => answer.prs); // the lines its pull requests change, by link

function renderRichContent(pane) {
  accounts.paneCard(pane, $("signin-section"));
  // The link the question asks you to open leads its card instead of waiting in Links.
  const asks = pane?.question && rawNeedsYou(pane), ask = asks ? askLink(pane) : null, about = asks ? askPrs(pane) : [];
  const asked = (link) => about.some((pr) => pr.href.toLowerCase() === link.href.toLowerCase());
  const all = linkGroups(pane, pageLinks(pane)), [links, pages] = [all.screen, all.pages].map((list) => list.filter((link) => link.href !== ask?.href));
  const prs = all.prs.toSorted((a, b) => asked(b) - asked(a)); // what the question is about first, so it is in view
  renderLinks($("ask-link"), [...ask && !asked(ask) ? [ask] : [], ...about], true);
  show("link-section", !!(links.length || prs.length || pages.length));
  for (const [id, list] of [["screen-group", links], ["pr-group", prs], ["page-group", pages]]) { show(id, !!list.length); text($(id).querySelector(".count"), list.length); }
  // Three of each kind; the header unfolds the rest of the PRs, or opens all the pages.
  renderLinks($("links"), links);
  // Only for a PR nothing more is known of: no export, or one newer than it.
  const changes = prs.some((pr) => needsLines(pr, prEntries.at(pr.href))) ? prChanges(pane) : {};
  renderLinks($("pr-links"), prs.slice(0, 3), false, changes);
  renderLinks($("pr-more"), prs.slice(3), false, changes);
  show("more-prs", prs.length > 3); text($("more-prs").firstChild, `${prs.length - 3} more`);
  renderLinks($("page-links"), pages.slice(0, 3));
  text($("more-pages").firstChild, pages.length > $("page-links").childElementCount ? `See all ${all.pages.length}` : "Details"); // the question's page too
  const tables = (Array.isArray(pane?.tables) ? pane.tables : []).filter((table) => table && Array.isArray(table.rows));
  show("table-section", !!tables.length);
  // Reconcile inside stable scroll containers so a poll never resets a table's position.
  reconcile($("tables"), tables, (table, i) => `${i}:${table.title || ""}`, () => {
    const box = document.createElement("div"); box.className = "pane-table";
    box.innerHTML = '<h2></h2><div class="table-scroll" tabindex="0" role="region"><table><thead><tr></tr></thead><tbody></tbody></table></div>';
    return box;
  }, (box, table) => {
    text(box.firstChild, table.title || ""); box.firstChild.hidden = !table.title;
    box.querySelector(".table-scroll").setAttribute("aria-label", table.title || "Pane table");
    const headers = Array.isArray(table.headers) ? table.headers : [];
    box.querySelector("thead").hidden = !headers.length;
    reconcile(box.querySelector("thead tr"), headers, (_, i) => i, () => {
      const cell = document.createElement("th"); cell.scope = "col"; return cell;
    }, (cell, value) => html(cell, linkifyText(value)));
    reconcile(box.querySelector("tbody"), table.rows.filter(Array.isArray), (_, i) => i, () => document.createElement("tr"), (row, cells) => {
      reconcile(row, cells, (_, i) => i, () => document.createElement("td"), (cell, value) => html(cell, linkifyText(value)));
    });
  });
}

// The rest of the Links: this pane's pages open in Scratch, filtered to it; its PRs unfold here.
$("more-pages").onclick = () => { scratchFrom = active; openPage("scratch"); };
$("more-prs").onclick = () => foldPrs($("more-prs").getAttribute("aria-expanded") !== "true");
// Merge, on a PR in a pane's overview, asks the agent you are with, and no other.
$("link-section").addEventListener("click", (e) => { const node = e.target.closest("[data-act]")?.closest(".pr-entry"); const here = panes.find((p) => p.pane_id === active && AGENT_TOOLS.has(p.tool)); if (node) prs.ask(node._pr, here, !!here, e.target.closest("[data-act]")); });
function foldPrs(open) { $("more-prs").setAttribute("aria-expanded", String(open)); show("pr-more", open); }
for (const id of ["more-pages", "more-prs"]) $(id).insertAdjacentHTML("beforeend", licon(id === "more-prs" ? "chevronDown" : "chevron", 14));
for (const [id, name] of [["screen-group", "external"], ["pr-group", "pullRequest"], ["page-group", "images"]]) $(id).firstChild.insertAdjacentHTML("afterbegin", licon(name, 15));

function renderTasks(pane) {
  // A copyable of an offer's text would repeat the question card's.
  const tasks = records(pane?.tasks), agents = records(pane?.subagents), copyables = records(pane?.copyables).filter((c) => !offersOf(pane).includes(String(c.text).trim()));
  show("task-section", !!tasks.length); show("agent-section", !!agents.length); show("copy-section", !!copyables.length);
  text($("task-count"), `${tasks.filter((t) => t.done).length}/${tasks.length}`);
  renderItems($("tasks"), tasks); renderItems($("agents"), agents, true);
  reconcile($("copyables"), copyables, (value, i) => `${i}:${value.label}`, () => {
    const node = document.createElement("div"); node.className = "copyable";
    node.innerHTML = '<div class="copy-heading"><strong></strong><button class="icon-button" aria-label="Copy text" title="Copy text">' + licon("clipboard") + '</button></div><pre></pre>';
    node.querySelector("button").onclick = () => copyText(node._value);
    return node;
  }, (node, value) => { node._value = value.text; text(node.querySelector("strong"), value.label); text(node.querySelector("pre"), value.text); });
}
async function copyText(value, copied = () => notice("Copied to clipboard.")) {
  try { await navigator.clipboard.writeText(value); }
  catch { // no Clipboard API (a plain-http origin) or no permission: the old select-and-copy
    const area = Object.assign(document.createElement("textarea"), { value, readOnly: true });
    area.style.cssText = "position: fixed; opacity: 0";
    document.body.append(area); area.select();
    const ok = document.execCommand("copy");
    area.remove();
    if (!ok) return notice("Could not copy. Select the text to copy it.");
  }
  copied();
}

// One line per task or sub-agent: the pane overview's lists, and the sidebar's agent rows.
// An open circle already says running (and its role=img label says it aloud), so only the
// other states are spelled out.
function renderItems(el, values, agents = false) {
  reconcile(el, values, (value, i) => `${i}:${value.text || value.label}`, () => {
    const node = document.createElement("div"); node.innerHTML = "<span></span><span></span><small></small>"; return node;
  }, (node, value) => {
    const done = itemDone(value);
    node.className = `${agents ? "agent" : "task"}${done ? " done" : ""}${agents && value.state === "compacting" ? " compacting" : ""}`;
    html(node.firstChild, licon(done ? "check" : "circle", 16));
    node.firstChild.setAttribute("role", "img");
    node.firstChild.ariaLabel = done ? "done" : agents ? value.state || "running" : "to do";
    text(node.children[1], value.text || value.label);
    node.title = value.text || value.label || "";
    text(node.lastChild, agents ? [value.state === "running" ? "" : value.state, value.progress && `workflow ${value.progress}`, value.elapsed, value.tokens ? `${value.tokens} tokens` : ""].filter(Boolean).join(" · ") : "");
  });
}

async function loadEvents(pane) {
  const key = `${pane.pane_id}:${pane.events_seq ?? pane.updated_at}:${panePending(pane)}`;
  // Same hidden-tab rule as restartDetail, which used to be the only path that ran first.
  if (eventsKey === key || document.hidden || !detailController || detailController.signal.aborted) return;
  eventsKey = key;
  const signal = detailController.signal;
  try {
    const events = await request(paneUrl(pane.pane_id, "events"), { signal });
    if (signal.aborted || active !== pane.pane_id || eventsKey !== key) return;
    reconcile($("events"), events.slice(-30).reverse(), (e, i) => `${e.ts}:${i}`, () => {
      const node = document.createElement("div"); node.className = "event"; node.innerHTML = "<time></time><p></p>"; return node;
    }, (node, event) => {
      text(node.firstChild, event.ts ? new Date(event.ts * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "Recent");
      html(node.lastChild, linkifyText(event.text || ""));
    });
    show("events-empty", !events.length); markLine($("events-empty"), "", pane, "No recent activity.");
  } catch {
    if (signal.aborted) return;
    eventsKey = null;
    show("events-empty", true); markLine($("events-empty"), "Activity unavailable. Reconnecting...", pane);
  }
}

function restartDetail() {
  detailController?.abort();
  liveQuestion = "";
  detailController = new AbortController();
  // A previously hidden detail may only get its real dimensions after render().
  // The resize observer restarts streams if that changes the resolved layout.
  streamedLayout = effectiveLayout();
  eventsKey = null;
  // Leaving the terminal, by pane, view or hidden page, sends a scrolled app home first, so the
  // watcher never keeps parsing old history nobody is looking at.
  if (detailId !== active || !terminalVisible() || document.hidden) wheelHome(detailId);
  fitCols = 0; fitAlt = undefined; // a terminal stream reports afresh: attachment, or the pane's app, may have changed
  if (detailId !== active) {
    $("events").replaceChildren(); text($("events-empty"), "Loading activity..."); show("events-empty", true);
    latestCapture = ""; clearCapture(); detailId = active;
  }
  if (!active || document.hidden) return;
  const pane = panes.find((p) => p.pane_id === active);
  if (terminalVisible()) streamTerminal(active, detailController.signal);
  if (pane && overviewVisible()) loadEvents(pane);
}

// Fit width (docs/design/fit-width.md): the columns this view shows at its font, which the
// daemon sizes a lone pane's window to so its app lays out at the screen's edge: reported
// as the terminal opens, and again on zoom, resize or the toggle. The window keeps the
// width after the view leaves (see the design note for why there is no restore).
function termCols() {
  const probe = $("capture").appendChild(document.createElement("span"));
  probe.textContent = "0".repeat(100);
  const char = probe.offsetWidth / 100, pad = parseFloat(getComputedStyle($("capture")).paddingLeft) * 2;
  probe.remove();
  return char ? Math.max(0, Math.floor(($("terminal-scroll").clientWidth - pad) / char)) : 0;
}
// One at a time, in the order asked: a tick and untick must reach the daemon in that order.
// fitCols is what the daemon last took; a failed report leaves it 0 for the stream to retry.
let fitLine = Promise.resolve(), fitBusy = 0; // fitBusy: reports queued or in flight
// What to fit: the pane's own pick (made in its menu, so it applies even with a terminal
// attached), else this browser's default. Picks are kept per pane incarnation.
const FIT_DEFAULTS = { auto: "Auto", width: "Width only", off: "Off" };
const FIT_PICKS = { "": "Default", width: "Width", tall: "Tall", off: "Off" };
const stored = (k, fallback) => { try { return localStorage.getItem(k) ?? fallback; } catch { return fallback; } };
const store = (k, v) => { try { localStorage.setItem(k, v); } catch {} };
let fitDefault = stored("tmuxrc-fit-default", "auto"), tallRows = Number(stored("tmuxrc-tall-rows", 500)) || 500;
// Desktop follows phone: opening a pane here focuses it in tmux on the host too. Per browser, on by default.
let followPhone = stored("tmuxrc-desktop-follows", "on");
const setFollowPhone = (v) => { followPhone = v; store("tmuxrc-desktop-follows", v); paintSettings(); };
let fitPicks = {}; try { fitPicks = JSON.parse(stored("tmuxrc-fit-picks", "{}")) || {}; } catch {}
const paneKey = (id) => `${id}:${panes.find((p) => p.pane_id === id)?.birth ?? ""}`;
const fitMode = (id) => fitPicks[paneKey(id)] || fitDefault;
function fitTo(id, cols) {
  // Not before the pane is in state: its own pick is filed under its incarnation, which
  // only state knows. fitCols stays 0, so the stream's next frame tries again.
  if (!id || !cols || !panes.some((p) => p.pane_id === id)) return; // a hidden view measures nothing
  const pick = fitPicks[paneKey(id)], mode = fitMode(id);
  if (mode === "off" && !pick) { fitCols = cols; return; } // nothing to send: the window is left as it is
  const body = { cols, mode, rows: tallRows, force: !!pick }, signal = detailController?.signal;
  const current = () => !signal?.aborted && id === active; // a reply to a stream since replaced is stale
  fitBusy++;
  fitLine = fitLine.then(() => post(paneUrl(id, "fit"), body)).finally(() => fitBusy--).then((r) => {
    if (!current() || !terminalVisible()) return fitDue();
    fitCols = cols;
    refit(); // resized while this was in flight: the last size wins
  }, () => { if (current()) fitCols = 0; else fitDue(); }); // our own failure: the stream's next frame retries
}
// The view on screen has no accepted report and none is queued: send one (the stream's first
// once rendered, a retry, or the one a stale reply held up).
const fitDue = () => { if (!fitCols && !fitBusy && terminalVisible()) fitTo(active, termCols()); };
// Mid-gesture sizes coalesce: while a report is in flight its reply measures again.
const refit = () => { const cols = !fitBusy && terminalVisible() && termCols(); if (cols && cols !== fitCols) fitTo(active, cols); };
const refitNow = () => { if (terminalVisible()) fitTo(active, termCols()); }; // this terminal, measured now
function pickFit(v) {
  if (v) fitPicks[paneKey(active)] = v; else delete fitPicks[paneKey(active)];
  store("tmuxrc-fit-picks", JSON.stringify(fitPicks)); paintFit(); refitNow();
}
const paintFit = () => choices("fit-pane", FIT_PICKS, fitPicks[paneKey(active)] || "", pickFit);
$("pane-menu").addEventListener("toggle", () => {
  // The fit is the terminal's, and a choice is filed under the pane's incarnation, which
  // only state knows: offered on the terminal once the pane is in state.
  show("fit-row", terminalVisible() && panes.some((p) => p.pane_id === active));
  if ($("pane-menu").open) paintFit();
});
const setFitDefault = (v) => { fitDefault = v; store("tmuxrc-fit-default", v); paintSettings(); refitNow(); };
$("tall-rows").onchange = (e) => {
  tallRows = Math.max(100, Math.min(2000, Math.round(Number(e.target.value)) || 500));
  e.target.value = tallRows; store("tmuxrc-tall-rows", tallRows); refitNow();
};

function clearCapture() { $("capture").replaceChildren(); captureLines = []; captureDirty = false; latestFrame = paintedFrame = ""; latestGeometry = [0, ""]; shownTop = 0; resetEarlier(); }
// At the tail, judged at the box's height before a shrink the ResizeObserver below has not
// seen yet: a frame painted in between still follows, and the observer then keeps it there.
let termHeight = 0;
const following = () => { const s = $("terminal-scroll"); return s.scrollTop + Math.max(s.clientHeight, termHeight) >= s.scrollHeight - FOLLOW_SLACK_PX; };
// One <span> per screen line, each ending in its own "\n" (except the last), so inside the
// <pre>'s `white-space: pre` the layout and copied text are exactly what one innerHTML of
// the whole frame gave — no extra CSS, and no block children to lose the newlines. The
// newline is part of the cached markup, so a line that becomes/stops being last is
// rewritten like any other change.
const lineMarkup = (lines) => lines.map((line, i) => i < lines.length - 1 ? `${line}\n` : line);
// Would this frame disturb the selection? Only if it changes a line the selection touches
// (or the line count, which reflows everything from there down). A selection outside
// #capture, or over lines the frame leaves alone, never holds the paint; one we cannot
// localize (no range, no lines painted yet) does, rather than risk eating it.
function selectionDirty(selection, lines) {
  const range = selection.rangeCount ? selection.getRangeAt(0) : null;
  if (!range) return true;
  if (!range.intersectsNode($("capture"))) return false;
  if (!captureLines.length || lines.length !== captureLines.length) return true;
  return captureLines.some((node, i) => node._html !== lines[i] && range.intersectsNode(node));
}
// Line-diff painter: only lines whose markup changed are written, so
// a busy pane repaints a few rows per frame and untouched rows keep their selection.
function paintLines(lines) {
  const pre = $("capture");
  lines.forEach((markup, i) => {
    let node = captureLines[i];
    if (!node) { node = document.createElement("span"); captureLines[i] = node; pre.appendChild(node); }
    if (node._html !== markup) { node._html = markup; node.innerHTML = markup; }
  });
  captureLines.splice(lines.length).forEach((node) => node.remove());
}
// A full-screen app's blank runs squeezed (keptRows): `kept` says which of the capture's
// `count` rows each line is, which a click counts in. Only there: its frame is the whole
// screen (capture_live), so no row of it ever lands in #earlier, which shows rows as they are.
function frameLines() {
  const all = renderCaptureLines(latestCapture, { color: true }), kept = fitAlt ? keptRows(all) : [...all.keys()];
  return Object.assign(lineMarkup(kept.map((i) => all[i])), { kept, count: all.length, raw: latestCapture.split("\n") });
}
// Pane `id`'s terminal is on screen showing /live's latest frame (a selection can hold one
// back). On screen is rendered, not just selected: a full-screen chat hides the pane behind it.
const showsLatest = (id) => active === id && detailId === id && terminalVisible() && $("detail").getClientRects().length > 0 && paintedFrame === latestFrame && !captureDirty;
const noteChord = () => { if (showsLatest(active)) seenChord = [active, liveQuestion]; }; // "" too: a newer frame unparsed
const selectionHolds = (lines) => { const s = getSelection(); return !!s && !s.isCollapsed && selectionDirty(s, lines); };
function paintCapture(force = false) {
  // A reflow (new width) or a switch of screen renumbers every row, and trimmed or cleared
  // history moves the frame's first row back: the rows held here no longer line up, so drop them
  // (and, by replacing `earlier`, any chunk still on its way), even if a selection holds
  // this frame back. While one does, nothing loads (loadEarlier), so no rows are placed
  // against a frame that is not the one on screen.
  const [top, screen] = latestGeometry;
  if (screen !== earlier.screen || top < earlier.seen) resetEarlier(top, screen);
  earlier.seen = top;
  const lines = frameLines();
  if (selectionHolds(lines)) { captureDirty = true; return; }
  captureDirty = false;
  const scroll = $("terminal-scroll"), follow = following();
  // Empty, the held range follows the frame while you follow the tail and no request is
  // using it as its edge. Reading further up, it stays, so the rows output scrolls out from
  // under you come back as a gap, and this frame waits for them: loadEarlier lands them
  // and paints it in one step, so what you are reading never jumps in between.
  if (earlier.top === earlier.end && !earlier.busy && follow) earlier.top = earlier.end = top;
  if (!follow && !force && earlier.end < top && !backingOff()) { loadEarlier(); return; }
  paintLines(lines);
  paintedFrame = latestFrame; shownTop = top; shown = lines; noteChord();
  if (follow) scroll.scrollTop = scroll.scrollHeight;
  loadEarlier();
}
function resetEarlier(top = 0, screen = "") {
  $("earlier").replaceChildren();
  earlier = { top, end: top, seen: top, screen };
  paintEarlierCue();
}
function paintEarlierCue() {
  const cue = earlier.loading ? "Loading earlier…" : earlier.top === 0 && earlier.end > 0 ? "Start of history" : "";
  text($("earlier-cue"), cue); show("earlier-cue", !!cue);
}
// Rows added above what you are reading must not move it: measure the frame's first line,
// make the change, and scroll by however far that line moved. Measured rather than
// computed, so it is right whether or not the browser anchors scrolling itself. `ifAbove`:
// only when you are reading the frame, not rows above it: that line is above the view, or
// there are no rows above it at all.
// Back at the tail, the view stays there instead.
function holdView(change, ifAbove = false) {
  const box = $("terminal-scroll"), mark = $("capture").firstChild || $("capture"), tail = following();
  const y = mark.getBoundingClientRect().top;
  const hold = !ifAbove || !$("earlier").firstChild || y < box.getBoundingClientRect().top; // nothing above: the frame it is
  change();
  if (tail) box.scrollTop = box.scrollHeight;
  else if (hold) box.scrollTop += mark.getBoundingClientRect().top - y;
}
const backingOff = () => performance.now() - (earlier.failed ?? -Infinity) < 3000; // after a failed request
const selected = (node) => { const s = getSelection(); return !!s?.rangeCount && !s.isCollapsed && s.getRangeAt(0).intersectsNode(node); };
// Fill whatever is missing, one request at a time: first a gap (output moved the frame's
// first row past #earlier's end while you read above the tail; left for later while you
// follow it, so a streaming pane costs nothing, and while a selection holds the frame
// back), then older rows while you are within a screen of the top. Each chunk is rendered
// by the live view's own renderer. A failure pauses loading for a few seconds, then retries.
//
// A gap has two parts, split at the painted frame's first row (`shownTop`), and requests
// never straddle it. Rows above it are on screen nowhere (left while you followed, or after
// a failed fetch), so they land at once and, if you are reading the frame, are held above
// it. Rows below it are on screen in the painted frame and leave it only with the frame
// that waits for them: they collect in `held` and land in the same step as that frame, in
// the place the old frame showed them, so whatever you were reading stays put. If a
// selection now holds that frame back, they are dropped and fetched again later.
//
// A line wrapped across a chunk's edge, by tmux (tmux.capture_history says so) or by the
// app's own newline, arrives in two pieces, so each chunk is rendered against the raw rows
// already held at that end (`head` and `tail`, and whether the last row wraps on) and the
// held lines it changes are replaced (besideHeld): a long URL stays one link, in its own
// colors. A held line inside a selection is left alone rather than replaced under it.
async function loadEarlier() {
  const h = earlier, id = active, box = $("terminal-scroll"), pre = $("earlier");
  if (h.busy || !id || !h.screen || captureDirty || backingOff()) return;
  h.busy = true;
  const whole = (raw) => raw.split("\n").length >= pre.children.length; // one end's rows are all there are, so both ends'
  const draw = (node, markup) => { node.innerHTML = `${markup}\n`; node.markup = markup; return node; };
  let held = [], redraws = [], heldEnd = h.end, heldTail, heldWraps, since = 0, older = false; // the staged rows' own, while any are
  const land = (force) => {
    if (paintedFrame !== latestFrame && selectionHolds(frameLines())) { captureDirty = true; return; }
    if (redraws.some(([node]) => selected(node))) return; // selected since: fetched again, left as shown meanwhile
    const tail = following();
    for (const [node, markup] of redraws) draw(node, markup);
    pre.append(...held); Object.assign(h, { end: heldEnd, tail: heldTail, wraps: heldWraps }); if (whole(heldTail)) h.head = heldTail;
    if (tail) box.scrollTop = box.scrollHeight;
    if (paintedFrame !== latestFrame) paintCapture(force); // the frame that waited
  };
  try {
    for (;;) {
      if (captureDirty) return;
      // Only on the way up: off the tail, or by a gesture up at the top of a frame too short
      // to scroll (a few long wrapped lines), one chunk per gesture. Older rows also need you
      // within a screen of the top.
      // Gaps go first, but under steady output there is always one, so after each gap
      // request an older one gets its turn when you are near the top, except while gap rows
      // wait to land (at most 5s): a prepend could replace the piece they are to replace,
      // or a frame painted meanwhile could strand them.
      const up = h.asked || !following(), want = latestGeometry[0];
      older = (!older || heldEnd >= want) && heldEnd === h.end && h.top > 0 && box.scrollTop < box.clientHeight && up;
      const gap = heldEnd < want && up && !older;
      if (!gap && !older) return;
      const unseen = heldEnd < shownTop; // 1000: the daemon's cap
      const before = gap ? Math.min(want, heldEnd + 1000, unseen ? shownTop : Infinity) : h.top;
      if (!gap) holdView(() => { h.loading = true; paintEarlierCue(); });
      const query = new URLSearchParams({ before, lines: gap ? before - heldEnd : EARLIER_LINES }), shown = shownTop;
      const { text: rows, start, wraps, screen } = await request(`${paneUrl(id, "history")}?${query}`);
      if (h !== earlier) return;
      // Numbered differently from the rows held here (history trimmed since, say): none of
      // them can be trusted. Drop them and load nothing until the next live frame says how
      // rows are numbered now (an unknown screen holds loading off, and repaints of the
      // frame already here keep it unknown); the frame waiting, if any, paints as it is.
      if (screen !== h.screen) { latestGeometry = [latestGeometry[0], ""]; paintCapture(true); return; }
      // A frame painted meanwhile moved the split this chunk was asked by: start the gap over.
      if (gap && shownTop !== shown) { held = []; redraws = []; heldEnd = h.end; continue; }
      const edge = gap ? held.at(-1) || pre.lastChild : pre.firstChild;
      const join = edge && !selected(edge);
      const [endRaw, endWraps] = heldEnd !== h.end ? [heldTail, heldWraps] : [h.tail, h.wraps]; // rows staged (a wrap's may add no node)
      const { lines, raw, again } = besideHeld(rows, join ? gap ? endRaw : h.head : null, gap, gap ? endWraps : wraps);
      // The held rows the new ones change are redrawn in place, from the edge in, unless
      // selected; staged rows run on into the shown rows above them.
      const near = (n) => !gap ? n.nextSibling : !held.includes(n) ? n.previousSibling : n !== held[0] ? held[held.indexOf(n) - 1] : pre.lastChild;
      const changes = [];
      for (let n = join && edge, i = 0; n && i < again.length; n = near(n), i++) if (!selected(n)) changes.push([n, again[i]]);
      const redraw = () => { for (const [node, markup] of changes) draw(node, markup); };
      const nodes = lines.map((markup) => draw(document.createElement("span"), markup));
      if (gap) { heldTail = raw; heldWraps = wraps; } else h.head = raw;
      if (!gap) {
        holdView(() => { redraw(); pre.prepend(...nodes); if (whole(h.head)) h.tail = h.head; if (!edge) h.wraps = wraps; h.top = start; h.loading = h.asked = false; paintEarlierCue(); });
      } else if (unseen) {
        holdView(() => { redraw(); pre.append(...nodes); h.end = heldEnd = before; Object.assign(h, { tail: raw, wraps }); if (whole(raw)) h.head = raw; }, true);
      } else {
        redraws.push(...changes); // with the rows that land
        held.push(...nodes); heldEnd = before;
        // Caught up, they land with the newest frame. Output that keeps ahead (over a
        // request's worth, or for 5s) can't hold them back: they land and that frame paints
        // anyway, the rows it passed becoming a gap above it.
        const behind = latestGeometry[0] - heldEnd, now = performance.now();
        since ||= now;
        if (behind <= 0 || behind > 1000 || now - since > 5000) { land(behind > 0); held = []; redraws = []; heldEnd = h.end; since = 0; }
      }
    }
  } catch { h.failed = performance.now(); setTimeout(loadEarlier, 3000); }
  finally {
    const cue = h.loading; // a failed load's cue; untouched otherwise, so a scroll stays put
    h.busy = h.loading = h.asked = false;
    if (h === earlier && cue) holdView(paintEarlierCue);
    // A frame still waiting (its gap failed, or you went back to the tail) paints as is; the
    // rows it skips are above it then, so a later fetch holds them.
    if (h === earlier && paintedFrame !== latestFrame && !captureDirty) paintCapture(true);
  }
}
async function streamTerminal(id, signal) {
  let frame = "";
  text($("terminal-status"), "Connecting");
  while (!signal.aborted) {
    try {
      // An unknown screen (loadEarlier met another numbering) asks for the whole frame again,
      // since only a full answer says how rows are numbered now.
      const query = new URLSearchParams({ frame: latestGeometry[1] ? frame : "" });
      if (liveSession) query.set("session", liveSession);
      if (liveQuestion) query.set("question", liveQuestion); // so a new one ends the hold
      const data = await request(`${paneUrl(id, "live")}?${query}`, { signal }, LONG_POLL_TIMEOUT_MS);
      if (signal.aborted) return;
      frame = data.frame || "";
      // A full-screen app came or went: Auto picks again between tall and width only.
      // The first word too: a fit sent before it may have judged a shell the app has since
      // left. Queued, not left to fitDue: a reply already in flight would mark it done.
      // Before the frame: a full-screen app's is drawn squeezed (frameLines).
      if ("alt" in data && data.alt !== fitAlt) { if (fitMode(id) === "auto") refitNow(); fitAlt = data.alt; }
      liveQuestion = data.question || ""; // first: the frame painted below pairs with it
      if (typeof data.text === "string") { latestCapture = data.text; latestFrame = frame; latestGeometry = [data.top, data.screen]; paintCapture(); }
      noteChord();
      fitDue();
      text($("terminal-status"), "Live terminal");
      await pause(100, signal);
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 404) {
        // The daemon says this pane is gone, and it is the FIRST thing to know: the live
        // stream 404s the moment the pane dies, while /api/state may still be holding its
        // long poll. Leaving you on a dead pane — stale frame, disabled keys — is a dead
        // end, and render()'s own check cannot fire until the pane list catches up. Only
        // act when this is still the pane on screen; a stale controller must not yank you
        // out of a pane you have since switched to, which is leaveMissingPane's own guard.
        text($("terminal-status"), "Pane closed or not found");
        leaveMissingPane(id);
        return;
      }
      text($("terminal-status"), "Reconnecting...");
      frame = "";
      await pause(1500, signal);
    }
  }
}

function startState() {
  stateController?.abort();
  stateController = new AbortController();
  // State keeps coming while the tab is hidden: a background tab's title and icon are what the
  // tab strip shows (docs/design/tab-icons.md). The history and meters wait to be seen.
  if (!document.hidden) { refreshHistory(); refreshCached(); }
  warmAgents();
  pollState(stateController.signal);
}
// Panes of windows this page is closing, by pane id: { birth, pane, label } while the request
// runs, then { birth, done } for each pane the server says it killed. A killed pane stays
// hidden until its %N comes back with another birth (tmux gave the id to a new pane), not
// just until a poll omits it: a watcher tick that read tmux before the kill can publish it
// again any time later, as slow as its classifications run.
const ending = new Map();
function showPanes() {
  panes = statePanes.flatMap((p) => {
    const e = ending.get(p.pane_id);
    if (e?.done && e.birth !== p.birth) ending.delete(p.pane_id);
    return !e || e.birth !== p.birth ? [p] : e.done ? [] : [{ ...p, ending: e.label }];
  });
  // Until the request answers, keep a pane the server already unpublished (drop_window wakes
  // the poll mid-request): only endPane decides it is gone, so the page leaves it cleanly.
  const listed = new Set(statePanes.map((p) => p.pane_id));
  for (const [id, e] of ending) if (!e.done && !listed.has(id)) panes.push({ ...e.pane, ending: e.label });
  noteSessions(panes);
}
const leavePane = (id) => { if (stillOnPane(location.hash, id)) navigate(null, "summary", { mode: "replace" }); };
// Kill or expunge a pane's window. The window as last seen is greyed while the request runs;
// what then hides for good is what the server says it killed, since tmux listed those in the
// kill's own command (a split moved in or out meanwhile is counted right). Errors are rethrown
// for the caller. Only a refusal (4xx, but not 404, which means it's already gone) restores
// the window, because nothing was killed. A 5xx or a lost connection may come after the kill
// (expunge's deletion runs after it), so the target at least stays hidden rather than letting
// stale polls revive a dead window; a reload shows it if it survived.
async function endPane(id, action, label, body, timeout) {
  const pane = statePanes.find((p) => p.pane_id === id);
  const splits = statePanes.filter((p) => pane && p.session === pane.session && p.window_index === pane.window_index);
  const mark = (e, of) => { for (const p of of) if (e) ending.set(p.pane_id, { birth: p.birth, pane: p, ...e }); else ending.delete(p.pane_id); showPanes(); render(); };
  // Forget the greyed splits quietly, leave whichever killed pane is on screen (unless state
  // already shows a newer pane under its id), and only then render: no "no longer available".
  const ended = (gone) => {
    for (const p of splits) ending.delete(p.pane_id);
    for (const p of gone) if ((statePanes.find((q) => q.pane_id === p.pane_id)?.birth ?? p.birth) === p.birth) leavePane(p.pane_id);
    mark({ done: true }, gone);
  };
  mark({ label }, splits);
  try {
    const done = await post(paneUrl(id, action), body, timeout);
    ended((done.killed || []).map(([paneId, birth]) => ({ pane_id: paneId, birth })));
    return done;
  } catch (error) {
    if (error.status >= 400 && error.status < 500 && error.status !== 404) mark(null, splits);
    else ended(pane ? [pane] : []);
    throw error;
  }
}
async function pollState(signal) {
  let version = null;
  while (!signal.aborted) {
    try {
      const params = [];
      if (version) params.push(`v=${version}`);
      if (document.hidden) params.push("bg=1");
      const url = params.length ? `/api/state?${params.join("&")}` : "/api/state";
      const data = await request(url, { signal }, LONG_POLL_TIMEOUT_MS);
      if (signal.aborted) return;
      version = Number.isFinite(data.version) && data.version > 0 ? data.version : null;
      // A pane opened, closed or started an agent: which account each runs on may have changed
      // (accounts.js). An agent restarted on another account changes nothing here, so at least
      // every 20s as well. A hidden tab shows no account: it asks once it is seen.
      const ids = (data.panes || []).map((p) => `${p.pane_id}:${p.birth}:${p.tool}`).join(); // birth: a recycled id is a new pane
      if (!document.hidden && (ids !== paneIds || Date.now() - accountsAt > 20000)) { paneIds = ids; accountsAt = Date.now(); accounts.refresh(); }
      const wasRunning = loaded ? tmuxRunning : null; // null: the first answer always asks
      scratchNews(data.scratch); nudged = data.nudge; recentScratch.seen(data.scratch_rev); statePanes = data.panes || []; showPanes(); loaded = true; booted = data.booted !== false; tmuxRunning = data.tmux_running !== false; prefix = data.prefix; host = data.host || ""; machines = data.machines || []; noteMachines(machines); askPeerLimits();
      if (wasRunning === null && machines.length > 1) warmAgents(); // the other machines' too
      const gone = machines.filter((m) => !m.online).map((m) => m.name).join(", ");
      // The notice says which machines are down now: it changes as they do, and goes once all answer.
      const said = ["notice", "viewer-notice"].some((id) => !$(id).hidden && $(id).textContent.startsWith("Can't reach ")); // notice() shows it in either
      if (gone !== offline && (gone || said)) notice(gone ? `Can't reach ${gone}: its panes are back when it answers.` : "", 10000); // expires; the badge's title keeps saying so
      offline = gone;
      if (wasRunning !== tmuxRunning || restore.due()) restore.refresh(); // a server came or went: the offer changes
      const local = { ...data, panes: statePanes.filter((p) => !onPeer(p)) }; // Stop, Resume and comparisons act on this machine only
      stale.update(local); sideBySide.update(local);
      if (!document.hidden) { refreshHistory(); refreshCached(); }
      pruneDrafts();
      stateStale = !!data.stale;
      const stalled = machines.filter((m) => m.stale).map((m) => m.name).join(", "); // a peer's watcher
      text($("connection"), data.stale || stalled ? "Stalled" : "Live");
      $("connection").classList.toggle("online", !data.stale && !stalled);
      const u = data.usage; // LLM spend this run: parser + voice, the debug readout the old UI kept under its status dot
      $("connection").title = (data.stale ? "Watcher stalled; pane summaries may be out of date" : "Connected") + (offline ? ` | Unreachable: ${offline}` : "") + (stalled ? ` | Stalled: ${stalled}` : "")
        + (u ? ` | LLM $${u.cost.toFixed(3)}, ${Math.round((u.in_tokens + u.out_tokens + (u.live?.in_tokens || 0) + (u.live?.out_tokens || 0)) / 1000)}k tokens` : "");
      render(); tellMoved();
      // A push's focus is spent on the first fresh, classified state of its pane: its ask, or none.
      const pushed = panes.find((p) => p.pane_id === active);
      if (focusPushComposer && booted && !panePending(pushed)) {
        focusPushComposer = false;
        if (pushed?.question && needsYou(pushed)) requestAnimationFrame(() => $(pushed.secret ? "secret" : "reply").focus({ preventScroll: true }));
      }
      await pause(version ? 100 : 1500, signal);
    } catch {
      if (signal.aborted) return;
      version = null;
      text($("connection"), "Offline"); $("connection").classList.remove("online");
      await pause(1500, signal);
    }
  }
}

// Drafts for panes that have closed: drop the empty ones (revoking chip object URLs the
// way Composer.edited does) but keep any with content, so text is not lost if the pane
// reappears. The active pane's draft is the editor on screen, so it always stays.
function pruneDrafts() {
  // Text already in a pane's draft when its password prompt appeared was likely typed for
  // it: in any composer, active or not, it must not wait to be sent in the clear later.
  for (const p of panes) {
    if (!p.secret) continue;
    for (const value of [drafts.get(p.pane_id), renderSidebar.drafts.get(p.pane_id), viewerDrafts.get(viewerKey(p))]) {
      if (value?.segments().length || value?.loading) value.replace([]);
    }
  }
  for (const [id, value] of drafts) {
    if (id === active || panes.some((p) => p.pane_id === id)) continue;
    if (value.segments().length || value.loading) continue;
    value.files.forEach((_, chip) => URL.revokeObjectURL(chip.src));
    drafts.delete(id);
  }
}
function updateComposer() {
  if (!active) return;
  const available = paneDeliverable(panes, active, launched, Date.now(), staleFor(active));
  const value = draft();
  // A pane at a password prompt (its tty stopped echoing) swaps the draft for a password
  // field. Its value lives only in that input: never a draft, never stored, cleared
  // when sent or when the prompt goes away.
  const secret = !!panes.find((p) => p.pane_id === active)?.secret;
  if (!secret) $("secret").value = ""; // and its draft is cleared by pruneDrafts
  $("reply").hidden = secret;
  $("secret").hidden = !secret;
  $("attach").hidden = secret;
  // The editor is never locked: a newly opened pane takes typing before its state lands.
  // Only delivery waits: Send, and Enter (the submit checks Send), do nothing until the pane
  // exists, keeping the text; a password prompt arriving with it empties the draft instead.
  block($("send"), sendWhy(), sending);
  block($("attach"), sendBlock({ sending }));
  const why = sendBlock({ sending, available, online: online() });
  $("keys").querySelectorAll("button").forEach((button) => block(button, why));
}
const online = () => $("connection").classList.contains("online");
// Why the open pane's Send can't go now ("" when it can), from live state: the submit asks
// again rather than trusting the button's last look.
function sendWhy() {
  const pane = panes.find((p) => p.pane_id === active), value = draft();
  const secret = !!pane?.secret, segments = secret ? [] : value.segments();
  const empty = secret ? !$("secret").value : !segments.length;
  return sendBlock({ sending, loading: !secret && value.loading, available: paneDeliverable(panes, active, launched, Date.now(), staleFor(active)), online: online(), secret, empty, big: secret ? "" : tooBig(files(segments), uploadLimit(active)), tooMany: secret ? "" : tooManyFiles(segments, value.max) });
}
// A greyed button (block()) says why when tapped. A submit is left to its form, which asks
// afresh (sendWhy), so a stale look can never refuse a send that may go.
document.addEventListener("click", (event) => {
  const button = event.target.closest?.('button[aria-disabled="true"]');
  if (!button || button.type === "submit" && button.form) return;
  event.preventDefault(); event.stopPropagation();
  const line = button.closest("dialog")?.querySelector("[data-why-line]"); // a sheet covers the notice
  if (line) text(line, button.dataset.why); else notice(button.dataset.why, 4000);
}, true);
// Returns whether the keys were DELIVERED. Most callers ignore it; the cursor walk
// (web/cursor-pick.js) cannot — a move it wrongly believes happened leaves every later
// step one row out and commits the wrong row.
const CHANGED = "This question changed. Look at the screen again.";
async function sendKeys(body, id = active) {
  if (sending || !paneDeliverable(panes, id, launched, Date.now(), staleFor(id))) return false;
  let delivered = false;
  sending = true;
  try {
    notice(); render(); // inside the try: a render that throws must not keep `sending` held
    const sent = await paneInput.run(id, () => post(paneUrl(id, "send"), body));
    // A menu answer the widget ignored went out, but the card goes live again (answer()).
    if (sent?.took === false) notice(UNTAKEN);
    else delivered = sent && "picker" in sent ? sent : true; // a walk's step: the screen it made
    if (delivered && active === id) text($("draft-status"), "Sent");
    startState();
  } catch (error) {
    if (error?.status === 404 && launched?.id === id) leaveMissingPane(id);
    // 409 on a cursor walk's step: nothing was sent, and the walk rereads and goes again.
    if ("picker" in body && error.status === 409) delivered = STALE;
    // 409 on a menu answer: the pane holds a different question now, and nothing was sent.
    else if (body.question && error.status === 409) { notice(CHANGED); startState(); }
    else if (body.session && error.status === 409) notice(error.detail, 6000);
    else notice("Delivery could not be confirmed. Check the terminal before retrying.");
  } finally { sending = false; render(); }
  return delivered;
}

// A question's tappable answers, for the pane's question card and the sidebar's Needs you
// cards alike. The row the parser marks as the agent's own free-text field is left to the
// composer (push.renderable_options reads the same mark).
// A question's answers as pills, then the finished turn's reply offers ("push", "delete it")
// not already among them: a reply is a pill (a tap sends it), while a `! command` offer is
// the mono Send it row (isCommand). Either way an offer is shown once.
function answerOptions(question, pane) {
  const same = (a, b) => a.trim().toLowerCase() === b.trim().toLowerCase(), pick = question?.pick || "";
  const listed = (Array.isArray(question?.options) ? question.options : []).map((option, index) => ({ option, index })).filter(({ option, index }) => typeof option === "string" && option.trim() && index !== question.free_text).map((o) => ({ ...o, pick: !!pick && o.option.trim() === pick.trim() }));
  // The agent's pick leads, as a button of its own where no answer says it (index -2, apart
  // from an offer's -1); an ask it could decide itself also offers Your call (docs/design/ask-kinds.md).
  const options = [...pick && !listed.some((o) => o.pick) ? [{ option: pick, index: -2, pick: true }] : [], ...listed.sort((a, b) => b.pick - a.pick)];
  if (question?.kind === "other") options.push({ option: YOUR_CALL, label: "Your call", index: -1 });
  return [...options, ...offersOf(pane).filter((o) => !isCommand(o) && !options.some((x) => x.pick ? x.option.trim() === o.trim() : same(x.option, o))).map((option) => ({ option, index: -1, offer: true }))];
}
const isCommand = (offer) => offer.startsWith("! ");
// What makes a question the same ask: its prompt, context, items and subject, and its options unless
// it is a cursor list, whose walk redraws them (a long list scrolls) under one prompt.
const questionKey = (q) => JSON.stringify([q?.prompt, q?.context, q?.items, q?.subject, q?.answer_style === "cursor" ? null : q?.options, q?.keys]);
// The tapped answer while its question is still the one on the card, else null. Once the
// pane shows another question, or none, the answer has landed and is forgotten; a sent
// offer, once the pane's state has moved on (a question-less turn keeps the same key).
function isAnswered(pane) {
  const pending = pendingAnswers.get(pane.pane_id);
  if (pending && (pending.key !== questionKey(pane.question) || "since" in pending && pending.since !== pane.state_since)) pendingAnswers.delete(pane.pane_id);
  return pendingAnswers.get(pane.pane_id) || null;
}
// Whether a pane reads as Needs you: not while a tapped answer holds it. Its card keeps its
// place (group, filter, list slot) for the hold, so the spinner stays under the finger.
// Whether option `o` is the tapped one: its row by text, since a walk renumbers the list,
// and by index too where two rows share the text.
function picked(pane, o) {
  const pending = isAnswered(pane), named = answerOptions(pane.question, pane).filter((x) => x.option === o.option);
  return pending?.option === o.option && (pending.index === o.index || named.length === 1);
}
function asks(pane) { return needsYou(pane) && !isAnswered(pane); }
// A pane's status badge: "Sending", then "Sent", while a tapped answer holds it, never "Needs you".
function badgeOf(pane) {
  const pending = isAnswered(pane);
  return pending ? { label: pending.sent ? "Sent" : "Sending", cls: "running" } : { label: activityLabel(pane), cls: activityClass(pane) };
}
// Holds pane `id`'s card under `pending` at once, "Sending…" and not Needs you. The returned
// settle(sent) ends the send: delivered, "Sent, waiting for the agent" until the pane's next
// state or ANSWER_PENDING_MS (see there); not sent, the options are live again (the notice says why).
function hold(id, pending) {
  const frame = () => panes.find((p) => p.pane_id === id)?.frame;
  pending.note = "Sending…"; pendingAnswers.set(id, pending); render();
  return (sent) => {
    if (pendingAnswers.get(id) !== pending || sent && pending.sent) return; // moved on, or said already
    if (!sent) { pendingAnswers.delete(id); render(); return; }
    pending.sent = true; pending.note = "Sent, waiting for the agent"; render();
    // Read at delivery, not the tap: a cursor walk's moves are parsed before its select lands.
    // A wall-clock deadline, so a page woken from suspension lets go at once.
    const unread = frame(), until = Date.now() + ANSWER_GIVE_UP_MS;
    const expire = (ms) => setTimeout(() => {
      if (pendingAnswers.get(id) !== pending) return;
      const left = until - Date.now();
      if (frame() === unread && left > 0) { expire(Math.min(ANSWER_PENDING_MS, left)); return; }
      pendingAnswers.delete(id); render();
    }, ms);
    expire(ANSWER_PENDING_MS);
  };
}
// A tap holds its card at once: the tapped option spins, the rest go grey, and the card
// stops reading as Needs you, through the send and on until the pane's next state. An
// offer (index -1) is sent as typed text plus Enter, as a text answer is.
async function answer(id, option, index, offer = false) {
  const current = panes.find((p) => p.pane_id === id);
  if (!(offer ? offersOf(current).includes(option) : current?.question && rawNeedsYou(current)) || isAnswered(current) || sending) return;
  const settle = hold(id, { key: questionKey(current.question), option, index, ...offer && { since: current.state_since } });
  // A cursor list answers to neither of the other two styles: the row's text and a
  // digit both land in the picker's search box. It needs a verified walk, and the walk
  // stops the moment its pane is off screen, so a sidebar tap opens the pane first.
  const q = offer ? {} : current.question, cursor = q.answer_style === "cursor", body = !cursor && answerBody(q, option, index);
  // Open the pane first, as the cursor walk does, so the keyboard reaches the right one. A
  // chord ("C-k" approve) answers a command its card never names (a key question keeps no
  // ask), so it goes only once that pane's terminal has painted /live's latest frame beside
  // the card's own token (seenChord): until then a tap opens the terminal there. /live
  // lands a new screen within a poll, well before its parse makes the question, so that
  // frame shows the command. A card whose parse ran ahead of a stalled stream, or one left
  // behind by a stream that ran ahead, waits.
  const chord = body && !body.literal;
  const tap = chord && chordTap(q, seenChord[0] === id ? seenChord[1] : "", showsLatest(id));
  // Either way a fresh parse is asked for: a look made before a timer moved the screen
  // left a card whose token no frame will pair with again until the pane is read anew.
  if (tap === "look") { leaveChatFull(); navigate(id, "terminal"); }
  if (chord && tap !== "send") {
    notice(tap === "look" ? "Check the command on screen, then tap again." : CHANGED);
    post(paneUrl(id, "reread")).catch(() => {}); startState(); return settle(false);
  }
  if ((cursor || !body) && active !== id) navigate(id);
  // Delivered: a walk says so as its select lands, before it waits on the picker to close.
  settle(!!(cursor ? await pickCursorRow(cursorIO(id, () => settle(true)), option, index)
    : body ? await sendKeys(body, id) : notice("Use the keyboard for this option.")));
}

// A brand-new session at its welcome screen (classify._ground_fresh): the agent's logo, the
// past sessions that screen lists, and the agent's own resume command, which opens its
// session picker; the picker is then a question card like any other. A listed session is a
// way in to that picker too, since only the picker knows which row each title is. The
// sessions and Resume only where the composer is proven empty (`resumable`): typed after a
// draft, the command would go out with it as one prompt.
function renderFresh(pane) {
  const resume = pane?.fresh === true && AGENTS[pane.tool]?.resume;
  // The welcome is the whole panel: a summary or history of a session that has not begun
  // would only restate "it started"; the model and context stay, small, under the title.
  show("fresh-section", !!resume); show("pane-summary", !resume); show("event-section", !resume);
  if (!resume) return;
  text($("fresh-meta"), paneMeta(pane));
  const logo = $("fresh-logo");
  if (logo.getAttribute("src") !== LOGOS[pane.tool]) logo.src = LOGOS[pane.tool];
  const why = sendBlock({ sending }), resumable = pane.resumable === true;
  show("fresh-resume", resumable);
  const go = () => sendKeys({ keys: resume, enter: true, literal: true });
  const recent = resumable && Array.isArray(pane.recent_sessions) ? pane.recent_sessions.filter((t) => typeof t === "string") : [];
  reconcile($("fresh-recent"), recent, (t, i) => `${active}:${i}:${t}`, () => {
    const button = document.createElement("button"); button.type = "button";
    button.onclick = () => button._go(); // this render's command: a reused row must not keep an older agent's
    return button;
  }, (button, title) => { button._go = go; html(button, `${licon("history", 18)}<span></span>`); text(button.lastChild, title); block(button, why); });
  const button = $("fresh-resume");
  html(button, `${licon("history", 18)}<span>${recent.length ? "More sessions" : "Resume a session"}…</span>`);
  button.onclick = go; block(button, why);
}

// What the agent hands the user to send back (classify.screen_offers), whatever the pane's
// state: choices on the pane's question card and its list card, sent with one tap.
function offersOf(pane) { return (Array.isArray(pane?.offers) ? pane.offers : []).filter((o) => typeof o === "string"); }

// This surface's half of the shared cursor walk. The tap's pending answer greys the
// options for the walk's length, but what keeps a second walk from starting is the
// module's own one-at-a-time lock — `sending` is released between every step — which is
// where that belongs since both surfaces have the same gap.
function cursorIO(id, committed) {
  // Two separate things, both needed. sendKeys takes the captured id, so no move can ever
  // be posted to a pane the walk was not started for — it defaults to `active` for every
  // other caller, but a default resolved at call time is exactly what a multi-second walk
  // must not rely on. And question() reports nothing once `active` has moved off that
  // pane, which STOPS the walk: a picker the user has navigated away from should not go on
  // being driven, let alone committed, out of sight.
  const pane = () => (active === id ? panes.find((p) => p.pane_id === id) : null);
  // What /send holds a step to: the picker screen q was read off. No pane birth is needed:
  // another pane under a recycled id refuses unless it shows that very screen, and then
  // the key does exactly what the walk computed. With no digest (classify grounded no
  // highlight) there is nothing to hold a key to, so none is sent and the walk stops here.
  const send = (body, q) => q.picker
    && sendKeys({ ...body, enter: false, prompt: q.prompt ?? "", picker: q.picker }, id);
  return {
    question: () => pane()?.question || null,
    parsedAt: () => pane()?.parsed_at || 0,
    sendKey: (k, q) => send({ keys: k, literal: false }, q),
    sendText: (t, q) => send({ keys: t, literal: true }, q),
    note: notice,
    committed,
  };
}
const same = (a, b) => a.length === b.length && a.every((s, i) => (s.file || s.text) === (b[i].file || b[i].text));
const KEPT = "Delivery could not be confirmed. Draft kept; check the terminal before retrying.";
const files = (segments) => segments.flatMap((segment) => segment.file ? [segment.file] : []);
// Send a draft to pane `id`: the pane's own composer and a sidebar card's Reply both come
// through here, so they share one endpoint and one confirmation. Resolves to delivered, or null when held.
// `value` is a Composer, or the password input, whose text goes as the one "secret" field.
// The draft is cleared as it goes, not when the reply lands: typing straight after Enter
// is the next message, and clearing on the reply erased it. A failed send puts the sent
// draft back in front of whatever was typed since (a password only into an empty field).
// A reply to a pane that needs you holds its card as a tapped answer does.
// `birth`: the pane's incarnation the user confirmed; the server types nothing into another.
// A failed send says why in a notice, and leaves it in compose.why for the viewer's status line.
// `fields`: from the scratch viewer, `scratch` (the folder, which the server names at the
// message's start) and `shot` and `view` (the size, theme and page to attach a screenshot of).
async function compose(id, value, birth, fields = {}) {
  const secret = value === $("secret");
  if (!secret && value.loading) { notice(compose.why = "Loading pasted image…", 4000); return false; }
  const sent = secret ? value.value : value.segments();
  const over = !secret && tooManyFiles(sent, value.max);
  if (over) { notice(compose.why = over, 4000); return false; }
  // Too big for one send: say so and keep the draft, rather than lose it to a proxy's cap.
  const big = !secret && tooBig(files(sent), uploadLimit(id));
  if (big) { notice(compose.why = big); return false; }
  const pane = panes.find((p) => p.pane_id === id);
  const settle = pane && rawNeedsYou(pane) && !isAnswered(pane) ? hold(id, { key: questionKey(pane.question), since: pane.state_since }) : () => {};
  if (secret) value.value = "";
  else value.replace([]);
  sending = true;
  try {
    notice(); render(); // inside the try, as sendKeys
    // In the pane's input queue from Send on, so keys typed during the uploads follow the draft;
    // bound to the pane as Send saw it, so one recycled meanwhile gets nothing.
    await paneInput.run(id, async () => {
      // Each slice gets 1 s per 100 kB on top, so a slow uplink isn't cut off mid-upload.
      const form = secret ? new FormData() : await draftForm(sent, (upload, slice) => request(paneUrl(id, `uploads/${upload}`), { method: "POST", body: slice }, 45000 + slice.size / 100));
      if (birth || pane?.birth) form.append("birth", birth || pane.birth);
      for (const [name, field] of Object.entries(fields)) form.append(name, field);
      if (secret) form.append("secret", sent);
      return request(paneUrl(id, "compose"), { method: "POST", body: form }, 45000);
    });
    // Not over a next draft typed while this one went: that one is unsent.
    if (active === id && !(secret ? value.value : draft(id).segments().length || draft(id).loading)) text($("draft-status"), "Sent");
    settle(true); startState();
    return true;
  } catch (error) {
    // Into whichever composer holds this pane's draft now: opening the pane mid-send moves
    // a sidebar Reply's draft into the pane's own composer and detaches the Reply.
    // The viewer's composer keeps its own.
    const owner = secret || [...viewerDrafts.values(), renderSidebar.drafts.get(id)].includes(value) ? value : draft(id), typed = secret ? [] : owner.segments();
    const wasLoading = !secret && owner.loading;
    if (secret) { if (active === id && !value.value) value.value = sent; } // the one field is the open pane's
    else owner.prepend(sent);
    if (error?.status === 404 && launched?.id === id) leaveMissingPane(id);
    // Held (push.typed_held): nothing went, and the draft is back. Where it went back alone
    // into the composer it came from (not a scratch message, whose page and screenshot can
    // change meanwhile), one more tap sends it into the incarnation the server checked,
    // unchecked only while it is still that draft unedited. Cancelling the Reply withdraws it.
    // A 413, from the daemon or a proxy in front of it, is a refusal before anything was typed.
    if (!error?.held) notice(compose.why = error?.status === 413 ? `Not sent: ${error.detail || "too large to upload"}. Draft kept.` : KEPT);
    else {
      const offer = owner === value && !typed.length && !wasLoading && !fields.scratch;
      if (active === id) text($("draft-status"), "Held");
      notice(`Held, not sent. ${error.detail} Pick on its card, or send it ${offer ? "anyway" : owner === value ? "again" : "from the pane, where it was kept"}.`, 0, offer && ["Send anyway", () => compose(id, owner, error.birth, same(owner.segments(), sent) ? { anyway: "1" } : {})]);
    }
    settle(false); return error?.held ? null : false; // last: it renders, and a render that throws must not lose the draft
  } finally { sending = false; render(); }
}
$("reply-form").onsubmit = (event) => {
  event.preventDefault();
  const why = active && sendWhy();
  if (why) notice(why, 4000); else if (active) compose(active, $("secret").hidden ? draft() : $("secret"));
};
$("secret").oninput = updateComposer;
// Enter SENDS, Shift+Enter inserts a newline — the standard chat-composer contract.
// It shipped requiring Cmd/Ctrl+Enter, a shortcut
// a phone keyboard cannot type at all, so the most obvious way to send did nothing and
// silently added a blank line instead. Cmd/Ctrl+Enter still sends, for a hardware
// keyboard and for anyone whose fingers already learned it. isComposing guards IME
// input: mid-composition Enter commits the candidate word and must not send.
// The handler is delegated from the FORM, not bound to the editor, because render()
// swaps in a per-pane editor element — a listener on #reply would die on the first pane
// switch. Delegation means keydown from the form's other controls lands here too, so it
// only acts on the editor: without that guard, a keyboard user who tabs to the Keys or
// attach button and presses Enter gets their draft SENT (preventDefault eats the button
// activation) instead of the key row or the file picker.
enterSubmits($("reply-form"), (target) => $("reply").contains(target));
bindAttach($("attach"), $("attach-file"), () => active && !sending ? draft() : null);

for (const [id, name] of Object.entries({ "menu-open": "menu", collapse: "panel", "dash-nav": "gauge", "prs-nav": "pullRequest", "graph-nav": "network", "scratch-nav": "images", "close-viewer": "back", "settings-open": "settings", "close-settings": "x", back: "back", "close-pane": "x", "pane-menu-button": "ellipsis", "new-window": "plus", "search-icon": "search", "clear-search": "x", send: "up", "viewer-send": "up", "close-moves": "x", "moves-back": "back", attach: "paperclip", keyboard: "keyboard", "close-launch": "x", "close-expunge": "x", "close-export": "x", "close-move": "x", "close-rename": "x", "close-snooze": "x", "zoom-in": "plus", "zoom-out": "minus", tail: "down", "view-summary": "fileText", "view-terminal": "terminal" })) icon(id, name);
html($("viewer-out"), licon("external") + "<span>Open in browser</span>");
// The phone's tab bar: Sessions, home, in the middle, Usage and Scratch either end. The gauge is Dashboard's
// everywhere; the 2×2 grid is the layout picker's. Only Needs you carries a count. The ☰ drawer
// lists the same five (below), so one list names them.
const TABS = [["dashboard-tab", "Dashboard", "gauge"], ["usage-tab", "Usage", "pie"], ["all-tab", "Sessions", "layers"], ["attention-tab", "Needs you", "alert"], ["prs-tab", "PRs", "pullRequest"], ["scratch-tab", "Scratch", "images"]];
for (const [id, label, glyph] of TABS) {
  html($(id), `<span class="nav-icon">${licon(glyph)}${id === "attention-tab" ? '<span id="attention-count" class="count"></span>' : ""}</span><span>${label}</span>`);
}
// The keys worth a thumb on a phone.
//
// Ctrl-B is a LITERAL C-b, distinct from Prefix (which sends the pane's current tmux
// prefix via send-prefix). Nested tmux and Claude Code's "ctrl+b to run in background"
// need the real byte, so Ctrl-B stays available even after a prefix reload or per-session
// override.
//
// Ctrl-D and Ctrl-O were missing here at first: this list was written fresh rather than
// ported, so EOF to close a pane that has dropped to a bare shell, and Claude Code's
// transcript viewer, were unreachable from a phone.
//
// The rest are the agents' own chords. Shift-Tab (tmux's BTab) cycles the permission or
// approval mode in Claude Code and Gemini, and the agent in opencode. Ctrl-T shows the
// task list (Claude Code, Gemini) or the transcript (Codex). Ctrl-K approves the pending
// subagent action in Antigravity's agy without leaving the main conversation.
//
// S-Left is the mobile-only one that matters most: codex parks follow-up questions behind
// "shift + ← to answer", which a hardware keyboard simply types. Here it is the
// difference between a question being answerable and not.
//
// The row is overflow-x:auto with flex:none buttons, so it scrolls rather than shrinking
// them below a thumb-sized target (see #keys in style.css).
//
// PgUp/PgDn scroll agent TUIs and pagers a screen at a time; they use tmux's canonical
// names (PPage/NPage, what list-keys prints) and sit beside the arrows they extend.
//
// Ctrl-X then Ctrl-S is Claude Code's "send now" chord for flushing queued messages.
//
// Fourth slot is the SPOKEN name, defaulting to the visible label. Only a button labelled
// with a glyph or an abbreviation needs one: a screen reader handed "⇧←" announces two arrow characters,
// or nothing at all — useless for the very key you opened the row to press. The icon
// buttons (Up/Down) already carry words, so they need nothing extra.
for (const [label, key, name, aria = label] of [["Esc", "Escape"], ["Tab", "Tab"], ["\u21e7Tab", "BTab", null, "Shift+Tab"], ["Up", "Up", "up"], ["Down", "Down", "down"], ["PgUp", "PPage", null, "Page Up"], ["PgDn", "NPage", null, "Page Down"], ["\u21e7\u2190", "S-Left", null, "Shift+Left"], ["Enter", "Enter"], ["Ctrl-C", "C-c"], ["Ctrl-D", "C-d"], ["Ctrl-O", "C-o"], ["Ctrl-T", "C-t"], ["Ctrl-K", "C-k"], ["Ctrl-X", "C-x"], ["Ctrl-S", "C-s"], ["Ctrl-B", "C-b"], ["Prefix", "prefix"]]) {
  const button = document.createElement("button"); button.title = aria; button.setAttribute("aria-label", aria);
  if (name) html(button, licon(name, 18)); else text(button, label);
  button.onclick = () => sendKeys({ keys: key === "prefix" ? keyPrefix() || "C-b" : key, ...(key === "prefix" ? { prefix: true } : {}), enter: false, literal: false });
  $("keys").append(button);
}
// Fade the right edge only while the key row actually has more to scroll to. A mask
// gradient does the drawing (see #keys); this just measures. It must react to scroll,
// to resize/rotation, and to the row being shown or its buttons changing, so a
// ResizeObserver on the row covers the last two without a layout-thrashing poll.
const KEYS_FADE = 24;
function fadeKeys() {
  const row = $("keys");
  const room = row.scrollWidth - row.clientWidth - Math.ceil(row.scrollLeft);
  row.style.setProperty("--keys-fade", `${room > 1 ? KEYS_FADE : 0}px`);
}
$("keys").addEventListener("scroll", fadeKeys, { passive: true });
new ResizeObserver(fadeKeys).observe($("keys"));
$("keyboard").onclick = () => { const open = $("keys").hidden; show("keys", open); $("keyboard").setAttribute("aria-expanded", open); if (open) fadeKeys(); };
$("dashboard-tab").onclick = () => openDashboard();
$("dash-nav").onclick = inApp(openDashboard);
// A phone's ☰ drawer: every destination, each row pressing the control that already goes there
// (the five tabs in the bar's order, Graph under the Dashboard it opens within, then Chat, Voice,
// Settings, the docs link), shown when it is and current while it is pressed. A modal
// dialog, so focus stays in it and returns to ☰; a tap off it, Escape or a drag left closes it.
// It slides every way it comes and goes (settle, below), a row's place opening once it is gone.
html($("drawer-nav"), [TABS[0], ["graph-nav", "Graph", "network"], ...TABS.slice(1), ["chat", "Chat", "message"], ["live-mode", "Voice", "mic"], ["settings-open", "Settings", "settings"], ["docs", "Documentation", "book"]]
  .map(([via, label, glyph]) => `<button type="button" data-via="${via}">${licon(glyph)}<span>${label}</span><span class="count"></span></button>`).join(""));
$("menu-open").onclick = (e) => {
  // One current row, the most specific pressed (rows run general to specific): Graph, not
  // also the Dashboard it opens within.
  const rows = [...$("drawer-nav").children], here = [...rows].reverse().find((row) => $(row.dataset.via).getAttribute("aria-pressed") === "true");
  for (const row of rows) { row.hidden = $(row.dataset.via).hidden; row.setAttribute("aria-current", row === here ? "page" : "false"); }
  text($("drawer-nav").querySelector('[data-via="attention-tab"] .count'), $("attention-count").textContent);
  openRecent();
  // ☰ first, so closing returns there even when an edge swipe opened it (and not to search, whose
  // focus would bring the keyboard back); then the drawer, not its first row: no ring until Tab.
  // Focus goes back to ☰ only for a keyboard (a click with no pointer, or Escape); after a tap
  // nothing is left focused, so Safari paints no ring.
  keyed = !e.detail && !drag?.live;
  $("menu-open").focus({ preventScroll: true }); drawer.showModal(); drawer.focus();
  if (!drag?.live) { slide(-drawer.offsetWidth); getComputedStyle(drawer, "::backdrop").opacity; settle(true); } // read: the scrim starts clear
};
$("drawer").onclick = (e) => {
  keyed ||= !e.detail; const row = e.target.closest("button, a");
  const page = scratchLink(row) && plainClick(e); if (page) e.preventDefault(); // the viewer opens it, once the drawer is shut
  if (row || e.target === drawer) settle(false, () => row?.dataset.via ? $(row.dataset.via).click() : row?.dataset.pane ? navigate(row.dataset.pane) : page && viewLink(row));
};
$("drawer").addEventListener("cancel", (e) => { e.preventDefault(); keyed = true; settle(false); });
// Below the places, what you opened last (GET /api/recent, read as the drawer opens, as the
// app or the viewer's page loads, and as /api/state's scratch_rev moves on: never a poll), each
// with when it was opened. The panes paint at once, as last read (before any visit, the list's
// most active, with their age), and again when the read lands; scratch's pages then, opened or
// changed last, beneath them and in the wide sidebar, each opening in the viewer as the
// gallery's cards do.
let opened = [];
const recentList = (label, rows) => rows.length ? `<h2>${label}</h2>${rows.join("")}` : "";
function paintRecent() {
  const byId = new Map(panes.map((p) => [p.pane_id, p]));
  const recent = opened.length ? opened.flatMap((v) => byId.has(v.pane_id) ? [[byId.get(v.pane_id), since({ state_since: v.at })]] : [])
    : [...panes].sort(newestFirst).slice(0, 5).map((p) => [p, age(p)]);
  html($("drawer-panes"), recentList("Recent", recent.map(([p, when]) => `<button type="button" data-pane="${esc(p.pane_id)}"><span class="pane-icon"><img alt=""></span><span>${esc(paneName(p))}</span><time>${when}</time></button>`)));
  $("drawer-panes").querySelectorAll("img:first-child").forEach((img, i) => markWorking(img, recent[i][0], LOGOS));
}
function openRecent() { paintRecent(); loadPins(); loadRecent(); }
// It tracks the finger, as Gmail's does: dragged sideways while open, or in from the list's left
// edge, it follows with its scrim fading in step, then settles open or shut, shut once a third of
// it has gone or on a flick. A drag that starts vertical is left to scroll.
const drawer = $("drawer"), still = matchMedia("(prefers-reduced-motion: reduce)");
// .settling animates the release (or an open or close). Only the latest may finish: a new drag
// or settle cancels the one still settling.
let drag = null, settling, keyed;
const slide = (x) => { if (drag) drag.pos = x; drawer.style.transform = `translateX(${x}px)`; drawer.style.setProperty("--shown", 1 + x / drawer.offsetWidth); };
function settle(open, then) {
  clearTimeout(settling); drawer.classList.add("settling"); slide(open ? 0 : -drawer.offsetWidth);
  settling = setTimeout(() => { drawer.classList.remove("settling"); drawer.style.transform = ""; drawer.style.removeProperty("--shown"); if (!open) { drawer.close(); if (!keyed) document.activeElement?.blur(); then?.(); } }, still.matches ? 0 : 200);
}
addEventListener("touchmove", (e) => {
  if (!drag) return;
  const t = e.touches[0], dx = t.clientX - drag.x, dy = Math.abs(t.clientY - drag.y);
  if (!drag.live) {
    if (dy > Math.abs(dx)) { if (dy > 10) drag = edge = null; return; } // vertical: a scroll, not a drag, and not a Back either
    if (Math.abs(dx) < 10 || !drag.open && dx < 0) return;
    // From where it is, which may be partway through settling, read before .settling is dropped.
    const x = drawer.open && new DOMMatrix(getComputedStyle(drawer).transform).m41;
    drag.live = true; clearTimeout(settling); drawer.classList.remove("settling"); if (!drawer.open) $("menu-open").click(); drag.base = x === false ? -drawer.offsetWidth : x;
  }
  drag.v = (t.clientX - drag.at) / Math.max(1, e.timeStamp - drag.t); drag.at = t.clientX; drag.t = e.timeStamp;
  slide(Math.min(0, Math.max(-drawer.offsetWidth, drag.base + dx)));
}, { passive: true });
for (const id of PLACES) $(id).onclick = inApp(() => openPage(id.split("-")[0]));
$("empty-history").onclick = () => live.ask(`Find my previous sessions about "${$("search").value.trim()}".`);
$("empty-needs").onclick = () => { const needs = $("empty-needs").dataset.all === "needs"; if (needs) $("search").value = ""; filter = needs ? ["attention"] : []; scope.tools = []; stayPut({ acct: [] }); };
// Close only leaves the pane, exactly like Back (which stands in for it on a narrow screen).
$("back").onclick = $("close-pane").onclick = () => navigate();
// A phone's Back is also a swipe in from the left edge: it presses the Back of the pane, the
// view or Scratch's viewer (whose left edge is kept for it; on the list, the same swipe draws the drawer in). Not under an open sheet, not from a strip scrolled sideways (that swipe scrolls
// it), and not once the URL moved under the finger: Safari's own edge swipe went back already.
// One owner per swipe: the edge is the browser's wherever it has a page to go back to (a tab,
// or an installed app that says so: navigation.canGoBack from Safari 26.2; before it any history
// at all counts, which yields more often and never doubles), and there neither Back nor the
// drawer answers it, so the two can never slide in together (☰ still opens the drawer, and an open one still drags);
// ours only where the browser has nothing behind, and then the list's edge opens the drawer
// and nothing else, decided once the drag commits.
let edge = null, headingSwipe = null, headingClickUntil = 0;
// The view under the bar rides with the finger: 1:1 up to the threshold, a third of the way past it
// (and from the start where no session lies that way), capped. Let go past it, the view slides out and
// the next pane's slides in from the other side; short of it, or moved under, it springs back. The
// overview and terminal move together, so the gesture reads the same in either view. Reduced motion just switches.
const swept = [$("overview"), $("terminal")], shift = (x) => `translateX(${x}px)`;
const swipeTarget = (swipe, dx) => { const index = swipe.ids.indexOf(active), id = index >= 0 && swipe.ids[index + (dx < 0 ? 1 : -1)]; return id && panes.some((p) => p.pane_id === id) && !ending.has(id) ? id : null; };
let gliding = [], opening; // the last glide and the open it leads to, for the finger that takes the view back mid-way
const glide = (frames, ms = 180) => { gliding = swept.map((v) => { v.style.transform = ""; return v.animate(frames, { duration: still.matches ? 0 : ms }); }); };
const settleSwipe = () => { if (headingSwipe?.live) glide([{ transform: shift(headingSwipe.at), easing: "ease-out" }, { transform: "none" }]); headingSwipe = null; };
addEventListener("touchstart", (e) => {
  settleSwipe(); // a second finger cancels session navigation
  headingClickUntil = 0; // a fresh touch is intentional, even just after a swipe
  if (drag?.live) return; // a second finger: the drag stays the first one's
  const t = e.touches[0], scrolled = (n) => n instanceof Element && (n.scrollLeft > 0 || scrolled(n.parentNode));
  // The bar and the title below it are both header space. Keep the screen edges for
  // browser/PWA Back, and leave open menus and sheets to their own gestures.
  if (!WIDE.matches && active && e.touches.length === 1 && t.clientX >= 20 && t.clientX < innerWidth - 20 && e.target.closest("#heading, .pane-heading-text") && !document.querySelector("dialog[open], #pane-menu[open]")) {
    headingSwipe = { x: t.clientX, y: t.clientY, at: 0, href: location.href, live: false,
      ids: [...$("pane-list").children].filter((n) => n._p && !ending.has(n._p.pane_id)).map((n) => n._p.pane_id) };
  }
  edge = standalone() && !(globalThis.navigation?.canGoBack ?? history.length > 1) && !WIDE.matches && e.touches.length === 1 && t.clientX < 20 && !scrolled(e.target) && !document.querySelector("dialog[open]:not(#scratch-viewer)") ? { x: t.clientX, y: t.clientY, href: location.href } : null;
  drag = !WIDE.matches && e.touches.length === 1 && (drawer.open || edge && !active && !page && !viewer.open) ? { x: t.clientX, y: t.clientY, at: t.clientX, t: e.timeStamp, v: 0, open: drawer.open } : null;
}, { passive: true });
// A gesture the page moved under (a touchcancel, or a route() mid-swipe) springs back to where it began.
const dropGesture = () => { settleSwipe(); edge = null; if (drag?.live) settle(drag.open); drag = null; };
addEventListener("touchcancel", dropGesture);
addEventListener("touchmove", (e) => {
  if (!headingSwipe) return;
  const t = e.touches[0], dx = t.clientX - headingSwipe.x, ax = Math.abs(dx), dy = Math.abs(t.clientY - headingSwipe.y);
  if (!headingSwipe.live) {
    if (Math.max(ax, dy) < 10) return;
    if (ax <= dy * 2) { headingSwipe = null; return; } // vertical or diagonal: leave it to scrolling
    headingSwipe.live = true;
    for (const a of gliding) a.cancel(); clearTimeout(opening); // a glide still running would hold the view against the finger, and its open would take it away
  }
  e.preventDefault(); // a horizontal header swipe must not pan the page or tap a control
  headingClickUntil = performance.now() + 500;
  const free = swipeTarget(headingSwipe, dx) ? 60 : 0;
  headingSwipe.at = Math.sign(dx) * Math.min(120, Math.min(ax, free) + Math.max(0, ax - free) / 3);
  for (const v of swept) v.style.transform = shift(headingSwipe.at);
}, { passive: false });
addEventListener("click", (e) => {
  if (e.detail && performance.now() < headingClickUntil && e.target.closest("#heading, .pane-heading-text")) { e.preventDefault(); e.stopImmediatePropagation(); }
}, { capture: true });
addEventListener("touchend", (e) => {
  const swipe = headingSwipe, t = e.changedTouches[0], sdx = swipe ? t.clientX - swipe.x : 0;
  const past = swipe && !WIDE.matches && !e.touches.length && location.href === swipe.href && Math.abs(sdx) > 60 && Math.abs(t.clientY - swipe.y) < Math.abs(sdx) / 2;
  if (past) headingClickUntil = performance.now() + 500;
  const id = past && swipeTarget(swipe, sdx);
  if (id) {
    headingSwipe = null;
    // Out the way the finger went, in from the other side: the two meet unseen at opacity 0, where the
    // next pane is opened (the timer and the keyframes agree at 80ms, each segment eased on its own) if
    // nothing moved meanwhile: a Back landing first, or the pane going, must not be covered by it.
    const out = Math.sign(sdx) * innerWidth;
    glide([{ transform: shift(swipe.at), opacity: 1, easing: "ease-in" }, { transform: shift(out), opacity: 0, offset: .4 }, { transform: shift(-out), opacity: 0, offset: .4, easing: "ease-out" }, { transform: "none", opacity: 1 }], 200);
    opening = setTimeout(() => { const to = location.href === swipe.href && !WIDE.matches && swipeTarget(swipe, sdx); if (to) navigate(to, view); }, still.matches ? 0 : 80);
  } else settleSwipe();
  const dx = edge && t.clientX - edge.x;
  if (drag?.live && e.timeStamp - drag.t > 100) drag.v = 0; // held before letting go: no flick
  if (drag?.live) settle(drag.v > .5 || drag.v > -.5 && drag.pos > -drawer.offsetWidth * (drag.open ? 1 : 2) / 3);
  else if (dx > 60 && Math.abs(t.clientY - edge.y) < dx / 2 && location.href === edge.href) (viewer.open ? $("close-viewer") : active ? $("back") : page && $("dash-page").querySelector('[data-key="page-back"]'))?.click();
  edge = drag = null;
});
// Typing only rewrites the URL's q (url-state.js) in place: a whole route() per keystroke would refetch the pane.
const searched = () => { writeHash(formatHash({ ...parseHash(location.hash), q: $("search").value })); renderList(); };
$("search").oninput = searched;
$("clear-search").onclick = () => { $("search").value = ""; searched(); $("search").focus(); };
function setUsageMode(mode) {
  usageMode = mode;
  try { localStorage.setItem("tmuxrc-usage", usageMode); } catch {}
  paintUsage(); paintSettings();
}
// Wide, the strip's top edge is a seam like the fleet chart's: drag it taller to show more
// meters without scrolling them; a double-click restores its own
// height. Dragged under one row it closes, which turns the setting Off rather than keeping
// a zero height, so the menu says why it is gone and the notice's Undo brings it back. The
// height is per screen, like the sidebar's width; unset (the default) is the natural height,
// and CSS caps it so the pane list keeps most of the column.
const USAGE_KEY = "tmuxrc-usage-height", USAGE_MIN = 72;
let usageHeight = 0, usageDrag = 0;
try { usageHeight = Number(localStorage.getItem(USAGE_KEY)) || 0; } catch {}
function sizeUsage(px = usageHeight, persist = false) {
  const el = $("usage"), h = px && Math.max(USAGE_MIN, px);
  el.classList.toggle("sized", !!h);
  el.classList.toggle("closing", !persist && px > 0 && px < USAGE_MIN); // a drag only: keys stop at the floor
  el.style.setProperty("--usage-h", `${h}px`);
  if (persist) {
    usageHeight = h && el.offsetHeight; // what CSS let it be, not an over-drag
    el.style.setProperty("--usage-h", `${usageHeight}px`); // so a taller window later does not grow it past that
    try { if (usageHeight) localStorage.setItem(USAGE_KEY, String(usageHeight)); else localStorage.removeItem(USAGE_KEY); } catch {}
  }
}
// The separator's value and range (a focusable one owes them), from the height
// CSS let the strip be: capped at 60% of the sidebar, natural, or 0 while hidden. Observed, so
// they follow a paint showing or hiding it and a window resize moving the cap alike.
const fitUsage = new ResizeObserver(() => {
  const shown = $("usage").offsetHeight;
  for (const [key, value] of Object.entries({ min: USAGE_MIN, max: Math.round($("sessions").clientHeight * 0.6), now: shown })) $("usage-handle").setAttribute(`aria-value${key}`, value);
});
for (const el of ["usage", "sessions"]) fitUsage.observe($(el));
sizeUsage(); // before the first meters arrive, so they draw at the chosen height
// Only a release commits: a cancelled or lost capture (crossing the breakpoint) puts it back.
seam($("usage-handle"), (e) => sizeUsage(usageDrag = Math.max(1, $("usage").getBoundingClientRect().bottom - e.clientY)), (e) => {
  const was = usageMode, px = e.type === "pointerup" && usageDrag;
  usageDrag = 0;
  if (px >= USAGE_MIN) return sizeUsage(px, true);
  sizeUsage();
  if (!px) return; // a click, or no release
  setUsageMode("off");
  notice("Plan usage hidden. Turn it back on in Settings › Plan usage.", 8000, ["Undo", () => setUsageMode(was)]);
});
$("usage-handle").ondblclick = () => sizeUsage(0, true);
$("usage-handle").onkeydown = (e) => {
  const step = { ArrowUp: 16, ArrowDown: -16 }[e.key];
  if (step) { e.preventDefault(); sizeUsage($("usage").offsetHeight + step, true); }
};
// The strip is a glance; tapping it opens the usage view, where the trend and times read,
// by way of the dashboard, so its Back lands on the Plan usage card.
// An agent filter with no plan meters (it hides the card) is dropped, so the view has some.
const openUsage = () => {
  if (!usage.some((a) => scope.tools.includes(a.provider))) scope.tools = [];
  openDashboard(); openPage("usage");
};
$("usage").onclick = (e) => { const full = e.target.closest("[data-move]"); full ? moves.open(full.dataset.move) : openUsage(); };
$("usage").onkeydown = (e) => { if (e.target === $("usage") && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openUsage(); } };
// Needs you is a one-of filter; Sessions leaves it for the list, keeping any the menu set.
$("list-nav").querySelectorAll("[data-filter]").forEach((button) => { button.onclick = () => { filter = button.dataset.filter === "attention" ? ["attention"] : String(filter) === "attention" ? [] : filter; navigate(); }; }); // a tab is a request for the list
// System follows the device, as index.html's boot script does with nothing stored.
function setTheme(theme) {
  try { if (theme === "system") localStorage.removeItem("tmuxrc-theme"); else localStorage.setItem("tmuxrc-theme", theme); } catch {}
  const light = theme === "light" || (theme === "system" && matchMedia("(prefers-color-scheme: light)").matches);
  document.documentElement.classList.toggle("light", light);
  document.querySelector('meta[name="theme-color"]').content = light ? "#f5f7f6" : "#101312";
  document.querySelector('meta[name="apple-mobile-web-app-status-bar-style"]').content = light ? "default" : "black";
  paintSettings(); tellScratch();
}
matchMedia("(prefers-color-scheme: light)").addEventListener?.("change", () => { if (savedTheme() === "system") setTheme("system"); });
const savedTheme = () => { try { return localStorage.getItem("tmuxrc-theme") || "system"; } catch { return "system"; } };

// Settings (docs/design/sidebar.md): the things you set once. Each choice is a row of
// buttons, one pressed; the accounts are listed, and Manage accounts… opens their sheet.
function choices(id, options, value, pick) {
  html($(id), Object.entries(options).map(([v, label]) => `<button type="button" data-v="${v}" aria-pressed="${v === value}">${label}</button>`).join("")); // html() skips unchanged markup
  // The pressed button is redrawn: keep keyboard focus on its replacement.
  $(id).onclick = (e) => { const b = e.target.closest("[data-v]"); if (b) { pick(b.dataset.v); $(id).querySelector(`[data-v="${b.dataset.v}"]`).focus(); } };
}
function paintSettings() {
  if (!$("settings").open) return;
  html($("settings-accounts"), accounts.rows());
  choices("theme", { system: "System", light: "Light", dark: "Dark" }, savedTheme(), setTheme);
  // Wide, every meter shows, so it is on or off; a phone also has Auto (the urgent ones).
  // Its On is the phone's On when that is the setting, else Auto, so a click on it changes nothing.
  choices("usage-mode", WIDE.matches ? { [usageMode === "on" ? "on" : "auto"]: "On", off: "Off" } : USAGE_MODES, usageMode, setUsageMode);
  choices("sort", SORTS, sort, setSort);
  choices("pin-needs", { on: "On", off: "Off" }, pinNeeds ? "on" : "off", setPinNeeds);
  choices("fit-default", FIT_DEFAULTS, fitDefault, setFitDefault);
  choices("desktop-follows", { on: "On", off: "Off" }, followPhone, setFollowPhone);
  $("tall-rows").value = tallRows;
  show("sort-row", !WIDE.matches); // wide, the filter menu's Sort by sets it
}
$("settings-open").onclick = () => {
  if ($("settings").open) return $("settings").close();
  openBeside($("settings"), $("settings-open")); paintSettings();
  accounts.refresh(); // repaints Settings, as every refresh does while it is open
};
$("close-settings").onclick = () => $("settings").close();
// Wide, Settings and New window dock as a panel beside the sidebar, not over the screen:
// non-modal, so the list stays in view and live, and closed by Escape or a click anywhere
// but the panel or the button that opened it. A phone keeps its sheet.
function openBeside(dialog, opener) {
  dialog._opener = opener; // on a phone too: what reopens it (the Start row's Session)
  if (!WIDE.matches) return dialog.showModal();
  besides().forEach((d) => d !== dialog && d.close()); // one panel at a time
  dialog.classList.add("beside"); dialog.show();
  dialog.focus(); // show() does not move focus as showModal() does: the next Tab enters the panel
}
const besides = () => document.querySelectorAll("dialog.beside[open]");
// Capture phase, so a click that closes a modal over the panel (its ×) still sees the modal open.
document.addEventListener("click", (e) => {
  if (!document.querySelector("dialog:modal")) besides().forEach((d) => { if (!d.contains(e.target) && !d._opener.contains(e.target)) d.close(); });
}, true);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !document.querySelector("dialog:modal")) besides().forEach((d) => d.close()); });
// A click in a frame (the Scratch gallery) never reaches this document, but it takes the focus.
addEventListener("blur", () => { if (document.activeElement?.tagName === "IFRAME" && !document.querySelector("dialog:modal")) besides().forEach((d) => d.close()); });
// Closed by its × or Escape, focus goes back to what opened it; not after a launch, whose
// navigation has already put focus on the pane. The event is queued: a dialog open again by
// then (the top bar's Voice over an idle Chat) keeps its place.
for (const d of [$("settings"), $("launch-dialog"), $("voice-dialog")]) d.addEventListener("close", () => {
  if (d.open) return;
  if (d.classList.contains("beside") && [null, document.body].includes(document.activeElement)) d._opener?.focus({ preventScroll: true });
  d.classList.remove("beside");
});
// A phone's sheets close as their × does when dragged down, or tapped above (on the dim
// backdrop: modal, so the tap reaches nothing under it). Every sheet's heading leads with its ×.
for (const d of document.querySelectorAll("dialog:not(#drawer)")) { // the drawer drags itself
  const close = () => d.querySelector(".dialog-heading button, #send-cancel").click();
  dragToDismiss(d, { onClose: close });
  d.addEventListener("click", (e) => {
    const r = d.getBoundingClientRect();
    if (e.target === d && !WIDE.matches && d.matches(":modal") && (e.clientY < r.top || e.clientX < r.left || e.clientX > r.right)) close();
  });
}
// Crossing the breakpoint changes which form a panel takes (sheet or docked): close it.
WIDE.addEventListener?.("change", () => { [$("settings"), $("launch-dialog"), $("drawer")].forEach((d) => d.close()); tellScratch(); }); // the gallery's Back is a phone's
function zoom(delta) { fontSize = Math.max(9, Math.min(22, fontSize + delta)); $("terminal-scroll").style.setProperty("--term-font", `${fontSize}px`); text($("font-size"), fontSize); $("zoom-out").disabled = fontSize === 9; $("zoom-in").disabled = fontSize === 22; refit(); }
$("zoom-in").onclick = () => zoom(1); $("zoom-out").onclick = () => zoom(-1);
$("tail").onclick = () => { $("terminal-scroll").scrollTop = $("terminal-scroll").scrollHeight; wheelHome(active); };
// Overscroll past the top of the live view scrolls the pane's own app (overscroll.js). Only
// tools whose fullscreen mode takes the wheel: Codex, omp and shells write their history
// into tmux, which the view already shows, and the daemon refuses anything else that has
// not asked for mouse reports (an inline Claude Code), after which this pane stops asking.
// Touch takes the same path, since a fullscreen agent's phone view is one screen and nothing
// else reaches older output.
function paintWheelCue() {
  const pull = wheel.net ? 0 : wheel.pull / RESIST_PX;
  $("capture").style.transform = pull ? `translateY(${Math.round(pull * 24)}px)` : "";
  text($("scroll-cue"), wheel.net ? "In the app's history" : "Keep scrolling for the app's history");
  show("scroll-cue", !!(wheel.net || pull));
}
// Every wheel request for every pane goes through one queue, in order, so a return home
// can never overtake the notches that scrolled the app up.
// A failed request must not stall the queue behind it. Retries stay in their place in the
// queue, so a later gesture can never overtake them.
function wheelPost(id, lines, retries = 0) {
  const attempt = (left) => post(paneUrl(id, "wheel"), { lines }).catch((error) => {
    if (!left) throw error;
    return attempt(left - 1);
  });
  const request = wheelLine.then(() => attempt(retries));
  wheelLine = request.catch(() => {});
  return request;
}
async function flushWheel() {
  if (wheelInFlight || !wheelQueued || !active) return;
  // `gesture` is this pane visit's state: wheelHome replaces it, so a late answer to an
  // older visit can never touch the current one.
  const id = active, gesture = wheel, lines = Math.max(-30, Math.min(30, wheelQueued));
  wheelQueued -= lines; wheelInFlight = lines;
  try {
    const { sent } = await wheelPost(id, lines);
    if (!sent && gesture === wheel) { wheel = { ...overscrollState(), off: true }; wheelQueued = 0; paintWheelCue(); }
  } catch {
    // A failed request may still have been delivered. Err toward the app being further up,
    // since a return home that overshoots the bottom does nothing: an upward batch counts
    // as sent, a downward one as not, and the next gesture tries it again.
    if (gesture === wheel && lines < 0) { wheel.net -= lines; paintWheelCue(); }
  } finally { wheelInFlight = 0; flushWheel(); }
}
// Bring the app back to its bottom when you leave it scrolled up, then forget this pane's
// gesture. It sends every notch that went up (`up`, never reduced by scrolling down) plus
// two spares, since the downs may not have undone the ups (overscroll.js) and extra notches
// below the bottom do nothing, so a failed batch is simply sent again (twice at most).
// Sent as 30-notch requests, the daemon's limit.
function wheelHome(id) {
  for (let left = id && wheel.up ? wheel.up + 2 : 0; left > 0; left -= 30)
    wheelPost(id, -Math.min(30, left), 2).catch(() => {});
  wheel = overscrollState(); wheelQueued = 0; paintWheelCue();
}
function overscrollPane(dy) {
  const box = $("terminal-scroll"), pane = panes.find((p) => p.pane_id === active);
  if (dy < 0 && box.scrollTop === 0 && (earlier.top > 0 || earlier.end < latestGeometry[0])) { earlier.asked = true; loadEarlier(); }
  if (wheel.off || !dy || !AGENTS[pane?.tool]?.wheel || (dy < 0 && earlier.top > 0)) return; // tmux history first
  if (dy < 0 ? box.scrollTop > 0 : box.scrollTop + box.clientHeight < box.scrollHeight - 1) return;
  wheelQueued += overscroll(wheel, dy, performance.now());
  paintWheelCue(); flushWheel();
  clearTimeout(wheelSpring);
  wheelSpring = setTimeout(() => { if (!wheel.net) wheel.pull = 0; paintWheelCue(); }, IDLE_MS);
}
// Pinch-zoom arrives as a ctrl+wheel. deltaMode counts in px, ~16px lines (Firefox) or pages.
$("terminal-scroll").addEventListener("scroll", loadEarlier, { passive: true });
// A box that shrinks (the chips wrapping to a second row, the keyboard opening) keeps its
// scrollTop, so the tail would slide out of view and stop being followed: one at it stays.
new ResizeObserver(([{ target: s }]) => { if (s.clientHeight < termHeight && following()) s.scrollTop = s.scrollHeight; termHeight = s.clientHeight; }).observe($("terminal-scroll"));
$("terminal-scroll").addEventListener("wheel", (e) => { if (!e.ctrlKey) overscrollPane(e.deltaY * [1, 16, e.currentTarget.clientHeight][e.deltaMode]); }, { passive: true });
$("terminal-scroll").addEventListener("touchstart", (e) => { touchY = e.touches.length === 1 ? e.touches[0].clientY : null; }, { passive: true });
// A second finger drops the baseline, so the move after a pinch starts a new one.
$("terminal-scroll").addEventListener("touchmove", (e) => {
  if (e.touches.length !== 1) { touchY = null; return; }
  const y = e.touches[0].clientY;
  if (touchY !== null) overscrollPane(touchY - y);
  touchY = y;
}, { passive: true });
// A toolbar mode switch, on by default and persisted per browser as "on"/"off". `apply`
// paints the button's label and tip and applies the mode; returns whether it is on.
function modeSwitch(id, storageKey, apply) {
  let on = true;
  try { on = localStorage.getItem(storageKey) !== "off"; } catch {}
  const paint = () => { $(id).setAttribute("aria-pressed", String(on)); $(id).ariaLabel = $(id).dataset.tip = apply(on); };
  paint();
  $(id).onclick = () => { on = !on; paint(); try { localStorage.setItem(storageKey, on ? "on" : "off"); } catch {} };
  return () => on;
}
// Click mode: a tap on the terminal is a mouse click in the pane (the daemon drops it
// unless the pane's app asked for mouse reports). Select mode is the plain text view, for
// copying. Two explicit modes rather than guessing intent from drag-vs-tap, because a tap
// that meant "place the selection" would otherwise click whatever is under it.
modeSwitch("click-mode", "tmuxrc-click-mode", (on) => {
  $("capture").classList.toggle("clicks", on);
  html($("click-mode"), `${licon(on ? "pointer" : "cursor", 16)}${on ? "Click" : "Select"}`);
  return on
    ? "Click mode: taps click inside the app, like menus and agent rows. Tap to switch to Select for copying text."
    : "Select mode: drag to select and copy text. Tap to switch to Click to use the app's menus and rows.";
});
// Desktop key passthrough (keys.js): with the terminal focused, keystrokes go to the pane,
// so Esc, Tab, arrows, Ctrl chords and plain typing work as in a terminal. Focus is the
// switch: clicking the terminal hands it the keys, clicking the composer takes them back,
// and the terminal's ring shows which has them. An EMPTY composer (or password field)
// still hands on Esc and Ctrl-C, the interrupt keys, since there is nothing in it for them to act on. Off restores
// the browser's own keys (Tab between controls, Ctrl-F find). F6, the browser's own
// move-focus key, is held back from the pane and moves focus to this switch, so a
// keyboard user is never trapped in the terminal. Wide only: a phone has the key row, and
// the CSS hides this switch there.
const keysOn = modeSwitch("key-mode", "tmuxrc-key-passthrough", (on) => {
  $("terminal").classList.toggle("keys-live", on);
  html($("key-mode"), `${licon("keyboard", 16)}${on ? "Keys" : "Keys off"}`);
  return on
    ? "Keys on: with the terminal focused, typing, Esc, Tab, arrows and Ctrl keys go to the pane; F6 leaves the terminal. Click to keep them in the browser."
    : "Keys off: the browser keeps its keys. Click to send keystrokes to the pane while the terminal is focused.";
});
$("key-mode").addEventListener("click", () => { if (keysOn()) $("terminal-scroll").focus(); });
// Not sendKeys: a keystroke must not hold the global `sending` lock (which locks the
// composer and refuses the next key), nor refresh the whole state on every press.
const paneInput = inputQueue(({ pane, keys, literal }) => post(paneUrl(pane, "send"), { keys, literal, enter: false })
  .then(() => true, (error) => {
    if (error?.status === 404) leaveMissingPane(pane);
    notice("A keystroke could not be delivered. Check the terminal before typing on.");
    return false;
  }));
const passing = () => keysOn() && WIDE.matches && active && terminalVisible();
document.addEventListener("keydown", (e) => {
  if (!passing() || e.defaultPrevented) return;
  const key = tmuxKey(e, !getSelection().isCollapsed);
  // Only the open pane's own composer hands keys on. A sidebar card's Reply is about a
  // pane that may not be on screen, and an interrupt sent there would be sent blind.
  const empty = $("reply").contains(e.target) ? !draft().segments().length : e.target === $("secret") && !$("secret").value;
  const handOff = empty && ["Escape", "C-c"].includes(key?.keys);
  // The scroll box itself, not a link inside it: a focused link keeps Enter and Tab.
  if (!key || !(e.target === $("terminal-scroll") || handOff)) return;
  e.preventDefault();
  if (key.keys === "F6") $("key-mode").focus();
  else paneInput({ pane: active, repeat: e.repeat, ...key });
});
// A paste into the focused terminal types the clipboard's text into the pane.
$("terminal-scroll").addEventListener("paste", (e) => {
  const keys = e.clipboardData.getData("text/plain");
  if (!passing() || !keys) return;
  e.preventDefault();
  paneInput({ pane: active, keys, literal: true });
});
// The cell comes from monospace geometry, not the tapped node, so blank space right of
// the text still hits its row. Rows count up from the frame's last line — the edge it
// shares with the screen (see tmux.click). A tap on a link still follows the link.
$("capture").onclick = (event) => {
  const pre = $("capture");
  if (!active || !paintedFrame || captureDirty || !captureLines.length || !pre.classList.contains("clicks") || event.target.closest("a")) return;
  const probe = pre.appendChild(document.createElement("span"));
  probe.textContent = "0".repeat(100);
  const cell = probe.getBoundingClientRect().width / 100;
  probe.remove();
  const style = getComputedStyle(pre), box = pre.getBoundingClientRect();
  const top = box.top + parseFloat(style.paddingTop);
  const row = Math.floor((event.clientY - top) / ((box.bottom - parseFloat(style.paddingBottom) - top) / captureLines.length));
  const col = Math.floor((event.clientX - box.left - parseFloat(style.paddingLeft)) / cell) + 1;
  if (row < 0 || row >= captureLines.length || col < 1) return;
  // `text`, the row under the finger as the frame sent it, is what this daemon checks (tmux.click); `frame` is for an older one.
  const body = { from_bottom: shown.count - 1 - shown.kept[row], col, text: plainRow(shown.raw[shown.kept[row]]), frame: paintedFrame }, id = active;
  // A tap that lands on nothing answers sent:false, not an error; a failure is a gone or
  // replaced pane, and it drops any keys queued behind it, so it has to say so.
  paneInput.run(id, () => post(paneUrl(id, "click"), body)).catch(() => notice("The click could not be delivered. Check the terminal before typing on."));
};

// One dialog for both: the session <select> ends in "New session…" (value ""), which swaps
// in directory + name fields and posts /api/sessions instead of /api/windows.
const launchBody = $("launch-dialog").querySelector(".panel-body");
const launchMode = () => {
  const fresh = !$("launch-session").value;
  show("launch-new", fresh); text($("launch-title"), "New session");
  show("launch-teleport", !fresh); // a teleport opens a window in a session that exists
  launchBody.style.height = ""; // another form, another size
  if (loadingAgents()) holdHeight();
};
// The launchers and folders are the machine's the new window opens on: another session's, or
// for a new session the Machine picked (shown with more than one).
const launchMachine = () => $("launch-session").value ? machineOf($("launch-session").value) : $("launch-machine").value;
let launchOn = null; // the machine the sheet's launchers came from
const relaunch = () => { if (launchMachine() !== launchOn) loadLaunch(true); };
// New session… hides Teleport, so a teleport's account step goes with it (a launcher's stays).
$("launch-session").onchange = () => { launchMode(); relaunch(); if (!$("launch-session").value) launchPick?.back(teleport); };
$("launch-machine").onchange = relaunch;
// The name defaults to the directory's basename, shown as the placeholder so typing a
// name of your own simply overrides it.
const sessionName = (dir) => (dir.replace(/\/+$/, "").split("/").pop() || "").replace(/^~$/, "home").replace(/[^\w-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 64) || "main"; // the API's limit
$("launch-dir").oninput = () => { $("launch-name").placeholder = sessionName($("launch-dir").value.trim()); };
document.querySelectorAll(".start-session").forEach((b) => { b.onclick = () => openLaunch(true, b); }); // docked beside the sidebar too
$("new-window").onclick = () => openLaunch(false, $("new-window"));
// A phone's floating action (style.css .fab) folds to its icon as its list scrolls down, like
// Gmail's Compose, and opens out again scrolling up or at the top.
const foldOnScroll = (scroller, button, last = 0) => scroller.addEventListener("scroll", () => {
  const y = scroller.scrollTop;
  if (Math.abs(y - last) > 8 || y <= 0) { button.classList.toggle("folded", y > last && y > 0); last = y; }
}, { passive: true });
foldOnScroll($("sessions"), $("new-window"));
const LAST_DIR = "tmuxrc-last-dir";
let launchPick = null, launchLoad = 0; // the account picker (accounts.js), with several accounts; the newest load
let launchTap = 0; // the newest pick: one still waiting for the accounts is dropped by another, or by a change to the form
const loadingAgents = () => launchBody.classList.contains("waiting");
// A pick still waiting for the accounts is dropped; a launch under way keeps saying so.
const dropPick = () => { launchTap++; if (!launching) launchSay(...listSaid); };
$("launch-dialog").addEventListener("input", dropPick);
// The launchers, by machine, as last answered: asked for ahead (warmAgents) so the sheet opens
// with them. An open sheet keeps the list it drew; a newer one shows the next time it opens,
// since a row that moved or changed could be under a finger.
// installedOn: the machines an Install was started on. An installer ends when it ends, and a
// list from before then lacks its agent, so there each open asks afresh and waits, as it did
// before lists were kept.
const agentLists = new Map(), asking = new Map(), installedOn = new Set(); // asking: the request out for each, which a second ask joins
function fetchAgents(machine, fresh = false) {
  if (fresh || !asking.has(machine)) {
    const ask = request(onMachine("/api/launchers", machine)).then((d) => {
      if (asking.get(machine) !== ask) return; // a fresher ask replaced it
      agentLists.set(machine, d);
    }).finally(() => { if (asking.get(machine) === ask) asking.delete(machine); });
    asking.set(machine, ask);
  }
  return asking.get(machine);
}
const warmAgents = () => ["", ...machines.slice(1).filter((m) => m.online).map((m) => m.name)].forEach((m) => fetchAgents(m).catch(() => {}));
// The session whose pane was last on screen, which a launch's own pane is too: what the sheet
// opens on from the list. Kept across reloads.
const LAST_SESSION = "tmuxrc-last-session";
let lastSession = ""; // this tab's; "" with no pane in view, so coming back to one counts again
const keepSession = (session) => { if (session !== lastSession && (lastSession = session)) store(LAST_SESSION, session); };
const UNPICKED = ":"; // the dropdown before a choice; tmux allows no session name with a colon
const launchSay = (line, bad = false) => { text($("launch-error"), line); $("launch-error").classList.toggle("bad", bad); };
let listSaid = [""]; // how the list stands, shown again once a pick has nothing left to say
const listSay = (...said) => launchSay(...listSaid = said);
// Until a machine's list is in, blank rows and what is going on, and nothing else to tap. The
// body keeps that size after, so the × stays put too.
const holdHeight = () => { launchBody.style.height ||= `${launchBody.offsetHeight}px`; };
function launchWait(machine) {
  const rows = (agentLists.get(machine) || agentLists.get(""))?.launchers.length || Object.keys(AGENTS).length + 1;
  $("launch-choices").replaceChildren(...Array.from({ length: rows }, () => Object.assign(document.createElement("div"), { className: "wait" })));
  listSay("Loading agents..."); launchBody.classList.add("waiting");
  holdHeight();
}
const launchDesc = (icon) => icon === "shell" ? "A plain shell in the session's folder" : AGENTS[icon]?.desc;
function openLaunch(fresh, opener, kind) {
  if (opener) openBeside($("launch-dialog"), opener); else $("launch-dialog").showModal();
  $("launch-name").value = ""; // the placeholder (the directory's name) is the default
  $("launch-dir").value = stored(LAST_DIR) || "~";
  $("launch-dir").oninput();
  const sessions = yourSessions();
  $("launch-session").replaceChildren(...sessions.map((s) => new Option(s, s)), new Option("New session…", ""));
  // The session on screen, else the one last there. With neither, and several, none is
  // picked: a window in the wrong session is worse than one more tap.
  const at = [panes.find((p) => p.pane_id === active)?.session, scope.session, stored(LAST_SESSION)].find((s) => sessions.includes(s)) || (sessions.length > 1 ? UNPICKED : sessions[0]);
  if (at === UNPICKED) $("launch-session").prepend(Object.assign(new Option("Choose a session", UNPICKED), { disabled: true, hidden: true }));
  $("launch-session").value = fresh || !at ? "" : at;
  const online = machines.filter((m) => m.online);
  $("launch-machine").replaceChildren(...online.map((m, i) => new Option(m.name, i ? m.name : "")));
  show("launch-machine-row", online.length > 1);
  launchBody.classList.remove("waiting"); launchMode(); sideBySide.compare(false);
  // Chat and Voice start as their own buttons do; greyed, the line under them says why.
  kindHome(); // the Start row may still sit in a docked Chat panel (its pick moves it there)
  const kinds = [...$("launch-kind").querySelectorAll("[data-start]")];
  kinds.forEach((b) => { b.dataset.why = live.why(b.dataset.start === "chat"); });
  show("launch-kind", kinds.some((b) => !b.dataset.why)); text($("launch-sub"), "Start an agent or shell in a new tmux window.");
  if (kind) kindRow.querySelector(`[data-start=${kind}]`).click(); // the top bar's Chat or Voice
  accounts.refresh(); // for the account step, and a teleport waits for it
  return loadLaunch();
}
// `switched`: to another machine, in an open sheet. Its session and machine stay, to switch back.
async function loadLaunch(switched = false) {
  launchPick?.remove(); launchPick = null;
  const load = ++launchLoad, machine = launchOn = launchMachine(); // a second open, or a close, while this one loads makes it stale
  const mine = () => load === launchLoad && $("launch-dialog").open;
  listSay(""); $("launch-dirs").replaceChildren(); moreAgents([]);
  show("launch-several", !machine); // a comparison's worktrees are this machine's
  // Suggestions only (open panes' and past agent sessions' directories); any path works.
  // Only this load's: a slower answer from the machine picked before must not land.
  request(onMachine("/api/sessions/dirs", machine)).then((d) => { if (mine()) $("launch-dirs").replaceChildren(...d.dirs.map((dir) => new Option(dir))); }, () => {});
  const fresh = installedOn.has(machine);
  if (fresh) agentLists.delete(machine);
  const asked = fetchAgents(machine, fresh);
  try {
    if (!agentLists.has(machine)) {
      launchWait(machine); launchBody.classList.toggle("switched", switched);
      await asked;
      if (!mine()) return;
    } else asked.catch(() => {});
    launchBody.classList.remove("waiting"); listSay("");
    $("launch-choices").replaceChildren(...agentLists.get(machine).launchers.map((launcher) => {
      const button = document.createElement("button");
      const logo = document.createElement("img");
      logo.src = Object.prototype.hasOwnProperty.call(LOGOS, launcher.icon) ? LOGOS[launcher.icon] : launcher.icon || "/tmux-logomark.svg"; logo.alt = "";
      const label = document.createElement("span");
      const name = document.createElement("strong"); name.textContent = launcher.label;
      // What it starts, one muted line: a variant's model (its label's parenthesis), else the
      // tool. No account here: one with several accounts asks for it in the next step.
      const desc = document.createElement("small");
      desc.textContent = /\((.+)\)/.exec(launcher.label)?.[1] || launchDesc(launcher.icon) || launchDesc(launcher.provider) || "A configured launcher";
      label.append(name, desc);
      // A launcher whose command the daemon can't find stays VISIBLE — the user
      // configured it, so hiding it would only be a second mystery — but is disabled and
      // states the reason, instead of opening a window that dies in milliseconds.
      // The marker outlives the disabled flag, which launchWindow's `finally` clears on
      // every button: without it one failed launch would re-arm the entries the daemon
      // has just told us cannot run.
      if (launcher.unavailable) { button.dataset.unavailable = launcher.unavailable; desc.textContent = launcher.unavailable; }
      button.append(logo, label);
      if (!launcher.unavailable) button.insertAdjacentHTML("beforeend", licon("plus"));
      button.disabled = !!launcher.unavailable;
      button.dataset.provider = launcher.provider || ""; button.dataset.label = launcher.label;
      if (launcher.solo) button.dataset.solo = launcher.solo; // greyed in compare mode; a tap says why
      button.onclick = () => sideBySide.add(launcher) || withAccount(launcher.provider, () => launchWindow(launcher.label, button));
      return button;
    }));
    moreAgents(agentLists.get(machine).more || [], machine);
  } catch {
    if (!mine()) return;
    const again = document.createElement("button");
    again.textContent = "Try again"; again.onclick = () => loadLaunch(switched);
    $("launch-choices").replaceChildren(again); listSay("Could not load the agents.", true);
    launchBody.classList.remove("waiting");
  }
}
// An agent or a teleport was picked: with several accounts the account step comes first. The
// accounts can take seconds, so the sheet doesn't wait for them: only a pick they matter to,
// made before they ever came, does. Each machine offers its own accounts (accounts.js).
// `must`: only with this open's answer, or the wrong one
// is asked.
async function withAccount(provider, start, must) {
  if (launching) return; // an install or a launch under way
  const tap = ++launchTap, load = launchLoad;
  if ($("launch-session").value === UNPICKED) return launchSay("Choose a session first.", true);
  if (must || accounts.profiled(provider) && !accounts.known()) {
    launchSay("Checking the accounts...");
    const fresh = await accounts.ready();
    if (tap !== launchTap || load !== launchLoad || !$("launch-dialog").open) return;
    if (!fresh && must) return launchSay("The accounts could not be loaded. Try again.", true);
    launchSay(...listSaid);
  }
  holdHeight(); // the account step is shorter than the list: the sheet keeps its size
  launchPick?.remove(); launchPick = accounts.picker($("launch-choices"), $("launch-session"), () => launchOn); // drawn from the accounts as they are now
  launchPick.pick(provider, start);
}
// A tap that began on another control, or the second of a double tap with something else now
// under it, was not aimed at the button it lands on: the sheet's buttons ignore it.
let press = {};
document.addEventListener("pointerdown", (e) => {
  const on = e.target.closest("button"), again = e.timeStamp - press.when < 400 && Math.hypot(e.clientX - press.x, e.clientY - press.y) < 30;
  press = { on, stray: again && on !== press.on, when: e.timeStamp, x: e.clientX, y: e.clientY, down: true };
}, true);
document.addEventListener("pointercancel", () => { press.down = false; }, true);
document.addEventListener("click", (e) => {
  const button = e.target.closest("#launch-dialog button");
  if (button && e.detail && press.down && (press.stray || press.on !== button)) e.stopPropagation(); // detail 0: the keyboard, or a script
  press.down = false; // a screen reader's click may come with no press
}, true);
// Known agents missing here that can be installed now, folded under one row that opens closed
// every time. A line opens to the command its Install runs, in a session of its own; only the
// agent's name goes back.
const SOURCES = { npm: "npm", uv: "uv", script: "official script" };
function moreAgents(more, machine) {
  const box = $("launch-more"), head = document.createElement("summary");
  box.open = false; box.hidden = !more.length;
  head.append("Try another agent…"); head.insertAdjacentHTML("beforeend", licon("chevronDown"));
  box.replaceChildren(head, ...more.map((agent) => {
    const line = document.createElement("details");
    line.innerHTML = `<summary><img alt=""><span><strong></strong><small></small></span>${agent.login ? "<em>Account</em>" : ""}</summary><code></code><button type="button">${licon("download")}Install</button>`;
    line.querySelector("img").src = agent.icon;
    line.querySelector("strong").textContent = agent.label;
    line.querySelector("small").textContent = `${agent.desc} · ${SOURCES[agent.source]}`;
    line.querySelector("code").textContent = agent.command;
    const install = line.querySelector("button");
    install.onclick = async () => {
      const load = launchLoad, current = () => load === launchLoad && $("launch-dialog").open; // a reply after a switch is dropped
      if (launching) return;
      dropPick(); launchPick?.back(); // a pick waiting for the accounts is dropped
      launching = install.disabled = true; launchSay(`Installing ${agent.label}...`);
      try {
        const data = await post(onMachine(`/api/agents/${agent.name}/install`, machine), {});
        installedOn.add(machine);
        if (current()) { $("launch-dialog").close(); openLaunched(data.pane_id, undefined, undefined, "terminal"); }
      } catch (error) { if (current()) launchSay(error.detail || "The install could not be confirmed. Check sessions before retrying.", true); }
      finally { launching = install.disabled = false; }
    };
    return line;
  }));
}
// Compare mode (side-by-side.js): the repository starts as the open pane's folder.
$("launch-several").onclick = () => { dropPick(); launchPick?.back(); sideBySide.compare(!sideBySide.comparing(), panes.find((p) => p.pane_id === active)?.cwd || $("launch-dir").value); };
$("close-launch").onclick = () => $("launch-dialog").close();
// The Start row goes with the choice: Chat or Voice carries it to the top of their sheet,
// pressed on the pick, so Session is one tap back (it reopens the sheet as its opener did).
// On a wide screen that sheet opens where New session was; it docks once it starts (live.js).
// The row comes home when that sheet closes, or when New session opens over a docked Chat.
const kindRow = $("launch-kind");
const pressKind = (b) => kindRow.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
const kindHome = () => { $("launch-sub").before(kindRow); pressKind(kindRow.firstElementChild); };
// The event is queued: crossing the breakpoint closes and reopens the sheet before it runs.
$("voice-dialog").addEventListener("close", () => $("voice-dialog").open || kindHome());
kindRow.onclick = (e) => {
  const b = e.target.closest("button"), kind = b?.dataset.start, busy = kind && live.kind();
  if (!b) return;
  // Greyed (asked afresh: a conversation that ended since the sheet opened was what made the
  // other mode available), or the other mode while a conversation runs (opening would only
  // bring that one back, so the pick would not take): the sheet's own line says why.
  if (kind) b.dataset.why = live.why(kind === "chat");
  const why = b.dataset.why || (busy && busy !== kind && `End ${busy === "chat" ? "the chat" : "Live Mode"} first.`);
  if (why) { text(b.closest("dialog").querySelector("[role=status]"), why); return; }
  if (!kind) { if (kindRow.closest("#voice-dialog")) { $("voice-close").click(); $("launch-dialog")._opener.click(); } return; }
  const opener = $("launch-dialog")._opener;
  pressKind(b); $("launch-dialog").close();
  if (WIDE.matches && opener && !busy) { $("voice-dialog")._opener = opener; $("voice-dialog").classList.add("beside"); }
  live.open[kind](false);
  $("voice-dialog").querySelector(".dialog-heading").after(kindRow);
};
let launching = false, launched = null;
// Go to a window the daemon just opened (a launcher, or a chat resume). Record the id BEFORE
// navigating to it: startState only *starts* a fetch, so the hashchange this triggers
// reaches render() while `panes` is still the previous poll's, without the pane that was
// created a moment ago. See awaitingLaunch. `at` is when the daemon reported it.
function openLaunched(id, at = Date.now(), draft, tab = "summary") {
  launched = { id, at };
  // The exemption expires on a clock, but only a render can act on it, and renders are
  // driven by /api/state — which may be parked on a 25s long poll. One scheduled render
  // at the deadline is what makes LAUNCH_GRACE_MS mean anything at all. No cancellation: an
  // extra render is idempotent, and both the pane-appeared and user-moved-on cases are
  // already handled (by the pane being found, and by leaveMissingPane's stillOnPane).
  setTimeout(render, at + LAUNCH_GRACE_MS - Date.now());
  startState(); navigate(id, tab, { draft });
}
async function launchWindow(launcher, button) {
  const session = $("launch-session").value, name = $("launch-name").value.trim() || $("launch-name").placeholder;
  if (launching) return;
  if (!session && !/^[\w-]{1,64}$/.test(name)) return launchSay("Session names are letters, digits, - and _ only.", true);
  launching = true; launchSay(session ? "Creating window..." : "Starting session...");
  $("launch-choices").querySelectorAll("button").forEach((button) => { button.disabled = true; });
  try {
    const account = launchPick?.account(button?.dataset.provider);
    const data = await (session ? post("/api/windows", { session, launcher, account })
      : post(onMachine("/api/sessions", $("launch-machine").value), { name, cwd: $("launch-dir").value.trim() || "~", launcher, account }));
    if (!session) try { localStorage.setItem(LAST_DIR, $("launch-dir").value.trim()); } catch {}
    $("launch-dialog").close(); openLaunched(data.pane_id);
  } catch (error) {
    launchSay(error.detail || "Creation could not be confirmed. Check sessions before retrying.", true);
    // The list was a snapshot from the GET; if the daemon has since decided it can't run
    // this one, believe it now rather than leaving a button that only ever re-shows the
    // same refusal. The marker is what `finally` restores from, so setting it is enough.
    // ONLY on 400, the preflight's own status: every FastAPI error carries a `detail`, so
    // a stale session (404) or any other transient refusal would otherwise disable a
    // perfectly good launcher for the rest of the dialog over something that isn't
    // about the command at all.
    if (button && error.status === 400 && error.detail) button.dataset.unavailable = error.detail;
  }
  finally { launching = false; $("launch-choices").querySelectorAll("button").forEach((button) => { button.disabled = "unavailable" in button.dataset; }); }
}

// Teleport: a claude.ai/code session continued in a window here, in a fresh worktree of its
// repository and under its own name; the daemon looks both up (docs/design/teleport.md).
async function teleport() {
  const cloud = $("teleport-id").value.trim();
  if (launching || !cloud) return;
  launching = true; launchSay("Teleporting...");
  try {
    // No timeout: the daemon asks claude.ai first, and a request given up on here could
    // still open its window, which a retry would then open twice.
    const data = await post("/api/teleport", { cloud, session: $("launch-session").value, account: launchPick?.account("claude") }, NO_TIMEOUT);
    $("teleport-id").value = ""; syncTeleportButton();
    $("launch-dialog").close(); openLaunched(data.pane_id);
    if (data.also?.length) notice(`Only ${data.repo} is checked out for this session. It also worked in ${data.also.join(", ")}.`, 10000);
  } catch (error) { launchSay(error.detail || "The session could not be teleported. Check sessions before retrying.", true); }
  finally { launching = false; }
}
$("teleport-go").onclick = () => { if ($("teleport-id").value.trim()) withAccount("claude", teleport, true); };
function syncTeleportButton() {
  $("teleport-go").disabled = !$("teleport-id").value.trim();
}
$("teleport-id").oninput = syncTeleportButton;
$("teleport-id").onkeydown = (e) => { if (e.key === "Enter") $("teleport-go").click(); };

const standalone = () => navigator.standalone || matchMedia("(display-mode: standalone)").matches; // installed, not a browser tab
function fitViewport() {
  const viewport = window.visualViewport, root = document.documentElement;
  const focused = document.activeElement;
  const textInput = focused?.tagName === "INPUT"
    && ["text", "search", "email", "url", "tel", "number", "password"].includes(focused.type);
  const editing = focused?.isContentEditable
    || ((textInput || focused?.tagName === "TEXTAREA") && !focused.readOnly && !focused.disabled);
  // Installed mode lets iOS reserve the status bar outside the app. Fill that
  // available viewport while browsing; editors still follow the keyboard.
  root.classList.toggle("standalone-fill", !!standalone() && !editing);
  root.classList.toggle("editing", !!editing); // the keyboard is up: the tab bar steps aside (style.css)
  // Only an editor measures: iOS resizes the visual viewport, not the layout viewport, for
  // its keyboard. At rest CSS sizes the app from dvh, so a height measured with the keyboard
  // up (or mid-dismissal, or while backgrounded) has nothing left to strand.
  if (!editing) for (const name of ["--app-height", "--app-top"]) root.style.removeProperty(name);
  else if (viewport?.scale === 1) {
    root.style.setProperty("--app-height", `${viewport.height}px`);
    root.style.setProperty("--app-top", `${viewport.offsetTop}px`);
  }
}
window.visualViewport?.addEventListener("resize", fitViewport);
window.visualViewport?.addEventListener("scroll", fitViewport);
window.addEventListener("resize", fitViewport);
document.addEventListener("focusin", fitViewport);
document.addEventListener("focusout", () => requestAnimationFrame(fitViewport));
// Crossing the breakpoint changes which elements are hidden, and only render() knows
// that. Without this, widening the window leaves the list hidden until the next poll
// repaints — and narrowing it leaves a sidebar with no room, which is the worse half.
// Older iOS Safari has only the deprecated addListener, and calling the modern name
// unguarded would throw here and abort the whole module — breaking the phone UI to add
// a wide-screen affordance those browsers can never show.
// The wide sidebar takes the header's controls into its slots, in this order; a phone
// gets them back where index.html put them (a comment marks each home), so every control
// is one element with one set of listeners, whichever layout it is in.
const CHROME = { "sb-head": ["brand", "connection", "chat", "live-mode", "collapse"], "sb-nav": ["settings-open"], "sb-sess": ["new-window"], "sb-sticky": ["find"] };
const homes = {};
let railPlaced = null;
function placeChrome() {
  railPlaced = null;
  for (const [slot, ids] of Object.entries(CHROME)) for (const id of ids) {
    if (!homes[id]) $(id).before(homes[id] = document.createComment(id));
    if (WIDE.matches) $(slot).append($(id)); else homes[id].after($(id));
  }
  $("sb-sticky").before($("sb-nav"), $("sb-recent"));
  // The account filter (accounts.js) is a group in the filter menu in both layouts (a phone's
  // opens as a bottom sheet); the active filters' chips are placed by placePill().
  renderSidebar.picker.lastChild.append(machGroup, accounts.filter, idleOpt, ...renderSidebar.views);
  placePill();
}
// The active filters' chips: under search (a phone's list hides them there: its filter button
// and the list's foot say it), and on a phone's dashboard (no search there) under its header,
// so a filter is never on without saying so. There the filter button moves into the header
// too, beside New window: the dashboard's filter row folds behind it (style.css). A card's own
// view follows the same filters, and on a phone its head is the bar: the button and the chips go
// in it, which a view's rebuild keeps (atlas.js renderHeatView), so neither loses focus.
// Plan usage follows none of them: it charts its own pick of accounts (usage-view.js), so its
// head holds that pick's button instead, the one funnel there, and wide it sits by the range.
function placePill() {
  const phone = !WIDE.matches, bar = phone && $("dash-page").querySelector(":scope > .landing-head"), dash = phone && dashboard;
  const own = page === "usage" && (usageView._filter ||= usageView.querySelector(".uv-filter")), to = own && (bar || usageView.firstChild);
  if (own && own.parentElement !== to) to.append(own); // held by the view: another view drops the head it sat in
  const head = !own && CARDS[page] && bar;
  const picker = renderSidebar.picker, at = head ? picker : bar ? $("find") : dash ? document.querySelector(".app-header") : $("find");
  // A wide graph seats it atop its own buttons, where its full screen, which covers the sidebar, keeps it.
  const tools = !phone && page === "graph" && dashboardVisible() && graphView.querySelector(".fg-tools");
  if (tools) { if (picker.parentElement !== tools) tools.prepend(picker); }
  else if (head) { if (picker.parentElement !== head) head.append(picker); }
  else if (dash && picker.nextElementSibling !== $("new-window")) $("new-window").before(picker);
  else if (!dash && picker.parentElement !== $("find")) $("find").append(picker);
  if (accounts.pill.previousElementSibling !== at) at.after(accounts.pill);
}
// Folded to the rail, the controls move in the DOM to the order they show in (expand, +,
// search, filter, Dashboard, Chat, Voice, the panes, Settings), so Tab walks them top down.
function placeRail() {
  const rail = $("app").classList.contains("rail");
  if (rail === railPlaced) return;
  if (rail) { $("sb-sticky").after($("sb-nav")); $("sb-nav").append($("chat"), $("live-mode")); $("side-list").after($("settings-open")); } else placeChrome();
  railPlaced = rail;
}
// Two filters that combine, not one radio group: the radios still group by their name.
renderSidebar.picker.lastChild.setAttribute("role", "group");
placeChrome();
// route() again, not just render(): a pane URL without a view opens on a different tab once wide.
const resizeWorkspace = () => { placeChrome(); paintUsage(); route(); };
if (WIDE.addEventListener) WIDE.addEventListener("change", resizeWorkspace);
else if (WIDE.addListener) WIDE.addListener(resizeWorkspace);
// Kill the pane's whole tmux window. Buried in the overflow menu, not on the X: an X reads
// as "close this view", and pressing it should never end a process. 404 means it is already
// gone, the outcome asked for.
dismissable($("pane-menu"));
// The item just hid: a keyboard's focus moves to the menu's button. A tap's is dropped, or the
// sheet the item opens hands it back on close and iOS paints a ring on the button.
const closePaneMenu = () => { const keyed = document.activeElement?.matches(":focus-visible"); $("pane-menu").open = false; keyed ? $("pane-menu-button").focus() : document.activeElement?.blur(); };
// The Layout picker's trigger: one fixed layout glyph (a grid, as Meet's "Adjust view"); its value says which layout is on.
$("review-layout-picker").querySelector("summary").insertAdjacentHTML("afterbegin", licon("dashboard", 18));
html($("kill-pane"), `${licon("power", 18)}<span>Kill window</span>`);
// Pin or Unpin, as render() labels it: the pane's session to the top of the list, on every device
// (openbus/session_pins.py; not the scratch pages' pins above).
$("pin-pane").onclick = async () => {
  closePaneMenu();
  const { pane_id, birth, pinned } = panes.find((p) => p.pane_id === active);
  try { await post(paneUrl(pane_id, "pin"), { birth: birth ?? "", unpin: pinned }); } // the state poll brings the list
  catch (e) { notice(`Could not ${pinned ? "unpin" : "pin"} this session: ${e.detail || e.message}`, 6000); }
};
// Rename: the pane's own name (kept in tmux; it beats the title its agent sets, and empty
// gives that back) and its tmux session's, both of which go stale as the work moves on.
// No "name" in its fields' ids or labels: iOS takes such a field for a person's and offers a contact.
html($("rename-pane"), `${licon("pencil", 18)}<span>Rename…</span>`);
$("close-rename").onclick = () => $("rename-dialog").close();
html($("question-snooze"), `${licon("clock", 15)}<span>Snooze</span>`);
$("close-snooze").onclick = () => $("snooze-choices").inert || $("snooze-dialog").close();
$("snooze-dialog").addEventListener("cancel", (e) => { if ($("snooze-choices").inert) e.preventDefault(); });
function snoozePresets(nowMs = Date.now()) {
  const fmt = (ms) => new Date(ms).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const now = new Date(nowMs);
  const tmrw9 = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 9, 0, 0, 0).getTime();
  return [
    ["30 minutes", `Until ${fmt(nowMs + 1800e3)}`, Math.round((nowMs + 1800e3) / 1000)],
    ["2 hours", `Until ${fmt(nowMs + 7200e3)}`, Math.round((nowMs + 7200e3) / 1000)],
    ["4 hours", `Until ${fmt(nowMs + 14400e3)}`, Math.round((nowMs + 14400e3) / 1000)],
    ["Tomorrow 9:00 AM", `Until tomorrow ${fmt(tmrw9)}`, Math.round(tmrw9 / 1000)],
    ["Until new ask", "Wakes when the prompt changes or you reply", null],
  ];
}
function showSnoozeError(prefix, error) {
  const msg = `${prefix}: ${error.detail || error.message}`;
  if (error.status === 409 || error.status === 404) {
    if ($("snooze-dialog").open) $("snooze-dialog").close();
    notice(msg, 6000);
    startState();
    return;
  }
  if ($("snooze-dialog").open) text($("snooze-error"), msg);
  else notice(msg, 6000);
}
async function submitSnooze(paneId, until, birth = "", askId = "") {
  text($("snooze-error"), "");
  $("snooze-choices").inert = true;
  try {
    const res = await post(paneUrl(paneId, "snooze"), { until, birth, ask_id: askId });
    const target = panes.find((p) => p.pane_id === paneId);
    if (target) target.snooze = res?.snooze ?? { until };
    $("snooze-dialog").close();
    if (res?.warning) notice(res.warning, 8000);
    render(); startState();
  } catch (error) {
    showSnoozeError("Could not snooze", error);
  } finally { $("snooze-choices").inert = false; }
}
async function wakePane(paneId, birth) {
  const target = panes.find((p) => p.pane_id === paneId);
  birth ??= target?.birth ?? "";
  text($("snooze-error"), "");
  if ($("snooze-dialog").open) $("snooze-choices").inert = true;
  try {
    await request(`${paneUrl(paneId, "snooze")}?birth=${encodeURIComponent(birth)}`, { method: "DELETE" });
    if (target) delete target.snooze;
    if ($("snooze-dialog").open) $("snooze-dialog").close();
    render(); startState();
  } catch (error) {
    showSnoozeError("Could not wake", error);
  } finally { $("snooze-choices").inert = false; }
}
function openSnooze(paneId = active) {
  const pane = panes.find((p) => p.pane_id === paneId);
  if (!pane || !rawNeedsYou(pane)) return;
  const snoozed = isSnoozed(pane);
  text($("snooze-title"), snoozed ? "Change snooze" : "Snooze");
  text($("snooze-what"), `${paneName(pane)} · ${snoozed ? snoozeUntilText(pane.snooze?.until) : "Hides from Needs you and pauses push alerts until then."}`);
  text($("snooze-error"), "");
  const rows = [
    ...(snoozed ? [["Wake now", "Return to Needs you right away", () => wakePane(pane.pane_id, pane.birth)]] : []),
    ...snoozePresets().map(([label, sub, until]) => [label, sub, () => submitSnooze(pane.pane_id, until, pane.birth ?? "", pane.ask_id ?? "")]),
  ];
  $("snooze-choices").replaceChildren(...rows.map(([label, sub, go]) => {
    const b = document.createElement("button"); b.type = "button";
    html(b, `<span><strong>${esc(label)}</strong>${sub ? `<small>${esc(sub)}</small>` : ""}</span>`);
    b.onclick = go; return b;
  }));
  $("snooze-dialog").showModal();
}
$("question-snooze").onclick = () => openSnooze(active);
$("snooze-change").onclick = () => openSnooze(active);
$("snooze-wake").onclick = () => wakePane(active);
$("snooze-pane").onclick = () => {
  closePaneMenu();
  const pane = panes.find((p) => p.pane_id === active);
  if (pane && isSnoozed(pane)) wakePane(active); else openSnooze(active);
};
let renaming; // the pane the sheet opened for: a newer one under its %N is refused (birth)
$("rename-pane").onclick = () => {
  closePaneMenu();
  // A save still pending owns the sheet: it reopens as it was left, and that save's answer closes it.
  if ($("rename-save").disabled) return $("rename-dialog").showModal();
  renaming = panes.find((p) => p.pane_id === active);
  if (!renaming) return;
  // defaultValue is what "unchanged" means: a session's own odd name is never sent back as is.
  $("pane-label").value = $("pane-label").defaultValue = renaming.name || "";
  $("pane-label").placeholder = renaming.name ? "" : paneName(renaming);
  $("session-label").value = $("session-label").defaultValue = renaming.session || "";
  text($("rename-error"), "");
  $("rename-dialog").showModal();
  $("pane-label").select();
};
// What the daemon takes for a session name (server.py RenameBody, which refuses anything else with a 422).
const SESSION_HINT = "A session name is letters, digits, spaces, _ and -, starting with a letter or digit.";
$("rename-form").onsubmit = async (e) => {
  e.preventDefault();
  const body = { birth: renaming.birth ?? "", was: renaming.session || "" };
  for (const [key, id] of [["name", "pane-label"], ["session", "session-label"]]) if ($(id).value !== $(id).defaultValue) body[key] = $(id).value;
  if (!("name" in body || "session" in body)) return $("rename-dialog").close();
  $("rename-save").disabled = true;
  try {
    await post(paneUrl(renaming.pane_id, "rename"), body);
    $("rename-dialog").close(); // the daemon wakes its watcher: the next poll shows the new name
  } catch (error) {
    text($("rename-error"), error.status === 422 && "session" in body ? SESSION_HINT : `Could not rename: ${error.detail || error.message}`);
  } finally { $("rename-save").disabled = false; }
};
// `birth` is the incarnation the menu or sheet was drawn for: a newer pane under its %N is refused.
async function killWindow(pane, birth) {
  if (!pane) return;
  try { await endPane(pane, `close?birth=${encodeURIComponent(birth ?? "")}`, "Closing…"); } catch (error) { if (error.status !== 404) notice(`Could not kill this window: ${error.detail || error.message}`, 6000); }
}
// Confirmed in the app's own sheet, like Expunge, rather than a native confirm().
$("kill-pane").onclick = () => { closePaneMenu(); const pane = active, birth = panes.find((p) => p.pane_id === pane)?.birth; expungeSheet("Kill this tmux window? Whatever is running in it will end.", () => killWindow(pane, birth), KILL); };
// Export all: the parts the server offers (openbus/export.py PARTS), sized once measured.
let exportParts = [];
const bytes = (n) => n < 1e6 ? `${Math.ceil(n / 1e3)} kB` : n < 1e9 ? `${Math.round(n / 1e6)} MB` : `${(n / 1e9).toFixed(1)} GB`;
const exportSum = () => {
  const on = exportParts.filter((p) => $("export-parts").querySelector(`[value="${p.part}"]`).checked);
  text($("export-total"), on.some((p) => p.bytes == null) ? "Total: measuring…" : `Total: ${bytes(on.reduce((n, p) => n + p.bytes, 0))} before compression`);
  $("export-go").href = `/api/export?${on.map((p) => `part=${p.part}`).join("&")}`;
};
$("export-parts").onchange = exportSum;
$("close-export").onclick = $("export-go").onclick = () => $("export-dialog").close();
$("export-open").onclick = async () => {
  $("export-dialog").showModal();
  for (const sizes of [false, true]) { // the labels at once, the sizes when the walk is done
    try { exportParts = await request(`/api/export/parts?sizes=${sizes}`, {}, 120000); } catch { return text($("export-total"), "Couldn't measure the parts."); }
    if (!sizes) html($("export-parts"), exportParts.map((p) => `<label class="acct-check${p.default === null ? " locked" : ""}"><input type="checkbox" value="${p.part}"${p.default === false ? "" : " checked"}${p.default === null ? " disabled" : ""}><span>${esc(p.label)}<small>${esc(p.note)}</small></span><b data-size="${p.part}">measuring…</b></label>`).join(""));
    else exportParts.forEach((p) => text($("export-parts").querySelector(`[data-size="${p.part}"]`), bytes(p.bytes)));
    exportSum();
  }
};

// Expunge: kill the window AND delete its agent session's local files (docs/design/expunge.md).
// The server names what it would delete first, and the confirmation is bound to that session id.
html($("expunge-pane"), `${licon("trash", 18)}<span>Expunge</span>`);
// A reload mid-request would hide the outcome of a kill or deletion still running.
const busy = () => sending || launching || moves.busy() || [...ending.values()].some((e) => !e.done);
const items = (n) => `${n} local file${n === 1 ? " or folder" : "s or folders"}`;
$("close-expunge").onclick = $("expunge-cancel").onclick = () => $("expunge-dialog").close();
// The sheet says what Expunge would delete, why it can't, or (a window with no saved
// conversation, like a sign-in) offers to close the window instead. `act` is its one action,
// and `other` names one that is not Expunge: its [label, icon]. `rows` are listed under `what`,
// each [label, go]: a tap closes the sheet and goes there.
const KILL = ["Kill window", "power"];
const expungeSheet = (what, act, other, rows = []) => {
  if ($("expunge-dialog").open) return; // a slow Expunge preview must not change what an open sheet's button does
  text($("expunge-title"), other ? other[0] : "Expunge session");
  text($("expunge-what"), what);
  show("expunge-rows", rows.length);
  $("expunge-rows").replaceChildren(...rows.map(([label, go]) => {
    const row = Object.assign(document.createElement(go ? "button" : "div"), go && { type: "button", onclick() { $("expunge-dialog").close(); go(); } });
    row.innerHTML = `<span>${esc(label)}</span>${go ? licon("chevron", 16) : ""}`;
    return row;
  }));
  $("expunge-caveat").hidden = !act || !!other;
  $("expunge-confirm").hidden = !act;
  html($("expunge-confirm"), other ? `${licon(other[1], 18)}<span>${other[0]}</span>` : `${licon("trash", 18)}<span>Expunge permanently</span>`);
  $("expunge-confirm").onclick = () => { $("expunge-dialog").close(); act(); };
  $("expunge-dialog").showModal();
};
$("expunge-pane").onclick = async () => {
  closePaneMenu();
  const pane = active, title = $("pane-title").textContent;
  const birth = panes.find((p) => p.pane_id === pane)?.birth; // the incarnation this menu is for
  if (!pane) return;
  let plan;
  try { plan = await request(`${paneUrl(pane, "expunge")}?birth=${encodeURIComponent(birth ?? "")}`); } catch (error) { return expungeSheet(`Could not expunge this window: ${error.detail || error.message}`); }
  if (plan.nothing) return expungeSheet("This window has no saved conversation to expunge. Close the window instead?", () => killWindow(pane, birth), KILL);
  const harness = plan.harness === "codex" ? "Codex" : "Claude Code", n = plan.files.length;
  expungeSheet(`This kills the tmux window of “${title}”, ending everything running in it, and permanently deletes its ${harness} session ${plan.session_id.slice(0, 8)}: ${items(n)}${plan.shared.length ? `, plus its entries in ${plan.shared.join(", ")}` : ""}.${plan.harness === "codex" ? " Codex's own databases keep their copy of the thread." : ""}`, async () => {
    try {
      const done = await endPane(pane, "expunge", "Expunging…", { session_id: plan.session_id, birth }, NO_TIMEOUT);
      notice(`Expunged: ${items(done.files.length)} and ${done.lines} history line${done.lines === 1 ? "" : "s"} deleted.`, 6000);
    } catch (error) { // a refusal (pane gone, 404; or 409) touched nothing and clears; a failure stays
      const refused = [404, 409].includes(error.status);
      // No status means no answer at all: the request may have run to completion.
      if (error.status === undefined) notice("Connection lost; the expunge may have completed. Check that the session no longer resumes.");
      else notice(`Expunge ${refused ? "refused" : "failed"}: ${error.detail || error.message}`, refused ? 6000 : 0);
    }
  });
};
// Move to another account: copy the pane's agent session into another account's dir and
// resume it there in a new window; this pane and the original are left alone. Send to another
// agent is handoff.js's, in the same dialog (docs/design/agent-accounts.md).
// Not while a choice runs: the sheet is where its outcome shows.
$("close-move").onclick = () => $("move-choices").inert || $("move-dialog").close();
$("move-dialog").addEventListener("cancel", (e) => { if ($("move-choices").inert) e.preventDefault(); });
$("move-pane").onclick = async () => {
  handoff.reset();
  closePaneMenu();
  const pane = panes.find((p) => p.pane_id === active);
  if (!pane) return;
  // Which account each pane runs on, fresh: a stale list offers the pane its own.
  if (!await accounts.refresh()) return notice("Could not load the accounts.", 6000);
  const targets = accounts.moveTargets(pane);
  if (!targets.length) return notice("No other signed-in account to move it to.", 6000);
  const failed = (what, maybe, error) => notice(failure(`Could not ${what}`, maybe, error), 6000);
  // The session it runs now, which every request below is bound to (Expunge's preview names it).
  let session_id;
  try { ({ session_id } = await sessionMover.look(pane)); }
  catch (error) { return failed("move this session", "nothing was moved.", error); }
  if (!session_id) return notice("This window has no saved conversation to move.", 6000);
  const sheet = (what, choices) => {
    text($("move-what"), what);
    $("move-choices").replaceChildren(...choices.map(([label, sub, act]) => {
      const button = document.createElement("button");
      html(button, `<span><strong>${label}</strong><small></small></span>${licon("chevron")}`);
      text(button.querySelector("small"), sub);
      button.onclick = async () => { // one choice at a time: a second tap waits out the first
        if ($("move-choices").inert) return;
        $("move-choices").inert = true;
        try { await act(); } finally { // and the tapped choice is gone: focus stays in the sheet
          $("move-choices").inert = false;
          $("move-choices").firstElementChild?.focus();
        }
      };
      return button;
    }));
  };
  const go = (id) => { $("move-dialog").close(); openLaunched(id); };
  const move = async (p, flags = {}) => {
    try {
      const r = await sessionMover.move(pane, session_id, p, flags);
      sheet(`It is running on ${p.name} in a new window. This window still runs it on this account until it exits.`, [
        ["Go to the new window", "", () => go(r.pane_id)],
        ["Exit the old pane", "Types /exit here, then goes to the new window", async () => {
          try { await sessionMover.exit(pane, session_id); }
          catch (error) { failed("exit the old pane", "the old pane may have exited.", error); }
          go(r.pane_id);
        }]]);
    } catch (error) {
      if (error.copied) return sheet(`An older copy exists on ${p.name} (copied ${since({ state_since: error.copied })} ago).`, [
        ["Replace it", "Copies this session over that one's files, then resumes it", () => move(p, { replace: true })],
        ...error.resumable ? [["Resume that copy", "Opens it as it is", () => move(p, { resume_existing: true })]] : []]);
      $("move-dialog").close();
      failed("move the session", MAYBE_MOVED, error);
    }
  };
  text($("move-title"), "Move to another account");
  sheet(`Copies this ${AGENT[pane.tool][0]} session to the account you pick and resumes it there, in a new window in ${pane.session}. It is a copy, never a move: the original stays readable on this account, and this window keeps running until you exit it. An account that has never opened this folder asks you to trust it first.`,
    targets.map((p) => [accounts.chip(p), p.sub, () => move(p)]));
  $("move-dialog").showModal();
};
const handoff = setupHandoff({ request, post, accounts, licon, notice, paneUrl, openLaunched, NO_TIMEOUT });
$("move-agent").onclick = () => { closePaneMenu(); handoff.open(panes.find((p) => p.pane_id === active)); };
window.addEventListener("hashchange", route);
// An address to show, routed like any move: a news notice's Open, or a tapped push (sw.js,
// through live.js). Pushed, not set on location.hash, so the bare-list "/m" routes too; the
// screen already showing (a cold start opened at it) is replaced, as navigate() would.
const openLink = (url) => {
  const how = historyMode(location.hash, new URL(url, location.href).hash);
  history[`${how}State`](how === "replace" ? history.state : null, "", url); route();
};
// iOS opens a declarative push's address (push.py) only to start the app: tapped while the
// home-screen app runs, in view or behind another app, it leaves the app on its screen, and
// no worker code runs for the tap (sw.js). What a tap does leave is its notification gone from
// the list. So a device that gets the pushes reads the list every second while in view, and
// once back in view: a push whose notification was listed last time, or was sent while the
// app was away, and is no longer listed (tapped, or swiped away: nothing tells the two apart)
// opens, the newest first, unless the screen changed meanwhile (an iOS that did open it, or
// the user). A failed lookup keeps the list and the time away for the next read to try again.
const TAP_READ_MS = 1000;
let away = null, retry = null, visit = 0, shade = { tags: [], at: -Infinity }, reading = Promise.resolve(), tapReads = 0;
async function readTaps(left, seen) {
  const current = () => seen === visit && !document.hidden; // a read from an earlier visit does nothing
  const registration = await navigator.serviceWorker.ready, held = await registration.pushManager.getSubscription();
  if (Notification.permission !== "granted" || !held || !current()) return;
  const shown = { tags: (await registration.getNotifications()).map((n) => n.tag), at: Date.now() }, href = left?.href ?? location.href;
  if (!current()) return;
  if (!left && shade.tags.every((tag) => shown.tags.includes(tag))) { shade = shown; return; } // nothing left the list
  // Only to a subscription the daemon still sends to: one it dropped never got the pushes.
  const asked = Date.now(), answer = await request("/api/push/sent", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ endpoint: held.endpoint }) });
  const { url, fresh } = tappedPush(answer, (asked + Date.now()) / 2, shown.tags, shade, left); // the answer's time, halfway
  if (!current()) return;
  shade = shown;
  if (url && href === location.href) openLink(url);
  else if (fresh) throw new Error("a push sent while away may still be on its way: read again");
}
// One read at a time, each on the list the last one left, and on a time away still to settle
// as it stands when the read starts, not when it was queued.
function checkTaps(left) {
  if (navigator.standalone !== true || document.hidden) return; // iOS's home-screen app only: elsewhere a tap reaches sw.js
  const seen = visit;
  tapReads++;
  reading = reading.then(async () => {
    const pending = left ?? retry;
    try { await readTaps(pending, seen); retry = null; } catch { retry = pending; } finally { tapReads--; }
  });
}
document.addEventListener("visibilitychange", () => { // a read begun before is the last visit's
  visit++; retry = null;
  if (document.hidden) away = { at: Date.now(), href: location.href };
  else { checkTaps(away && { ...away, back: Date.now() }); away = null; }
});
setInterval(() => tapReads || checkTaps(), TAP_READ_MS);
checkTaps();
// Pages that landed (push.py's news in /api/state), each told once: a notice with Open (a link
// to the page itself, or to the gallery for several) and the Recent pages read again. A
// notification is the push's alone, so a device that turned them off gets none, and two tabs
// never show one twice. A first state's news is old.
let newsAt = null;
function scratchNews(news = []) {
  const fresh = newsAt === null ? [] : news.filter((n) => n.at > newsAt);
  newsAt = Math.max(newsAt ?? 0, ...news.map((n) => n.at));
  const one = fresh.length === 1 && fresh[0]; // several at once: one notice, the gallery to open
  const gallery = () => { viewer.close(); scratchFrom = null; openLink("#view=scratch"); }; // all of it, out of any page
  const page = one && scratchUrl(parseHash(new URL(one.url, location.href).hash).open, location.href);
  const open = page ? [() => viewScratch(page, ""), page] : [gallery, "#view=scratch"];
  // Catch up's page: its button says so, if it is this run's (the news names the run by when it was asked for)
  const landed = fresh.filter((n) => parseHash(new URL(n.url, location.href).hash).open === CATCH_UP_PAGE).map((n) => n.created);
  if (catchRun && !catchRun.pane && !catchRun.error) catchRun.landed = [...catchRun.landed || [], ...landed]; // its tap's reply still out
  const caught = landed.length && (!catchRun || catchRun.pane && landed.includes(catchRun.asked)); // no run known to match: the plain notice
  if (caught) { catchRun = { ...catchRun, ready: true }; paintHelp(); }
  if (caught && one) notice(catchUp(catchRun, panes).label, 10000, ["Open", catchOpen, open[1]]);
  else if (fresh.length) notice(one ? one.title : `Ready: ${fresh.length} pages`, 10000, ["Open", ...open]);
  if (fresh.length) openRecent();
}
// Only catch up a frame that was held for a selection; composer keystrokes also fire this.
document.addEventListener("selectionchange", () => { if (terminalVisible() && captureDirty) paintCapture(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) awayPane = null; render(); startState(); restartDetail(); fitViewport(); }); // render: the tab's icon notes or clears "done"
window.addEventListener("online", () => { startState(); restartDetail(); });
window.addEventListener("pageshow", () => { startState(); restartDetail(); fitViewport(); });
window.addEventListener("pagehide", () => { stateController?.abort(); detailController?.abort(); });
// A link shared to the app, by Android's share sheet (the manifest's share_target) or an iOS
// Shortcut opening /m?url=…: the list is the picker, and route() hands it to the pane picked.
// A draft link holds 500 characters (url-state.js linkDraft): a longer one is refused, not cut.
// A scratch page's link opened in a tab of its own comes as /m?scratch=… (server.py), its
// #fragment still on: the viewer opens the page at that fragment.
const sharing = new URLSearchParams(location.search), link = sharing.get("url") || sharing.get("text") || sharing.get("title");
const tabbed = sharing.get("scratch"), at = tabbed === null ? location.hash : `#${new URLSearchParams({ view: "scratch", open: `/scratch/${tabbed}${location.hash}` })}`;
if (link || tabbed !== null) history.replaceState(null, "", location.pathname + at);
fitViewport(); route(); startState();
if (link?.length > 500) notice("That link is too long for a draft (over 500 characters). Copy and paste it instead.");
else if (link) askShare(link);
setupPush($("push"), notice, licon("bell"));
// A chat Open button offered within the launch grace may name a window too new for
// /api/state; a stale one whose pane has since closed takes the normal gone-pane path.
const openOffered = (id, at) => !panes.some((p) => p.pane_id === id) && awaitingLaunch({ id, at }, id)
  ? openLaunched(id, at) : navigate(id);
const live = setupLiveMode({ request, session: liveSession, licon, wide: WIDE, open: openOffered, onLink: openLink, report: reportError, onVersion: observeVersion, onUploadLimit: (bytes) => { uploads.limit = bytes; updateComposer(); }, onChat: () => renderList(), account: accounts.consent, panes: () => panes, logos: LOGOS });
// Wide, the top bar's Chat and Voice open New session on that tab, beside the sidebar; nothing
// starts or docks until something is asked. A conversation already running is just brought back.
for (const [id, kind] of [["chat", "chat"], ["live-mode", "voice"]]) {
  const own = $(id).onclick;
  $(id).onclick = (e) => WIDE.matches && !live.kind() ? openLaunch(false, $("new-window"), kind) : own(e);
}
document.documentElement.classList.add("booted"); // icons in, chrome placed: unveil (style.css)
let assetVersion = loadedAssetVersion(import.meta.url);
// What a reload would lose, each in the user's words with the way to it. Not a closed pane's
// draft, which nothing can open any more; a pane missing while its machine's list is still
// unknown may only be late. A scratch page's draft always counts: its page outlives the pane.
function unsaved() {
  const known = (id) => loaded && (machineOf(id) ? machines.slice(1).find((m) => m.name === machineOf(id)).booted : booted);
  const to = (p) => p ? ` for “${paneName(p)}”` : "";
  const link = shared;
  return [[link && "the link you shared", () => { navigate(); askShare(link); }], // its notice, over the list to pick from
    ...[...drafts, ...renderSidebar.drafts].map(([id, value]) => {
      const p = panes.find((q) => q.pane_id === id);
      return [(p || !known(id) || id === active || id === launched?.id) && value.unsent(to(p)), () => { leaveChatFull(); navigate(id); }];
    }),
    ...[...viewerDrafts.values()].map((value) => [value.unsent(` on the scratch page “${value.page?.title}”`), () => { bringDraft(value); viewLink(value.page); }]),
    ...live.unsaved()].filter(([label]) => label);
}
function observeVersion(version) {
  if (typeof version !== "string" || !version) return;
  if (assetVersion === null) assetVersion = version;
  const changed = version !== assetVersion;
  show("update-notice", changed);
  $("reload-update").disabled = busy();
  // A deploy must not eat another pane's draft, an in-flight action, or a voice session.
  if (changed && !document.hidden && !busy() && !unsaved().length && !live.isActive() && !document.querySelector("dialog[open]")) location.reload();
}
$("reload-update").onclick = () => {
  if (busy()) return;
  const lost = unsaved(), asks = [live.kind() === "voice" && "This ends your voice call.", lost.length && "You’ll lose:"].filter(Boolean);
  if (asks.length) expungeSheet(asks.join(" "), () => location.reload(), ["Reload", "refresh"], lost); else location.reload();
};
setInterval(() => { if (!document.hidden) live.refresh(); }, VERSION_POLL_MS);
