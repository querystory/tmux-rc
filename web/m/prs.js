// The Pull requests view (#view=prs): a card for every open PR,
// from /api/prs, in the order someone deciding reads them. It reads GitHub only while it is
// on screen, and says how old what it shows is.
// `card` is the view's body, which app.js places. Each PR keeps its node, and its times are
// set apart from its markup, so a refresh redraws only the cards that changed.
import { esc } from "/m/pane-model.js";

// Group, its heading, and whether it starts folded: asking for a review is no decision, and
// a parked PR is not in flight, so neither stands among the ones that need you.
const GROUPS = [["call", "Decisions waiting on you"], ["ready", "Ready on your word"], ["reviews", "Reviews for you"], ["progress", "In progress"],
  ["unsent", "Not sent for review", true], ["landed", "Recently landed"], ["parked", "Parked", true]];
const FLIGHT = ["call", "ready", "reviews", "progress"]; // what the count chips count
const POLL_MS = 30000, FIRST_MS = 4000; // the first read of every PR lands page by page
const TONES = { "Your call": "call", Ready: "ok", "Needs a fix": "bad", Waiting: "wait", Merged: "done",
  green: "ok", clean: "ok", approved: "ok", red: "bad", "changes requested": "bad", running: "wait", waiting: "wait" };

