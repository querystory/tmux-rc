// Navigation state <-> location.hash, with no DOM so `node --test` can drive it.
//
// The hash is the whole addressable state: `#pane=%25N&view=terminal&filter=working,attention&acct=claude-work&q=api`
// or, with no pane, `#view=dashboard`, or one of PAGES: a dashboard card's own view (`#view=heat`, `#view=usage`). A hash (not a path) because the daemon serves /m and
// nothing under it, and because the installed PWA's start_url stays the plain list. Unknown
// fields (push's `from=push`) are ignored on read and dropped on write; `compose=1` is
// read-only, set by push links to focus the reply box. `open` is the page the Scratch view's viewer
// shows (`#view=scratch&open=/scratch/wip/`), so the URL bar is a link to it. `draft`, text a link offers for the
// pane's composer (linkDraft), is read-only too. `filter`, `acct` and `agent` are lists (a
// pane shows if it matches any state, any account and any agent; empty is all), comma-separated, so an old
// single-value link reads as a list of one. The sort is a per-browser preference, not here.
//
// Also reads the old desktop UI's `#/pane/<id>` and `#/list/<filter>` so links saved from it
// keep working.

const FILTERS = ["attention", "working", "blocked", "snoozed", "finished", "stale", "idle"]; // the list's sections, in its order
const OLD = { running: "working", recent: "finished", waiting: "attention" }; // earlier links' names
export const PAGES = ["heat", "usage", "restore", "stale", "compare", "scratch", "graph", "prs"]; // the dashboard's cards that open their own view

// `tab` is the view a pane opens on when the hash names none: the wide Layout picker's choice.
export function parseHash(hash, tab = "summary") {
  const raw = String(hash || "").replace(/^#/, "");
  const legacy = /^\/(pane|list)\/(.+)$/.exec(raw);
  let params, lists = raw;
  if (legacy) {
    let value = legacy[2];
    try { value = decodeURIComponent(value); } catch { /* keep the raw text; it just won't match a pane */ }
    params = new URLSearchParams(legacy[1] === "pane" ? { pane: value } : { filter: value });
    lists = params.toString();
  } else params = new URLSearchParams(raw);
  const pane = params.get("pane") || null;
  return {
    pane,
    view: ["summary", "terminal"].includes(params.get("view")) ? params.get("view") : tab,
    dashboard: !pane && (params.get("view") === "dashboard" || PAGES.includes(params.get("view"))),
    page: !pane && PAGES.includes(params.get("view")) ? params.get("view") : null,
    filter: FILTERS.filter((f) => list(lists, "filter").map((v) => OLD[v] || v).includes(f)),
    acct: list(lists, "acct"), // the account filter: names accounts.js resolves
    agent: list(lists, "agent"), // the agent filter (a pane's tool), the list's and the dashboard's alike
    q: params.get("q")?.trim() || "", // the list's search box
    compose: params.get("compose") === "1",
    open: params.get("open"),
    draft: linkDraft(params.get("draft")),
  };
}

// A link's draft is only ever put in the composer, never sent: the user's Send confirms it. Still,
// a link is anyone's, so it is cut to 500 characters and control and format characters (a hidden
// newline, a bidi override) become spaces. Null when nothing is left.
export const linkDraft = (s) => [...String(s ?? "").replace(/[\p{Cc}\p{Cf}]/gu, " ")].slice(0, 500).join("").trim() || null;

// Defaults are omitted so the bare list is the bare URL.
export function formatHash({ pane = null, view = "summary", dashboard = false, page = null, filter = [], acct = [], agent = [], q = "", open = null }) {
  const params = new URLSearchParams();
  if (q.trim()) params.set("q", q.trim());
  if (pane) { params.set("pane", pane); if (view === "terminal") params.set("view", "terminal"); }
  else if (dashboard) params.set("view", page || "dashboard");
  if (page === "scratch" && open) params.set("open", open);
  const lists = Object.entries({ filter, acct, agent }).filter(([, v]) => v.length).map(([k, v]) => `${k}=${v.map(encodeURIComponent).join(",")}`);
  return [...lists, params.toString().replace(/%2F/g, "/")].filter(Boolean).join("&"); // a slash reads as one
}
// The hash with a link's one-shots (compose, draft) taken out and every other field as written:
// formatHash would also make an absent view explicit, or drop an explicit one. Matched by
// decoded name, as parseHash reads them.
export const dropOneShots = (hash) => String(hash || "").replace(/^#/, "").split("&").filter((kv) => !["compose", "draft"].includes([...new URLSearchParams(kv).keys()][0])).join("&");
// A list is read from the raw hash: a literal comma divides it, and each item is encoded on
// its own, so an account dir with a comma is one item, as is an old single-value link's
// (URLSearchParams wrote acct=team%2Cwest, and + for a space).
const decode = (s) => { try { return decodeURIComponent(s.replace(/\+/g, " ")); } catch { return s; } };
const list = (raw, name) => [...new Set((new RegExp(`(?:^|&)${name}=([^&]*)`).exec(raw)?.[1] || "").split(",").filter(Boolean).map(decode))];

// Back should undo a move to another screen (list, dashboard, a card's view, a scratch page or a different pane) and
// nothing smaller: tab and filter (state, account or search) changes replace, or Back would step through every
// tap instead of leaving the pane.
export function historyMode(fromHash, toHash) {
  const from = parseHash(fromHash), to = parseHash(toHash);
  return from.pane !== to.pane || from.dashboard !== to.dashboard || from.page !== to.page || from.open !== to.open ? "push" : "replace";
}

export const PEER_SCRATCH = "/scratch/.peer/"; // a peer's Scratch, served here (peers.py SCRATCH)

// The Scratch page a link names, as a URL the app opens, or null: only a path under /scratch/
// on the app's own origin, or under a peer machine's scratch URL (`machines`, /api/state),
// which this machine serves under PEER_SCRATCH (peers.py). The parser resolves dot segments
// (%2e too) and backslashes; an encoded slash, which the daemon decodes into a real one, is refused.
export function scratchUrl(href, base, machines = []) {
  if (typeof href !== "string") return null;
  try {
    let url = new URL(href, base);
    const parsed = (s) => { try { return new URL(s).href; } catch { return null; } }; // a bad address spoils no other link
    const [name, at] = machines.map((m) => [m?.name, parsed(m?.scratch)]).find(([, at]) => at && url.href.startsWith(at)) || []; // at ends in a slash
    if (name && url.origin !== new URL(base).origin) url = new URL(`${PEER_SCRATCH}${encodeURIComponent(name)}/${url.href.slice(at.length)}`, base);
    scratchWhere(url.pathname); // its machine's name decodes, and is there
    return url.origin === new URL(base).origin && url.pathname.startsWith("/scratch/") && !/%(2f|5c)/i.test(url.pathname) ? url.href : null;
  } catch { return null; }
}

// A Scratch path's machine ("" for this one) and its path on that machine.
export function scratchWhere(pathname) {
  if (!pathname.startsWith(PEER_SCRATCH)) return { machine: "", path: pathname };
  const [machine, ...rest] = pathname.slice(PEER_SCRATCH.length).split("/");
  if (!machine) throw new URIError("no machine"); // never read as this machine's page
  return { machine: decodeURIComponent(machine), path: `/scratch/${rest.join("/")}` };
}
