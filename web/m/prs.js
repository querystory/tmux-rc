// The Pull requests view (#view=prs): an entry (pr-entry.js) for each pull request that comes from
// the panes (/api/prs), to compare at a glance, with how long it has waited, the session it came
// from and the user's one move. The rest are under one folded line that counts them. It is kept
// fresh only while it is on screen.
import { esc } from "/m/pane-model.js";
import { issues, lastFetched, span, total } from "/m/pr-entry.js";

const GROUPS = [["call", "Your call"], ["ready", "Ready"], ["more", "more"]];
const POLL_MS = 30000, FIRST_MS = 2000; // the first look takes a few seconds
const HOLD_MS = 480; // a long press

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
// Picks to merge, grouped by the session each one's merge goes to (`to`, by its PR): none, last, for those with none open.
export function bySession(prs, to) {
  const groups = new Map();
  for (const p of prs) { const t = to(p) || null; groups.set(t, [...groups.get(t) || [], p]); }
  return [...groups].sort(([a], [b]) => !a - !b);
}
// When a Later ends, from what the user typed (merge_nudge.py keeps the hold), in seconds: "in 3h",
// "tomorrow", a weekday, a time ("10pm", "after 22:30"), or, for anything else, the next 10pm.
const DAYS = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"], JOINS = new Set(["after", "at", "by", "on", "until", "this", "next"]), FILLER = new Set([...JOINS, "tonight", "tomorrow"]);
export function later(said, now = new Date()) {
  const s = said.toLowerCase().replace(/[,;!?]|\.(?=\s|$)/g, " ").trim().replace(/\s+(am|pm)\b/g, "$1"), wait = s.match(/^in (\d+) ?(m|mins?|minutes?|h|hrs?|hours?|d|days?)$/);
  if (wait) return now / 1000 + wait[1] * { m: 60, h: 3600, d: 86400 }[wait[2][0]];
  // Every word must be one it knows, or none counts: a fragment read as a time misleads. A clock
  // time has am/pm or minutes, and is a real one.
  let day = -1, t = null, known = true, joins = false, named = 0; // a joining word ("at", "on") wants a word after it
  for (const w of s.split(/\s+/).filter(Boolean)) {
    joins = JOINS.has(w);
    const c = w.match(/^(\d{1,2})(?::(\d\d))?(am|pm)?$/), d = DAYS.findIndex((x) => w === x || w === x.slice(0, 3));
    if (c && (c[2] || c[3]) && !t && (c[3] ? +c[1] >= 1 && +c[1] <= 12 : +c[1] < 24) && +(c[2] || 0) < 60) t = c;
    else if (d >= 0) day = d; else known &&= FILLER.has(w);
    named += d >= 0 || w === "tonight" || w === "tomorrow"; // a second day contradicts the first
  }
  const vague = !known || joins || named > 1, tomorrow = !vague && s.includes("tomorrow"); // one day, said once
  if (vague) [day, t] = [-1, null];
  let h = t ? +t[1] : day >= 0 || tomorrow ? 9 : 22;
  if (t?.[3] === "pm" && h < 12) h += 12; else if (t?.[3] === "am" && h === 12) h = 0;
  // The day and its time as one: a time set on today, then moved, keeps today's clock change.
  const on = (days) => new Date(now.getFullYear(), now.getMonth(), now.getDate() + days, h, +(t?.[2] || 0));
  let days = tomorrow ? 1 : day >= 0 ? (day - now.getDay() + 7) % 7 : 0;
  if (!days && (on(0) <= now || (day >= 0 && /\bnext\b/.test(s)))) days = day >= 0 ? 7 : 1; // today counts while its time is ahead
  return on(days) / 1000;
}
const when = (until) => new Date(until * 1000).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
// What a hold sends the PR's session: every no fixes the PR and becomes a rule, so it doesn't recur.
const RULE = "turn the reason into one general rule, worded as what to do (not what to avoid), with a one-line why, in the \"What the user says no to\" section of this repository's AGENTS.md, in its own small PR; if a rule there already covers it, sharpen that one instead. A lesson for every repository goes in that section of ~/.config/agents/AGENTS.md, edited in place.";
const oneLine = (s) => s.replace(/[\s\p{Cc}\p{Cf}]+/gu, " ").trim(); // all a send takes (sendIntent)
export const task = (p, reason, until) => until
  ? `The user wants ${p.url} left unmerged until ${new Date(until * 1000).toString()}: ${oneLine(reason)}. If that reason is a general one (say, risky changes wait for a quiet hour), ${RULE}`
  : `The user held ${p.url} (#${p.number}): ${oneLine(reason)}. Fix it, push, rerun qs-review. Then ${RULE}`;
