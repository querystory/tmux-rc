// Stale sessions (docs/design/stale-sessions.md): Claude panes the daemon marks stale
// (openbus/stale.py), to stop in bulk while keeping each resumable, and those stopped, each
// with its Resume. Nothing stops but the panes ticked here, and none is ticked for you.
// `mount` is the list's row that opens the view, `warning` the dashboard's memory warning;
// `card` is the view's body, which app.js places, as Restore's (restore.js); `link` makes
// an anchor open a pane, as the list's rows do.
// Each row says where its session ended and, once the daemon has judged it (stale.verdict),
// whether anything is left: Done rows list first, and "Select them" ticks just those.
import { since, home, bytes, esc, paneName, FILTERS } from "/m/pane-model.js";

const VERDICT = { done: ["Done", "circleCheck"], unclear: ["Unclear", "circleHelp"], loose: ["Loose end", "circleAlert"] };
const verdictOf = (p) => p.stale.verdict?.verdict;
// Safe stops first: Done, then Unclear (a row still being judged with them), then Loose end.
const rank = (p) => Object.keys(VERDICT).indexOf(verdictOf(p) || "unclear");
export const ranked = (panes) => [...panes].sort((a, b) => rank(a) - rank(b)); // stable: ties keep the list's order
export const lookDone = (panes) => panes.filter((p) => verdictOf(p) === "done");
const PR_STATE = { MERGED: ["Merged", "gitMerge"], CLOSED: ["Closed", "pullRequest"], OPEN: ["Open", "pullRequest"] };

