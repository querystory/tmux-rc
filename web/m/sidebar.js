// The wide-screen sidebar's pane list (round 3 of docs' layout mock: I3's sidebar with
// I5's inbox). Needs you is pinned as cards you can answer without opening the pane;
// everything else is grouped by state or by tmux session. Each group folds and switches
// between one-line rows and activity cards, and those choices are a per-screen preference,
// so they live in localStorage, not the URL. So does the one Sub-agents switch, which lists
// every pane's running sub-agents under its row in either density (Needs you cards only
// count them): seeing them is its own question, apart from how much of each pane's
// activity to show. Folded, the sidebar is a rail: its actions and every listed pane as icons
// (docs/design/sidebar.md).
// Phones never draw this list (theirs is renderPhoneList in app.js), but their Needs-you rows
// borrow its answers and inline Reply: render.answers, so there is one of each.
import { dismissable } from "/m/header-picker.js";
import { dragToDismiss } from "/m/drag-dismiss.js";
import { Composer, enterSubmits, sendBlock, block, tooManyFiles } from "/m/composer.js";
import { needsYou, isSnoozed, snoozeRemaining, isRunning, isRecent, FILTERS, markWorking, paneName, newestFirst, pinnedOf, paneActivity, paneHeadline, markLine, paneMeta, questionItems, leadAnswer, since, age, markEnding, records, liveSubagents, subagentCount, sessionOf, oneSession, esc } from "/m/pane-model.js";
import { paneLinks, askLink, askPrs, samePr } from "/pr-links.js";

const KEY = "tmuxrc-sidebar-list";
const prefs = { by: "state", rail: false, fold: {}, cards: {}, subagents: true };
try { const saved = JSON.parse(localStorage.getItem(KEY)); if (saved?.fold && saved.cards) Object.assign(prefs, saved); } catch {}
const save = () => { try { localStorage.setItem(KEY, JSON.stringify(prefs)); } catch {} };

const rank = (p) => needsYou(p) ? 0 : isRunning(p) ? 1 : isSnoozed(p) ? 2 : isRecent(p) ? 3 : 4;
export const SHOW = { attention: "Needs you", working: "Working", blocked: "Quota blocked", snoozed: "Snoozed", finished: "Just finished", stale: "Stale", idle: "Idle" }; // the sections, by filter name
const STATES = [["run", "working"], ["blocked", "blocked"], ["snoozed", "snoozed"], ["done", "finished"], ["stale", "stale"], ["idle", "idle"]].map(([id, f]) => [id, SHOW[f], (p, now) => FILTERS[f](p, now)]); // explicit now: never array index
export const SORTS = { updated: "Last activity", session: "Session order" }; // app.js keeps the choice
const HOVER_MS = 350;
const bySession = () => prefs.by === "session" && !oneSession(); // one session is one group: by state instead

// Pinned first (in the order pinned, whatever the sort), then Needs you, then the groups; a
// group with nothing in it is not drawn.
const searched = { query: "", fold: {} };
function groups(subset, query, sort, need) { // need: how many need you, whom a search still counts
  if (searched.query !== query) Object.assign(searched, { query, fold: {} });
  const now = Date.now();
  // Session order is the order the watcher publishes, tmux's own: a stable sort that ties keeps it.
  const order = sort === "session" ? () => 0 : (a, b) => rank(a) - rank(b) || newestFirst(a, b);
  const quiet = subset.filter((p) => !needsYou(p, now));
  const rest = quiet.filter((p) => !p.pinned).sort(order); // in session order, the sessions are too
  const list = bySession()
    ? [...new Set(rest.map((p) => p.session))].map((s) => {
      const panes = rest.filter((p) => p.session === s);
      return { id: `session:${s}`, label: s || "Session", panes };
    })
    : STATES.map(([id, label, test]) => {
      const panes = rest.filter((p) => test(p, now));
      panes.forEach((p) => rest.splice(rest.indexOf(p), 1)); // each pane lands in its first matching state
      return { id, label, panes };
    });
  list.unshift({ id: "pinned", label: "Pinned", panes: pinnedOf(quiet), icon: "pin" }, { id: "need", label: "Needs you", panes: subset.filter((p) => needsYou(p, now)).sort(order), icon: "alert", count: query && need });
  for (const g of list) {
    g.cards = prefs.cards[g.id] ?? g.id === "need";
    // Open unless folded (only explicit folds are stored). A search opens every section, and a
    // fold tapped during it holds until the search changes.
    g.folds = query ? searched.fold : prefs.fold;
    g.open = !g.folds[g.id];
  }
  return list.filter((g) => g.panes.length || g.count);
}

