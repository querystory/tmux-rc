// Old sessions (docs/design/stale-sessions.md): Claude panes the daemon marks stale
// (openbus/stale.py), to stop in bulk while keeping each resumable, and those stopped, each
// with its Resume. Nothing stops but the panes ticked here, and none is ticked for you.
// `mount` is the list's row that opens the view, `warning` the dashboard's memory warning;
// `card` is the view's body, which app.js places, as Restore's (restore.js); `link` makes
// an anchor open a pane, as the list's rows do.
// Two tabs, Idle and Stopped, under one search. Each row says where its session ended and,
// once the daemon has judged it (stale.verdict), whether anything is left: Done rows list
// first, and "Select them" ticks just those. A tap on a row opens the reader: its overview
// and last turns, with the actions its state allows.
import { since, home, bytes, esc, paneName, FILTERS } from "/m/pane-model.js";
import { renderChatMarkdown } from "/chat-markdown.js";

const VERDICT = { done: ["Done", "circleCheck"], unclear: ["Unclear", "circleHelp"], loose: ["Loose end", "circleAlert"] };
const facts = (x) => x.stale || x; // a pane's stale facts, or a stopped session's record, which keeps them
// A row's reader: its own transcript, as a copy Move made in another account keeps the session
// id; Stop keeps the path, so a reader stays on a session as it stops. Older records: the id.
const keyOf = (x) => facts(x).transcript || facts(x).session_id;
const verdictOf = (p) => facts(p).verdict?.verdict;
// Safe stops first: Done, then Unclear (a row still being judged with them), then Loose end.
const rank = (p) => Object.keys(VERDICT).indexOf(verdictOf(p) || "unclear");
export const ranked = (panes) => [...panes].sort((a, b) => rank(a) - rank(b)); // stable: ties keep the list's order
export const lookDone = (panes) => panes.filter((p) => verdictOf(p) === "done");
const PR_STATE = { MERGED: ["Merged", "gitMerge"], CLOSED: ["Closed", "pullRequest"], OPEN: ["Open", "pullRequest"] };
// Shared with the session report (report.js): a verdict's chip, and a PR with its state.
export const chip = (v, licon) => `<span class="stale-chip ${esc(v)}">${licon(VERDICT[v][1], 12)}${VERDICT[v][0]}</span>`;
export const prWord = (p) => (p.draft && p.state === "OPEN" ? "Draft" : PR_STATE[p.state]?.[0]); // none until GitHub answers
export const unknown = (why) => `<span class="muted">Can't tell: ${esc(why)}</span>`;
export const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
// PRs with no state: not looked up yet, or GitHub can't be asked (no gh). A session with one gets no verdict.
export const unread = (prs) => { const n = prs.filter((p) => !prWord(p)).length; return n ? unknown(`no state from GitHub yet for ${plural(n, "pull request")}.`) : ""; };
export const prRow = (p, licon) => `<a class="stale-pr" href="https://github.com/${esc(p.repo)}/pull/${esc(p.number)}" target="_blank" rel="noopener">${licon(PR_STATE[p.state]?.[1] || "pullRequest", 14)}<span>${esc(p.title || `#${p.number}`)}<small>${esc(p.repo)}#${esc(p.number)}</small></span>${prWord(p) ? `<span class="stale-state ${esc(p.state.toLowerCase())}">${prWord(p)}</span>` : ""}</a>`;
const WHO = { user: "You", assistant: "Claude" };
const TURNS = 6, MORE = 20, MOST = 200; // the turns the reader opens on, how many more each tap shows, and the server's limit