export function setupStale({ mount, warning, request, slow, licon, logos, notice, open, link }) {
  let panes = [], stopped = [], memory = {}, drawn = "", busy = false;
  const picked = new Set(), opened = new Set(), card = document.createElement("div");
  card.className = "restore-card";
  mount.onclick = warning.onclick = open;
  // A pick is the pane, process and session the user saw: one replaced under it is unpicked.
  const ident = (p) => `${p.pane_id} ${p.birth} ${p.stale.session_id}`;
  const total = (list) => bytes(list.reduce((n, p) => n + (p.stale.rss || 0), 0));

  function render() {
    for (const id of picked) if (!panes.some((p) => ident(p) === id)) picked.delete(id);
    for (const id of opened) if (!panes.some((p) => p.pane_id === id)) opened.delete(id);
    const chosen = panes.filter((p) => picked.has(ident(p)));
    const done = lookDone(panes), allDone = done.length && done.every((p) => picked.has(ident(p)));
    const key = JSON.stringify([panes.map((p) => [p.pane_id, p.stale, paneName(p), p.headline, p.session_summary]), stopped, memory, [...picked], [...opened], busy]);
    if (key === drawn) return;
    drawn = key;
    // A redraw keeps the reader's place: the control they were on keeps focus.
    const was = card.contains(document.activeElement) ? document.activeElement.dataset : {};
    const at = ["pane", "go", "open", "act", "resume", "forget"].find((k) => was[k]);
    mount.hidden = !panes.length && !stopped.length;
    const what = panes.length ? `${panes.length} idle for days, holding ${total(panes)}` : `${stopped.length} stopped, ready to resume`;
    mount.innerHTML = `${licon("history", 18)}<span><strong>Stale sessions</strong><small>${esc(what)}</small></span>${licon("chevron", 16)}`;
    mount.title = `Stale sessions: ${what}`;
    warning.hidden = !memory.high;
    warning.innerHTML = `${licon("alert", 16)}<span><strong>Memory is tight</strong><small>Swap ${esc(memory.swap_pct)}% used${memory.pressure ? `, ${esc(memory.pressure)}% stalled on memory` : ""}${panes.length ? ` · ${esc(what)}` : ""}</small></span>${licon("chevron", 16)}`;
    // The checkbox picks a row for Stop, the caret folds its overview open; the rest of it is a
    // link to the pane, to look before deciding.
    const chip = (v) => `<span class="stale-chip ${esc(v.verdict)}">${licon(VERDICT[v.verdict][1], 12)}${VERDICT[v.verdict][0]}</span>`;
    const pr = (x) => { const [word, icon] = PR_STATE[x.state] || [null, "pullRequest"]; // no state until GitHub answers
      return `<p class="stale-pr">${licon(icon, 14)}<span>${esc(x.title || `#${x.number}`)}<small>${esc(x.repo)}#${esc(x.number)}</small></span>${word ? `<span class="stale-state ${esc(x.state.toLowerCase())}">${x.draft && x.state === "OPEN" ? "Draft" : word}</span>` : ""}</p>`; };
    const overview = (p, v) => `<div class="stale-over">
      ${v?.about || p.session_summary ? `<p><span class="stale-k">About</span>${esc(v?.about || p.session_summary)}</p>` : ""}
      ${v?.ask || v?.answer ? `<p><span class="stale-k">Last turn</span>${v.ask ? `<b>You</b> ${esc(v.ask)}<br>` : ""}<b>Claude</b> ${esc(v.answer)}</p>` : ""}
      ${(p.stale.prs || []).map(pr).join("")}</div>`;
    const row = (p) => { const v = p.stale.verdict, open = opened.has(p.pane_id), ended = p.headline || p.session_summary;
      return `<div class="restore-pane stale-row${open ? " open" : ""}"><input type="checkbox" data-pane="${esc(ident(p))}" aria-label="Select ${esc(paneName(p))}"${picked.has(ident(p)) ? " checked" : ""}${busy ? " disabled" : ""}>
      <a class="stale-go" data-go="${esc(p.pane_id)}"><img src="${esc(logos.claude)}" alt="" width="16" height="16"><span class="stale-body"><b>${esc(paneName(p))}</b>
      <small>${esc(home(p.stale.cwd))} · idle ${esc(since(p))} · ${esc(bytes(p.stale.rss))}</small>
      ${ended ? `<span class="stale-ended">${esc(ended)}</span>` : ""}${v ? `<span class="stale-verdict">${chip(v)}${esc(v.reason)}</span>` : ""}
      ${open ? overview(p, v) : ""}</span></a><button type="button" class="stale-caret" data-open="${esc(p.pane_id)}" aria-expanded="${open}" aria-label="Overview of ${esc(paneName(p))}">${licon("chevronDown", 16)}</button></div>`; };
    const gone = (r) => `<div class="restore-pane"><img src="${esc(logos.claude)}" alt="" width="16" height="16"><span><b>${esc(r.title || "claude")}</b>
      <small>${esc(home(r.cwd))} · stopped ${esc(since({ state_since: r.stopped_at }))} ago</small></span>
      <button type="button" data-resume="${esc(r.session_id)}"${busy ? " disabled" : ""}>Resume</button><button type="button" data-forget="${esc(r.session_id)}" title="Drop its Resume; the conversation stays on disk"${busy ? " disabled" : ""}>Forget</button></div>`;
    card.innerHTML = `<div class="landing-head"><h2>Stale sessions</h2></div>
      <p class="muted">Claude sessions with no work, sub-agents, input or messages for days. Stopping one ends its process; the conversation stays, and Resume brings it back where it was.</p>
      ${done.length ? `<div class="stale-done">${licon("circleCheck", 16)}<span><b>${done.length} look done</b><small>Nothing left to do in them</small></span>
        <button type="button" data-act="done"${busy ? " disabled" : ""}>${allDone ? "Clear" : "Select them"}</button></div>` : ""}
      ${panes.length ? `${panes.map(row).join("")}<div class="restore-actions">
        <button type="button" class="primary fab" data-act="stop"${chosen.length && !busy ? "" : " disabled"}>${chosen.length ? `Stop ${chosen.length}<span> and keep resumable (${total(chosen)})</span>` : "Stop and keep resumable"}</button>
        <button type="button" data-act="all"${busy ? " disabled" : ""}>${chosen.length === panes.length ? "Select none" : "Select all"}</button></div>` : '<p class="muted">Nothing is stale.</p>'}
      ${stopped.length ? `<h3>Stopped</h3>${stopped.map(gone).join("")}` : ""}`;
    card.querySelectorAll("[data-go]").forEach((a) => link(a, a.dataset.go));
    if (at) card.querySelector(`[data-${at}="${CSS.escape(was[at])}"]`)?.focus({ preventScroll: true });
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
  card.addEventListener("change", (e) => {
    const id = e.target.dataset.pane;
    if (id) { if (e.target.checked) picked.add(id); else picked.delete(id); render(); }
  });
  card.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.open) { if (!opened.delete(b.dataset.open)) opened.add(b.dataset.open); render(); }
    if (b.dataset.act === "done") { const done = lookDone(panes), all = done.every((p) => picked.has(ident(p))); done.forEach((p) => (all ? picked.delete(ident(p)) : picked.add(ident(p)))); render(); }
    if (b.dataset.act === "all") { const all = picked.size < panes.length; picked.clear(); if (all) panes.forEach((p) => picked.add(ident(p))); render(); }
    if (b.dataset.act === "stop") {
      const chosen = panes.filter((p) => picked.has(ident(p)));
      act("/api/stale/stop", { panes: chosen.map((p) => [p.pane_id, p.birth, p.stale.session_id]) },
        (r) => `Stopped ${r.stopped.length}.${r.refused.map(([id, why]) => ` Not ${paneName(chosen.find((p) => p.pane_id === id))}: ${why}.`).join("")}`);
      picked.clear();
    }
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
