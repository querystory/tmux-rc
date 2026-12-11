// Side-by-side runs (docs/design/side-by-side.md): New session's "Compare several agents",
// which sends one prompt to 2 to 4 agents, each in a git worktree of its own, and the view
// that sets their results beside each other to pick from. What git measured is the daemon's
// (openbus/side_by_side.py); an agent's state is its pane's, in the list's own words.
// `row` is the list's way in, shown while a run still waits on a pick or a discard.
import { esc, home, isRunning, since, FILTERS } from "/m/pane-model.js";
import { block } from "/m/composer.js";

const JSON_POST = (body) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const REFRESH_MS = 15000, OPENING_S = 30; // how long a pane just opened may take to reach /api/state
export const settled = (run) => run.pick != null && run.entries.every((e, n) => n === run.pick || e.discarded);
export const named = (e) => [e.label, e.model].filter(Boolean).join(" · ");
export const took = (secs) => { const s = Math.max(0, Math.round(secs)); return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s / 60) % 60}m`; };
// The diff's text by file, in the order its list of files has (git sorts both by path), from
// its first hunk: the header only repeats the name. One without hunks (a mode) keeps it.
export const byFile = (diff) => diff.split(/^(?=diff --git )/m).filter(Boolean).map((d) => d.slice(Math.max(0, d.search(/^@@ /m))));
export function warning(n, src) {
  const times = { 2: "twice", 3: "three times", 4: "four times" }[n];
  return [`Runs ${times}, so it uses about ${n} times the usage of one. Each agent gets its own copy of the files, but nothing else is separate: anything the prompt pushes, sends or deploys happens ${times}. Each is told not to, which is an instruction, not a guarantee.`,
    src?.uncommitted ? `${src.uncommitted} uncommitted change${src.uncommitted > 1 ? "s" : ""} in ${home(src.repo)} will not be in the copies, which start from the last commit.` : ""].filter(Boolean);
}

export function setupSideBySide({ row, dialog, choices, toggle, request, slow, licon, logos, states, notice, open, link }) {
  let runs = [], most = 4, server = null, seen = "", panes = null, reads = 0, loading = false, at = null, facts = {}, loaded = 0, readFor = null, drawn = "", busy = false, asking = null;
  const opened = new Set(), card = document.createElement("div");
  card.className = "restore-card sbs-card";
  const logo = (icon, size) => `<img src="${esc(logos[icon] || "/tmux-logomark.svg")}" alt="" width="${size}" height="${size}">`;
  const plus = (n, sign) => (n ? `<span class="sbs-${sign === "+" ? "add" : "del"}">${sign}${n}</span>` : "");

  // --- The view ---
  const paneOf = (e) => e.pane && e.server === server && panes?.find((p) => p.pane_id === e.pane && String(p.birth) === String(e.birth));
  function state(e) {
    if (e.error) return "Did not start";
    if (e.discarded) return "Discarded";
    const p = paneOf(e);
    if (p) return states[Object.keys(FILTERS).find((f) => FILTERS[f](p))] || "Idle";
    return !panes ? "Loading" : e.server === server && Math.abs(Date.now() / 1000 - e.started) < OPENING_S ? "Starting" : "Window closed";
  }
  function entry(run, e, n) {
    const f = facts[`${run.id}/${n}`], p = paneOf(e), picked = run.pick === n, dis = busy ? " disabled" : "";
    const changed = !f ? "Reading its changes..." : f.error ? esc(f.error) : !f.files.length ? `<b class="sbs-none">No changes</b>`
      : `${f.files.length} file${f.files.length > 1 ? "s" : ""} ${plus(f.files.reduce((a, x) => a + (x.added || 0), 0), "+")} ${plus(f.files.reduce((a, x) => a + (x.removed || 0), 0), "-")}`;
    const time = e.finished ? `First turn took ${took(e.finished - e.began)}${e.asked ? ", waiting on you included" : ""}` : !p ? "First turn not timed" : e.began ? `Started ${since({ state_since: e.began })} ago` : "Not started yet";
    const rows = [["Changed", changed], ["Time", esc(time)], ["Model", esc(e.ran || (e.model ? `${e.model} (asked for)` : "Not reported"))], ["Cost", esc(e.cost || "Not reported")],
      ["Branch", `<code>${esc(e.branch)}</code>${f?.uncommitted ? `<small>${f.uncommitted} change${f.uncommitted > 1 ? "s" : ""} not committed</small>` : ""}`]];
    const parts = f?.diff ? byFile(f.diff) : [];
    const line = (l) => `<span class="${l[0] === "+" ? "sbs-add" : l[0] === "-" ? "sbs-del" : l[0] === "@" ? "sbs-at" : ""}">${esc(l) || " "}</span>`;
    const files = e.error ? "" : (f?.files || []).map((x, i) => { const key = `${run.id}/${n}/${x.path}`;
      return `<details data-file="${esc(key)}"${opened.has(key) ? " open" : ""}><summary><span>${esc(x.path)}</span>${x.added == null ? "binary" : `${plus(x.added, "+")} ${plus(x.removed, "-")}`}</summary><pre>${parts[i] ? parts[i].trimEnd().split("\n").map(line).join("") : "Past the end of the diff shown here."}</pre></details>`; }).join("");
    const acts = e.discarded ? (e.kept ? `<p class="sbs-next">Its folder stays, as ${esc(e.kept)}: <code>${esc(home(e.worktree))}</code></p><div class="stale-acts"><button type="button" data-discard="${n}"${dis}>${licon("trash", 16)}Try removing it again</button></div>` : `<p class="muted">Everything it did is committed, on its branch.</p>`)
      : asking === n ? `<div class="sbs-ask" role="alert"><p>Discard ${esc(named(e))}? ${p ? `Its pane closes${isRunning(p) ? ", stopping it mid-task," : ""}. ` : ""}Its folder is removed only if everything in it is committed, and otherwise stays. Its branch stays either way.</p>
          <button type="button" class="sbs-danger" data-discard="${n}"${dis}>${licon("trash", 16)}Discard</button><button type="button" data-act="cancel">Cancel</button></div>`
      : `<div class="stale-acts">${p ? `<a data-go="${esc(p.pane_id)}">${licon("terminal", 16)}Open pane</a>` : ""}${picked ? `<button type="button" data-pick="null"${dis}>${licon("x", 16)}Undo pick</button>`
        : run.pick != null ? `<button type="button" data-ask="${n}"${dis}>${licon("trash", 16)}Discard</button>` : ""}${!picked && !e.error ? `<button type="button" class="${run.pick == null ? "primary" : ""}" data-pick="${n}"${dis}>${licon("check", 16)}Pick</button>` : ""}</div>`;
    return `<section class="sbs-entry${picked ? " picked" : ""}" aria-label="${esc(named(e))}"><div class="stale-head">${logo(e.icon, 20)}<div><h3>${esc(named(e))}</h3><small>${esc(state(e))}</small></div>${picked ? `<span class="stale-chip done">${licon("circleCheck", 12)}Picked</span>` : ""}</div>
      ${e.error ? `<p>${esc(e.error)}</p>` : `<dl>${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`}${acts}${files}${f?.cut ? '<p class="muted">The diff is cut at 200 KB. Open the pane for the rest.</p>' : ""}</section>`;
  }
  function render() {
    const waiting = runs.filter((r) => !settled(r));
    row.hidden = !waiting.length;
    row.innerHTML = `${licon("columns", 18)}<span><strong>Side by side</strong><small>${waiting.length} to compare</small></span>${licon("chevron", 16)}`;
    const run = runs.find((r) => r.id === at) || waiting[0] || runs[0];
    if (run) at = run.id;
    const key = JSON.stringify([runs, at, facts, busy, asking, run?.entries.map((e) => [state(e), paneOf(e) && since({ state_since: e.started })])]);
    if (key === drawn) return;
    drawn = key;
    if (!run) { card.innerHTML = `<div class="landing-head"><h2>Side by side</h2></div><p class="muted">No comparisons yet. Start one from New session.</p>`; return; }
    const merge = run.pick >= 0 && run.pick != null ? `<p class="sbs-next">Merging is yours: ${esc(named(run.entries[run.pick]))}'s work is on <code>${esc(run.entries[run.pick].branch)}</code> in <code>${esc(home(run.entries[run.pick].worktree))}</code>.</p>` : "";
    // A repaint keeps the keyboard's place, or the heading when its control is gone.
    const on = card.contains(document.activeElement) ? document.activeElement : null, data = on && Object.entries(on.closest("[data-file]")?.dataset || on.dataset)[0];
    card.innerHTML = `<div class="landing-head"><h2 tabindex="-1">Side by side</h2></div>
      ${runs.length > 1 ? `<select aria-label="Comparison">${runs.map((r) => `<option value="${esc(r.id)}"${r === run ? " selected" : ""}>${esc(r.prompt.slice(0, 60))} (${esc(since({ state_since: r.created }))} ago)</option>`).join("")}</select>` : ""}
      <p class="sbs-prompt">${esc(run.prompt)}</p><p class="muted">${esc(home(run.repo))}, from ${esc(run.from)} at <code>${esc(run.base.slice(0, 8))}</code>, ${esc(since({ state_since: run.created }))} ago</p>${merge}
      <div class="sbs-grid">${run.entries.map((e, n) => entry(run, e, n)).join("")}</div>
      <div class="restore-actions">${run.pick == null ? `<button type="button" data-pick="-1"${busy ? " disabled" : ""}>Pick none of them</button>` : run.pick < 0 ? `<button type="button" data-pick="null"${busy ? " disabled" : ""}>Undo: none picked</button>` : ""}<button type="button" data-act="refresh">Refresh</button></div>
      <p class="muted">Changes are measured with git. No tests are run here: open a pane to see what its agent ran. Model and cost are what the agent's own screen says.</p>`;
    card.querySelectorAll("[data-go]").forEach((a) => link(a, a.dataset.go));
    const same = data ? card.querySelector(`[data-${data[0]}="${CSS.escape(data[1])}"]`) : on && card.querySelector(on.tagName);
    if (on) (same?.querySelector("summary") || same || card.querySelector("h2")).focus({ preventScroll: true });
  }
  // Where each entry's agent stands: any change since the last reading means new files to read,
  // a later turn too quick to be seen running included.
  const turns = (run) => run.entries.map(paneOf).map((p) => p && `${p.activity} ${p.state_since}`).join();
  async function read() {
    const run = runs.find((r) => r.id === at);
    if (!run) return;
    const mine = ++reads, got = {};
    loaded = Date.now(); readFor = at; seen = turns(run);
    await Promise.all(run.entries.map(async (e, n) => {
      if (e.error) return;
      try { got[`${run.id}/${n}`] = await request(`/api/side-by-side/${run.id}/${n}`, {}, slow); } catch (err) { got[`${run.id}/${n}`] = { files: [], error: err.detail || err.message }; }
    }));
    if (mine !== reads) return; // a later reading is out, or in: this one is older
    facts = { ...facts, ...got };
    render();
  }
  async function load() {
    loading = true;
    try { ({ runs, most, server } = await request("/api/side-by-side")); } catch { return; } finally { loading = false; }
    render();
  }
  // Opened by a link or a reload, the view has its first reading once the runs and panes are in.
  const first = () => { if (panes && !loading && card.isConnected && runs.length && readFor !== at) read(); };
  async function act(path, body) {
    busy = true; render();
    try {
      const run = await request(`/api/side-by-side/${at}/${path}`, JSON_POST(body), slow);
      runs = runs.map((r) => (r.id === run.id ? run : r));
      asking = null;
    } catch (err) { notice(err.detail || err.message, 6000); }
    busy = false; render(); read();
  }
  card.addEventListener("toggle", (e) => { const k = e.target.dataset?.file; if (k) { if (e.target.open) opened.add(k); else opened.delete(k); } }, true);
  card.addEventListener("change", (e) => { if (e.target.tagName === "SELECT") { at = e.target.value; asking = null; render(); read(); } });
  card.addEventListener("click", (e) => {
    const b = e.target.closest("button")?.dataset;
    if (!b) return;
    if (b.pick) act("pick", { entry: JSON.parse(b.pick) });
    if (b.ask) { asking = +b.ask; render(); card.querySelector(".sbs-ask button")?.focus(); }
    if (b.act === "cancel") { asking = null; render(); }
    if (b.discard) act("discard", { entry: +b.discard });
    if (b.act === "refresh") load().then(read);
  });
  const show = () => { const ready = load(); open(); ready.then(read); };
  row.onclick = show;

  // --- New session's compare mode: the agents below are then added to a list, not started. ---
  const top = document.createElement("div"), foot = document.createElement("div");
  let picks = [], src = null, asked = 0, starting = false;
  let catalogs = {}; // launcher label -> its models for this folder, once asked
  top.id = "compare-top"; foot.id = "compare-foot";
  top.innerHTML = `<label for="compare-dir">Repository</label><input id="compare-dir" list="launch-dirs" autocomplete="off" autocapitalize="off" spellcheck="false"><p id="compare-src" class="muted" role="status"></p>
    <label for="compare-prompt">Prompt for all of them</label><textarea id="compare-prompt" rows="4" placeholder="A self-contained task"></textarea><div id="compare-picks"></div><p class="sbs-hint">Tap an agent to add it. Add one twice to compare two of its models.</p>`;
  foot.innerHTML = `<div id="compare-warn"></div><button type="button" id="compare-go" class="primary"></button><p id="compare-why" role="status" data-why-line></p><button type="button" id="compare-past" hidden></button>`;
  choices.before(top); choices.after(foot);
  const q = (sel) => dialog.querySelector(sel);
  const comparing = () => dialog.classList.contains("comparing");
  const why = () => (picks.length < 2 ? "Add at least two agents." : !q("#compare-prompt").value.trim() ? "Write the prompt to send." : !src?.base ? src?.error || (q("#compare-dir").value.trim() ? "Checking the repository..." : "Choose a git repository.") : "");
  function paint() {
    q("#compare-picks").innerHTML = picks.map((p, i) => { const models = catalogs[p.label];
      return `<div class="sbs-pick">${logo(p.icon, 20)}<b>${esc(p.label)}</b>${models?.length ? `<select data-model="${i}" aria-label="Model for ${esc(p.label)}"><option value="">Default model</option>${models.map((m) => `<option${m === p.model ? " selected" : ""}>${esc(m)}</option>`).join("")}</select>` : `<small>${models ? "Default model" : "Reading its models..."}</small>`}<button type="button" class="icon-button" data-drop="${i}" aria-label="Remove ${esc(p.label)}">${licon("x", 16)}</button></div>`; }).join("");
    q("#compare-warn").innerHTML = picks.length > 1 ? warning(picks.length, src).map((w) => `<p>${licon("alert", 16)}<span>${esc(w)}</span></p>`).join("") : "";
    q("#compare-src").textContent = src?.error || (src?.base ? `Starts from ${src.from} at ${src.base.slice(0, 8)}.` : "");
    q("#compare-go").textContent = starting ? "Starting..." : picks.length > 1 ? `Start ${picks.length} agents` : "Start";
    block(q("#compare-go"), starting ? "Still starting." : why());
  }
  // The list's row goes once a run is settled; this stays, for a folder a discard kept too.
  const past = () => { const b = q("#compare-past"); b.hidden = !runs.length; b.innerHTML = `${licon("history", 16)}Past comparisons (${runs.length})`; };
  q("#compare-past").onclick = () => { dialog.close(); show(); };
  const say = (line) => { q("#compare-why").textContent = line; };
  // Asked for the folder: its tmux session decides the account, and so the models.
  function catalog(label) {
    const mine = catalogs;
    if (mine[label] !== undefined) return;
    mine[label] = null;
    request(`/api/launchers/models?${new URLSearchParams({ launcher: label, cwd: q("#compare-dir").value.trim() || "~" })}`, {}, slow)
      .then((d) => { mine[label] = d.models; }, () => { mine[label] = []; }).then(paint);
  }
  async function look() {
    const mine = ++asked, cwd = q("#compare-dir").value.trim();
    src = null; catalogs = {}; picks.forEach((p) => { p.model = null; catalog(p.label); }); paint(); // Start waits for this folder's answer, never runs on the last one's
    if (cwd) {
      const got = await request(`/api/side-by-side/source?${new URLSearchParams({ cwd })}`).catch((e) => ({ error: e.detail || "That folder could not be read." }));
      if (mine !== asked) return;
      src = got;
    }
    paint();
  }
  function compare(on, dir) {
    dialog.classList.toggle("comparing", on);
    toggle.innerHTML = on ? `${licon("back", 16)}Start one agent instead` : `${licon("columns", 16)}Compare several agents`;
    q("#launch-title").textContent = on ? "Compare agents" : "New session";
    picks = []; say("");
    if (!on) return;
    load().then(past);
    q("#compare-dir").value = dir || "";
    paint(); look();
  }
  // A launcher tapped in this mode: true when it was taken here, so it starts nothing.
  function add(launcher) {
    if (!comparing()) return false;
    const no = launcher.solo ? `${launcher.label}: ${launcher.solo}.` : picks.length >= most ? `${most} agents at most.` : "";
    say(no);
    if (no) return true;
    picks.push({ label: launcher.label, icon: launcher.icon, model: null });
    catalog(launcher.label);
    paint();
    return true;
  }
  q("#compare-dir").onchange = look;
  q("#compare-prompt").oninput = () => { say(""); paint(); };
  q("#compare-picks").addEventListener("change", (e) => { const i = e.target.dataset.model; if (i) picks[i].model = e.target.value || null; });
  q("#compare-picks").addEventListener("click", (e) => { const i = e.target.closest("button")?.dataset.drop; if (i) { picks.splice(i, 1); say(""); paint(); } });
  q("#compare-go").onclick = async () => {
    starting = true; say(""); paint();
    try {
      const run = await request("/api/side-by-side", JSON_POST({ cwd: q("#compare-dir").value.trim(), prompt: q("#compare-prompt").value.trim(), entries: picks.map((p) => ({ launcher: p.label, model: p.model })) }), slow);
      runs = [run, ...runs]; at = run.id; q("#compare-prompt").value = ""; // known before the view draws, or it opens an older one
      dialog.close(); show();
    } catch (err) { say(err.detail || "Starting could not be confirmed. Check the list before trying again."); load().then(past); }
    starting = false; paint();
  };

  // Each /api/state answer. Open on screen, changes are read again while an agent works, at
  // most every REFRESH_MS, and at once when its turn ends.
  const update = (data) => {
    panes = data.panes || [];
    render(); first();
    const run = runs.find((r) => r.id === at);
    if (!run || loading || !card.isConnected || !card.offsetParent) return;
    const working = run.entries.some((e) => isRunning(paneOf(e) || {}));
    if (working ? Date.now() - loaded > REFRESH_MS : turns(run) !== seen) load().then(read);
  };
  return { card, update, load: () => load().then(first), show, compare, comparing, add };
}