export function setupSidebar(ctx) {
  const { licon, reconcile, place, text, renderItems } = ctx;
  const root = document.getElementById("side-list"), banners = document.getElementById("banners");
  let shown = [], replyTo = null;
  // Inline drafts, per pane like the footer's: kept until sent or cancelled.
  const drafts = new Map(), draft = () => drafts.get(replyTo);
  const compose = (id) => {
    if (!drafts.has(id)) drafts.set(id, ctx.bind(id, new Composer(() => { ctx.bind(id, drafts.get(id)); repaint(); }, ctx.notice, { id: "side-reply", label: "Reply to this pane" })));
    return drafts.get(id);
  };
  const repaint = ctx.repaint;
  // A control never moves under the pointer: whatever it folds, unfolds or reorders moves
  // around it, so a second click undoes the first. Every control re-renders through here,
  // which holds the last-clicked button's screen position. Folding near the end leaves too little
  // list below to scroll back by, so the shortfall is padded until the next control changes it.
  // Expanded, the whole sidebar above the usage strip scrolls (#sb-scroll); the rail, its list.
  let anchor = null;
  const wrap = document.getElementById("sb-scroll"), scroller = () => prefs.rail ? root : wrap;
  root.addEventListener("click", (e) => { anchor = !e.target.closest("#banners") && e.target.closest("button"); }, true); // a banner leaves the list as it folds
  const rerender = () => {
    save();
    const el = anchor?.isConnected ? anchor : null, y = el?.getBoundingClientRect().top;
    root.style.paddingBottom = "";
    repaint();
    if (!el?.isConnected) return;
    const sc = scroller(), want = sc.scrollTop + el.getBoundingClientRect().top - y;
    sc.scrollTop = want;
    if (sc.scrollTop < want - 1) { // pad a screen, scroll, then trim the padding to fit
      root.style.paddingBottom = `${sc.clientHeight}px`;
      sc.scrollTop = want;
      root.style.paddingBottom = `${parseFloat(root.style.paddingBottom) + sc.clientHeight + want - sc.scrollHeight}px`;
    }
  };
  const app = document.getElementById("app");
  const collapse = document.getElementById("collapse");
  collapse.onclick = () => { prefs.rail = !prefs.rail; rerender(); };
  // The rail's search is the box's own icon: focusing the box (a click, or Tab) expands the sidebar.
  const search = document.querySelector("#find .search"), input = search.querySelector("input");
  search.addEventListener("click", () => input.focus());
  input.addEventListener("focus", () => { if (prefs.rail) { prefs.rail = false; rerender(); } });

  // The Sessions title's counts: the panes listed, plain text beside it, and at the right their
  // running sub-agents, a button with an eye (open while they are listed under their panes'
  // rows, slashed while not).
  const count = Object.assign(document.createElement("span"), { className: "sb-count" });
  const subs = Object.assign(document.createElement("button"), { className: "sb-subs", title: "List the running sub-agents of every pane outside Needs you under its row" });
  subs.onclick = () => { prefs.subagents = !prefs.subagents; rerender(); };
  document.querySelector("#sb-sess b").after(count, subs);
  // The URL's filters are a button beside the search box, in both layouts,
  // since both narrow the list. Its menu: State (a union; none is All), Account (the
  // accounts, app.js adds them), then Group by and Sort by, how you like to read the list:
  // per-browser preferences the button does not count. It stays open as you pick.
  const picker = document.createElement("details"), menu = document.createElement("div");
  picker.id = "side-filter-picker"; picker.className = "header-picker"; // a phone has it too, beside its search
  picker.innerHTML = `<summary title="Filter" aria-label="Filter panes" data-n="">${licon("filter", 16)}</summary>`;
  menu.className = "header-picker-menu"; picker.append(menu);
  dismissable(picker);
  dragToDismiss(menu, { onClose: () => { picker.open = false; } }); // a phone's bottom sheet
  // A group of the menu: options are buttons whose aria-pressed draws the check (and, for the
  // states, a dot in the state's colour, as their chips have). Options that come and go (the
  // agents and sessions present) are redrawn only when they change, so a focused one keeps focus.
  const group = (label, opts, pick, rule = "<hr>", dot = "") => {
    const el = document.createElement("div");
    el.setAttribute("role", "group"); el.ariaLabel = label;
    el.options = (o) => {
      const html = `${rule}<div class="menu-sec">${label}</div>${Object.entries(o).map(([v, l]) => `<button type="button" class="acct-opt" data-v="${esc(v)}"${dot && ` data-s="${esc(v)}"`}>${dot && `<i class="acct-dot${v ? "" : " none"}"></i>`}<span>${l}</span></button>`).join("")}`;
      if (el._html !== html) el.innerHTML = el._html = html;
    };
    el.options(opts);
    el.onclick = (e) => { const b = e.target.closest("[data-v]"); if (b) pick(b.dataset.v); };
    el.mark = (on) => el.querySelectorAll("[data-v]").forEach((b) => b.setAttribute("aria-pressed", String(on(b.dataset.v))));
    return el;
  };
  // A pick in a union of several (the empty value, All, clears it): the states', the agents'.
  // Empty, not "all", since a tmux session may well be called "all".
  const toggle = (list, v) => !v ? [] : list.includes(v) ? list.filter((x) => x !== v) : [...list, v];
  let filters = [], picked = {};
  const show = group("State", { "": "All", ...SHOW }, (v) => ctx.setFilter(toggle(filters, v)), "", "dot"); // each state's dot in its colour
  // Agent: the kinds of pane present, each with its logo and count; the dashboard's chips set the
  // same filter (app.js). Session: a phone's dashboard picks one tmux session, as the wide
  // dashboard's own select does (style.css shows it there only).
  const agents = group("Agent", {}, (v) => ctx.setAgents(toggle(picked.agent, v)));
  const sessions = group("Session", {}, ctx.setSession);
  const by = group("Group by", { state: "State", session: "Session" }, (v) => { prefs.by = v; rerender(); });
  const sortBy = group("Sort by", SORTS, ctx.setSort);
  // Clear filters, at the head so a phone's sheet shows it on opening: what the chips' Clear all
  // does (app.js hides it with nothing on, so it takes no room then).
  const clearAll = Object.assign(document.createElement("button"), { type: "button", className: "acct-opt menu-clear", textContent: "Clear filters" });
  clearAll.onclick = ctx.clearAll;
  menu.append(clearAll, show, agents, sessions);
  document.getElementById("find").append(picker);
  // The menu opens beside the list it filters, never over it: past the sidebar's edge, level
  // with the trigger, so the list narrows in view. With no room there it drops under the
  // trigger, nudged in where a narrow sidebar would clip its left edge.
  picker.addEventListener("toggle", () => {
    Object.assign(menu.style, { position: "", left: "", top: "", right: "", maxHeight: "" });
    if (!picker.open || !root.getClientRects().length) return; // a phone's is a bottom sheet (style.css)
    const side = root.getBoundingClientRect(), top = picker.getBoundingClientRect().top;
    if (picker.closest("#find") && innerWidth - side.right >= menu.offsetWidth + 16) Object.assign(menu.style, { position: "fixed", right: "auto",
      left: `${side.right + 8}px`, top: `${Math.max(8, Math.min(top, innerHeight - menu.offsetHeight - 8))}px` });
    else {
      const over = side.left + 8 - menu.getBoundingClientRect().left;
      if (over > 0) menu.style.right = `${-over}px`;
    }
    // Many accounts: it scrolls, within the screen, and within the graph that clips it when seated there (app.js placePill).
    const floor = Math.min(innerHeight, picker.closest(".fg-box")?.getBoundingClientRect().bottom ?? innerHeight);
    menu.style.maxHeight = `${floor - menu.getBoundingClientRect().top - 8}px`;
  });

  function head(g) {
    const node = document.createElement("div");
    node.className = "sb-group";
    node.innerHTML = '<button class="sb-fold"></button><button class="sb-icon"></button>';
    node.firstChild.onclick = () => { node._g.folds[node._g.id] = node._g.open; rerender(); };
    node.lastChild.onclick = () => { prefs.cards[node._g.id] = !node._g.cards; rerender(); };
    node.firstChild.after(ctx.helpButton());
    return node;
  }
  function updateHead(node, g) {
    node._g = g;
    node.children[1].hidden = g.id !== "need" || !ctx.piledUp();
    const fold = node.firstChild, density = node.lastChild, running = g.panes.filter(isRunning).length;
    fold.setAttribute("aria-expanded", String(g.open));
    ctx.html(fold, `${licon(g.open ? "chevronDown" : "chevron", 14)}${g.icon ? licon(g.icon, 13) : g.id === "snoozed" ? licon("clock", 13) : ""}<span class="l"></span><span class="c acct-badge">${running && g.id !== "run" ? `<i></i>${running} · ` : ""}${g.count || g.panes.length}</span>`);
    fold.lastChild.dataset.s = g.id; // its state's colour; set as data, since a session's id holds its name
    text(fold.querySelector(".l"), g.label);
    fold.disabled = density.hidden = !g.panes.length;
    density.setAttribute("aria-pressed", String(g.cards));
    density.title = density.ariaLabel = `${g.cards ? "Compact rows" : "Show the latest activity"} for ${g.label}`;
    ctx.html(density, licon("rows", 15));
  }

  // A row is one line; a card adds the latest activity and, for Needs you, the answers.
  // Either way the pane's link is .sb-open (ctx.paneLink), and its running sub-agents are listed under it
  // while the switch is on; off, a count beside the age says they are there.
  function row(card) {
    const node = document.createElement("div"), open = document.createElement("a");
    node.className = card ? "sb-card" : "sb-row";
    open.className = "sb-open";
    open.innerHTML = '<span class="sb-logo"><img alt=""></span><span class="t"><b></b><span class="s"></span><span class="sb-acct"></span></span><span class="a"></span><span class="sb-n" role="img"></span>' + (card ? '<p></p><p class="sb-items"></p>' : "");
    node.append(open, Object.assign(document.createElement("div"), { className: "sb-agents" }));
    if (card) {
      const more = Object.assign(document.createElement("button"), { type: "button", className: "sb-more", hidden: true });
      more.onclick = () => { node.classList.toggle("full"); fit(node); };
      open.after(more);
      addAnswers(node);
    }
    return node;
  }
  // A long question shows three lines and More, which unfolds the rest in place (the pane has it all too).
  function fit(node) {
    const items = node.querySelector(".sb-items"), more = node.querySelector(".sb-more"), full = node.classList.contains("full");
    more.hidden = !items.textContent || !full && items.scrollHeight <= items.clientHeight;
    text(more, full ? "Less" : "More");
  }
  // Measured once the cards are in the list, and again when its width changes.
  const fitAll = () => root.querySelectorAll(".sb-card").forEach(fit);
  new ResizeObserver(fitAll).observe(root);
  // A Needs-you card's answer buttons and its Reply composer, for the pane in `node._p`.
  function addAnswers(node) {
    node.insertAdjacentHTML("beforeend", `<div class="sb-prs pr-in"></div><div class="sb-replies"></div><form class="sb-compose" hidden><button type="button" class="sb-icon" aria-label="Cancel" title="Cancel">${licon("x", 15)}</button><button type="submit" class="sb-icon primary" aria-label="Send message" title="Send message">${licon("up", 15)}</button></form>`);
    const form = node.querySelector("form");
    // Pasted images are object URLs (and in-flight fetches): release them with the draft.
    const done = (id) => { drafts.get(id)?.replace([]); drafts.delete(id); if (replyTo === id) replyTo = null; repaint(); };
    form.querySelector("[type=button]").onclick = () => { ctx.notice(); done(node._p.pane_id); }; // the draft, and any offer to send it anyway
    enterSubmits(form, (target) => !!draft()?.editor.contains(target));
    form.onsubmit = async (event) => {
      event.preventDefault();
      const id = node._p.pane_id, value = drafts.get(id);
      // Sent: close the Reply, unless more was typed (or is loading) while it went.
      const segments = value?.segments() || [];
      const why = sendBlock({ sending: ctx.sending, pane: id, loading: !!value?.loading, empty: !segments.length, tooMany: tooManyFiles(segments, value?.max) });
      if (why) ctx.notice(why, 4000);
      else if (await ctx.compose(id, value) && drafts.get(id) === value && !value.segments().length && !value.loading) done(id);
    };
  }
  function updateRow(node, { p, g, card }) {
    markPane(node, p, node.firstChild);
    node.classList.toggle("need", ctx.asks(p));
    node.querySelector("img").alt = p.tool || "tmux";
    // By state the session is context; by session it is the group heading already.
    text(node.querySelector("b"), paneName(p));
    text(node.querySelector(".s"), (!bySession() || g.icon) && sessionOf(p) ? ` · ${sessionOf(p)}` : "");
    ctx.html(node.querySelector(".sb-acct"), ctx.badge(p.pane_id));
    text(node.querySelector(".a"), p.ending || (isSnoozed(p) ? (snoozeRemaining(p) || "snoozed") : age(p)));
    // Needs you is about the question and its answers, so its cards only count sub-agents.
    const agents = liveSubagents(p), badge = node.querySelector(".sb-n"), list = node.querySelector(".sb-agents"), lines = prefs.subagents && g.id !== "need";
    badge.hidden = !agents.length || lines; list.hidden = !agents.length || !lines;
    badge.title = badge.ariaLabel = `${agents.length} sub-agent${agents.length === 1 ? "" : "s"} working`;
    ctx.html(badge, `${licon("bot", 12)}${agents.length}`);
    renderItems(list, list.hidden ? [] : agents, true);
    if (card) {
      markLine(node.querySelector("p"), paneActivity(p), p);
      text(node.querySelector(".sb-items"), needsYou(p) ? questionItems(p.question, ctx.answers(p.question).map((o) => o.option)) : "");
      replies(node, p);
    }
  }

  // The same answers, the same send and the same pending hold as the pane's own question
  // card, its note standing in for Reply; Reply opens a composer that posts to the pane's
  // /compose like its footer. A question about a link leads with Open link.
  function replies(node, p) {
    const answered = ctx.answered(p);
    const options = ctx.answers(needsYou(p) ? p.question : null, p), asks = needsYou(p);
    // Each PR it asks about is a PR row, never a box: that is an answer.
    const asked = asks ? askPrs(p) : [], about = asked.map((pr) => ctx.prEntries.entry(pr, {}));
    reconcile(node.querySelector(".sb-prs"), about, (pr) => pr.url, () => document.createElement("article"), (el, pr) => ctx.prEntries.paint(el, pr, `list ${p.pane_id}`));
    const entry = (link) => about.some((pr) => samePr(link, pr.url));
    const named = asks && askLink(p), links = [...new Map([...named ? [named] : [], ...asked].filter((link) => !entry(link)).map((link) => [link.href.toLowerCase(), link])).values()];
    // A finished turn's first command offer rides every card, Needs you or not (app.js render shows all).
    const offers = ctx.offers(p).slice(0, 1).flatMap((offer) => ["text", "send", "copy"].map((part) => ({ offer, part, option: offer, index: -1 })));
    const snoozed = isSnoozed(p);
    const tail = answered ? [{ note: answered.note }] : snoozed ? [{ wake: true }, { snooze: true }] : needsYou(p) ? [{ reply: true }, { snooze: true }] : [];
    const items = [...links.map((link) => ({ link })), ...options, ...offers, ...(tail[1] ? [{ tail }] : tail)], lead = leadAnswer(options);
    const paint = (box, items) => reconcile(box, items, (o) => o.tail ? "tail" : o.note != null ? "note" : o.reply ? "reply" : o.snooze ? "snooze" : o.wake ? "wake" : o.link ? `link:${o.link.href}` : o.part ? `${o.part}:${o.offer}` : `${o.index}:${o.option}`, (o) => {
      if (o.tail) return Object.assign(document.createElement("span"), { className: "sb-tail" });
      if (o.note != null) return Object.assign(document.createElement("span"), { className: "sb-note", role: "status" });
      if (o.part === "text") return Object.assign(document.createElement("code"), { className: "sb-offer" });
      if (o.link) return ctx.linkPair(o.link.href);
      const button = document.createElement("button");
      button.type = "button";
      button.onclick = () => o.reply ? openReply(node._p.pane_id, node._p.secret) : o.snooze ? ctx.snooze(node._p.pane_id) : o.wake ? ctx.wake(node._p.pane_id) : o.part === "copy" ? ctx.copy(o.offer) : ctx.answer(node._p.pane_id, o.option, o.index, !!o.part || !!o.offer);
      return button;
    }, (el, o) => {
      if (o.tail) return paint(el, o.tail);
      if (o.note != null) return text(el, o.note);
      if (o.part === "text") return text(el, o.offer);
      if (o.link) { text(el.querySelector("a > span"), `${o.link.text || "Open link"} ↗`); el.firstChild.title = o.link.href; return; }
      el._asks = o.option && ctx.asksOf(p, o.part && o.offer); // a suggested reply (no part) answers the question
      const label = o.reply ? "Reply" : o.snooze ? "Snooze" : o.wake ? "Wake" : o.part === "send" ? "Send it" : o.part === "copy" ? "Copy" : o.option;
      el.classList.toggle("sb-quiet", !!(o.reply || o.snooze || o.wake) || o.part === "copy");
      el.classList.toggle("default", o === lead);
      if (o.snooze) ctx.html(el, `${licon("clock", 13)}<span>Snooze</span>`);
      else text(el, label);
      el.title = o.reply || o.snooze || o.wake ? "" : label;
      block(el, o.part === "copy" || o.snooze || o.wake ? "" : answered?.note || sendBlock({ sending: ctx.sending, pane: p.pane_id }));
      el.classList.toggle("picked", !o.reply && !o.snooze && !o.wake && o.part !== "copy" && ctx.picked(p, o));
    });
    paint(node.querySelector(".sb-replies"), items);
    const form = node.querySelector(".sb-compose"); // a secret pane's draft: see app.js pruneDrafts
    form.hidden = replyTo !== p.pane_id || !!p.secret;
    if (form.hidden) return form.querySelector("#side-reply")?.remove();
    if (!form.contains(draft().editor)) form.prepend(draft().editor);
    const segments = draft().segments();
    block(form.querySelector("button[type=submit]"), sendBlock({ sending: ctx.sending, pane: p.pane_id, loading: !!draft()?.loading, empty: !segments.length, tooMany: tooManyFiles(segments, draft().max) }), ctx.composing.has(draft()));
  }
  // On a phone, or at a password prompt, Reply opens the pane: its composer sits above the
  // keyboard (and at a password prompt is the password field), scrolled to the question.
  function openReply(id, secret) {
    const opens = (secret || !ctx.wide()) && id !== ctx.active(), busy = opens && ctx.picking(); // a row pick under way needs its pane
    if (busy) return ctx.notice(busy);
    if (opens) ctx.navigate(id);
    if (id === ctx.active()) { // its own composer is on screen, once a full-screen chat steps aside
      ctx.leaveChatFull();
      const box = document.getElementById(secret ? "secret" : "reply");
      box.focus({ preventScroll: true });
      // Until the keyboard shrinks the pane there may be too little below the question to
      // lift it to the top, so land again once it is up (if still replying to this pane).
      const land = (behavior) => document.getElementById("question").scrollIntoView({ block: "start", behavior });
      window.visualViewport?.addEventListener("resize", () => id === ctx.active() && document.activeElement === box && land("smooth"), { once: true });
      return land("instant");
    }
    replyTo = id;
    compose(id);
    repaint();
    draft().editor.focus();
  }
  // Folded to the rail: every pane the list shows, in its order, each with its state's dot
  // (and, with several accounts, its account's); hovering one shows its card.
  function rail(subset, query) { // the query keeps a search's folds for when it expands
    place(banners, "before", root); // above the rail, out of the list's way
    shown = groups(subset, query, ctx.sort());
    reconcile(root, shown.flatMap((g) => g.panes), (p) => `rail:${p.pane_id}`, () => {
      const b = document.createElement("a");
      b.className = "sb-rail";
      b.innerHTML = '<span class="sb-logo"><img alt=""></span><span class="sb-acct"></span>';
      return b;
    }, (b, p) => {
      markPane(b, p, b);
      const agents = subagentCount(p);
      b.ariaLabel = `${[sessionOf(p), paneName(p)].filter(Boolean).join(" / ")}${agents ? `, ${agents} sub-agent${agents === 1 ? "" : "s"} working` : ""}${ctx.outside(p) ? ", outside filter" : ""}`;
      b.classList.toggle("need", ctx.asks(p));
      b.dataset.state = ctx.asks(p) ? "need" : isRunning(p) ? "run" : "";
      ctx.html(b.lastChild, ctx.badge(p.pane_id));
    });
  }
  // What a row, a card and a rail icon all show of pane `p`; `link` is the part that opens it.
  function markPane(node, p, link) {
    node._p = p;
    ctx.paneLink(link, p.pane_id);
    markEnding(node, p);
    node.classList.toggle("outside", ctx.outside(p)); // needs you, shown though the filter leaves it out
    // On the card for its styling and on its link, which is what assistive tech lands on.
    for (const el of [node, link]) {
      if (p.pane_id === ctx.active()) el.setAttribute("aria-current", "true"); else el.removeAttribute("aria-current");
    }
    markWorking(node.querySelector("img"), p, ctx.logos);
  }

  // The hover card: what the pane overview would tell you, from the same /api/state record
  // and the same helpers, beside the sidebar after a short hover (or keyboard focus).
  // Mouse only: a tap is a navigation, and phones never render this list anyway.
  const card = Object.assign(document.createElement("div"), { id: "side-hover", hidden: true });
  card.setAttribute("role", "tooltip");
  card.innerHTML = '<div class="h"><span class="sb-logo"><img alt=""></span><span><b></b><small></small></span></div><small class="w"></small><span class="sb-acct"></span><span class="badge"></span><p class="x"></p><p class="q"></p><p class="q-cmd"></p><small class="m"></small><small class="k"></small><div class="sb-agents"></div><div class="l"></div>';
  document.body.append(card);
  let hoverOn = null, pending = null, hoverTimer = 0;
  const paneOf = (el) => (el.closest(".sb-row, .sb-card") || el)._p;
  function fill(el) {
    const p = paneOf(el), $c = (sel) => card.querySelector(sel), tasks = records(p.tasks);
    markWorking($c("img"), p, ctx.logos);
    text($c("b"), paneName(p));
    text($c(".h small"), [p.tool, p.model].filter(Boolean).join(" · "));
    text($c(".w"), [sessionOf(p), p.window_name, p.pane_id].filter(Boolean).join(" / "));
    ctx.html($c(".sb-acct"), ctx.badge(p.pane_id));
    $c(".badge").className = `badge ${ctx.badgeOf(p).cls}`;
    text($c(".badge"), [ctx.badgeOf(p).label, since(p)].filter(Boolean).join(" · "));
    markLine($c(".x"), paneHeadline(p), p);
    const asked = needsYou(p) && (p.question?.ask || p.question?.prompt);
    text($c(".q"), asked && asked !== paneHeadline(p) ? asked : "");
    text($c(".q-cmd"), (needsYou(p) && p.question?.context) || "");
    text($c(".m"), paneMeta(p));
    renderItems($c(".sb-agents"), records(p.subagents), true);
    text($c(".k"), tasks.length ? `Tasks ${tasks.filter((t) => t.done).length}/${tasks.length}` : "");
    reconcile($c(".l"), paneLinks(p).slice(0, 2), (l) => l.href, () => document.createElement("small"), (n, l) => text(n, l.detail ? `${l.text} (${l.detail})` : l.text));
  }
  function hover(el) {
    if (el === hoverOn || el === pending) return;
    unhover();
    pending = el;
    hoverTimer = setTimeout(() => {
      pending = null;
      if (!el.isConnected) return;
      hoverOn = el; fill(el); card.hidden = false;
      el.setAttribute("aria-describedby", card.id);
      const r = el.getBoundingClientRect(), h = card.offsetHeight;
      card.style.left = `${document.getElementById("sessions").getBoundingClientRect().right + 8}px`;
      // Below the row's top edge, or flipped up to end at its bottom near the screen's foot.
      card.style.top = `${Math.max(8, r.top + h > innerHeight - 8 ? r.bottom - h : r.top)}px`;
    }, HOVER_MS);
  }
  function unhover() {
    clearTimeout(hoverTimer);
    pending = null;
    hoverOn?.removeAttribute("aria-describedby");
    hoverOn = null; card.hidden = true;
  }
  // The pointer hovers a whole card (answers and composer too); the keyboard lands on its button.
  const target = (e, sel = ".sb-row, .sb-rail, .sb-card") => e.target.closest?.(sel);
  root.addEventListener("pointerover", (e) => { if (e.pointerType === "mouse" && target(e)) hover(target(e)); });
  root.addEventListener("pointerout", (e) => { const el = target(e); if (el && !el.contains(e.relatedTarget)) unhover(); });
  root.addEventListener("focusin", (e) => { const el = target(e, ".sb-rail, .sb-open"); if (el?.matches(":focus-visible")) hover(el); });
  root.addEventListener("focusout", unhover);
  for (const el of [root, wrap]) el.addEventListener("scroll", unhover, { passive: true });
  // The Sessions block sticks at the top of the scroll; a hairline shows once it has.
  const sticky = document.getElementById("sb-sticky");
  wrap.addEventListener("scroll", () => sticky.classList.toggle("stuck", wrap.scrollTop > sticky.offsetTop - wrap.offsetTop - 1 && wrap.scrollTop > 0), { passive: true });
  root.addEventListener("click", unhover);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") unhover(); });
  addEventListener("resize", unhover); // a breakpoint crossing hides the sidebar but not this

  function render(subset, query, filter, more) {
    app.classList.toggle("rail", prefs.rail);
    collapse.title = collapse.ariaLabel = prefs.rail ? "Expand sidebar" : "Collapse sidebar";
    search.title = prefs.rail ? "Search" : "";
    marks(filter, more);
    if (prefs.rail) rail(subset, query); else list(subset, query);
    // Reconciling may have replaced the hovered row (a card that became a row, say).
    if (hoverOn) { if (hoverOn.isConnected) fill(hoverOn); else unhover(); }
  }
  function list(subset, query) {
    shown = groups(subset, query, ctx.sort(), ctx.needing());
    // A folded group still shows the open pane, so the selection never disappears. A pane
    // with offers to tap is a card in any group, as Needs you is.
    const of = (g) => [{ g }, ...g.panes.filter((p) => g.open || p.pane_id === ctx.active()).map((p) => ({ p, g, card: g.cards || ctx.offers(p).length > 0 }))];
    // The banners follow Pinned (always first), else lead.
    const items = shown.flatMap(of);
    items.splice(shown[0]?.id === "pinned" ? of(shown[0]).length : 0, 0, {});
    reconcile(root, items, (i) => i.p ? `${i.card ? "c" : "r"}:${i.p.pane_id}` : i.g ? `g:${i.g.id}` : "banners",
      (i) => i.p ? row(i.card) : i.g ? head(i.g) : banners, (node, i) => i.p ? updateRow(node, i) : i.g && updateHead(node, i.g));
    fitAll();
    const n = subset.reduce((n, p) => n + liveSubagents(p).length, 0);
    subs.setAttribute("aria-pressed", String(prefs.subagents));
    subs.ariaLabel = `${n} sub-agents: ${prefs.subagents ? "hide" : "list"} them under their panes`;
    text(count, subset.length);
    ctx.html(subs, `${n} sub-agent${n === 1 ? "" : "s"} ${licon(prefs.subagents ? "eye" : "eyeOff", 13)}`);
  }
  // The menu's checks, for either layout (a phone draws no sidebar, but has the menu). `more`
  // is the agents present ([tool, count]), the agent filter, the sessions and the session picked.
  function marks(filter, more = picked) {
    filters = filter; picked = more;
    show.mark((v) => !v ? !filter.length : filter.includes(v));
    agents.options({ "": "All agents", ...Object.fromEntries((more.agents || []).map(([t, n]) => [t, `<img src="${esc(ctx.logos[t] || "/tmux-logomark.svg")}" alt="" width="16" height="16">${esc(t)} <small>${n}</small>`])) });
    agents.mark((v) => !v ? !more.agent?.length : more.agent.includes(v));
    sessions.options({ "": "All tmux sessions", ...Object.fromEntries((more.sessions || []).map((s) => [s, esc(s)])) });
    sessions.mark((v) => v === (more.session || ""));
    by.mark((v) => v === prefs.by); by.hidden = oneSession();
    sortBy.mark((v) => v === ctx.sort());
  }
  render.marks = marks;
  render.needs = () => shown.find((g) => g.id === "need")?.panes.map((p) => p.pane_id) || []; // in the order listed, for the N key
  render.picker = picker; // the filter menu: app.js adds the account filter, then these
  render.group = group; // for app.js's own options, the graph's idle pick
  render.views = [by, sortBy];
  render.clearAll = clearAll;
  render.drafts = drafts; render.compose = compose; // for the app's unsent-draft guard on reload, and what comes back after
  // Both layouts' lists call this first: a Reply closes once its pane stops needing you.
  render.answers = { add: addAnswers, update: replies, prune: (subset) => {
    if (replyTo && (!drafts.has(replyTo) || !subset.some((p) => p.pane_id === replyTo && needsYou(p)))) replyTo = null;
  } };
  return render;
}
