// One pull request, to decide on without leaving the app: a line (state, lines added and removed,
// what it does in a word) that opens in place on its impact, the screen before and after, and
// its files, each opening on its changed lines. The same entry on the Pull requests page
// (prs.js), in a pane's overview (app.js) and on a question that asks about one (sidebar.js).
import { esc } from "/m/pane-model.js";

const TONES = { call: "call", ready: "ok", fix: "bad", wait: "wait", merging: "wait", notlive: "" };
const FILES = 8; // listed at once, the rest a tap away
const KEPT_MS = 60000, FIRST_MS = 5000; // between two asks about a PR outside its page
const ASK_MAX = 64; // links in one ask: GET /api/prs refuses more
const ASK_MS = 30000, LATE_MS = 8000; // an ask's wait: a loaded machine answers past the usual 8s, and the tunnel cuts at 60s

export const span = (s) => s < 3600 ? `${Math.max(1, Math.floor(s / 60))} min` : s < 172800 ? `${Math.floor(s / 3600)} h` : `${Math.floor(s / 86400)} d`;
const lines = ([added, removed]) => `<b class="pr-add">+${added}</b> <b class="pr-del">−${removed}</b>`;
// Every line there is to read, whatever its kind; lock files and pictures only where there is no
// other. Null where none is counted.
export function total({ unread, ...size }) {
  const kinds = Object.values(size).length ? Object.values(size) : unread ? [unread] : [];
  return kinds.length ? kinds.reduce(([a, r], [added, removed]) => [a + added, r + removed]) : null;
}
// Of a PR whose clone can't be fetched: when that last worked, as far as is known.
export const lastFetched = (p) => p.stale ? `last ${span(Date.now() / 1000 - p.stale)} ago` : "last time unknown";
// What there is to weigh beyond size: each row qs-review weighed that says something (a row it
// newly weighs as "Name: word"), and what the changed files prove.
const WORDS = { Complexity: { lower: "Simpler", higher: "More complex" }, Irreversible: { yes: "Can't be undone" },
  LLM: { cheaper: "AI cost down", costlier: "AI cost up" }, Performance: { better: "Faster", worse: "Slower" } };
