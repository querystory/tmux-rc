// Side-by-side runs (docs/design/side-by-side.md): New session's "Compare several agents",
// which sends one prompt to 2 to 4 agents, each in a git worktree of its own, and the view
// that sets their results beside each other to pick from. What git measured is the daemon's
// (openbus/side_by_side.py); an agent's state is its pane's, in the list's own words.
// `row` is the list's way in, shown while a run still waits on a pick or a discard.
import { esc, home, isRunning, needsYou, paneHeadline, panePending, since, FILTERS } from "/m/pane-model.js";
import { block } from "/m/composer.js";
import { renderChatMarkdown } from "/chat-markdown.js";

const JSON_POST = (body) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const REFRESH_MS = 15000, OPENING_S = 30; // how long a pane just opened may take to reach /api/state
export const settled = (run) => run.pick != null && run.entries.every((e, n) => n === run.pick || e.discarded);
export const named = (e) => [e.label, e.model].filter(Boolean).join(" · ");
const modelOf = (e) => e.ran || e.model?.split("/").pop() || e.label;
const count = (n) => n < 1e3 ? `${n}` : n < 999500 ? `${Math.round(n / 1e3)}k` : `${(n / 1e6).toFixed(1)}M`;
const span = (s) => { const m = Math.round(s / 60); return s < 60 ? `${s}s` : m < 60 ? `${m}m` : `${Math.floor(m / 60)}h ${m % 60}m`; };
// Its first prompt's work (openbus/first_task.py), as far as its own records say.
const spent = (e) => [e.took && span(e.took), e.tokens && `${count(e.tokens)} tokens`].filter(Boolean);
const changed = (f) => f.commits + f.elsewhere + f.uncommitted > 0;
const some = (n, what) => `${n} ${what}${n === 1 ? "" : "s"}`;
export function warning(n, src) {
  const times = { 2: "twice", 3: "three times", 4: "four times" }[n], lack = src ? [src.uncommitted && some(src.uncommitted, "uncommitted change"), src.submodules && "submodules", src.ignored?.length && `files git ignores (${src.ignored.join(", ")}${src.ignored.length > 2 ? "..." : ""})`].filter(Boolean) : [];
  return [`Runs ${times}, so it uses about ${n} times the usage of one. Each agent gets its own copy of the files, but nothing else is separate: anything the prompt pushes, sends or deploys happens ${times}. Each is told not to, which is an instruction, not a guarantee.`,
    lack.length ? `The copies start from the last commit, without your ${lack.join(", ").replace(/, (?=[^,()]*(\([^)]*\))?$)/, " and ")}.` : ""].filter(Boolean);
}

