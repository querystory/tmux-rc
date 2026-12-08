// Stale sessions (docs/design/stale-sessions.md): Claude panes the daemon marks stale
// (openbus/stale.py), to stop in bulk while keeping each resumable, and those stopped, each
// with its Resume. Nothing stops but the panes ticked here, and none is ticked for you.
// `mount` is the list's row that opens the view, `warning` the dashboard's memory warning;
// `card` is the view's body, which app.js places, as Restore's (restore.js); `link` makes
// an anchor open a pane, as the list's rows do.
import { since, home, bytes, esc, paneName, FILTERS } from "/m/pane-model.js";

export function setupStale({ mount, warning, request, slow, licon, logos, notice, open, link }) {
  let panes = [], stopped = [], memory = {}, drawn = "", busy = false;
  const picked = new Set(), card = document.createElement("div");
  card.className = "restore-card";
  mount.onclick = warning.onclick = open;
  // A pick is the pane, process and session the user saw: one replaced under it is unpicked.
  const ident = (p) => `${p.pane_id} ${p.birth} ${p.stale.session_id}`;
  const total = (list) => bytes(list.reduce((n, p) => n + (p.stale.rss || 0), 0));

  function render() {
    for (const id of picked) if (!panes.some((p) => ident(p) === id)) picked.delete(id);
    const chosen = panes.filter((p) => picked.has(ident(p)));
    const key = JSON.stringify([panes.map((p) => [p.pane_id, p.stale, paneName(p)]), stopped, memory, [...picked], busy]);
    if (key === drawn) return;
    drawn = key;
    mount.hidden = !panes.length && !stopped.length;
    const what = panes.length ? `${panes.length} idle for days, holding ${total(panes)}` : `${stopped.length} stopped, ready to resume`;
    mount.innerHTML = `${licon("history", 18)}<span><strong>Stale sessions</strong><small>${esc(what)}</small></span>${licon("chevron", 16)}`;
    mount.title = `Stale sessions: ${what}`;
    warning.hidden = !memory.high;
    warning.innerHTML = `${licon("alert", 16)}<span><strong>Memory is tight</strong><small>Swap ${esc(memory.swap_pct)}% used${memory.pressure ? `, ${esc(memory.pressure)}% stalled on memory` : ""}${panes.length ? ` · ${esc(what)}` : ""}</small></span>${licon("chevron", 16)}`;
    // The checkbox picks a row for Stop; the rest of it is a link to the pane, to look before deciding.
    const row = (p) => `<div class="restore-pane"><input type="checkbox" data-pane="${esc(ident(p))}" aria-label="Select ${esc(paneName(p))}"${picked.has(ident(p)) ? " checked" : ""}${busy ? " disabled" : ""}>
      <a class="stale-go" data-go="${esc(p.pane_id)}"><img src="${esc(logos.claude)}" alt="" width="16" height="16"><span><b>${esc(paneName(p))}</b>
      <small>${esc(home(p.stale.cwd))} · idle ${esc(since(p))} · ${esc(bytes(p.stale.rss))}</small></span>${licon("chevron", 16)}</a></div>`;
    const gone = (r) => `<div class="restore-pane"><img src="${esc(logos.claude)}" alt="" width="16" height="16"><span><b>${esc(r.title || "claude")}</b>
      <small>${esc(home(r.cwd))} · stopped ${esc(since({ state_since: r.stopped_at }))} ago</small></span>
      <button type="button" data-resume="${esc(r.session_id)}"${busy ? " disabled" : ""}>Resume</button><button type="button" data-forget="${esc(r.session_id)}" title="Drop its Resume; the conversation stays on disk"${busy ? " disabled" : ""}>Forget</button></div>`;
    // A redraw keeps the focused control focused, as Restore's does (restore.js).
    const [was] = card.contains(document.activeElement) ? Object.entries(document.activeElement.dataset) : [];
    card.innerHTML = `<div class="landing-head"><h2>Stale sessions</h2></div>
      <p class="muted">Claude sessions with no work, sub-agents, input or messages for days. Stopping one ends its process; the conversation stays, and Resume brings it back where it was.</p>
      ${panes.length ? `${panes.map(row).join("")}<div class="restore-actions">
        <button type="button" class="primary" data-act="stop"${chosen.length && !busy ? "" : " disabled"}>${chosen.length ? `Stop ${chosen.length} and keep resumable (${total(chosen)})` : "Stop and keep resumable"}</button>
        <button type="button" data-act="all"${busy ? " disabled" : ""}>${chosen.length === panes.length ? "Select none" : "Select all"}</button></div>` : '<p class="muted">Nothing is stale.</p>'}
      ${stopped.length ? `<h3>Stopped</h3>${stopped.map(gone).join("")}` : ""}`;
    card.querySelectorAll("[data-go]").forEach((a) => link(a, a.dataset.go));
    if (was) card.querySelector(`[data-${was[0]}="${CSS.escape(was[1])}"]`)?.focus({ preventScroll: true });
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
    panes = (data.panes || []).filter((p) => p.stale && FILTERS.stale(p));
    stopped = data.stopped || []; memory = data.memory || {};
    render();
  };
  return { card, update };
}
