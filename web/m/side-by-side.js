// Side-by-side runs (docs/design/side-by-side.md): New session's "Compare several agents",
// which sends one prompt to 2 to 4 agents, each in a git worktree of its own, and the view
// that sets their results beside each other to pick from. What git measured is the daemon's
// (openbus/side_by_side.py); an agent's state is its pane's, in the list's own words.
// Under the results, "Compare these": a model's quick read of them, or an agent sent to review them.
// `row` is its navigation place, counting the runs still waiting on a pick.
import { esc, home, isRunning, needsYou, paneHeadline, panePending, since, FILTERS } from "/m/pane-model.js";
import { block } from "/m/composer.js";
import { renderChatMarkdown } from "/chat-markdown.js";

const JSON_POST = (body) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const REFRESH_MS = 15000, OPENING_S = 30; // how long a pane just opened may take to reach /api/state
// A model as its agent's screen names it, unless it says the same of two that this agent was given:
// then as they were chosen.
const ran = (e) => e.ran || e.model?.split("/").pop();
const modelOf = (run, e) => { const all = run.entries.filter((x) => x.label === e.label); return all.some((x) => all.some((y) => ran(x) === ran(y) && x.model !== y.model)) ? e.model || "Default model" : ran(e); };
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

export function setupSideBySide({ row, dialog, choices, toggle, request, slow, licon, logos, accounts, states, notice, open, link, pages, copy, go, launch }) {
  let runs = [], most = 4, longest = Infinity, stamp = null, server = null, seen = "", panes = null, reads = 0, lists = 0, loading = false, listState = null, at = null, facts = {}, loaded = 0, readFor = null, drawn = "", busy = false, listTop = 0,
     quick = {}, asking = null; // what a quick read takes here; the run one was asked of from this page
  const opened = new Set(), failed = {}, card = document.createElement("div");
  card.className = "restore-card sbs-card";
  const logo = (icon, size) => `<img src="${esc(logos[icon] || "/tmux-logomark.svg")}" alt="" width="${size}" height="${size}">`;

  // --- The view ---
  // The account, where one was chosen for the entry and is still listed here.
  const ranOn = (e) => e.account && accounts().profile(e.account)?.name;
  const named = (run, e) => [e.label, modelOf(run, e), ranOn(e)].filter(Boolean).join(" · ");
  const paneOf = (e) => e.pane && e.server === server && panes?.find((p) => p.pane_id === e.pane && String(p.birth) === String(e.birth));
  // An agent at its prompt with no page, never one at a dialog that Enter would answer.
  const askable = (e) => { const p = paneOf(e); return !!(e.ask && p && !e.exit && p.activity === "idle" && !isRunning(p) && !needsYou(p) && !panePending(p)); };
  // "" once it is done, whether or not its window is still there.
  function state(e, f) {
    if (e.error) return "Did not start";
    const p = paneOf(e), young = Math.abs(Date.now() / 1000 - e.started) < OPENING_S;
    // An agent sits idle while it loads, which the list calls Just finished.
    if (e.exit) return e.exit.code ? "Exited" : ""; // before its pane: tmux can be told to keep an exited one
    if (p && (panePending(p) || (young && !needsYou(p) && p.activity === "idle" && !(f && changed(f))))) return "Starting";
    const is = p && Object.keys(FILTERS).find((f) => FILTERS[f](p));
    if (p) return ["attention", "working", "blocked"].includes(is) ? states[is] : "";
    return !panes ? "Loading" : e.server === server && young ? "Starting" : "";
  }
  // What an agent produced leads: its scratch pages, else its closing message, else the headline
  // its pane shows, or last showed.
  function produced(e, key, n, says) {
    const p = paneOf(e), working = p && isRunning(p), now = p ? paneHeadline(p) : e.said;
    const listed = e.pages?.length ? `<div class="link-group sbs-pages" data-pages="${n}"></div>` : "";
    return listed + (e.pages?.some((x) => !x.pending) ? ""
      : e.reply && !working ? `<details class="sbs-reply" data-file="${key}"${opened.has(key) ? " open" : ""}><summary><div class="chat-markdown">${renderChatMarkdown(e.reply)}</div></summary></details>`
      : now ? `<p class="sbs-now">${esc(now)}</p>`
      : listed || working || e.exit || says === "Starting" || says === "Loading" ? "" : `<p class="sbs-now muted">It left no page and no closing message.</p>`);
  }
  // An agent that went at once leaves nothing else to say why.
  const exited = (e) => (e.exit ? `<div class="sbs-exit"><p>Exited with code ${e.exit.code}.${e.exit.output ? " The last it showed:" : ""}</p>${e.exit.output ? `<pre>${esc(e.exit.output)}</pre>` : ""}</div>` : "");
  const openPane = (p) => (p ? `<a data-go="${esc(p.pane_id)}">${licon("terminal", 16)}Open pane</a>` : "");
  const standing = (p, says) => (p && needsYou(p) ? `<span class="sbs-need">${licon("alert", 12)}${esc(says)}</span>` : esc(says));
  function entry(run, e, n) {
    const f = facts[`${run.id}/${n}`], p = paneOf(e), picked = run.pick === n, dis = held() ? " disabled" : "";
    const says = state(e, f), working = p && isRunning(p);
    const about = [standing(p, says), ...[...(working ? [] : [...spent(e), e.cost]),
      f && (f.error || (f.submodules ? "Submodules not checked" : f.overlooked ? "Some files not checked" : !changed(f) && !e.pages?.length && "No files changed"))].filter(Boolean).map(esc)].filter(Boolean).join(" · ");
    // An idle agent with no page can be asked for a report.
    const asks = askable(e) ? `<button type="button" class="sbs-ask-report" data-request="${n}"${dis}>${licon("fileText", 16)}Ask for a report</button>` : "";
    const acts = picked ? next(run, e, f, p, n)
      : `<div class="stale-acts">${openPane(p)}${!e.error ? `<button type="button" class="${run.pick == null ? "primary" : ""}" data-pick="${n}"${dis}>${licon("check", 16)}Pick</button>` : ""}</div>`;
    const head = `${logo(e.icon, 20)}<div><h3>${esc(named(run, e))}</h3><small>${about}</small></div>${picked ? `<span class="stale-chip done">${licon("circleCheck", 12)}Picked</span>` : ""}`;
    const made = `${e.error ? `<p>${esc(e.error)}</p>` : `${produced(e, `${run.id}/${n}/reply`, n, says)}${asks}`}${exited(e)}`, body = picked ? acts + where(e, f, p, n) + made : made + acts, fold = `${run.id}/${n}/other`;
    // Once one is picked the others are a row each, so what comes next is on the screen.
    return run.pick >= 0 && run.pick != null && !picked
      ? `<details class="sbs-entry sbs-other" data-file="${fold}" aria-label="${esc(named(run, e))}"${opened.has(fold) ? " open" : ""}><summary class="stale-head">${head}${licon("chevronDown", 16)}</summary>${body}</details>`
      : `<section class="sbs-entry${picked ? " picked" : ""}" aria-label="${esc(named(run, e))}"><div class="stale-head">${head}</div>${body}</section>`;
  }
  // What a pick leads to: going on with that agent, which lost its place when its window closed.
  function next(run, e, f, p, n) {
    const dis = held() ? " disabled" : "", gone = f?.on === null, open = p && !e.exit, fresh = !open && !e.resumes;
    const verb = fresh ? `Start ${e.label} on this work` : `Continue with ${e.label}`;
    return `<p>${gone ? "Picked. Nothing was merged, and its folder is gone, so its branch is what is left." : `Picked. Nothing was merged: ${fresh ? `start ${esc(e.label)} on it` : "continue"} to change it${f?.pushable && f.commits ? " or open a pull request" : ""}.`}</p>
      <button type="button" class="sbs-branch" data-copy="${esc(e.branch)}" aria-label="Copy the branch name"><code>${esc(e.branch)}</code>${licon("copy", 16)}</button>
      ${gone ? "" : `<button type="button" class="primary sbs-go" data-continue="${n}"${dis}>${licon(fresh ? "plus" : "terminal", 16)}${esc(busy === "continue" ? "Opening..." : verb)}</button>`}
      <div class="stale-acts"><button type="button" data-pick="null"${dis}>${licon("x", 16)}Undo pick</button></div>`;
  }
  // Its prompt told it not to push or open a pull request, so the words that lift that are
  // ready in its composer, to edit and send. Only where there is something to push.
  const draftFor = (run, e, f, how) => (!f?.pushable || !f.commits ? "" : how === "started"
    ? `I picked the work on this branch. Read what changed since ${run.base.slice(0, 7)}, then push the branch and open a draft pull request for it.`
    : "I picked your version. Push its branch and open a draft pull request for it.");
  // A run as a tap's answer has it. A list asked for before that tap knows nothing of it: the next state lists again.
  const took = (run) => { lists++; loading = false; stamp = null; runs = runs.map((r) => (r.id === run.id ? run : r)); };
  async function carryOn(n) {
    const run = current(), e = run.entries[n], f = facts[`${run.id}/${n}`];
    busy = "continue"; render();
    try {
      const got = await request(`/api/side-by-side/${run.id}/continue`, JSON_POST({ entry: n }), slow);
      took(got.run); busy = false;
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
      <button type="button" data-commit="${n}" aria-disabled="${held() || !!(p && isRunning(p))}" data-why="${busy ? "Still working on the last tap." : held() ? "Still reading the comparisons." : "Its agent is still working. Commit once it stops."}">${licon("check", 16)}${busy === "commit" ? "Committing..." : "Commit to its branch"}</button></div>`;
    const unread = [f.submodules && "Submodules in its folder were not checked.", f.overlooked && "Some of its files git was told to overlook, so changes in them do not show."].filter(Boolean).join(" ");
    return unread || !f.commits ? `<p>${f.commits || unread ? "" : "It changed no files. "}${unread}</p>` : "";
  }
  // --- Compare these: one box under the results. ---
  const everyone = (run) => [...run.entries, ...(run.review ? [run.review] : [])]; // as the daemon's: the reviewer last
  const ready = (e) => e.pages?.some((x) => !x.pending) || e.reply;
  const promptNamed = (run) => !run.entries.some((e) => e.name || e.pages?.some((x) => !x.pending && x.title)); // named by its prompt, as _name() falls back to
  // The shortest name that tells the entries apart: the agent, else its model, else both.
  function shortNames(run) {
    const all = [(e) => e.label, (e) => modelOf(run, e) || e.label, (e) => named(run, e)].map((f) => run.entries.map(f));
    return all.find((x) => new Set(x).size === x.length) || all[2].map((x, n) => `${x} ${n + 1}`);
  }
  const NUMBER = ["none", "one", "two", "three", "four"], KINDS = [["differ", "They split on"], ["agree", "They agree on"], ["some", "Only some noticed"], ["gap", "They all missed"]];
  // One reading drawn twice, for CSS to show one: a short summary, and where there is room for
  // every answer under its agent, a table of questions.
  function reading(run, who) {
    const { findings, opinion, unread, cut } = run.read, of = (kind) => findings.filter((f) => f.kind === kind), read = run.entries.map((_, n) => n).filter((n) => !unread.includes(n));
    const points = (kind, title, item = (f) => esc(f.point)) => (of(kind).length ? `<section><h4>${title}</h4><ul>${of(kind).map((f) => `<li>${item(f)}</li>`).join("")}</ul></section>` : "");
    const said = (f) => [...new Set(read.map((n) => f.answers[n]?.answer).filter(Boolean))].map((a) => `<span class="cmp-said">${read.filter((n) => f.answers[n]?.answer === a).map(who).join("")}<b>${esc(a)}</b></span>`).join("");
    const short = `<div class="cmp-short"><div>${points("agree", "They agree")}${points("differ", "They differ", (f) => `<b>${esc(f.question)}</b>${said(f)}`)}</div>
      <div>${points("some", "Only some noticed", (f) => `${esc(f.point)}<span class="cmp-said">${read.filter((n) => f.answers[n]).map(who).join("")}</span>`)}${points("gap", "They all missed")}</div></div>`;
    const cell = (f) => (_, n) => { const a = f.answers[n]; return `<div role="cell">${a ? `<b>${esc(a.answer)}</b><small>“${esc(a.quote)}”</small>` : `<span class="muted">${unread.includes(n) ? "Nothing to read" : cut.includes(n) ? "Not in the part read" : "Doesn't say"}</span>`}</div>`; };
    const row = (cells, as) => `<div class="cmp-cells" ${as} style="--of:${run.entries.length}">${cells.join("")}</div>`;
    const table = `<div class="cmp-table" role="table" aria-label="Answers by agent">${row([`<span role="columnheader" aria-label="Question"></span>`, ...run.entries.map((_, n) => `<div role="columnheader">${who(n)}</div>`)], 'role="row"')}${KINDS.map(([kind, title]) => (of(kind).length ? `<section role="rowgroup" aria-label="${title}"><h4>${title}</h4>${of(kind).map((f) => `<div class="cmp-q" role="row"><b role="rowheader">${esc(f.question)}</b>${row(run.entries.map(cell(f)), 'role="none"')}</div>`).join("")}</section>` : "")).join("")}</div>`;
    const list = (ns) => ns.map(who).join(" ");
    return `${short}${table}${unread.length ? `<p class="muted">${list(unread)} left nothing to read, so this is about the others.</p>` : ""}${cut.length ? `<p class="muted">Only the start of what ${list(cut)} wrote was read.</p>` : ""}
      ${opinion ? `<div class="cmp-pick">${licon("message", 16)}<span><small>Its opinion</small>It would pick ${who(opinion.entry)}. ${esc(opinion.why)}</span></div>` : ""}`;
  }
  // The agent sent to review them, and what it wrote.
  function reviewer(run) {
    const e = run.review, p = paneOf(e), says = state(e), working = p && isRunning(p);
    const about = e.error ? "" : [standing(p, says || (ready(e) ? "Done" : "")), (working || says === "Starting") && e.transcripts ? "reading transcripts too" : "", !working && e.took ? esc(span(e.took)) : ""].filter(Boolean).join(" · ");
    return `<div class="cmp-agent"><div class="stale-head">${logo(e.icon, 20)}<div><b>${esc(named(run, e))}</b><small>${about}</small></div>${openPane(p)}</div>
      ${e.error ? `<p>${esc(e.error)}</p>` : working && !ready(e) ? `<div class="cmp-busy" role="status"><span class="acct-spin"></span>${esc(paneHeadline(p) || "Working")}</div>` : produced(e, `${run.id}/review/reply`, run.entries.length, says)}${exited(e)}</div>`;
  }
  function comparison(run) {
    const names = shortNames(run), who = (n) => `<span class="cmp-who">${logo(run.entries[n].icon, 16)}<span>${esc(names[n])}</span></span>`;
    const e = run.review, out = asking === run.id || run.reading, read = run.read, enough = run.entries.filter(ready).length > 1, all = NUMBER[run.entries.length] || "results";
    const few = enough ? "" : "At least two of them need a page or a closing message first.", why = few || quick.unset || "";
    // Another can be sent once the last one went without leaving anything.
    const again = !e || e.error || (!paneOf(e) && state(e) !== "Starting" && panes && !ready(e));
    const button = (what, label, icon, no, main) => `<button type="button"${main ? ' class="primary"' : ""} data-act="${what}" aria-disabled="${!!no}" data-why="${esc(no)}">${licon(icon, 16)}${label}</button>`;
    const acts = [out || (read && !read.old) ? "" : button("read", "Quick read", "eye", why, true), out || !again ? "" : button("review", "Send to an agent", "bot", few)].join("");
    return `<section class="cmp" aria-label="Compare these"><div class="cmp-head">${licon("columns", 18)}<h3>Compare these</h3></div>
      ${out ? `<div class="cmp-busy" role="status"><span class="acct-spin"></span>Reading the ${all} results...</div>` : read ? reading(run, who) : `<p>See where the ${all} agree, where they differ, and what each one missed.</p>`}
      ${read?.old && !out ? `<p class="muted">The results have changed since this was read.</p>` : ""}${failed[run.id] && !out ? `<p class="cmp-failed" role="alert">${esc(failed[run.id])}</p>` : ""}${e ? reviewer(run) : ""}
      ${acts ? `<div class="stale-acts">${acts}</div>` : ""}${acts.includes('"read"') ? `<p class="muted">${quick.unset ? esc(quick.unset) : `${quick.cents ? `A quick read costs about ${quick.cents === 1 ? "a cent" : `${quick.cents} cents`}. ` : ""}It isn't told which agent is which.`}</p>` : ""}</section>`;
  }
  async function quickRead(id) {
    asking = id; delete failed[id]; render();
    try {
      took(await request(`/api/side-by-side/${id}/read`, JSON_POST({}), slow));
    } catch (err) { failed[id] = err.detail || "The answer did not reach this page. If it was made, it will show here."; load(); }
    asking = null; render();
    if (at === id && !failed[id]) card.querySelector(".cmp")?.scrollIntoView({ block: "start" });
  }
  const waiting = () => runs.filter((r) => r.pick == null);
  // Picks and commits wait for a tap's answer, for the sessions (whose agents may still work), and for the list that decides which run opens.
  const held = () => !!busy || !panes || at == null && (loading || !listState);
  // The run on screen: the one tapped, else the only one waiting (or the only one at all).
  // Several, and the view lists them; `at` "" is that list, asked for.
  function current() {
    const open = waiting();
    return runs.find((r) => r.id === at) || (at == null && (open.length === 1 ? open[0] : runs.length === 1 ? runs[0] : null)) || null;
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
  const plain = (md) => { const d = document.createElement("div"); d.innerHTML = renderChatMarkdown(md); return d.textContent.trim(); };
  const tile = (r) => (e, n) => {
    const p = paneOf(e), now = state(e), busy = p && isRunning(p), made = e.pages?.find((x) => !x.pending), thumb = made?.thumb;
    const words = (made ? made.description || made.title : busy ? paneHeadline(p) : e.reply ? plain(e.reply) : p ? paneHeadline(p) : e.said) || (e.exit ? `Exited with code ${e.exit.code}` : "No page or message");
    const says = p && needsYou(p) ? `<span class="sbs-need">${esc(now)}</span>` : now && now !== "Loading" ? esc(now) : spent(e).map((x, i) => `<span>${i ? " · " : ""}${esc(x)}</span>`).join("");
    return `<span class="sbs-tile${thumb ? "" : " wordy"}${r.pick === n ? " picked" : ""}"><span class="sbs-shot">${thumb ? `<img src="/scratch/${esc(thumb)}" alt="">` : `<span>${esc(words)}</span>`}${logo(e.icon, 16)}</span><b>${esc([modelOf(r, e) || e.label, ranOn(e)].filter(Boolean).join(" · "))}</b><small>${says}</small><span class="sbs-made">${esc(words)}</span></span>`;
  };
  const repoOf = (r) => r.repo.split("/").pop();
  const listed = (r) => `<button type="button" class="sbs-run" data-run="${esc(r.id)}"><span class="sbs-what"><b>${esc(r.name)}</b><small>${[stands(r), runs.some((x) => repoOf(x) !== repoOf(r)) && esc(repoOf(r)), `${esc(since({ state_since: r.created }))} ago`].filter(Boolean).join(" · ")}</small></span>${licon("chevron", 16)}<span class="sbs-tiles">${r.entries.map(tile(r)).join("")}</span></button>`;
  // New session's sheet, comparing: on the list and on a run, as one run opens straight in. One
  // button, moved into each repaint's head, so the sheet's close still has it to focus.
  const start = document.createRange().createContextualFragment('<button type="button" class="primary start-session" data-act="new" data-list>New comparison</button>').firstChild;
  const newButton = document.createRange().createContextualFragment(`<button type="button" id="sbs-new" class="icon-button fab" data-act="new" data-list aria-label="New comparison" title="New comparison">${licon("plus")}</button>`).firstChild;
  function render() {
    const open = waiting(), todo = `${open.length} to compare`;
    for (const el of [row, ...document.querySelectorAll(`[data-via="${row.id}"]`)]) el.querySelector(".count").textContent = open.length || ""; // the nav and ☰ rows have theirs from boot (app.js)
    row.title = row.ariaLabel = open.length ? `Side by side: ${todo}` : "Side by side";
    const run = current();
    if (run && !loading && listState) at = run.id; // the run a current list opens stays open as runs come and go
    const key = JSON.stringify([runs, at, facts, busy, asking, failed, quick, !panes || loading, listState, runs.map((r) => everyone(r).map((e, n) => [ranOn(e), state(e, facts[`${r.id}/${n}`]), isRunning(paneOf(e) || {}), paneHeadline(paneOf(e))]))]);
    if (key === drawn) return;
    drawn = key;
    // A repaint keeps the keyboard's place, or the heading when its control is gone.
    const on = card.contains(document.activeElement) ? document.activeElement : null, data = on && Object.entries(on.closest("[data-file]")?.dataset || on.dataset)[0], kept = card.dataset.run === String(run?.id); // a control's place, in the same run only
    card.dataset.run = run?.id;
    if (!run) {
      const done = runs.filter((r) => r.pick != null);
      card.innerHTML = `<div class="landing-head"><h2 tabindex="-1">Side by side</h2></div>${!runs.length ? { null: '<p class="muted">Reading the comparisons...</p>', false: "", true: "<h3>Nothing here yet</h3><p>Side by side sends one prompt to two to four agents, each in its own copy of the repository, and sets what they made beside each other for you to pick one.</p>" }[listState]
        : `${open.length ? `<h3>${todo}</h3>${open.map(listed).join("")}` : ""}${done.length ? `<h3>Picked</h3>${done.map(listed).join("")}` : ""}`}`;
    } else {
      const prompt = `${run.id}/prompt`;
      card.innerHTML = `<div class="landing-head">${runs.length > 1 ? `<button type="button" class="icon-button" data-act="runs" aria-label="All comparisons">${licon("back", 18)}</button>` : ""}<h2 tabindex="-1"${promptNamed(run) ? ' class="sbs-asked"' : ""}>${esc(run.name)}</h2></div>
      <details class="sbs-prompt" data-file="${esc(prompt)}"${opened.has(prompt) ? " open" : ""}><summary>Prompt</summary><p>${esc(run.prompt)}</p></details>
      <p class="muted" title="${esc(run.repo)}">${esc(repoOf(run))} · ${esc(run.from)} <code>${esc(run.base.slice(0, 7))}</code> · ${esc(since({ state_since: run.created }))} ago</p>
      <div class="sbs-grid">${run.entries.map((e, n) => [n !== run.pick, entry(run, e, n)]).sort((a, b) => a[0] - b[0]).map((x) => x[1]).join("")}</div>${comparison(run)}
      <div class="restore-actions">${run.pick == null ? `<button type="button" data-pick="-1"${held() ? " disabled" : ""}>Pick none of them</button>` : run.pick < 0 ? `<button type="button" data-pick="null"${held() ? " disabled" : ""}>Undo: none picked</button>` : ""}<button type="button" data-act="refresh">Refresh</button></div>
      <p class="muted">Pages and messages are the agents' own words. No tests are run here.</p>`;
      card.querySelectorAll("[data-go]").forEach((a) => link(a, a.dataset.go));
      card.querySelectorAll("[data-pages]").forEach((el) => pages(el, everyone(run)[el.dataset.pages].pages));
    }
    if (listState === false) card.querySelector(".landing-head").insertAdjacentHTML("afterend", '<p class="muted">The comparisons could not be read. <button type="button" data-retry data-list>Try again</button></p>'); // what shows may be out of date
    card.querySelector(".landing-head").append(newButton); newButton.hidden = !runs.length; // empty, the body's own button says it
    if (!runs.length && listState !== null) card.append(start); // one button across repaints, so closing its sheet returns focus to it
    const same = on?.isConnected ? on : !kept ? null : data ? card.querySelector(`[data-${data[0]}="${CSS.escape(data[1])}"]`) : on && card.querySelector(on.tagName);
    if (on) (same?.querySelector("summary") || same || card.querySelector("h2")).focus({ preventScroll: true });
  }
  // Where each entry stands: any change since the last reading means new files to read. A
  // reparse counts (an idle pane read again after a quick turn keeps its state_since), as do
  // an exit never seen at all and a tap on another client.
  const turns = (run) => JSON.stringify(run.entries.map((e) => { const p = paneOf(e); return [p && [p.activity, p.parsed_at], e.committed, !!e.exit]; }));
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
    loading = false; listState = !!got; // read, or failed: the empty view says which
    if (!got) { stamp = null; render(); return; } // so the next state asks again
    ({ runs, most, longest = Infinity, server, quick = {} } = got);
    for (const r of runs) if (r.read && !r.read.old) delete failed[r.id]; // made after all
    render();
  }
  // Opened by a link or a reload, the view has its first reading once the runs and panes are in.
  const first = () => { if (panes && !loading && card.isConnected && current() && readFor !== current().id) read(); };
  async function act(path, body, id = at) {
    busy = path; render();
    try {
      took(await request(`/api/side-by-side/${id}/${path}`, JSON_POST(body), slow));
    } catch (err) { notice(err.detail || err.message, path === "commit" ? 20000 : 6000); } // a hook's reason takes reading
    busy = false; render(); read();
  }
  dialog.addEventListener("close", () => { if (dialog._opener === start && !start.isConnected && card.isConnected && !dialog.open && document.activeElement === document.body) newButton.focus({ preventScroll: true }); }); // a first run came meanwhile: the + is the way in now
  card.addEventListener("toggle", (e) => { const k = e.target.dataset?.file; if (k) { if (e.target.open) opened.add(k); else opened.delete(k); } }, true);
  card.addEventListener("click", (e) => {
    const b = e.target.closest("button")?.dataset;
    if (!b) return;
    if (!("list" in b)) at ??= current()?.id ?? null; // a tap in the run a list opened keeps it open; New comparison and Try again leave it to the list
    if (b.run || b.act === "runs") {
      const box = card.closest("#landing"), top = b.run ? 0 : listTop; // a run from its name, the list from where it was left
      if (b.run) listTop = box.scrollTop;
      at = b.run || ""; render(); card.querySelector("h2").focus({ preventScroll: true }); box.scrollTop = top;
      if (b.run) read();
    }
    if (b.pick) act("pick", { entry: JSON.parse(b.pick) });
    if (b.copy) copy(e.target.closest("button"), b.copy);
    if (b.continue) carryOn(+b.continue);
    if (b.commit) act("commit", { entry: +b.commit });
    if (b.request) { const e = current().entries[b.request]; if (askable(e)) go(paneOf(e).pane_id, e.ask); else render(); } // a draft: sending is the user's
    if (b.act === "new") { launch(e.target.closest("button")); compare(true); }
    if (b.act === "refresh" || "retry" in b) load().then(read);
    if (b.act === "read" && !b.why) quickRead(at);
    if (b.act === "review" && !b.why) choose(current());
  });
  const show = () => { at = null; const ready = load(); render(); open(); ready.then(read); }; // asking first: a list arriving decides which run opens

  // --- New session's compare mode: the agents below are then added to a list, not started. ---
  const top = document.createElement("div"), foot = document.createElement("div");
  let picks = [], reviewing = null, // the run whose reviewer is being chosen, in the same sheet
     src = null, asked = 0, opens = 0, // the sheet, as opened this time
     starting = false, repos = [], picksHtml = [];
  let catalogs = Object.create(null); // launcher label, any word, and account -> its models for this folder, once asked
  top.id = "compare-top"; foot.id = "compare-foot";
  top.innerHTML = `<p id="compare-lead">It reviews all the results and writes a page. It can open their pages and folders and check what they claim.</p><label for="compare-dir">Repository</label><input id="compare-dir" list="launch-dirs" autocomplete="off" autocapitalize="off" spellcheck="false"><p id="compare-src" class="muted" role="status"></p><div id="compare-repos" role="group" aria-label="Repositories"></div>
    <label for="compare-prompt">Prompt for all of them</label><textarea id="compare-prompt" rows="4" placeholder="A self-contained task"></textarea><div id="compare-picks"></div><p class="sbs-hint">Tap an agent to add it. Add one twice to compare two of its models.</p>`;
  foot.innerHTML = `<label class="acct-check" id="compare-transcripts"><input type="checkbox"><span>Include transcripts<small>Shows how each agent got there. Slower, and uses more.</small></span></label><div id="compare-warn"></div><button type="button" id="compare-go" class="primary"></button><p id="compare-why" role="status" data-why-line></p><button type="button" id="compare-past" hidden></button>`;
  choices.before(top); choices.after(foot);
  const q = (sel) => dialog.querySelector(sel);
  const comparing = () => dialog.classList.contains("comparing");
  const over = () => new TextEncoder().encode(q("#compare-prompt").value.trim()).length - longest;
  const keyOf = (p) => JSON.stringify([p.label, p.account]);
  // The account a pick runs on: where its provider has several, which one, first whichever its
  // window's tmux session gives it. One signed out since it was chosen stays, for Start to refuse.
  function onAccount(p, i) {
    const all = accounts().offered(p.provider), usual = all.find((a) => a.dir === src?.accounts?.[p.provider]);
    if (!p.account && all.length < 2 && (!all.length || usual || !src?.accounts?.[p.provider])) return ""; // no choice to make
    const list = all.filter((a) => a !== usual || a.dir === p.account);
    if (p.account && !list.some((a) => a.dir === p.account)) list.push({ dir: p.account, name: "Signed out" });
    return `<select data-account="${i}" aria-label="Account for ${esc(p.label)}"><option value="">Default account${usual ? ` (${esc(usual.name)})` : ""}</option>${list.map((a) => `<option value="${esc(a.dir)}">${esc(a.name)}</option>`).join("")}</select>`;
  }
  const models = () => (picks.some((p) => p.model && catalogs[keyOf(p)] == null) ? "Reading the models..." : "");
  const found = () => (!src?.base ? src?.error || (q("#compare-dir").value.trim() ? "Checking the repository..." : "Choose a git repository.") : "");
  const why = () => reviewing ? (!picks.length ? "Choose an agent." : models() || found()) : (over() > 0 ? `The prompt is too long, by about ${over()} characters.` : picks.length < 2 ? "Add at least two agents." : !q("#compare-prompt").value.trim() ? "Write the prompt to send." : models() || found());
  // A pick's row is drawn again only when it changes, and its choices (and a long model's
  // full name) set after: a picker
  // drawn anew under the finger closes, and iOS opens one again when it is given focus.
  // A row drawn anew under the keyboard hands focus to its Remove, or to Send when choosing a reviewer (no Remove there).
  const keep = (i) => (reviewing ? q("#compare-go") : q(`[data-drop="${i}"]`))?.focus();
  function paint() {
    const box = q("#compare-picks"), rows = picks.map((p, i) => { const read = catalogs[keyOf(p)], models = read?.length || !p.model ? read : [p.model]; // not read: the one chosen stays, for Start to check
      return `<div class="sbs-pick">${logo(p.icon, 20)}<b>${esc(p.label)}</b>${models?.length ? `<select data-model="${i}" aria-label="Model for ${esc(p.label)}"><option value="">Default model</option>${models.map((m) => `<option>${esc(m)}</option>`).join("")}</select><small class="sbs-full"></small>` : `<small>${read == null ? "Reading its models..." : "Default model"}</small>`}${onAccount(p, i)}<button type="button" class="icon-button" data-drop="${i}" aria-label="Remove ${esc(p.label)}">${licon("x", 16)}</button></div>`; });
    rows.forEach((html, i) => { if (html === picksHtml[i]) return; const t = document.createElement("template"), old = box.children[i], had = old?.contains(document.activeElement); t.innerHTML = html; if (old) old.replaceWith(t.content); else box.append(t.content); if (had) keep(i); });
    while (box.children.length > rows.length) box.lastChild.remove();
    picksHtml = rows;
    box.querySelectorAll("select").forEach((s) => { const [what, i] = Object.entries(s.dataset)[0], v = picks[i][what] || ""; s.value = v; if (what === "model") Object.assign(s.nextElementSibling, { textContent: v, hidden: v.length <= 30 }); });
    q("#compare-warn").innerHTML = picks.length > 1 ? warning(picks.length, src).map((w) => `<p>${licon("alert", 16)}<span>${esc(w)}</span></p>`).join("") : "";
    q("#compare-src").textContent = src?.error ? `${src.error}${repos.length ? " Choose one of these, or type its path:" : ""}` : src?.base ? `Starts from ${src.from} at ${src.base.slice(0, 8)}.${src.inside ? ` The agents start at the top of the repository, ${home(src.repo)}, not in ${src.inside}.` : ""}` : "";
    q("#compare-repos").innerHTML = src?.error ? repos.map((r) => `<button type="button" data-repo="${esc(r)}">${esc(home(r))}</button>`).join("") : "";
    if (reviewing) choices.querySelectorAll("button").forEach((b) => { const on = b.dataset.label === picks[0]?.label; b.setAttribute("aria-pressed", String(on)); const i = b.querySelector(":scope > svg"); if (i) i.outerHTML = licon(on ? "check" : "plus", 18); });
    q("#compare-go").textContent = reviewing ? (starting ? "Sending..." : `Send to ${picks[0]?.label || "an agent"}`) : starting ? "Starting..." : picks.length > 1 ? `Start ${picks.length} agents` : "Start";
    block(q("#compare-go"), starting ? "Still starting." : why());
  }
  // The sheet's way to them, beside the navigation's.
  const past = () => { const b = q("#compare-past"); b.hidden = !runs.length; b.innerHTML = `${licon("history", 16)}Past comparisons (${runs.length})`; };
  q("#compare-past").onclick = () => { dialog.close(); show(); };
  const say = (line) => { q("#compare-why").textContent = line; };
  // Asked for the folder, whose tmux session decides the account, or for the one chosen: each
  // has its own models, and a model chosen on another account goes if this one lacks it.
  function catalog(p) {
    const mine = catalogs, key = keyOf(p);
    const fit = () => { if (mine === catalogs) picks.forEach((x) => { if (keyOf(x) === key && !mine[key].includes(x.model)) x.model = null; }); };
    if (mine[key]) return fit();
    if (mine[key] === null) return;
    mine[key] = null;
    request("/api/launchers/models", JSON_POST({ launcher: p.label, cwd: q("#compare-dir").value.trim() || "~", account: p.account, run: reviewing?.id }), slow)
      .then((d) => { mine[key] = d.models; fit(); }, () => { mine[key] = false; }).then(paint); // false: asked again if it is chosen again
  }
  async function look(same = false) {
    const mine = ++asked, cwd = q("#compare-dir").value.trim(), usual = JSON.stringify(src?.accounts);
    src = null;
    if (same !== true) { catalogs = Object.create(null); picks.forEach((p) => { p.model = null; catalog(p); }); }
    paint(); // Start waits for this folder's answer, never runs on the last one's
    if (cwd) {
      const got = await request("/api/side-by-side/source", JSON_POST({ cwd, run: reviewing?.id })).catch((e) => ({ error: e.detail || "That folder could not be read." }));
      if (mine !== asked) return;
      src = got;
      if (same === true && JSON.stringify(src.accounts) !== usual) { catalogs = Object.create(null); picks.forEach(catalog); } // another default account, other models
    }
    paint();
  }
  function compare(on, dir, run = null) {
    opens++; reviewing = run;
    dialog.classList.toggle("comparing", on); dialog.classList.toggle("reviewing", !!run);
    toggle.innerHTML = on ? `${licon("back", 16)}Start one agent instead` : `${licon("columns", 16)}Compare several agents`;
    q("#launch-title").textContent = run ? "Send to an agent" : on ? "Compare agents" : "New session";
    picks = []; say("");
    if (!on) return;
    load().then(() => { past(); paint(); });
    accounts().refresh().then(paint);
    q("#compare-dir").value = dir || "";
    look(); // never the last open's repository and models
    if (run) return;
    // Home is the sheet's "nowhere in particular": the repository worked in last is a better guess.
    request("/api/side-by-side/repos").then((d) => { repos = d.repos; }, () => {}).then(() => {
      if (["", "~"].includes(q("#compare-dir").value) && repos.length) { q("#compare-dir").value = repos[0]; look(); }
    });
  }
  // The same sheet for the one agent that reviews a run: an agent, its model and its account.
  async function choose(run) {
    const ready = launch();
    compare(true, run.repo, run); q("#compare-transcripts input").checked = false;
    const mine = opens;
    await ready;
    if (mine === opens && dialog.open && !picks.length) choices.querySelector("button:not(:disabled, [data-solo])")?.click();
  }
  async function send() {
    const run = reviewing, [p] = picks, mine = opens;
    starting = true; say(""); paint();
    try {
      took(await request(`/api/side-by-side/${run.id}/review`, JSON_POST({ launcher: p.label, model: p.model, account: p.account || undefined, transcripts: q("#compare-transcripts input").checked, usual: src.accounts }), slow));
      if (mine === opens && dialog.open) dialog.close();
      render(); card.querySelector(".cmp-agent")?.scrollIntoView({ block: "center" });
    } catch (err) { (mine === opens && dialog.open ? say : notice)(err.detail || "Sending could not be confirmed. Check the list before trying again."); load(); look(true); accounts().refresh().then(paint); }
    starting = false; paint();
  }
  // A launcher tapped in this mode: true when it was taken here, so it starts nothing.
  function add(launcher) {
    if (!comparing()) return false;
    const no = launcher.solo ? `${launcher.label}: ${launcher.solo}.` : !reviewing && picks.length >= most ? `${most} agents at most.` : "";
    say(no);
    if (no) return true;
    if (reviewing) picks = []; // the one tapped last
    picks.push({ label: launcher.label, icon: launcher.icon, provider: launcher.provider, model: null, account: null });
    catalog(picks.at(-1));
    paint();
    return true;
  }
  q("#compare-dir").onchange = look;
  q("#compare-repos").onclick = (e) => { const r = e.target.closest("button")?.dataset.repo; if (r) { q("#compare-dir").value = r; look(); } };
  q("#compare-prompt").oninput = () => { say(""); paint(); };
  q("#compare-picks").addEventListener("change", (e) => {
    const [what, i] = Object.entries(e.target.dataset)[0]; // model or account, and whose
    picks[i][what] = e.target.value || null;
    if (what === "account") { say(""); catalog(picks[i]); }
    paint(); if (!e.target.isConnected) keep(i); // drawn anew: focus stays in its row, never on a picker
  });
  q("#compare-picks").addEventListener("click", (e) => { const i = e.target.closest("button")?.dataset.drop; if (i) { picks.splice(i, 1); say(""); paint(); } });
  q("#compare-go").onclick = async () => {
    if (reviewing) return send();
    const draft = () => JSON.stringify([opens, q("#compare-dir").value, q("#compare-prompt").value, picks]), sent = draft(), mine = () => dialog.open && draft() === sent;
    starting = true; say(""); paint();
    try {
      const run = await request("/api/side-by-side", JSON_POST({ cwd: q("#compare-dir").value.trim(), prompt: q("#compare-prompt").value.trim(), entries: picks.map((p) => ({ launcher: p.label, model: p.model, account: p.account || undefined })), seen: [src.base, src.uncommitted], usual: src.accounts }), slow);
      lists++; loading = false;
      if (!runs.some((r) => r.id === run.id)) runs = [run, ...runs]; // listed already, it may say more by now
      if (mine()) { q("#compare-prompt").value = ""; dialog.close(); show(); at = run.id; render(); } // known before the view draws, or it opens an older one
      else { render(); load().then(past); notice("The comparison started. It is under Side by side.", 6000); } // the sheet holds a newer draft, or was left
    } catch (err) { (dialog.open ? say : notice)(err.detail || "Starting could not be confirmed. Check the list before trying again."); load().then(past); look(true); accounts().refresh().then(paint); } // the repository or an account may be what changed
    starting = false; paint();
  };

  // Each /api/state answer. Open on screen, changes are read again while an agent works, at
  // most every REFRESH_MS, and at once when its turn ends.
  const update = (data) => {
    panes = data.panes || [];
    const news = stamp !== data.side_by_side; // a run or a pick, here or on another client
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
  return { card, update, show, render, compare, comparing, add };
}