export function setupSideBySide({ row, dialog, choices, toggle, request, slow, licon, logos, states, notice, open, link, pages, ask, copy, go }) {
  let runs = [], most = 4, longest = Infinity, stamp = null, server = null, seen = "", panes = null, reads = 0, lists = 0, loading = false, at = null, facts = {}, loaded = 0, readFor = null, drawn = "", busy = false, asking = null;
  const opened = new Set(), card = document.createElement("div");
  card.className = "restore-card sbs-card";
  const logo = (icon, size) => `<img src="${esc(logos[icon] || "/tmux-logomark.svg")}" alt="" width="${size}" height="${size}">`;

  // --- The view ---
  const paneOf = (e) => e.pane && e.server === server && panes?.find((p) => p.pane_id === e.pane && String(p.birth) === String(e.birth));
  // An agent at its prompt with no page, never one at a dialog that Enter would answer.
  const askable = (e) => { const p = paneOf(e); return !!(e.ask && p && !e.exit && !e.discarded && p.activity === "idle" && !isRunning(p) && !needsYou(p) && !panePending(p)); };
  function state(e, f) {
    if (e.error) return "Did not start";
    if (e.discarded) return "Discarded";
    const p = paneOf(e), young = Math.abs(Date.now() / 1000 - e.started) < OPENING_S;
    // An agent sits idle while it loads, which the list calls Just finished.
    if (e.exit) return "Exited"; // before its pane: tmux can be told to keep an exited one
    if (p && (panePending(p) || (young && !needsYou(p) && p.activity === "idle" && !(f && changed(f))))) return "Starting";
    if (p) return states[Object.keys(FILTERS).find((f) => FILTERS[f](p))] || "Idle";
    return !panes ? "Loading" : e.server === server && young ? "Starting" : "Window closed";
  }
  function entry(run, e, n) {
    const f = facts[`${run.id}/${n}`], p = paneOf(e), picked = run.pick === n, dis = busy ? " disabled" : "";
    const says = state(e, f), working = p && isRunning(p), now = p ? paneHeadline(p) : e.said, key = `${run.id}/${n}/reply`;
    const about = [e.ran !== e.model && e.ran, ...spent(e), e.cost, f && (f.error || (f.submodules ? "Submodules not checked" : f.overlooked ? "Some files not checked" : !changed(f) && "No files changed"))].filter(Boolean).map((x) => ` · ${esc(x)}`).join("");
    // What it produced leads: its scratch pages, else its closing message, else the headline
    // its pane shows, or last showed. An idle agent with no page can be asked for a report.
    const listed = e.pages?.length ? `<div class="link-group sbs-pages" data-pages="${n}"></div>` : "";
    const words = e.pages?.some((x) => !x.pending) ? ""
      : e.reply && !working ? `<details class="sbs-reply" data-file="${key}"${opened.has(key) ? " open" : ""}><summary><div class="chat-markdown">${renderChatMarkdown(e.reply)}</div></summary></details>`
      : now ? `<p class="sbs-now">${esc(now)}</p>`
      : listed || working || e.exit || e.discarded || says === "Starting" || says === "Loading" ? "" : `<p class="sbs-now muted">It left no page and no closing message.</p>`;
    const asks = askable(e) ? `<button type="button" class="sbs-ask-report" data-request="${n}"${dis}>${licon("fileText", 16)}Ask for a report</button>` : "";
    // An agent that went at once leaves nothing else to say why.
    const exit = e.exit ? `<div class="sbs-exit"><p>Exited with code ${e.exit.code}.${e.exit.output ? " The last it showed:" : ""}</p>${e.exit.output ? `<pre>${esc(e.exit.output)}</pre>` : ""}</div>` : "";
    // The delete button removes every one of them, so every name is there to read.
    const left = e.kept?.left || [], names = (xs) => xs.map((x) => `<code>${esc(x)}</code>`).join(", ");
    const acts = e.discarded ? (e.kept ? `<div class="sbs-next"><p>Its folder stays, as ${esc(e.kept.why)}: <code>${esc(home(e.worktree))}</code></p>${left.length ? `<p>Only there: ${names(left.slice(0, 20))}</p>${left.length > 20 ? `<details><summary>And ${left.length - 20} more</summary><p>${names(left.slice(20))}</p></details>` : ""}` : ""}</div>
        <div class="stale-acts"><button type="button" data-discard="${n}"${dis}>Check again</button>${left.length ? `<button type="button" class="sbs-danger" data-discard="${n}" data-delete="${esc(e.kept.id)}"${dis}>${licon("trash", 16)}Delete ${e.kept.count === 1 ? "it" : `all ${e.kept.count}`} and the folder</button>` : ""}</div>`
        : `<p class="muted">${e.deleted ? `Its folder was deleted with ${some(e.deleted, "item")} that had not been committed. Its branch stays.` : "Nothing was only in its folder, so the folder is gone. Its branch stays."}</p>`)
      : asking === n ? `<div class="sbs-ask" role="alert"><p>Discard ${esc(named(e))}? ${p ? `Its pane closes${isRunning(p) ? ", stopping it mid-task," : ""}. ` : ""}If anything in its folder is not committed, the folder stays and you are shown what. Its branch stays either way.</p>
          <button type="button" class="sbs-danger" data-discard="${n}"${dis}>${licon("trash", 16)}Discard</button><button type="button" data-act="cancel">Cancel</button></div>`
      : picked ? next(run, e, f, p, n)
      : `<div class="stale-acts">${p ? `<a data-go="${esc(p.pane_id)}">${licon("terminal", 16)}Open pane</a>` : ""}${run.pick != null ? `<button type="button" data-ask="${n}"${dis}>${licon("trash", 16)}Discard</button>` : ""}${!e.error ? `<button type="button" class="${run.pick == null ? "primary" : ""}" data-pick="${n}"${dis}>${licon("check", 16)}Pick</button>` : ""}</div>`;
    const head = `${logo(e.icon, 20)}<div><h3>${esc(named(e))}</h3><small>${p && needsYou(p) && !e.discarded ? `<span class="sbs-need">${licon("alert", 12)}${esc(says)}</span>` : esc(says)}${about}${e.kept ? " · Folder kept" : ""}</small></div>${picked ? `<span class="stale-chip done">${licon("circleCheck", 12)}Picked</span>` : ""}`;
    const made = `${e.error ? `<p>${esc(e.error)}</p>` : `${listed}${words}${asks}`}${exit}`, body = picked ? acts + where(e, f, p, n) + made : made + acts, fold = `${run.id}/${n}/other`;
    // Once one is picked the others are a row each, so what comes next is on the screen.
    return run.pick >= 0 && run.pick != null && !picked
      ? `<details class="sbs-entry sbs-other" data-file="${fold}" aria-label="${esc(named(e))}"${opened.has(fold) || asking === n ? " open" : ""}><summary class="stale-head">${head}${licon("chevronDown", 16)}</summary>${body}</details>`
      : `<section class="sbs-entry${picked ? " picked" : ""}" aria-label="${esc(named(e))}"><div class="stale-head">${head}</div>${body}</section>`;
  }
  // What a pick leads to: going on with that agent, which lost its place when its window
  // closed, and clearing the others away.
  const others = (run) => run.entries.flatMap((e, n) => (n === run.pick || e.discarded ? [] : [n]));
  function next(run, e, f, p, n) {
    const dis = busy ? " disabled" : "", gone = f?.on === null, rest = others(run), open = p && !e.exit, fresh = !open && !e.resumes;
    const verb = fresh ? `Start ${e.label} on this work` : `Continue with ${e.label}`;
    return `<p>${gone ? "Picked. Nothing was merged, and its folder is gone, so its branch is what is left." : `Picked. Nothing was merged: ${fresh ? `start ${esc(e.label)} on it` : "continue"} to change it${f?.pushable && f.commits ? " or open a pull request" : ""}.`}</p>
      <button type="button" class="sbs-branch" data-copy="${esc(e.branch)}" aria-label="Copy the branch name"><code>${esc(e.branch)}</code>${licon("copy", 16)}</button>
      ${gone ? "" : `<button type="button" class="primary sbs-go" data-continue="${n}"${dis}>${licon(fresh ? "plus" : "terminal", 16)}${esc(busy === "continue" ? "Opening..." : verb)}</button>`}
      ${asking === "others" ? `<div class="sbs-ask" role="alert"><p>Discard ${rest.map((i) => esc(named(run.entries[i]))).join(", ")}? ${rest.length > 1 ? "Their panes close" : "Its pane closes"}${rest.some((i) => isRunning(paneOf(run.entries[i]) || {})) ? ", stopping work in progress" : " if open"}. A folder with anything not committed stays, and you are shown what. Branches stay either way.</p>
          <button type="button" class="sbs-danger" data-act="discard-others"${dis}>${licon("trash", 16)}Discard</button><button type="button" data-act="cancel">Cancel</button></div>`
      : `<div class="stale-acts">${rest.length ? `<button type="button" data-act="ask-others"${dis}>${licon("trash", 16)}Discard the other${rest.length > 1 ? "s" : ""}</button>` : ""}<button type="button" data-pick="null"${dis}>${licon("x", 16)}Undo pick</button></div>`}`;
  }
  // Its prompt told it not to push or open a pull request, so the words that lift that are
  // ready in its composer, to edit and send. Only where there is something to push.
  const draftFor = (run, e, f, how) => (!f?.pushable || !f.commits ? "" : how === "started"
    ? `I picked the work on this branch. Read what changed since ${run.base.slice(0, 7)}, then push the branch and open a draft pull request for it.`
    : "I picked your version. Push its branch and open a draft pull request for it.");
  async function carryOn(n) {
    const run = current(), e = run.entries[n], f = facts[`${run.id}/${n}`];
    busy = "continue"; render();
    try {
      const got = await request(`/api/side-by-side/${run.id}/continue`, JSON_POST({ entry: n }), slow);
      lists++; loading = false; stamp = null; busy = false;
      runs = runs.map((r) => (r.id === run.id ? got.run : r));
      go(got.pane, draftFor(run, e, f, got.how));
    } catch (err) { busy = false; notice(err.detail || err.message, 10000); render(); }
  }
  // Where a picked entry's work is: only what is committed to its branch is there to merge,
  // and some agents' sandboxes cannot commit in a worktree.
  function where(e, f, p, n) {
    if (!f || f.error) return "";
    const branch = `<code>${esc(e.branch)}</code>`, folder = `<code>${esc(home(e.worktree))}</code>`;
    // A commit there would not land on its branch either.
    if (f.on && f.on !== e.branch && (f.uncommitted || f.elsewhere)) return `<div class="sbs-where"><p>${licon("alert", 16)}<span><b>Not on its branch.</b> ${folder} is on ${f.on === "HEAD" ? "no branch" : `<code>${esc(f.on)}</code>`} now, with ${[f.elsewhere && some(f.elsewhere, "commit"), f.uncommitted && some(f.uncommitted, "uncommitted change")].filter(Boolean).join(" and ")} that ${branch} does not have.</span></p></div>`;
    if (f.uncommitted) return `<div class="sbs-where"><p>${licon("alert", 16)}<span><b>Not on its branch yet.</b> ${some(f.uncommitted, "change")} ${f.uncommitted === 1 ? "is" : "are"} only in ${folder}, so merging ${branch} would ${f.commits ? "leave them out" : "bring nothing"}.</span></p>
      <button type="button" data-commit="${n}" aria-disabled="${!!busy || !!(p && isRunning(p))}" data-why="${busy ? "Still working on the last tap." : "Its agent is still working. Commit once it stops."}">${licon("check", 16)}${busy === "commit" ? "Committing..." : "Commit to its branch"}</button></div>`;
    const unread = [f.submodules && "Submodules in its folder were not checked.", f.overlooked && "Some of its files git was told to overlook, so changes in them do not show."].filter(Boolean).join(" ");
    return unread || !f.commits ? `<p>${f.commits || f.overlooked ? "" : "It changed no files. "}${unread}</p>` : "";
  }
  const waiting = () => runs.filter((r) => r.pick == null);
  // The run on screen: the one tapped, else the only one waiting (or the only one at all).
  // Several, and the view lists them; `at` "" is that list, asked for.
  function current() {
    const open = waiting(), due = open.length ? open : runs.filter((r) => !settled(r));
    return runs.find((r) => r.id === at) || (at == null && (due.length === 1 ? due[0] : runs.length === 1 ? runs[0] : null)) || null;
  }
  // Where a run stands, in one phrase: the pick, else who waits on the user, else who still works.
  function stands(r) {
    if (r.pick != null) return r.pick < 0 ? "None picked" : `Picked ${esc(r.entries[r.pick].label)}`;
    if (r.entries.every((e) => e.error)) return "None started";
    const ask = r.entries.filter((e) => needsYou(paneOf(e) || {})), on = r.entries.filter((e) => isRunning(paneOf(e) || {}) || state(e) === "Starting").length;
    return ask.length ? `<span class="sbs-need">${licon("alert", 12)}${ask.length > 1 ? `${ask.length} need you` : `${esc(ask[0].label)} needs you`}</span>` : on ? `${on} of ${r.entries.length} working` : panes ? "Ready to compare" : "";
  }
  // What each made is what tells two runs apart, or its words where it made no page, over what
  // sets the entries themselves apart: the model, and how long and how much it took.
  const plain = (md) => { const d = document.createElement("div"); d.innerHTML = renderChatMarkdown(md); return d.textContent; };
  const tile = (r) => (e, n) => {
    const p = paneOf(e), now = state(e), busy = p && isRunning(p), page = e.pages?.find((x) => x.thumb);
    const words = busy ? paneHeadline(p) : e.reply ? plain(e.reply) : p ? paneHeadline(p) : e.said;
    const says = p && needsYou(p) && !e.discarded ? `<span class="sbs-need">${esc(now)}</span>` : busy || now === "Starting" || e.error ? esc(now) : spent(e).map((x, i) => `<span>${i ? " · " : ""}${esc(x)}</span>`).join("");
    return `<span class="sbs-tile${page ? "" : " wordy"}${r.pick === n ? " picked" : ""}"><span class="sbs-shot">${page ? `<img src="/scratch/${esc(page.thumb)}" alt="">` : `<span>${esc(words || (e.exit ? `Exited with code ${e.exit.code}` : "No page or message"))}</span>`}${logo(e.icon, 16)}</span><b>${esc(modelOf(e))}</b><small>${says}</small></span>`;
  };
  const repoOf = (r) => r.repo.split("/").pop();
  const listed = (r) => `<button type="button" class="sbs-run" data-run="${esc(r.id)}"><span class="sbs-what"><b>${esc(r.name)}</b>${r.about ? `<span>${esc(r.about)}</span>` : ""}<small>${[stands(r), runs.some((x) => repoOf(x) !== repoOf(r)) && esc(repoOf(r)), `${esc(since({ state_since: r.created }))} ago`].filter(Boolean).join(" · ")}</small></span>${licon("chevron", 16)}<span class="sbs-tiles">${r.entries.map(tile(r)).join("")}</span></button>`;
  function render() {
    const open = waiting(), todo = open.length ? `${open.length} to compare` : "Some left to discard";
    row.hidden = runs.every(settled);
    row.innerHTML = `${licon("columns", 18)}<span><strong>Side by side</strong><small>${todo}</small></span>${licon("chevron", 16)}`;
    // The folded rail hides the text, so the name rides on the button itself.
    row.title = `Side by side: ${todo}`;
    row.setAttribute("aria-label", row.title);
    const run = current();
    if (run) at = run.id;
    const key = JSON.stringify([runs, at, facts, busy, asking, !panes || loading, runs.map((r) => r.entries.map((e, n) => [state(e, facts[`${r.id}/${n}`]), isRunning(paneOf(e) || {}), paneHeadline(paneOf(e))]))]);
    if (key === drawn) return;
    drawn = key;
    if (!run) {
      const done = runs.filter((r) => r.pick != null);
      card.innerHTML = `<div class="landing-head"><h2 tabindex="-1">Side by side</h2></div>${!runs.length ? `<p class="muted">${panes && !loading ? "No comparisons yet. Start one from New session." : "Reading the comparisons..."}</p>`
        : `${open.length ? `<h3>${todo}</h3>${open.map(listed).join("")}` : ""}${done.length ? `<h3>Picked</h3>${done.map(listed).join("")}` : ""}`}`;
      return;
    }
    // A repaint keeps the keyboard's place, or the heading when its control is gone.
    const on = card.contains(document.activeElement) ? document.activeElement : null, data = on && Object.entries(on.closest("[data-file]")?.dataset || on.dataset)[0];
    const prompt = `${run.id}/prompt`;
    card.innerHTML = `<div class="landing-head">${runs.length > 1 ? `<button type="button" class="icon-button" data-act="runs" aria-label="All comparisons">${licon("back", 18)}</button>` : ""}<h2 tabindex="-1">${esc(run.name)}</h2></div>
      <details class="sbs-prompt" data-file="${esc(prompt)}"${opened.has(prompt) ? " open" : ""}><summary>Prompt</summary><p>${esc(run.prompt)}</p></details>
      <p class="muted" title="${esc(run.repo)}">${esc(repoOf(run))} · ${esc(run.from)} <code>${esc(run.base.slice(0, 7))}</code> · ${esc(since({ state_since: run.created }))} ago</p>
      <div class="sbs-grid">${run.entries.map((e, n) => [n !== run.pick, entry(run, e, n)]).sort((a, b) => a[0] - b[0]).map((x) => x[1]).join("")}</div>
      <div class="restore-actions">${run.pick == null ? `<button type="button" data-pick="-1"${busy ? " disabled" : ""}>Pick none of them</button>` : run.pick < 0 ? `<button type="button" data-pick="null"${busy ? " disabled" : ""}>Undo: none picked</button>` : ""}<button type="button" data-act="refresh">Refresh</button></div>
      <p class="muted">Pages and messages are the agents' own words, and no tests are run here. Model and cost are what each agent's screen says, when it says.</p>`;
    card.querySelectorAll("[data-go]").forEach((a) => link(a, a.dataset.go));
    card.querySelectorAll("[data-pages]").forEach((el) => pages(el, run.entries[el.dataset.pages].pages));
    const same = data ? card.querySelector(`[data-${data[0]}="${CSS.escape(data[1])}"]`) : on && card.querySelector(on.tagName);
    if (on) (same?.querySelector("summary") || same || card.querySelector("h2")).focus({ preventScroll: true });
  }
  // Where each entry stands: any change since the last reading means new files to read. A
  // reparse counts (an idle pane read again after a quick turn keeps its state_since), as do
  // an exit never seen at all and a tap on another client.
  const turns = (run) => JSON.stringify(run.entries.map((e) => { const p = paneOf(e); return [p && [p.activity, p.parsed_at], e.discarded, e.committed, !!e.exit]; }));
  async function read() {
    const run = current();
    if (!run) return;
    const mine = ++reads, got = {};
    loaded = Date.now(); readFor = run.id; seen = turns(run);
    await Promise.all(run.entries.map(async (e, n) => {
      if (e.error) return;
      try { got[`${run.id}/${n}`] = await request(`/api/side-by-side/${run.id}/${n}`, JSON_POST({}), slow); } catch (err) { got[`${run.id}/${n}`] = { error: err.detail || err.message }; }
    }));
    if (mine !== reads) return; // a later reading is out, or in: this one is older
    facts = { ...facts, ...got };
    render();
  }
  async function load() {
    const mine = ++lists;
    let got;
    loading = true;
    try { got = await request("/api/side-by-side"); } catch { /* asked again below */ }
    if (mine !== lists) return; // a later list, or a tap's answer, is newer than this one
    loading = false;
    if (!got) { stamp = null; return; } // so the next state asks again
    ({ runs, most, longest = Infinity, server } = got);
    render();
  }
  // Opened by a link or a reload, the view has its first reading once the runs and panes are in.
  const first = () => { if (panes && !loading && card.isConnected && current() && readFor !== current().id) read(); };
  async function act(path, body, id = at) {
    busy = path; render();
    try {
      const run = await request(`/api/side-by-side/${id}/${path}`, JSON_POST(body), slow);
      lists++; loading = false; stamp = null; // a list asked for before this tap knows nothing of it: the next state lists again
      runs = runs.map((r) => (r.id === run.id ? run : r));
      asking = null;
    } catch (err) { notice(err.detail || err.message, path === "commit" ? 20000 : 6000); } // a hook's reason takes reading
    busy = false; render(); read();
  }
  async function discardOthers() { // one at a time, each as its own Discard would
    const run = current(); // the one confirmed, wherever the view goes meanwhile
    for (const n of others(run)) await act("discard", { entry: n, delete: null }, run.id);
  }
  card.addEventListener("toggle", (e) => { const k = e.target.dataset?.file; if (k) { if (e.target.open) opened.add(k); else opened.delete(k); } }, true);
  card.addEventListener("click", (e) => {
    const b = e.target.closest("button")?.dataset;
    if (!b) return;
    if (b.run || b.act === "runs") { at = b.run || ""; asking = null; render(); card.querySelector("h2").focus({ preventScroll: true }); if (b.run) read(); }
    if (b.pick) act("pick", { entry: JSON.parse(b.pick) });
    if (b.ask) { asking = +b.ask; render(); card.querySelector(".sbs-ask button")?.focus(); }
    if (b.copy) copy(e.target.closest("button"), b.copy);
    if (b.continue) carryOn(+b.continue);
    if (b.act === "ask-others") { asking = "others"; render(); card.querySelector(".sbs-ask button")?.focus(); }
    if (b.act === "discard-others") discardOthers();
    if (b.act === "cancel") { asking = null; render(); }
    if (b.discard) act("discard", { entry: +b.discard, delete: b.delete || null });
    if (b.commit) act("commit", { entry: +b.commit });
    if (b.request) { const e = current().entries[b.request]; if (askable(e)) ask(paneOf(e), e.ask).then((sent) => sent && notice("Asked for a report.", 4000)); else render(); }
    if (b.act === "refresh") load().then(read);
  });
  const show = () => { at = null; const ready = load(); open(); ready.then(read); };
  row.onclick = show;

  // --- New session's compare mode: the agents below are then added to a list, not started. ---
  const top = document.createElement("div"), foot = document.createElement("div");
  let picks = [], src = null, asked = 0, opens = 0, // the sheet, as opened this time
     starting = false, repos = [];
  let catalogs = Object.create(null); // launcher label, any word -> its models for this folder, once asked
  top.id = "compare-top"; foot.id = "compare-foot";
  top.innerHTML = `<label for="compare-dir">Repository</label><input id="compare-dir" list="launch-dirs" autocomplete="off" autocapitalize="off" spellcheck="false"><p id="compare-src" class="muted" role="status"></p><div id="compare-repos" role="group" aria-label="Repositories"></div>
    <label for="compare-prompt">Prompt for all of them</label><textarea id="compare-prompt" rows="4" placeholder="A self-contained task"></textarea><div id="compare-picks"></div><p class="sbs-hint">Tap an agent to add it. Add one twice to compare two of its models.</p>`;
  foot.innerHTML = `<div id="compare-warn"></div><button type="button" id="compare-go" class="primary"></button><p id="compare-why" role="status" data-why-line></p><button type="button" id="compare-past" hidden></button>`;
  choices.before(top); choices.after(foot);
  const q = (sel) => dialog.querySelector(sel);
  const comparing = () => dialog.classList.contains("comparing");
  const over = () => new TextEncoder().encode(q("#compare-prompt").value.trim()).length - longest;
  const why = () => (over() > 0 ? `The prompt is too long, by about ${over()} characters.` : picks.length < 2 ? "Add at least two agents." : !q("#compare-prompt").value.trim() ? "Write the prompt to send." : !src?.base ? src?.error || (q("#compare-dir").value.trim() ? "Checking the repository..." : "Choose a git repository.") : "");
  function paint() {
    q("#compare-picks").innerHTML = picks.map((p, i) => { const models = catalogs[p.label];
      return `<div class="sbs-pick">${logo(p.icon, 20)}<b>${esc(p.label)}</b>${models?.length ? `<select data-model="${i}" aria-label="Model for ${esc(p.label)}"><option value="">Default model</option>${models.map((m) => `<option${m === p.model ? " selected" : ""}>${esc(m)}</option>`).join("")}</select>${p.model?.length > 30 ? `<small class="sbs-full">${esc(p.model)}</small>` : ""}` : `<small>${models ? "Default model" : "Reading its models..."}</small>`}<button type="button" class="icon-button" data-drop="${i}" aria-label="Remove ${esc(p.label)}">${licon("x", 16)}</button></div>`; }).join("");
    q("#compare-warn").innerHTML = picks.length > 1 ? warning(picks.length, src).map((w) => `<p>${licon("alert", 16)}<span>${esc(w)}</span></p>`).join("") : "";
    q("#compare-src").textContent = src?.error ? `${src.error}${repos.length ? " Choose one of these, or type its path:" : ""}` : src?.base ? `Starts from ${src.from} at ${src.base.slice(0, 8)}.${src.inside ? ` The agents start at the top of the repository, ${home(src.repo)}, not in ${src.inside}.` : ""}` : "";
    q("#compare-repos").innerHTML = src?.error ? repos.map((r) => `<button type="button" data-repo="${esc(r)}">${esc(home(r))}</button>`).join("") : "";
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
    request("/api/launchers/models", JSON_POST({ launcher: label, cwd: q("#compare-dir").value.trim() || "~" }), slow)
      .then((d) => { mine[label] = d.models; }, () => { mine[label] = []; }).then(paint);
  }
  async function look(same = false) {
    const mine = ++asked, cwd = q("#compare-dir").value.trim();
    src = null;
    if (same !== true) { catalogs = Object.create(null); picks.forEach((p) => { p.model = null; catalog(p.label); }); }
    paint(); // Start waits for this folder's answer, never runs on the last one's
    if (cwd) {
      const got = await request("/api/side-by-side/source", JSON_POST({ cwd })).catch((e) => ({ error: e.detail || "That folder could not be read." }));
      if (mine !== asked) return;
      src = got;
    }
    paint();
  }
  function compare(on, dir) {
    opens++;
    dialog.classList.toggle("comparing", on);
    toggle.innerHTML = on ? `${licon("back", 16)}Start one agent instead` : `${licon("columns", 16)}Compare several agents`;
    q("#launch-title").textContent = on ? "Compare agents" : "New session";
    picks = []; say("");
    if (!on) return;
    load().then(() => { past(); paint(); });
    q("#compare-dir").value = dir || "";
    look(); // never the last open's repository and models
    // Home is the sheet's "nowhere in particular": the repository worked in last is a better guess.
    request("/api/side-by-side/repos").then((d) => { repos = d.repos; }, () => {}).then(() => {
      if (["", "~"].includes(q("#compare-dir").value) && repos.length) { q("#compare-dir").value = repos[0]; look(); }
    });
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
  q("#compare-repos").onclick = (e) => { const r = e.target.closest("button")?.dataset.repo; if (r) { q("#compare-dir").value = r; look(); } };
  q("#compare-prompt").oninput = () => { say(""); paint(); };
  q("#compare-picks").addEventListener("change", (e) => { const i = e.target.dataset.model; if (i) { picks[i].model = e.target.value || null; paint(); q(`[data-model="${i}"]`).focus(); } });
  q("#compare-picks").addEventListener("click", (e) => { const i = e.target.closest("button")?.dataset.drop; if (i) { picks.splice(i, 1); say(""); paint(); } });
  q("#compare-go").onclick = async () => {
    const draft = () => JSON.stringify([opens, q("#compare-dir").value, q("#compare-prompt").value, picks]), sent = draft(), mine = () => dialog.open && draft() === sent;
    starting = true; say(""); paint();
    try {
      const run = await request("/api/side-by-side", JSON_POST({ cwd: q("#compare-dir").value.trim(), prompt: q("#compare-prompt").value.trim(), entries: picks.map((p) => ({ launcher: p.label, model: p.model })), seen: [src.base, src.uncommitted] }), slow);
      lists++; loading = false;
      runs = [run, ...runs];
      if (mine()) { q("#compare-prompt").value = ""; dialog.close(); show(); at = run.id; render(); } // known before the view draws, or it opens an older one
      else { render(); past(); notice("The comparison started. It is under Side by side.", 6000); } // the sheet holds a newer draft, or was left
    } catch (err) { (dialog.open ? say : notice)(err.detail || "Starting could not be confirmed. Check the list before trying again."); load().then(past); look(true); } // the repository may be what changed
    starting = false; paint();
  };

  // Each /api/state answer. Open on screen, changes are read again while an agent works, at
  // most every REFRESH_MS, and at once when its turn ends.
  const update = (data) => {
    panes = data.panes || [];
    const news = stamp !== data.side_by_side; // a run, a pick or a discard, here or on another client
    stamp = data.side_by_side;
    if (news) load().then(catchUp); else catchUp();
  };
  function catchUp() {
    render(); first();
    const run = current();
    if (!run || loading || !card.isConnected || !card.offsetParent) return;
    const working = run.entries.some((e) => isRunning(paneOf(e) || {}));
    if (working ? Date.now() - loaded > REFRESH_MS : turns(run) !== seen) load().then(read);
  }
  return { card, update, show, compare, comparing, add };
}