export const ago = (at, now = Date.now()) => {
  const m = Math.floor((now / 1000 - at) / 60);
  return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 2880 ? `${Math.floor(m / 60)} h ago` : `${Math.floor(m / 1440)} d ago`;
};
const keyOf = (p) => `${p.repo}#${p.number}`;
const ref = (p) => `${p.repo.split("/")[1]}#${p.number}`;
const time = (at, how = "") => `<time data-at="${at}" data-how="${how}"></time>`;
const word = (w) => w === "none" ? '<span class="muted">none</span>' : `<span class="pr-s ${TONES[w] || (w.endsWith(" open") ? "bad" : "")}">${esc(w)}</span>`;
const cell = (name, value, more = "") => `<div class="pr-cell"><span class="pr-k">${name}</span>${word(value)}${more && `<small>${esc(more)}</small>`}</div>`;
const older = (p, bot) => p.stale.includes(bot) ? "older commit" : ""; // its last review is not of what would merge
const code = (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>");
const lines = ([added, gone]) => `<b class="pr-add">+${added}</b> <b class="pr-del">−${gone}</b>`;

// What the filters leave, and how many of each state and repository there are to pick from.
export function slice(prs, { state, repo }) {
  const inRepo = prs.filter((p) => !repo || p.repo === repo);
  const states = {};
  for (const p of inRepo) if (FLIGHT.includes(p.group)) states[p.state] = (states[p.state] || 0) + 1;
  return { shown: inRepo.filter((p) => !state || p.state === state), states,
    repos: [...new Set(prs.map((p) => p.repo))].sort() };
}
// The one line that says what the user must do now.
export function needs(prs) {
  const of = (group) => prs.filter((p) => p.group === group);
  const some = (list) => list.slice(0, 4).map(ref).join(", ") + (list.length > 4 ? ` and ${list.length - 4} more` : "");
  return [["merge", of("ready")], ["decide on", of("call")], ["review", of("reviews")]].filter(([, list]) => list.length).map(([verb, list]) => `${verb} ${some(list)}`).join("; ") || "nothing";
}

// `pane` gives a live agent pane by id; `send` opens the send sheet; `filter` is app.js's
// (the URL's), `pick` changes it.
export function setupPrs({ request, post, licon, notice, html, text, pane, paneName, paneLink, send, opened, filter, pick }) {
  const card = document.createElement("section"), nodes = new Map(), big = new Set(), toggled = new Set();
  card.className = "prs-view";
  card.ariaLabel = "Pull requests";
  card.innerHTML = `<p class="pr-fresh" role="status"></p><p class="pr-needs"></p><div class="pr-filter"></div>${GROUPS.map(([g, title, folded]) =>
    `<details class="pr-group" data-group="${g}"${folded ? "" : " open"}><summary><h3>${title}</h3> <span class="pr-n"></span></summary><div class="pr-head"><span>PR</span><span>Size</span><span>CI</span><span>Copilot</span><span>qs-review</span><span>Review</span></div><div class="pr-cards"></div></details>`).join("")}`;
  const $ = (sel) => card.querySelector(sel);
  const names = (s) => data.states[s]; // the server's words: one per state, everywhere
  let data = null, timer, asking = false, failed = false;

  function session(p) {
    const s = p.session, live = s?.pane && pane(s.pane), opener = p.opener && (p.opener.pane && pane(p.opener.pane) ? paneName(pane(p.opener.pane)) : p.opener.title || "an untitled session");
    const who = !s ? `<span>No session found</span>` : live ? `<a data-pane="${esc(s.pane)}">${licon("terminal", 14)}${esc(paneName(live))}</a>`
      : `<span>${esc(s.title || "Untitled session")} (ended)</span>${s.resumable ? `<button type="button" data-act="resume">${licon("history", 14)}Resume</button>` : ""}`;
    return `<p class="pr-who">${who}${opener ? `<span class="pr-opener">opened by ${esc(opener)}</span>` : ""}${time(p.touched_at, "touched")}</p>`;
  }
  // The send sheet names who it goes to and lets the user change it (app.js, askSend).
  function action(p) {
    if (p.group === "reviews") return `<a class="pr-merge" href="${esc(p.url)}/files" target="_blank" rel="noopener">${licon("external", 14)}Review</a>`;
    if (p.state !== "ready") return `<button type="button" class="pr-merge" data-act="why" aria-disabled="true">Merge</button><small>${esc(p.why.split(":")[0])}</small>`;
    return `<button type="button" class="pr-merge primary" data-act="merge">Merge…</button>`;
  }
  function draw(p) {
    const title = `<a class="pr-ref" href="${esc(p.url)}" target="_blank" rel="noopener">${esc(ref(p))}</a> <b class="pr-title">${esc(p.title)}</b>`;
    const head = `<div class="pr-main">${word(names(p.state))} ${title}${p.mine ? "" : ` <span class="muted">by ${esc(p.author)}</span>`}</div>`;
    if (p.state === "merged") return `${head}<p class="pr-who">${time(p.merged_at, "merged")}</p>`;
    const size = Object.entries(p.size).map(([kind, n]) => `<span>${kind} ${lines(n)}</span>`).join("");
    const shots = p.shots.map((name) => `<button type="button" class="pr-shot" data-act="shot" data-name="${esc(name)}" aria-expanded="${big.has(name)}" aria-label="Screenshot from the description"><img src="/api/prs/shots/${esc(name)}" alt="" loading="lazy"></button>`).join("");
    const pages = p.pages.slice(0, 3).map((g) => `<a href="#view=scratch&open=${encodeURI(g.href)}">${licon("images", 14)}${esc(g.title)}${time(g.at)}</a>`).join("");
    const next = `<p class="pr-next"><b>${p.state === "call" ? "Ask" : p.state === "fix" ? "For its session" : "Next"}:</b> ${esc(p.why[0].toUpperCase() + p.why.slice(1))}</p>`;
    return `${head}<div class="pr-top">${next}${session(p)}</div><a class="pr-cell pr-size" href="${esc(p.url)}/files" target="_blank" rel="noopener" title="${p.files} file${p.files === 1 ? "" : "s"} changed">${size || lines(p.lines)}</a>
      ${cell("CI", p.ci)}${cell("Copilot", p.copilot, older(p, "copilot"))}${cell("qs-review", p.qs, [p.round && `round ${p.round}`, older(p, "qs")].filter(Boolean).join(", "))}${cell("Review", p.review, p.reviewers.join(", "))}
      <div class="pr-notes">${p.what && p.what !== p.title ? `<p><b>What it does:</b> ${code(p.what)}</p>` : ""}${p.test ? `<p><b>Test:</b> ${code(p.test)}</p>` : ""}
      ${shots ? `<div class="pr-shots">${shots}</div>` : ""}${pages ? `<p class="pr-pages">${pages}${p.pages.length > 3 ? `<span class="muted">${p.pages.length - 3} older</span>` : ""}</p>` : ""}</div><div class="pr-act">${action(p)}</div>`;
  }

  function tick() {
    for (const t of card.querySelectorAll("time")) text(t, `${t.dataset.how} ${ago(t.dataset.at)}`.trim());
    const fresh = $(".pr-fresh");
    fresh.classList.toggle("late", failed || !!data?.failed);
    text(fresh, !data ? failed ? "The daemon didn't answer. Trying again…" : "Reading your pull requests from GitHub…"
      : data.failed || failed ? `GitHub didn't answer. Last read ${data.read_at ? ago(data.read_at) : "never"}; trying again.`
        : !data.complete ? `Reading your pull requests from GitHub: ${data.prs.length} so far…` : `Read from GitHub ${ago(data.read_at)}`);
  }
  function render() {
    tick();
    if (!data) return card;
    const { state, repo } = filter(), { shown, states, repos } = slice(data.prs, { state, repo });
    html($(".pr-needs"), data.complete ? `<b>Needs you:</b> ${esc(needs(shown))}.` : "");
    html($(".pr-filter"), `${Object.keys(data.states).filter((s) => states[s] || s === state).map((s) =>
      `<button type="button" class="pr-s ${TONES[names(s)]}" data-act="state" data-state="${s}" aria-pressed="${s === state}">${states[s] || 0} ${esc(names(s))}</button>`).join("")}${repos.length > 1
      ? `<select aria-label="Repository"><option value="">All repositories</option>${repos.map((r) => `<option value="${esc(r)}"${r === repo ? " selected" : ""}>${esc(r.split("/")[1])}</option>`).join("")}</select>` : ""}`);
    const seen = new Set();
    for (const [group, , folded] of GROUPS) {
      const list = shown.filter((p) => p.group === group), box = $(`[data-group="${group}"]`), body = box.querySelector(".pr-cards");
      box.hidden = !list.length;
      text(box.querySelector(".pr-n"), `(${list.length}${group === "landed" ? ", last 48 h" : group === "parked" ? ", untouched for 21 days" : ""})`);
      if (!box.open && folded) { body.replaceChildren(); continue; } // hundreds, drawn once asked for
      const cards = list.map((p) => {
        const key = keyOf(p), node = nodes.get(key) || document.createElement("article");
        nodes.set(key, node); seen.add(key);
        node._pr = p; node.className = `pr-card ${p.state}`;
        html(node, draw(p));
        for (const a of node.querySelectorAll("a[data-pane]")) paneLink(a, a.dataset.pane);
        return node;
      });
      if (cards.length !== body.children.length || cards.some((c, i) => c !== body.children[i])) body.replaceChildren(...cards);
    }
    for (const key of nodes.keys()) if (!seen.has(key)) nodes.delete(key);
    tick();
    return card;
  }
  async function refresh() {
    clearTimeout(timer);
    if (!card.isConnected || document.hidden || asking) return; // nobody is looking: GitHub is left alone
    asking = true;
    try {
      const got = await request(`/api/prs${data ? `?v=${data.version}` : ""}`, {}, 20000);
      data = { ...data, ...got }; failed = false; // an unchanged list is not sent again
    } catch { failed = true; } finally { asking = false; }
    render();
    timer = setTimeout(refresh, data?.complete || failed ? POLL_MS : FIRST_MS);
  }
  setInterval(() => { if (card.isConnected) tick(); }, 10000);
  document.addEventListener("visibilitychange", refresh);

  card.addEventListener("toggle", (e) => { if (e.target.matches?.(".pr-group")) render(); }, true); // toggle doesn't bubble
  card.addEventListener("change", (e) => { if (e.target.matches("select")) pick({ repo: e.target.value || null }); });
  card.addEventListener("click", async (e) => {
    const button = e.target.closest("[data-act]"), p = button?.closest(".pr-card")?._pr;
    if (!button) return;
    const act = button.dataset.act;
    if (act === "state") pick({ state: filter().state === button.dataset.state ? null : button.dataset.state });
    if (act === "shot") { const open = big.has(button.dataset.name); big[open ? "delete" : "add"](button.dataset.name); button.setAttribute("aria-expanded", !open); }
    if (act === "why") notice(`${ref(p)} can't merge yet: ${p.why}.`, 6000);
    if (act === "merge") send(p.session?.pane, `merge ${p.url}`, p.repo);
    if (act !== "resume" || button.disabled) return;
    button.disabled = true;
    try { opened((await post("/api/prs/resume", { session_id: p.session.session_id }, 30000)).pane_id); }
    catch (error) { notice(`Couldn't resume that session: ${error.message}`); button.disabled = false; }
  });
  return { card, render, refresh };
}