// `pane` gives a live agent pane by id; `send` opens the send sheet on one, `deliver` sends to one
// as that sheet's Send does, `mergeTo` is who a repository's merges go to, `logo` draws a pane's icon.
export function setupPrs({ showMoves, licon, picker, entries, request, post, notice, text, pane, paneName, paneLink, send, deliver, mergeTo, logo, opened, unseen = () => document.hidden }) {
  const card = document.createElement("section"), nodes = new Map();
  card.className = "prs-view";
  card.innerHTML = `<div class="search" role="search">${licon("search", 16)}<input type="search" placeholder="Find by number, title or session" aria-label="Find a pull request" autocomplete="off" autocapitalize="off" spellcheck="false"><button class="search-clear" type="button" aria-label="Clear search" title="Clear search" hidden>${licon("x", 18)}</button></div><div class="pr-bar"><p class="pr-fresh" role="status"></p><select id="prs-sort" aria-label="Sort by">${Object.entries(SORTS).map(([key, [name]]) => `<option value="${key}">${name}</option>`).join("")}</select></div><p class="pr-late pr-behind" role="status"></p><div class="pr-head" aria-hidden="true"><span>State</span><span>Pull request</span><span>Code</span><span>Tests</span><span>Docs</span><span>Impact</span><span>Screen</span><span>Touched</span></div>${GROUPS.map(([g, title]) =>
    `<details class="pr-group" data-group="${g}"${g === "more" ? "" : " open"} hidden><summary><h3>${title}</h3> <span class="pr-n"></span></summary><div></div></details>`).join("")}<p class="pr-none muted" hidden></p>
    <div class="pr-pick" hidden><button type="button" data-pick="cancel">Cancel</button><span></span><button type="button" class="primary" data-pick="merge"></button></div>
    <dialog class="pr-confirm" aria-labelledby="pr-confirm-title"><div class="sheet-handle"></div><div class="dialog-heading"><h2 id="pr-confirm-title"></h2></div><p class="muted">Each session is sent "merge" and the link of each of its own, one at a time.</p><div class="pr-sessions"></div><button type="button" class="primary" data-pick="go"></button><button type="button" data-pick="close">Cancel</button></dialog>`;
  const $ = (sel) => card.querySelector(sel);
  const input = $("input"), folds = [...card.querySelectorAll(".pr-group")];
  const sort = $("select");
  try { sort.value = localStorage.getItem(SORT_KEY); } catch {}
  if (!SORTS[sort.value]) sort.value = "latest";
  picker(sort)();
  let data = null, timer, asking = false, again = false, failed = false, folded = null, wanted = null, asks = 0, reads = 0, wantedAt = 0; // what was open before a search; the url a tap on the Needs-you item opens at its Not yet; readings asked, the last one's number, and the tap's
  let picking = false, held = false, hold; const picked = new Set(); // select mode: the urls picked to merge
  const holding = new Map(); // url -> the open hold form: its kind, "held" (Not yet) or "later", the head it holds and what is typed
  const sending = new Set(); // the urls whose hold is on its way
  const unfocus = (el) => el.contains(document.activeElement) && document.activeElement.blur();
  const kept = new Map(); // url -> the hold just saved, drawn until a reading of the board has it (one begun before the save does not)
  // Each reading of the board (`fresh`), and the one on screen as a hold saves, with those holds on it
  // until a reading has them, while its head stands: a Later over by then, like the board, shows none.
  function keep(d, fresh = true) {
    for (const p of d?.prs || []) {
      const h = kept.get(p.url);
      const on = h && (h.head ?? p.head) === p.head; // a Not yet or Unhold names no head: on any
      if (h && fresh && (!on || p.held?.at >= h.at)) kept.delete(p.url);
      else if (on) p.held = h.kind !== "released" && (h.until ?? Infinity) * 1000 > Date.now() ? h : null;
    }
    return d;
  }

  // The user's one move, whoever is known to make it: each drafts a line in the send sheet.
  // Merge pins the commit the page judged, so a push since fails the merge instead of landing unread.
  // The export dates a review but names no commit, so the agent confirms the review was of it.
  const merge = (p) => p.head ? `merge ${p.url} with --match-head-commit ${p.head}, once you have checked the review that made it ready (an approval, a clean review round or a Copilot review) is of that commit, or of one it has since only merged its base into cleanly; if not, or its head has moved, stop and tell me` : `merge ${p.url} only once you have checked its head is the commit that was reviewed, or has since only merged its base in cleanly`;
  // With anything outstanding (pr-entry's list, drawn above the button) Merge becomes Merge anyway,
  // which says what the user saw and overrides, so its session doesn't stop on it. It pins the head
  // the user saw, so none is offered before the head is known; nor where GitHub can't merge as is.
  const anyway = (p) => p.head && !p.draft && !p.conflicts && ["ready", "notlive", "call", "fix", "wait"].includes(p.state) && issues(p).length > 0;
  const override = (p) => `merge ${p.url} with --match-head-commit ${p.head} anyway: I have seen what is outstanding (${oneLine(issues(p).join("; "))}) and want it merged as it is`;
  const move = (p) => p.state === "ready" ? (anyway(p) ? null : ["Merge", merge(p)]) : p.state !== "call" ? null : p.threads === null ? ["Check threads", `check whether every review thread of ${p.url} is resolved, and tell me`] : ["Ask again", `ask ${p.people.join(" and ")} to review ${p.url} again`];
  // Not while the user holds it: nothing asks to merge a held PR until it is released (AGENTS.md).
  const anywayButton = (p) => anyway(p) && !p.held ? '<button type="button" class="pr-anyway" data-act="anyway">Merge anyway</button>' : "";
  const button = (p) => `${move(p) ? `<button type="button" class="${p.state === "ready" ? "primary" : ""}" data-act="send">${move(p)[0]}</button>` : ""}${anywayButton(p)}`;
  // `here`: that one, with no other to choose. Only a merge names its repository: the session that
  // merges it may be a coordinator, where asking for a review goes to the PR's own. Merge anyway on
  // a shut line first opens it, on what is outstanding.
  const ask = (p, to, here, act) => {
    const over = act?.dataset.act === "anyway", entry = act?.closest(".pr-entry");
    if (over && entry && !entry.querySelector(".pr-body")) return entry.querySelector("[data-pr-open]").click();
    send(to, over ? override(p) : move(p)[1], p.state === "ready" || over ? p.repo : "", here);
  };
  // A Ready line's Not yet and Later, with the hold that stands on it and the form that makes one.
  function holds(p) {
    if (p.state !== "ready") return "";
    const h = p.held, kind = holding.get(p.url)?.kind, later = kind === "later";
    return `${h ? `<p class="pr-held">${h.kind === "later" ? `Later: after ${esc(when(h.until))}` : "Held"}${h.reason ? `: ${esc(h.reason)}` : ""}</p>` : ""}${h ? '<button type="button" data-act="release">Unhold</button>' : ""}<button type="button" data-act="held">Not yet</button><button type="button" data-act="later">Later</button>${kind
      ? `<form class="pr-hold"><fieldset${sending.has(p.url) ? " disabled" : ""}>${later ? '<input name="when" placeholder="When? Tonight, Saturday, after 10pm" aria-label="When">' : ""}<textarea name="reason" rows="2" aria-label="Why" placeholder="${later ? "Why (optional)" : "Why not? Its session gets this to fix"}"></textarea><div><button type="submit" class="primary">${later ? "Later" : "Hold"}</button><button type="button" data-act="unhold">Cancel</button></div></fieldset></form>` : ""}`;
  }
  // The reason goes only to the session on the PR itself, never to a pane that merely listed it.
  async function holdPr(p, form) {
    const by = form.elements.when; // by name: form.when is EventTarget's own when() in newer browsers
    const reason = form.elements.reason.value.trim(), until = by ? later(by.value) : null, draft = holding.get(p.url), { head } = draft || {};
    const live = !p.listed && pane(p.pane);
    if (!until && !reason) return notice("Say why not, so its session can fix it.", 4000);
    if ([...reason].length > 2000) return notice("Keep the reason under 2,000 characters.", 6000); // the server's limit
    if (by && !Number.isFinite(until)) return notice("That time is too far off. Try a day or a time.", 6000);
    unfocus(form); // the typing is over, whether this saves or not
    if (sending.has(p.url)) return;
    if (head !== p.head) { holding.delete(p.url); render(); return notice("It changed since you opened that. Look again.", 6000); }
    sending.add(p.url); render(); // its fields locked, in every redraw: what is sent is what was typed
    let saved = false;
    try { kept.set(p.url, await post("/api/prs/hold", { repo: p.repo, number: p.number, head, reason, until })); keep(data, false); saved = true; }
    catch (error) { notice(`Couldn't hold it: ${error.detail || error.message}`); }
    finally {
      sending.delete(p.url);
      if (saved && holding.get(p.url) === draft) holding.delete(p.url); // not one opened anew meanwhile
      showMoves(render)();
    }
    if (!saved) return;
    refresh(); // held, shown now, whether or when its session takes the task
    if (live && reason) await deliver(live, task(p, reason, until)); else notice(until ? `Held until ${when(until)}.` : "Held. No session of its own is open to fix it.", 6000);
  }
  // What was typed in a hold form, put back after a redraw replaced it.
  function typed(node, p) {
    const form = node.querySelector(".pr-hold"), draft = holding.get(p.url);
    for (const field of form ? ["when", "reason"] : []) if (form.elements[field] && !form.elements[field].value) form.elements[field].value = draft[field] || "";
  }
  // The session's disc: a link to it, or the closed one's mark.
  const disc = (live) => live ? `<span class="pane-icon"><img alt="${esc(live.tool)}"></span>` : licon("history", 12);
  const press = (node) => node.querySelector(".pr-tick")?.setAttribute("aria-pressed", node.classList.contains("pr-picked")); // a redraw keeps the line's class
  // A Ready line's session disc stands where its pill would, a tick in select mode; the line opens on its moves.
  function own(p) {
    const live = pane(p.pane), tag = live ? "a" : "span", at = live ? ` data-pane="${esc(p.pane)}" aria-label="Open ${esc(paneName(live))}"` : "";
    return { pill: p.state === "ready" ? `<${tag} class="pr-disc"${at}>${disc(live)}${licon("check", 13)}</${tag}><button type="button" class="pr-disc pr-tick" title="Select" aria-label="Select #${p.number}">${licon("check", 13)}</button>` : "",
      acts: `<div class="pr-acts">${button(p)}${holds(p)}${live ? `<a class="pr-go"${at}>${disc(live)}${p.listed ? "Listed in " : ""}${esc(paneName(live))}</a>` : p.session_id ? `<button type="button" data-act="resume">Resume ${p.listed ? "the session that listed it" : "its session"}</button>` : ""}</div>`,
      after: (node) => { press(node); typed(node, p); for (const a of node.querySelectorAll("a[data-pane]")) { paneLink(a, p.pane); logo(a.querySelector("img"), live); } } };
  }
  const to = (p) => mergeTo(p.repo) || pane(p.pane);
  const picks = () => data?.prs.filter((p) => p.state === "ready" && picked.has(p.url)) || [];
  function paintPicks() {
    const n = picks().length, go = $("[data-pick=merge]");
    card.classList.toggle("picking", picking);
    for (const [url, node] of nodes) { node.classList.toggle("pr-picked", picking && picked.has(url)); press(node); }
    $(".pr-pick").hidden = !picking;
    text($(".pr-pick span"), n ? `${n} selected` : "Pick Ready ones");
    text(go, `Merge${n ? ` ${n}` : ""}`);
    go.setAttribute("aria-disabled", !n);
  }
  const stop = () => { picking = false; picked.clear(); paintPicks(); };
  function pick(p) {
    if (p.state !== "ready") return notice("Only Ready pull requests can be merged.", 4000);
    picked.delete(p.url) || picked.add(p.url);
    paintPicks();
  }
  // The confirm: the picks under the session each goes to; one with none open is left to resume.
  function confirm() {
    const groups = bySession(picks(), to), going = groups.flatMap(([live, list]) => live ? list.map((p) => [live, p]) : []);
    text($("h2"), `Merge ${going.length} pull request${going.length === 1 ? "" : "s"}`);
    $(".pr-sessions").innerHTML = groups.map(([live, list]) => `<section><h3>${live ? `<span class="pr-disc">${disc(live)}</span>${esc(paneName(live))}` : "No session open: resume it first"}</h3>${list.map((p) => `<p><span class="muted">#${p.number}</span> ${esc(p.title)}${p.held ? ` <b class="pr-held">· you held it${p.held.reason ? `: ${esc(p.held.reason)}` : ""}</b>` : ""}${anyway(p) ? ` <b class="pr-held">· ${esc(issues(p).join("; "))}</b>` : ""}</p>`).join("")}</section>`).join("");
    $(".pr-sessions").querySelectorAll("img").forEach((img, i) => logo(img, groups[i][0]));
    const go = $("[data-pick=go]");
    text(go, `Merge ${going.length}${going.some(([, p]) => anyway(p)) ? " anyway" : ""}`);
    go.hidden = !going.length;
    go.onclick = async () => {
      $("dialog").close(); stop();
      for (const [live, p] of going) await deliver(live, anyway(p) ? override(p) : merge(p)); // to the pane shown, which deliver checks is still it; one at a time
    };
    $("dialog").showModal();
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
    const want = wanted && data?.prs.find((p) => p.url === wanted && p.state === "ready");
    if (want || (data?.complete && !data.failed && reads > wantedAt)) wanted = null; // a PR gone from Ready since the tap opens nothing
    if (want) { input.value = ""; entries.reveal(`page ${want.url}`); holding.has(want.url) || holding.set(want.url, { kind: "held", head: want.head }); }
    const old = new Map(nodes), query = input.value.trim(), found = data ? find(data.prs.toSorted(SORTS[sort.value][1]), query, (p) => { const live = pane(p.pane); return live ? paneName(live) : ""; }) : [];
    if (query && !folded) { folded = folds.map((d) => d.open); for (const d of folds) d.open = true; } // a match is never behind a fold
    else if (!query && folded) { folds.forEach((d, i) => { d.open = folded[i]; }); folded = null; }
    if (want) $(`[data-group="${want.group}"]`).open = true; // after the folds a search put back
    $(".search-clear").hidden = !input.value;
    nodes.clear();
    for (const url of picked) if (!data?.prs.some((p) => p.url === url && p.state === "ready")) picked.delete(url); // merged meanwhile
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
    paintPicks();
    if (want) requestAnimationFrame(() => nodes.get(want.url)?.querySelector(".pr-hold textarea")?.scrollIntoView({ block: "center" })); // after the view's own scroll keeping (steady)
    return card;
  }
  async function refresh() {
    clearTimeout(timer);
    if (!card.isConnected || unseen()) return; // asked again once seen (visibilitychange, or the app as a page over it closes)
    if (asking) { again = true; return; } // asked while an answer is on its way, which may predate a send: once more after it
    asking = true;
    const n = ++asks;
    try { data = keep(await request("/api/prs")); reads = n; entries.states(data.states); failed = false; } catch { failed = true; } finally { asking = false; }
    showMoves(render)();
    if (again) { again = false; return refresh(); }
    timer = setTimeout(refresh, data?.complete || failed ? POLL_MS : FIRST_MS);
  }
  document.addEventListener("visibilitychange", refresh);
  const redraw = () => { showMoves.forget(2); render(); }; // the reader's own search, sort or fold
  input.addEventListener("input", redraw);
  sort.onchange = () => { try { localStorage.setItem(SORT_KEY, sort.value); } catch {} redraw(); };
  $(".search-clear").onclick = () => { input.value = ""; redraw(); input.focus(); };
  card.addEventListener("toggle", (e) => data && e.target.matches(".pr-group") && redraw(), true); // it doesn't bubble
  // A long press on a line, or a click on its tick or with shift, starts select mode with it picked; then a tap on a line picks it, not opens it.
  const line = (e) => !e.target.closest(".pr-body") && e.target.closest(".pr-group article");
  card.addEventListener("pointerdown", (e) => {
    held = false; clearTimeout(hold);
    const node = line(e);
    if (node) hold = setTimeout(() => { held = true; picking ||= node._pr.state === "ready"; pick(node._pr); navigator.vibrate?.(15); }, HOLD_MS);
  });
  for (const type of ["pointerup", "pointercancel"]) card.addEventListener(type, () => clearTimeout(hold)); // a scroll cancels it
  card.addEventListener("contextmenu", (e) => line(e) && e.preventDefault());
  card.addEventListener("click", (e) => {
    const node = line(e);
    if (!node || !(picking || held || e.target.closest(".pr-tick") || (e.shiftKey && node._pr.state === "ready" && !e.target.closest("a")))) return;
    e.preventDefault(); e.stopPropagation();
    if (held) held = false; else { picking ||= node._pr.state === "ready"; pick(node._pr); }
  }, true);
  card.addEventListener("click", async (e) => {
    const act = e.target.closest("[data-pick]")?.dataset.pick;
    if (act === "cancel") stop();
    if (act === "merge") { if (picks().length) confirm(); else notice("Pick at least one Ready pull request.", 4000); }
    if (act === "close") $("dialog").close();
    const button = e.target.closest("[data-act]"), p = button?.closest("article")._pr;
    if (["send", "anyway"].includes(button?.dataset.act)) ask(p, pane(p.pane), false, button);
    if (button?.dataset.act === "release") {
      try { kept.set(p.url, await post("/api/prs/hold", { repo: p.repo, number: p.number, head: p.head, reason: "", until: null })); keep(data, false); showMoves(render)(); refresh(); }
      catch (error) { notice(`Couldn't unhold it: ${error.detail || error.message}`); }
    }
    if (["held", "later", "unhold"].includes(button?.dataset.act)) {
      const line = button.closest("article"); // before render() replaces the button
      if (button.dataset.act === "unhold") { unfocus(line); holding.delete(p.url); } else if (holding.get(p.url)?.kind !== button.dataset.act) holding.set(p.url, { kind: button.dataset.act, head: p.head });
      render(); line.querySelector(".pr-hold :is(input, textarea)")?.focus();
    }
    if (button?.dataset.act !== "resume" || button.disabled) return;
    button.disabled = true;
    try { opened((await post("/api/prs/resume", { session_id: p.session_id }, 30000)).pane_id); }
    catch (error) { button.disabled = false; notice(`Couldn't resume that session: ${error.detail || error.message}`); }
  });
  card.addEventListener("input", (e) => { const form = e.target.closest(".pr-hold"); if (form) Object.assign(holding.get(form.closest("article")._pr.url) || {}, { [e.target.name]: e.target.value }); });
  card.addEventListener("submit", (e) => { e.preventDefault(); holdPr(e.target.closest("article")._pr, e.target); });
  // A tap on a hold's buttons leaves the focus in its box: the typing ending mid-tap brings the tab
  // bar back over the screen's foot, under the finger, and the release would land on it. The typing
  // ends once the tap has done its work (unfocus): a box taken away ends nothing in every browser.
  card.addEventListener("mousedown", (e) => { if (e.target.closest(".pr-hold button, [data-act=held], [data-act=later]")) e.preventDefault(); });
  // Wherever else a line is shown: `merge` is its button atop (Merge on a ready one, else only Merge
  // anyway, as asking for a review goes to its own session), `below` where Merge anyway moves once the
  // line is open, under what is outstanding, and `ask` what a tap on either does.
  // `want`: the Needs-you item's tap, which lands on that PR's Not yet, its reason box open.
  return { card, render, refresh, ask, want: (url) => { wanted = url; wantedAt = asks; refresh(); },
    merge: (p) => p.state === "ready" ? button(p) : anywayButton(p),
    below: (p) => anywayButton(p) && `<div class="pr-acts">${anywayButton(p)}</div>` };
}
