// The Pull requests view (#view=prs): an entry (pr-entry.js) for each pull request that comes from
// the panes (/api/prs), to compare at a glance, with how long it has waited, the session it came
// from and the user's one move. The rest are under one folded line that counts them. It is kept
// fresh only while it is on screen.
import { esc } from "/m/pane-model.js";
import { lastFetched, span, total } from "/m/pr-entry.js";

const GROUPS = [["call", "Your call"], ["ready", "Ready"], ["more", "more"]];
const POLL_MS = 30000, FIRST_MS = 2000; // the first look takes a few seconds

// What the folded line holds, in counts: finished work in there stays visible as a number.
export function within(prs) {
  const of = (state) => prs.filter((p) => p.state === state).length, [ready, call, idle] = ["ready", "call", "notlive"].map(of);
  return [[ready, "ready"], [call, "your call"], [idle, "not live"], [prs.length - ready - call - idle, "in progress"]].filter(([n]) => n).map(([n, what]) => `${n} ${what}`).join(", ");
}
// How each group is ordered, the user's pick: by when anyone last wrote or reviewed, either way, or
// by every line there is to read, one not counted yet last. Never by number: each repository has its own.
const read = (p) => total(p.size)?.reduce((a, b) => a + b) ?? 1e9;
export const SORTS = { latest: ["Latest touched", (a, b) => b.since - a.since], waiting: ["Waiting longest", (a, b) => a.since - b.since], smallest: ["Smallest first", (a, b) => read(a) - read(b)] };
const SORT_KEY = "tmuxrc-prs-sort";
// Those a search finds: by number when it is one (#82 is 82, 820 and up, 82 itself first), else
// each of its words in the title, the repository, the link or the session's name.
export function find(prs, query, session = () => "") {
  const number = query.trim().match(/^#?(\d+)$/)?.[1];
  if (number) return prs.filter((p) => String(p.number).startsWith(number)).sort((a, b) => (b.number === +number) - (a.number === +number));
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  return words.length ? prs.filter((p) => { const said = `${p.title} ${p.repo}#${p.number} ${p.url} ${session(p)}`.toLowerCase(); return words.every((w) => said.includes(w)); }) : prs;
}
// The repositories whose clones can't be fetched, so a line that looks current may be old.
export function stale(prs) {
  const repos = new Map(prs.filter((p) => (p.stale ?? null) !== null).map((p) => [p.repo, lastFetched(p)]));
  return repos.size ? `Lines may be old. Can't update from GitHub: ${[...repos].map(([repo, when]) => `${repo} (${when})`).join(", ")}.` : "";
}
// `pane` gives a live agent pane by id; `send` opens the send sheet on one.
export function setupPrs({ licon, picker, entries, request, post, notice, text, pane, paneName, paneLink, send, opened }) {
  const card = document.createElement("section"), nodes = new Map();
  card.className = "prs-view";
  card.innerHTML = `<div class="search" role="search">${licon("search", 16)}<input type="search" placeholder="Find by number, title or session" aria-label="Find a pull request" autocomplete="off" autocapitalize="off" spellcheck="false"><button class="search-clear" type="button" aria-label="Clear search" title="Clear search" hidden>${licon("x", 18)}</button></div><div class="pr-bar"><p class="pr-fresh" role="status"></p><select id="prs-sort" aria-label="Sort by">${Object.entries(SORTS).map(([key, [name]]) => `<option value="${key}">${name}</option>`).join("")}</select></div><p class="pr-late pr-behind" role="status"></p><div class="pr-head" aria-hidden="true"><span>State</span><span>Pull request</span><span>Code</span><span>Tests</span><span>Docs</span><span>Impact</span><span>Screen</span><span>Session</span><span>Touched</span></div>${GROUPS.map(([g, title]) =>
    `<details class="pr-group" data-group="${g}"${g === "more" ? "" : " open"} hidden><summary><h3>${title}</h3> <span class="pr-n"></span></summary><div></div></details>`).join("")}<p class="pr-none muted" hidden></p>`;
  const $ = (sel) => card.querySelector(sel);
  const input = $("input"), folds = [...card.querySelectorAll(".pr-group")];
  const sort = $("select");
  try { sort.value = localStorage.getItem(SORT_KEY); } catch {}
  if (!SORTS[sort.value]) sort.value = "latest";
  picker(sort)();
  let data = null, timer, asking = false, failed = false, folded = null; // what was open before a search

  // The user's one move, whoever is known to make it: each drafts a line in the send sheet.
  // Merge pins the commit the page judged, so a push since fails the merge instead of landing unread.
  // The export dates a review but names no commit, so the agent confirms the review was of it.
  const merge = (p) => p.head ? `merge ${p.url} with --match-head-commit ${p.head}, once you have checked its approving review or clean review round is of that commit; if not, or its head has moved, stop and tell me` : `merge ${p.url} only once you have checked its head is the commit that was reviewed`;
  const move = (p) => p.state === "ready" ? ["Merge", merge(p)] : p.state !== "call" ? null : p.threads === null ? ["Check threads", `check whether every review thread of ${p.url} is resolved, and tell me`] : ["Ask again", `ask ${p.people.join(" and ")} to review ${p.url} again`];
  const button = (p) => move(p) ? `<button type="button" class="${p.state === "ready" ? "primary" : ""}" data-act="send">${move(p)[0]}</button>` : "";
  const ask = (p, to, here) => send(to, move(p)[1], p.repo, here); // `here`: that one, with no other to choose
  function own(p) {
    const live = pane(p.pane);
    return { from: live ? `${p.listed ? "listed in " : ""}<a data-pane="${esc(p.pane)}">${esc(paneName(live))}</a>` : p.session_id ? "closed" : "",
      act: button(p),
      foot: !live && p.session_id ? `<button type="button" data-act="resume">Resume ${p.listed ? "the session that listed it" : "its session"}</button>` : "",
      after: (node) => { for (const a of node.querySelectorAll("a[data-pane]")) paneLink(a, p.pane); } };
  }
  function tick() { // apart from the markup, so a minute passing redraws no line
    const now = Date.now() / 1000;
    for (const [url, node] of nodes) text(node.querySelector(".pr-wait"), node._pr.since ? span(now - node._pr.since) : "");
    $(".pr-fresh").classList.toggle("late", failed || !!data?.failed || data?.configured === false);
    text($(".pr-fresh"), failed ? "The daemon didn't answer. Trying again…" : !data?.complete ? "Reading the pull requests from your panes…"
      : !data.configured ? "States and sizes need an export of your pull requests: set TMUXRC_PR_EXPORT (docs/design/pull-requests.md)."
        : `${data.failed ? `Not refreshed: ${data.failed}. ` : ""}${data.read_at ? `As of ${span(now - data.read_at)} ago` : ""}`);
    text($(".pr-behind"), stale(data?.prs || []));
  }
  function render() {
    const old = new Map(nodes), query = input.value.trim(), found = data ? find(data.prs.toSorted(SORTS[sort.value][1]), query, (p) => { const live = pane(p.pane); return live ? paneName(live) : ""; }) : [];
    if (query && !folded) { folded = folds.map((d) => d.open); for (const d of folds) d.open = true; } // a match is never behind a fold
    else if (!query && folded) { folds.forEach((d, i) => { d.open = folded[i]; }); folded = null; }
    $(".search-clear").hidden = !input.value;
    nodes.clear();
    for (const [group] of data ? GROUPS : []) {
      const list = found.filter((p) => p.group === group), box = $(`[data-group="${group}"]`), into = box.lastElementChild;
      box.hidden = !list.length;
      if (group === "more") text(box.querySelector("h3"), `${list.length} more`);
      text(box.querySelector(".pr-n"), group === "more" ? within(list) : list.length);
      const cards = (box.open ? list : []).map((p) => {
        const node = old.get(p.url) || document.createElement("article");
        nodes.set(p.url, node);
        entries.paint(node, p, "page", own(p));
        return node;
      });
      if (cards.length !== into.children.length || cards.some((c, i) => c !== into.children[i])) into.replaceChildren(...cards);
    }
    $(".pr-none").hidden = !data?.complete || found.length > 0;
    text($(".pr-none"), query ? `Nothing matches "${query}" among the ${data?.prs.length} open pull requests from your panes.` : "No pull requests from your open panes.");
    tick();
    return card;
  }
  async function refresh() {
    clearTimeout(timer);
    if (!card.isConnected || document.hidden || asking) return;
    asking = true;
    try { data = await request("/api/prs"); entries.states(data.states); failed = false; } catch { failed = true; } finally { asking = false; }
    render();
    timer = setTimeout(refresh, data?.complete || failed ? POLL_MS : FIRST_MS);
  }
  document.addEventListener("visibilitychange", refresh);
  input.addEventListener("input", render);
  sort.onchange = () => { try { localStorage.setItem(SORT_KEY, sort.value); } catch {} render(); };
  $(".search-clear").onclick = () => { input.value = ""; render(); input.focus(); };
  card.addEventListener("toggle", (e) => data && e.target.matches(".pr-group") && render(), true); // it doesn't bubble
  card.addEventListener("click", async (e) => {
    const button = e.target.closest("[data-act]"), p = button?.closest("article")._pr;
    if (button?.dataset.act === "send") ask(p, pane(p.pane));
    if (button?.dataset.act !== "resume" || button.disabled) return;
    button.disabled = true;
    try { opened((await post("/api/prs/resume", { session_id: p.session_id }, 30000)).pane_id); }
    catch (error) { button.disabled = false; notice(`Couldn't resume that session: ${error.detail || error.message}`); }
  });
  // `merge` is the button on a ready one wherever else it is shown, and `ask` what a tap on it does.
  return { card, render, refresh, ask, merge: (p) => p.state === "ready" ? button(p) : "" };
}