export function setupStale({ mount, warning, request, slow, licon, logos, notice, open, link }) {
  let panes = [], stopped = [], memory = {}, drawn = "", busy = false, tab = "idle", query = "", reading = null, aim = null;
  const picked = new Set(), said = {}, asking = {}, card = document.createElement("div");
  // The search keeps its own node, so typing in it never redraws it under the keyboard.
  const [top, search, list] = ["div", "div", "div"].map((t) => document.createElement(t));
  card.className = "restore-card";
  search.className = "find-row";
  search.innerHTML = `<div class="find-bar">${licon("search", 16)}<input type="search" placeholder="Search titles, folders, what they did" aria-label="Search old sessions"></div>`;
  card.append(top, search, list);
  mount.onclick = warning.onclick = open;
  // A pick is the pane, process and session the user saw: one replaced under it is unpicked.
  const ident = (p) => `${p.pane_id} ${p.birth} ${p.stale.session_id}`;
  const total = (list) => bytes(list.reduce((n, p) => n + (p.stale.rss || 0), 0));
  const title = (x) => (x.stale ? paneName(x) : x.title || "claude");
  const ended = (x) => x.headline || x.session_summary;
  const when = (x) => (x.stale ? `idle ${since(x)} · ${bytes(x.stale.rss)}` : `stopped ${since({ state_since: x.stopped_at })} ago`);
  const hit = (x) => [title(x), facts(x).cwd, x.headline, x.session_summary, facts(x).verdict?.about].join(" ").toLowerCase().includes(query.trim().toLowerCase());
  const find = () => [...panes, ...stopped].find((y) => keyOf(y) === reading);

  function render() {
    for (const id of picked) if (!panes.some((p) => ident(p) === id)) picked.delete(id);
    const x = reading && find();
    if (!x) reading = null; // resumed or forgotten: back to the list
    const shown = panes.filter(hit), gone = stopped.filter(hit), chosen = shown.filter((p) => picked.has(ident(p)));
    const done = lookDone(shown), allDone = done.length && done.every((p) => picked.has(ident(p)));
    const key = JSON.stringify([panes.map((p) => [p.pane_id, p.stale, paneName(p), p.headline, p.session_summary]), stopped, memory, [...picked], busy, tab, query, reading, said[reading]]);
    if (key === drawn) return;
    drawn = key;
    // A redraw keeps the reader's place: the control they were on keeps focus.
    const on = card.contains(document.activeElement) && document.activeElement, was = on ? on.dataset : {};
    const at = ["pane", "read", "go", "act", "tab", "resume", "forget"].find((k) => was[k]);
    // In sight before the redraw: inside the scroller, below the pinned filter and above the sticky bar rather than behind either.
    const [pin, bar] = on ? [card.querySelector(".find-row:not([hidden])"), card.querySelector(".restore-actions")] : [], v = document.getElementById("landing").getBoundingClientRect();
    const r = on && on.getBoundingClientRect(), seen = r && r.bottom > (pin ? pin.getBoundingClientRect().bottom : v.top) && r.top < Math.min(v.bottom, bar ? bar.getBoundingClientRect().top : v.bottom);
    mount.hidden = !panes.length && !stopped.length;
    const what = panes.length ? `${panes.length} idle for days, holding ${total(panes)}` : `${stopped.length} stopped, ready to resume`;
    mount.innerHTML = `${licon("history", 18)}<span><strong>Old sessions</strong><small>${esc(what)}</small></span>${licon("chevron", 16)}`;
    mount.title = `Old sessions: ${what}`;
    warning.hidden = !memory.high;
    warning.innerHTML = `${licon("alert", 16)}<span><strong>Memory is tight</strong><small>Swap ${esc(memory.swap_pct)}% used${memory.pressure ? `, ${esc(memory.pressure)}% stalled on memory` : ""}${panes.length ? ` · ${esc(what)}` : ""}</small></span>${licon("chevron", 16)}`;
    const verdict = (f) => { const v = f.verdict, said = VERDICT[v?.verdict] ? chip(v.verdict, licon) + esc(v.reason) : "stopped_at" in f ? "" : unread(f.prs || []); return said && `<span class="stale-verdict">${said}</span>`; };
    const logo = (size) => `<img src="${esc(logos.claude)}" alt="" width="${size}" height="${size}">`;
    // The checkbox picks an idle row for Stop; the rest of a row opens it in the reader.
    const row = (y) => `<div class="restore-pane stale-row">${y.stale ? `<input type="checkbox" data-pane="${esc(ident(y))}" aria-label="Select ${esc(title(y))}"${picked.has(ident(y)) ? " checked" : ""}${busy ? " disabled" : ""}>` : ""}
      <button type="button" class="stale-go" data-read="${esc(keyOf(y))}">${logo(16)}<span class="stale-body"><b>${esc(title(y))}</b>
      <small>${esc(home(facts(y).cwd))} · ${esc(when(y))}</small>
      ${ended(y) ? `<span class="stale-ended">${esc(ended(y))}</span>` : ""}${verdict(facts(y))}</span>${licon("chevron", 16)}</button></div>`;
    search.hidden = !!x;
    if (x) {
      const f = facts(x), t = said[reading], dis = busy ? " disabled" : "";
      top.innerHTML = `<button type="button" class="stale-back" data-act="back">${licon("back", 16)}Old sessions</button>
        <div class="stale-head">${logo(20)}<div><h2>${esc(title(x))}</h2><small>${esc(home(f.cwd))} · ${esc(when(x))}</small></div></div>`;
      list.innerHTML = `<div class="stale-acts">${x.stale
        ? `<a class="primary" data-go="${esc(x.pane_id)}">${licon("terminal", 16)}Open pane</a><button type="button" data-act="stop1"${dis}>${licon("power", 16)}Stop and keep resumable</button>`
        : `<button type="button" class="primary" data-resume="${esc(f.session_id)}"${dis}>${licon("play", 16)}Resume</button><button type="button" data-forget="${esc(f.session_id)}" title="Drop its Resume; the conversation stays on disk"${dis}>${licon("trash", 16)}Forget</button>`}</div>
        <div class="stale-over">${f.verdict?.about || x.session_summary ? `<p><span class="stale-k">About</span>${esc(f.verdict?.about || x.session_summary)}</p>` : ""}
          ${ended(x) ? `<p><span class="stale-k">Where it ended</span>${esc(ended(x))}</p>` : ""}${verdict(f)}${(f.prs || []).map((p) => prRow(p, licon)).join("")}</div>
        <h3>Last turns</h3>
        ${t?.more && t.n < MOST ? `<button type="button" class="stale-more" data-act="more">${licon("chevronUp", 14)}Show earlier turns</button>` : ""}
        ${t?.error ? `<p class="muted">${esc(t.error)}</p>` : ""}${!t ? '<p class="muted">Reading its transcript...</p>'
          : `<div class="stale-turns">${t.turns.map(([who, text]) => `<div class="stale-turn ${esc(who)}"><b>${WHO[who] || esc(who)}</b>${who === "assistant" ? `<div class="chat-markdown">${renderChatMarkdown(text)}</div>` : esc(text)}</div>`).join("")}</div>`}`;
    } else {
      const seg = (k, label, n) => `<button type="button" data-tab="${k}" aria-pressed="${tab === k}">${label} <span>${n}</span></button>`;
      top.innerHTML = '<div class="landing-head"><h2>Old sessions</h2></div>';
      const tabs = `<div class="stale-tabs">${seg("idle", "Idle", shown.length)}${seg("stopped", "Stopped", gone.length)}</div>`;
      const none = (what) => `<p class="muted">${query.trim() ? `No ${what} sessions match.` : `No ${what} sessions.`}</p>`;
      list.innerHTML = tabs + (tab === "stopped"
        ? `<p class="muted">Stopped here; the conversation is kept. Tap one to read it, then Resume or Forget.</p>${gone.length ? gone.map(row).join("") : none("stopped")}`
        : `<p class="muted">Claude sessions with no work, sub-agents, input or messages for days. Tap one to read it; tick it to stop it and keep it resumable.</p>
      ${done.length ? `<div class="stale-done">${licon("circleCheck", 16)}<span><b>${done.length} look done</b><small>Nothing left to do in them</small></span>
        <button type="button" data-act="done"${busy ? " disabled" : ""}>${allDone ? "Clear" : "Select them"}</button></div>` : ""}
      ${shown.length ? `${shown.map(row).join("")}<div class="restore-actions">
        <button type="button" class="primary fab" data-act="stop"${chosen.length && !busy ? "" : " disabled"}>${chosen.length ? `Stop ${chosen.length}<span> and keep resumable (${total(chosen)})</span>` : "Stop and keep resumable"}</button>
        <button type="button" data-act="all"${busy ? " disabled" : ""}>${chosen.length === shown.length ? "Select none" : "Select all"}</button></div>` : none("idle")}`);
    }
    list.querySelectorAll("[data-go]").forEach((a) => link(a, a.dataset.go));
    // Into the reader, focus is on its way back; out of it, on the row it was opened from.
    const to = aim || (at && `[data-${at}="${CSS.escape(was[at])}"]`);
    aim = null;
    const el = to && card.querySelector(to);
    // A row in sight stays so, as little as it takes: a wider bar can cover it. One scrolled away stays
    // put: a background update must not pull the list back. A control in the bar, already in sight, goes
    // back along the bar's sideways scroll only, which the redraw reset (a negative scrollLeft is 0),
    // its leading edge kept when it is wider than the bar.
    const inBar = el?.closest(".restore-actions");
    if (el) el.focus({ preventScroll: true });
    if (inBar) inBar.scrollLeft = Math.min(el.offsetLeft, el.offsetLeft + el.offsetWidth - inBar.clientWidth);
    else if (el && seen) el.scrollIntoView({ block: "nearest" });
  }

  async function act(url, body, done) {
    busy = true; render();
    try {
      const r = await request(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }, slow); // Stop waits on each shell
      if (done) notice(done(r), 5000);
    } catch (err) {
      notice(err.detail || err.message, 6000);
    }
    busy = false; render();
  }
  const stop = (chosen) => act("/api/stale/stop", { panes: chosen.map((p) => [p.pane_id, p.birth, p.stale.session_id]) },
    (r) => `Stopped ${r.stopped.length}.${r.refused.map(([id, why]) => ` Not ${paneName(chosen.find((p) => p.pane_id === id))}: ${why}.`).join("")}`);
  // The reader's turns: the last few, then more on each tap; what it showed stays meanwhile,
  // and through a failed read, which says why under it. Only the latest ask's answer lands.
  async function load(key, n) {
    const x = find();
    if (!x) return;
    const f = facts(x), ask = asking[key] = {}, q = new URLSearchParams({ session_id: f.session_id, n: Math.min(n, MOST) });
    if (f.transcript) q.set("transcript", f.transcript);
    let got;
    try {
      got = { n: +q.get("n"), ...(await request(`/api/stale/turns?${q}`)) };
    } catch (err) {
      got = { n: TURNS, turns: [], ...said[key], error: err.detail || err.message };
    }
    if (asking[key] === ask) { said[key] = got; render(); }
  }
  card.addEventListener("input", (e) => { if (e.target.type === "search") { query = e.target.value; render(); } });
  card.addEventListener("change", (e) => {
    const id = e.target.dataset.pane;
    if (id) { if (e.target.checked) picked.add(id); else picked.delete(id); render(); }
  });
  // Ticks them all, or, when they are, clears them.
  const flip = (list) => { const on = list.some((p) => !picked.has(ident(p))); list.forEach((p) => picked[on ? "add" : "delete"](ident(p))); render(); };
  card.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    const shown = panes.filter(hit), tap = b.dataset.act;
    if (b.dataset.tab) { tab = b.dataset.tab; render(); }
    if (b.dataset.read) { reading = b.dataset.read; aim = '[data-act="back"]'; load(reading, said[reading]?.n || TURNS); render(); card.scrollIntoView?.(); }
    if (tap === "back") { tab = find()?.stale ? "idle" : "stopped"; aim = `[data-read="${CSS.escape(reading)}"]`; reading = null; render(); }
    if (tap === "more") load(reading, said[reading].n + MORE);
    if (tap === "stop1") stop([find()]);
    if (tap === "done") flip(lookDone(shown));
    // Select all and Stop act on the rows the search shows; a pick it hides stays picked.
    if (tap === "all") flip(shown);
    if (tap === "stop") { const chosen = shown.filter((p) => picked.has(ident(p))); stop(chosen); chosen.forEach((p) => picked.delete(ident(p))); }
    if (b.dataset.resume) act("/api/stale/resume", { session_id: b.dataset.resume }, () => "Resuming.");
    if (b.dataset.forget) act("/api/stale/forget", { session_id: b.dataset.forget });
  });
  // Each /api/state answer: its panes, memory and stopped sessions.
  const update = (data) => {
    panes = ranked((data.panes || []).filter((p) => p.stale && FILTERS.stale(p)));
    stopped = data.stopped || []; memory = data.memory || {};
    render();
  };
  return { card, update };
}