const TONE = { Simpler: "good", "AI cost down": "good", Faster: "good", "More complex": "warn", "AI cost up": "warn", Slower: "warn", "Can't be undone": "warn" };
const QUIET = ["none", "same", "unclear", "mixed"]; // says nothing either way
export const chips = (p) => [...(p.impact?.lines || []).flatMap((l) => QUIET.includes(l.word) ? [] : WORDS[l.name]?.[l.word] || `${l.name}: ${l.word}`), ...p.flags, ...p.held ? [`${p.held.kind === "later" ? "Later" : "Held"}${p.held.reason ? `: ${p.held.reason}` : ""}`] : []].map((c) => [c, TONE[c] || ""]);
// How long its head has run in the daemon's integration checkout; nothing where none runs, or where its state says Not live already and no older head runs.
export const liveChip = (p) => p.live == null ? "" : p.live ? `Live ${span(Date.now() / 1000 - p.live)}` : p.older ? "Live, older head" : p.state === "notlive" ? "" : "Not live";
// GitHub's reviewer list (pull_requests.facts): each login, then its state's icon, coloured as GitHub does;
// an approval green only for the latest version. An opened line says in words what an icon can't: an approval's version, a dismissal.
// A review asked for again adds its circle.
const MARK = { APPROVED: ["check", "Approved", "good"], CHANGES_REQUESTED: ["x", "Changes requested", "bad"], REQUESTED: ["circle", "Review requested", ""], DISMISSED: ["message", "Review dismissed", ""] };
const mark = (licon, [icon, said, tone]) => `<i class="${tone}" role="img" aria-label="${said}" title="${said}">${licon(icon, 13)}</i>`;
const reviewers = (p, licon) => (p.reviewers || []).map(({ login, state, older, asked }) => {
  const [icon, said, tone] = MARK[state] || ["message", "Commented", ""], old = state === "APPROVED" && older !== false;
  const note = old ? (older ? "earlier version" : "version unchecked") : state === "DISMISSED" ? "dismissed" : "";
  return `<span class="pr-rv">${esc(login)}${mark(licon, [icon, old ? `${said}, ${note}` : said, old ? "" : tone])}${note ? `<small aria-hidden="true">${note}</small>` : ""}${asked && state !== "REQUESTED" ? mark(licon, MARK.REQUESTED) : ""}</span>`;
}).join("");
// How little it touches.
export function footprint({ files, areas }) {
  const named = areas.length > 3 ? [...areas.slice(0, 3), `${areas.length - 3} more`] : areas;
  return `${files} file${files === 1 ? "" : "s"}${named.length ? ` in ${named.join(", ")}` : ""}`;
}
// Whether a pane's PR row needs plainPr's lines: nothing to open on it (`known`, at()'s null), and
// not known to be finished, a PR with no state included.
export const needsLines = ({ state }, known) => known === null && !["Merged", "Closed"].includes(state);
// The entry of a PR nothing is known of but the lines it changes (GET /api/panes/{id}/prs), or
// only its row (change {}): no export says more, or not yet. `link` is its row in the pane's
// list, `diffs` where its files are read.
export const plain = (said) => Array.from(String(said).replace(/[\u202A-\u202E\u2066-\u2069]/g, "")).slice(0, 160).join("");
export function plainPr({ href, open, text, state }, change, diffs) {
  const [, repo, number] = href.match(/^https:\/\/github\.com\/([^/?#]+\/[^/?#]+)\/pull\/(\d+)$/) || [];
  if (!change || !repo) return null; // another host's /pull/N stays a link
  const { at, files = [] } = change, said = typeof text === "string" ? plain(text).trim() : "";
  return { repo, number: +number, url: href, open, title: /[^\s\u061C\u200B-\u200F\u2060\uFEFF]/.test(said) ? said : `${repo}#${number}`, label: state, at, diffs, changed: files, files: files.length, areas: [], flags: [], shots: [],
    size: files.length ? { all: [1, 2].map((i) => files.reduce((sum, file) => sum + file[i], 0)) } : {} };
}

// What stands between a PR and a clean merge, as [outstanding, said] lines: one source for the
// list above its Merge, the button's look and the batch confirm's warnings (the merge sent stays
// plain). Null where the export knows nothing of it. The export counts open threads but names
// only the latest qs-review round's findings, and has no CI; asked of GitHub (pr_github.py) it is there.
const CI = { passed: [false, "CI passed"], failed: [true, "A CI check failed"], running: [true, "CI is still running"], none: [false, "No CI checks on the latest commit"], unread: [false, "CI: couldn't be read"] };
const seen = (n) => n === 0 ? " on the latest commit" : n == null ? ", on a commit unknown here" : `, but hasn't seen the ${n === 1 ? "latest commit" : `last ${n} commits`}`;
export function outstanding({ state, why, threads, review, ci, changes = [] }, words = {}) {
  if (!review) return null;
  const { qs, copilot } = review, fix = qs?.findings.filter((f) => f.level !== "P3") || [];
  const levels = ["P0", "P1", "P2"].map((l) => [fix.filter((f) => f.level === l).length, l]).filter(([n]) => n).map((x) => x.join(" ")).join(", ");
  const round = !qs?.fix ? "qs-review clean" : fix.length ? `qs-review found ${fix.length} to fix (${levels})` : "qs-review's latest round isn't clean";
  const lines = [threads === null ? [true, "Over 100 review threads; can't tell if all are resolved"] : [threads > 0, `${threads || "No"} unresolved thread${threads === 1 ? "" : "s"}`],
    ...changes.length ? [[true, `Changes requested by ${changes.join(", ")}`]] : [],
    ...qs ? [[qs.fix || qs.behind !== 0, round + seen(qs.behind)]] : [],
    ...copilot ? [[!qs && copilot.behind !== 0, `Copilot reviewed${seen(copilot.behind)}`]] : [],
    CI[ci] || [false, "CI: not in the export"]];
  // The state's why first, unless a line below says it already (pull_requests.status words them alike;
  // the reviewer list above says who approved): then that line is outstanding.
  const said = lines.find(([, line]) => line.toLowerCase() === why.toLowerCase());
  if (said) said[0] ||= state !== "ready";
  return why.startsWith("approved by ") || said ? lines : [[state !== "ready", `${words[state] || state}: ${why}`], ...lines];
}
export const issues = (p, words) => (outstanding(p, words) || []).filter(([out]) => out).map(([, said]) => said);
function checks(p, words) {
  const lines = outstanding(p, words);
  if (!lines) return "";
  const finding = (f) => `<details class="pr-finding${f.level === "P3" ? " minor" : ""}" data-k="${esc(f.url)}"><summary><b>${esc(f.level)}</b> ${esc(f.title)}</summary><p>${esc(f.text)}</p><p class="muted">${esc(f.path)} · <a href="${esc(f.url)}" target="_blank" rel="noopener noreferrer">the thread on GitHub</a></p></details>`;
  const found = (p.review.qs?.findings || []).map(finding).join(""); // under its round's line; a clean one is one line
  return issues(p, words).length ? `<div class="pr-checks out">${lines.map(([out, said]) => `<p class="${out ? "pr-out" : "muted"}">${esc(said)}</p>${/^qs-review[ ']/.test(said) ? found : ""}`).join("")}</div>`
    : `<div class="pr-checks"><p class="muted">${esc(lines.map(([, said]) => said).join(" · "))}</p>${found}</div>`;
}

const img = (p, side, name, wide) => `<img src="/api/prs/shot?${esc(new URLSearchParams({ repo: p.repo, number: p.number, side, name, ...wide && { wide } }))}" alt="${{ base: "Before", head: "After", diff: "Changed pixels" }[side]}" loading="lazy">`;
const pair = ([, sides]) => ["base", "head"].filter((side) => sides.includes(side));
function effects({ impact }) {
  if (!impact) return '<p class="muted">Impact: not reported</p>';
  const quiet = impact.lines.filter((l) => ["none", "same"].includes(l.word));
  return `${impact.lines.filter((l) => !quiet.includes(l)).map((l) => `<p><b>${esc(l.name)}: ${esc(l.word)}</b> ${esc(l.why)}</p>`).join("")}<p class="muted">${esc([...quiet.map((l) => `${l.name}: ${l.word}${l.name === "Irreversible" ? " found" : ""}`), ...impact.older ? ["judged on an older commit"] : []].join(" · "))}</p>`;
}
// What its author chose without asking, from the description (pr_export.decided).
const decisions = ({ decided }) => decided?.length ? `<p><b>Decided without asking</b></p><ul class="pr-decided">${decided.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : "";
const screens = (p) => p.moved === 0 ? '<p class="muted">No visual change</p>' : `${p.shots.map((shot) =>
  `<details class="pr-shot" data-k="${esc(shot[0])}"><summary><span>${pair(shot).map((side) => img(p, side, shot[0], 1)).join("")}</span>${esc(shot[0].replaceAll("-", " "))}</summary>${shot[1].includes("diff") ? img(p, "diff", shot[0], 1) : ""}</details>`).join("")}${p.moved > p.shots.length ? `<p class="muted">${p.moved - p.shots.length} more screenshots changed</p>` : ""}`;
const FAILED = '<p class="muted">Its changes couldn\'t be read. Close it and open it again.</p>';
// A file's changed lines as git prints them, its own markup escaped.
export const diffLines = ({ lines, more }) => !lines.length ? '<p class="muted">No lines to show: a binary or very large file, an empty one, or one only moved.</p>'
  : `<div class="pr-diff">${lines.map((l) => `<span class="${{ "+": "diff-add", "-": "diff-del", "@": "diff-at" }[l[0]] || ""}">${esc(l) || " "}</span>`).join("")}</div>${more ? `<p class="muted">${more} more lines, not shown here</p>` : ""}`;

// Its explanation in the model's words (POST /api/prs/explain): `t` is what is known of it, `at`
// the diff range (base...head) shown now. Asked for on a tap; one written for an older range stays until asked again.
// Its button and its box: the button joins the entry's moves, the box goes under them.
const said = (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>");
const bullets = (items) => `<ul>${items.map((i) => `<li>${said(i)}</li>`).join("")}</ul>`;
const cell = (label, body) => `<div><span class="stale-k">${label}</span>${body}</div>`;
export function explainHtml(t, at, licon) {
  const { got } = t, old = got && got.at !== at, cut = got?.trimmed || [];
  const word = got || t.error ? "Explain again" : "Explain"; // one more move in the row: its word only where the row has room
  const button = !got || old || t.error ? `<button type="button" data-explain aria-label="${word}" title="${word}"${t.asking ? " disabled" : ""}>${licon("sparkles", 16)}<span class="pr-wide"> ${word}</span></button>` : "";
  const now = t.asking ? '<p class="muted">Reading this pull request...</p>' : t.error ? `<p class="muted">Can't tell: ${esc(t.error)}</p>` : "";
  return [button, now || got ? `<div class="stale-over">${now}${got ? `${cell("What changes", said(got.what))}${cell("How it works", bullets(got.how))}${got.risks.length ? cell("Look twice at", bullets(got.risks)) : ""}
    ${cut.length ? `<p class="muted">Read in part or not at all: ${esc([...cut.slice(0, 5), ...cut.length > 5 ? [`${cut.length - 5} more`] : []].join(", "))}</p>` : ""}${old ? '<p class="muted">Written before its latest changes.</p>' : ""}` : ""}</div>` : ""];
}

export function setupPrEntries({ request, html, text, repaint, live = (paint) => paint(), licon = () => "", slow, refresh = () => {} }) {
  const open = new Set(), unfolded = new Set(), diffs = new Map(), known = new Map(), told = new Map();
  let words = {}, asking = null;

  const diffKey = (p, path) => `${p.url} ${p.at} ${path}`;
  function files(p, link = "") {
    if (!p.files) return "";
    const row = ([path, added, removed, old]) => `<details class="pr-file" data-k="${esc(path)}" data-path="${esc(path)}"><summary><span>${old ? `${esc(old)} → ` : ""}${esc(path)}</span> ${lines([added, removed])}</summary>${diffs.get(diffKey(p, path)) || ""}</details>`;
    const rest = p.changed.slice(FILES), left = p.files - p.changed.length;
    return `<p class="muted">${esc(footprint(p))}${link}</p>${p.changed.slice(0, FILES).map(row).join("")}${rest.length ? `<details class="pr-rest" data-k="/rest"><summary>${rest.length} more files</summary>${rest.map(row).join("")}</details>` : ""}${left && p.changed.length ? `<p class="muted">${left} more, not listed here</p>` : ""}`;
  }
  // `own` is the page's own markup on it: its session or button (`from`), what stands for its state (`pill`), its moves under what is outstanding once opened (`acts`, which then replace `from`), and Explain's box under them (`said`).
  function draw(p, isOpen, own) {
    const { code, tests, docs, all } = p.size;
    const sum = total(p.size), more = p.state || p.files, lv = liveChip(p); // with neither, nothing to open: its title is GitHub's link
    const row = `<div class="pr-row"><span class="pr-name"><a class="muted pr-ref" href="${esc(p.open || p.url)}" target="_blank" rel="noopener noreferrer"><span class="pr-wide">${esc(p.repo.split("/")[1])}</span>#${p.number}</a> ${more ? `<b>${esc(p.title)}</b><button type="button" class="pr-open" data-pr-open aria-expanded="${isOpen}" aria-label="${esc(p.title)}"></button>` : `<a href="${esc(p.open || p.url)}" target="_blank" rel="noopener noreferrer"><b>${esc(p.title)}</b></a>`}</span>${p.summary ? `<span class="pr-sum muted">${esc(p.summary)}</span>` : ""}
      <span class="pr-meta">${own.pill ?? `<span class="pr-s ${TONES[p.state] ?? (p.label === "Open" ? "ok" : "")}">${esc(words[p.state] || p.label)}</span>`}<span class="pr-wide pr-rvs">${reviewers(p, licon) || "—"}</span><span class="pr-all">${sum ? lines(sum) : ""}</span><span class="pr-wide pr-code">${code || all ? lines(code || all) : ""}</span><span class="pr-wide pr-tests">${tests ? lines(tests) : ""}</span><span class="pr-wide pr-docs">${docs ? lines(docs) : ""}</span><span class="pr-wait muted"></span><span class="pr-from">${isOpen && own.acts ? "" : own.from || ""}</span></span>
      ${lv || chips(p).length || p.reviewers?.length ? `<span class="pr-chips">${reviewers(p, licon)}${lv ? `<span class="pr-live"></span>` : ""}${chips(p).map(([c, tone]) => `<span class="${tone}">${esc(c)}</span>`).join("")}</span>` : ""}${p.shots[0] ? `<span class="pr-thumb">${pair(p.shots[0]).map((side) => img(p, side, p.shots[0][0])).join("")}</span>` : ""}<span class="pr-do"></span></div>`;
    if (!isOpen || !more) return row;
    const link = `<a href="${esc(p.open || p.url)}" target="_blank" rel="noopener noreferrer">${esc(p.repo)}#${p.number} on GitHub</a>`;
    if (!p.state) return `${row}<div class="pr-body">${files(p, ` · ${link}`)}</div>`;
    return `${row}<div class="pr-body">${p.reviewers?.length ? `<p class="pr-rvs">${reviewers(p, licon)}</p>` : ""}${checks(p, words)}${own.acts || own.said ? `<div class="pr-acts">${own.acts || ""}${own.said || ""}</div>` : ""}<p>${[["Code", code || all], ["Tests", tests], ["Docs", docs]].filter(([, n]) => n).map(([kind, n]) => `${kind} ${lines(n)}`).join(" · ")}</p><p class="pr-late"></p>${effects(p)}${decisions(p)}${(p.fields || []).map(([name, said]) => `<p class="pr-field"><b>${esc(name)}</b>\n${esc(said)}</p>`).join("")}${screens(p)}${files(p)}
      <p class="muted">${p.review ? "" : `<b>${esc(words[p.state])}:</b> ${esc(p.why)} · CI: not known · `}${link}</p></div>`;
  }
  // Whether each thing inside an entry is unfolded, kept apart from its node: a list that draws
  // anew makes another, and must not shut the file being read.
  const foldKey = (node, d) => `${node._fold} ${d.dataset.k}`;
  const keep = (node, d) => unfolded[d.open ? "add" : "delete"](foldKey(node, d));
  // What ages, filled in apart from the markup, so a minute passing redraws no line (nor takes a reason being typed out of focus).
  function ages(node) {
    const p = node._pr, live = node.querySelector(".pr-live");
    text(node.querySelector(".pr-wait"), p.since ? span(Date.now() / 1000 - p.since) : "");
    if (live) text(live, liveChip(p));
  }
  // Draw `p` into `node`, whose _key is its list's own (reconcile). `place` keeps the same PR opened in one place shut in another.
  function paint(node, p, place, own = {}) {
    for (const d of node.querySelectorAll("details")) keep(node, d);
    node._pr = p; node._paint = () => paint(node, p, place, own); node._fold = `${place} ${p.url}`;
    node.classList.add("pr-entry");
    const isOpen = open.has(node._fold), [ask, box] = p.head && p.files ? explainHtml(told.get(p.url) || {}, p.at, licon) : [];
    // Explain joins the opened line's moves (the PR view's, even with none), or else the line holding its counts and age.
    const go = !isOpen || !ask ? {} : own.acts || own.from === undefined && own.acts !== undefined ? { acts: own.acts + ask } : { from: (own.from || "") + ask };
    html(node, draw(p, isOpen, { ...own, ...go, said: box }));
    for (const d of node.querySelectorAll("details")) if (unfolded.has(foldKey(node, d))) d.open = true;
    ages(node);
    const late = node.querySelector(".pr-late"); // apart from the markup too, so it comes, ages and goes without a redraw
    if (late) text(late, (p.stale ?? null) === null ? "" : `These lines may be old. Can't update ${p.repo} from GitHub (${lastFetched(p)}).`);
    own.after?.(node);
  }
  async function explain(node) { // every copy of the PR shown shares the one ask, and is redrawn with it
    const p = node._pr, copies = () => { for (const n of document.querySelectorAll(".pr-entry")) if (n._pr?.url === p.url) n._paint(); repaint(); };
    if (told.get(p.url)?.asking) return;
    const t = { got: told.get(p.url)?.got, asking: true };
    told.set(p.url, t); copies();
    try { t.got = await request(`/api/prs/explain?${new URLSearchParams({ repo: p.repo, number: p.number, at: p.at })}`, { method: "POST" }, slow); }
    catch (err) { t.error = err.detail || err.message; if (err.status === 409) { forget(); refresh(); } } // changed: every view reads it afresh
    t.asking = false; live(copies);
  }
  document.addEventListener("click", (e) => {
    const node = e.target.closest("[data-pr-open]")?.closest(".pr-entry");
    if (node) { open.delete(node._fold) || open.add(node._fold); node._paint(); }
    const asked = e.target.closest("[data-explain]")?.closest(".pr-entry");
    if (asked) explain(asked);
  });
  document.addEventListener("toggle", async ({ target }) => { // a file opened: its lines are read now, and once
    const node = target.closest?.(".pr-entry"), p = node?._pr;
    if (p) keep(node, target);
    const key = p && target.dataset.path && diffKey(p, target.dataset.path);
    if (key && !target.open && diffs.get(key) === FAILED) diffs.delete(key); // opened again, it is asked again
    if (!key || !target.open || diffs.has(key)) return;
    const show = (said) => { diffs.set(key, said); node._paint(); if (!node.isConnected) repaint(); }; // drawn anew meanwhile, elsewhere
    show('<p class="muted">Reading its changes…</p>');
    const said = await request(`${p.diffs || "/api/prs"}/diff?${new URLSearchParams({ repo: p.repo, number: p.number, at: p.at, path: target.dataset.path })}`).then(diffLines, () => FAILED);
    live(() => show(said));
  }, true); // it doesn't bubble

  // What is known now of the PR at `link`, for a place that only shows it: undefined until it has
  // been asked, null where there is nothing to open (merged, or not in the export). It asks after the fact, a
  // paint's links ASK_MAX to an ask, and repaints with each answer: nothing waits for it.
  function at(link) {
    const key = link.toLowerCase(), had = known.get(key);
    if (!(had?.until > Date.now()) && !document.hidden) {
      if (!asking || asking.length >= ASK_MAX) setTimeout(ask, 0, asking = []);
      asking.push(key);
      known.set(key, { ...had, until: Date.now() + KEPT_MS, by: asking }); // an older ask's answer, as from before a merge, is dropped
    }
    return had?.p;
  }
  async function ask(links) {
    if (links === asking) asking = null;
    // Past the usual wait, a PR nothing is known of yet shows its clone's lines until the answer comes.
    const late = setTimeout(() => { for (const key of links) { const had = known.get(key); if (had?.by === links && had.p === undefined) had.p = null; } repaint(); }, LATE_MS);
    const data = await request(`/api/prs?${links.map((l) => `of=${encodeURIComponent(l)}`).join("&")}`, {}, ASK_MS).catch(() => null);
    clearTimeout(late);
    if (data) words = data.states;
    const found = new Map((data?.prs || []).map((p) => [p.url.toLowerCase(), p]));
    const failed = !data || !!data.failed, done = data?.complete && !failed, due = new Set(); // a read that failed counts as one, whole or not
    for (const key of links) {
      const p = found.get(key), full = p && Object.keys(p.size).length ? p : null, had = known.get(key);
      if (had.by !== links) continue;
      const wait = !done && !(had.failed && failed) ? FIRST_MS : KEPT_MS; // one that failed is asked again soon, once
      due.add(wait);
      known.set(key, { p: full || (data?.complete ? null : had.p !== undefined ? had.p : failed ? null : undefined), until: Date.now() + wait, failed });
    }
    repaint();
    if (!done) for (const ms of due) setTimeout(repaint, ms); // to ask again when each is due
  }
  // Ask again at the next paint, as after a merge sent: a PR shown here may be Merging now.
  const forget = () => { for (const had of known.values()) Object.assign(had, { until: 0, by: null }); repaint(); }; // and drop what was asked before
  // The entry to draw for a PR row: the export's, else plainPr's from `change` (none: null); once the
  // pane says it merged or closed, only its row. Its links go to `link.open` where it has one (askPrs).
  const entry = (link, change, diffs) => {
    const done = ["Merged", "Closed"].includes(link.state), p = !done && at(link.href);
    return p ? { ...p, open: link.open } : plainPr(link, done && change ? {} : change, diffs);
  };
  return { paint, ages, at, entry, forget, reveal: (fold) => open.add(fold), states: (s) => { words = s; } };
}
