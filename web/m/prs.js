// The Pull requests view (#view=prs): what the user can act on as full cards (a screenshot, how
// much it changes and where, Merge), and every other open PR under a folded line, from
// /api/prs. A PR is on the page once. It reads GitHub only while it is on screen, and says how
// old what it shows is.
// `card` is the view's body, which app.js places. Each PR keeps its node, and its times are
// set apart from its markup, so a refresh redraws only the cards that changed.
import { esc } from "/m/pane-model.js";

// Group and heading. Those in OPEN are the user's move, as cards; the rest start folded, as
// rows: asking for a review is no decision, and counted as one it buried the real ones.
const GROUPS = [["call", "Your call"], ["ready", "Ready"], ["reviews", "Reviews for you"], ["fix", "Needs a fix"], ["wait", "Waiting"],
  ["unsent", "Not sent for review"], ["drafts", "Drafts"], ["landed", "Recently landed"], ["parked", "Parked"]];
const OPEN = ["call", "ready"], FIRST = 10; // cards shown before "Show the other N"
const NOTE = { landed: "last 48 h", parked: "untouched for 21 days" };
const POLL_MS = 30000, FIRST_MS = 4000; // the first read of every PR lands page by page
const TONES = { call: "call", ready: "ok", fix: "bad", wait: "wait", merged: "done" };

export const ago = (at, now = Date.now()) => {
  const m = Math.floor((now / 1000 - at) / 60);
  return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 2880 ? `${Math.floor(m / 60)} h ago` : `${Math.floor(m / 1440)} d ago`;
};
const keyOf = (p) => `${p.repo}#${p.number}`;
const ref = (p) => `${p.repo.split("/")[1]}#${p.number}`;
const time = (at, how = "") => `<time data-at="${at}" data-how="${how}"></time>`;
const code = (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>");
const several = (n, what) => `${n} ${what}${n === 1 ? "" : "s"}`;
const join = (list) => list.length > 1 ? `${list.slice(0, -1).join(", ")} and ${list.at(-1)}` : list.join("");

// Net lines of a kind: what it leaves more, or less, of. A reduction stands out.
export const net = ([added, removed]) => added > removed ? `+${added - removed}` : added < removed ? `−${removed - added}` : "±0";
const lines = (p, kind) => `<b class="${p.size[kind][0] < p.size[kind][1] ? "pr-less" : ""}">${net(p.size[kind])}</b>`;
// How much, and how little it touches.
export function footprint({ files, counted, areas }) {
  const named = areas.slice(0, 3), more = areas.length - named.length;
  return `${several(files, "file")} in ${join(more ? [...named, `${more} more`] : named)}${counted < files ? ` (the first ${counted} read)` : ""}`;
}
// What the filters leave, and how many of each state and repository there are to pick from.
export function slice(prs, { state, repo }) {
  const inRepo = prs.filter((p) => !repo || p.repo === repo), states = {};
  for (const p of inRepo) if (["call", "ready", "fix", "wait"].includes(p.group)) states[p.state] = (states[p.state] || 0) + 1;
  return { shown: inRepo.filter((p) => !state || p.state === state), states, repos: [...new Set(prs.map((p) => p.repo))].sort() };
}
// The one line that says what the user must do now.
export function needs(prs) {
  return [["to decide", "call"], ["to merge", "ready"], ["to review", "reviews"]].map(([verb, group]) => [prs.filter((p) => p.group === group).length, verb])
    .filter(([n]) => n).map(([n, verb]) => `${n} ${verb}`).join(", ") || "nothing";
}

// `pane` gives a live agent pane by id; `send` opens the send sheet; `filter` is app.js's
// (the URL's), `pick` changes it.
export function setupPrs({ request, post, licon, notice, html, text, pane, paneName, paneLink, send, opened, filter, pick }) {
  const card = document.createElement("section"), nodes = new Map(), files = new Map();
  const open = new Set(), big = new Set(), all = new Set(); // rows opened, screenshots opened, groups shown whole
  card.className = "prs-view";
  card.ariaLabel = "Pull requests";
  card.innerHTML = `<p class="pr-needs"></p><div class="pr-filter"></div><p class="pr-fresh" role="status"></p>${GROUPS.map(([g, title]) =>
    `<details class="pr-group" data-group="${g}"${OPEN.includes(g) ? " open" : ""}><summary><h3>${title}</h3> <span class="pr-n"></span></summary><div class="pr-cards"></div><button type="button" class="pr-more" data-act="all" hidden></button></details>`).join("")}`;
  const $ = (sel) => card.querySelector(sel);
  const names = (s) => data.states[s]; // the server's words: one per state, everywhere
  let data = null, timer, asking = false, failed = false, sliced = "";

  const chip = (s) => `<span class="pr-s ${TONES[s]}">${esc(names(s))}</span>`;
  const img = (name, alt) => `<img src="/api/prs/shots/${esc(name)}" alt="${esc(alt)}" loading="lazy">`;
  const side = (shot, which, label) => shot[which] ? `<span class="pr-side">${img(shot[which], `${label}: ${shot.name}`)}<small>${label}</small></span>` : "";
  // What qs-review says the change does beyond its code; no path proves any of it.
  function impact({ impact: said }) {
    if (!said) return '<p class="pr-quiet">Irreversible, cost or speed effects: not checked</p>';
    const some = said.lines.filter((l) => l.word !== "none"), none = said.lines.filter((l) => l.word === "none");
    return `<div class="pr-impact">${some.map((l) => `<p${l.where ? ` title="${esc(l.where)}"` : ""}><b>${esc(l.name)}: ${esc(l.word)}</b> ${esc(l.why)}</p>`).join("")}${none.length
      ? `<p class="pr-quiet">${none.map((l) => `${esc(l.name)}: none${l.name === "Irreversible" ? " found" : ""}`).join(" · ")}</p>` : ""}${said.older ? '<p class="pr-quiet">Judged on an older commit</p>' : ""}</div>`;
  }
  // CI's own before and after where it shot the app; else what the author put in the body,
  // named as theirs, since nothing says it shows all that moved.
  function shots(p) {
    if (!p.shots) return "";
    const { by, count, images } = p.shots, shown = all.has(keyOf(p)) ? images : images.slice(0, 1);
    if (!images.length) return `<p class="pr-quiet">${count ? `${several(count, "screenshot")} changed; CI kept no images` : "No visual change"}</p>`;
    const figures = shown.map((s) => { const name = s.after || s.before, wide = big.has(name);
      return `<figure><button type="button" class="pr-shot" data-act="shot" data-name="${esc(name)}" aria-expanded="${wide}" aria-label="${wide ? "Close" : "Open"} the screenshot">${by === "ci"
        ? side(s, "before", "Before") + side(s, "after", "After") + (wide ? side(s, "diff", "Changed pixels") : "") : `<span class="pr-side">${img(name, "The author's screenshot")}</span>`}</button><figcaption>${by === "ci" ? esc(`${s.name.replaceAll("-", " ")}, ${s.change}`) : "The author's screenshot"}</figcaption></figure>`; }).join("");
    return `<div class="pr-shots">${figures}</div>${images.length > shown.length ? `<button type="button" class="pr-link" data-act="shots">${count - shown.length} more ${by === "ci" ? "changed" : "from the author"}</button>` : ""}`;
  }
  function session(p) {
    const s = p.session, live = s?.pane && pane(s.pane), opener = p.opener && (p.opener.pane && pane(p.opener.pane) ? paneName(pane(p.opener.pane)) : p.opener.title || "an untitled session");
    const who = !s ? "No session found" : live ? `<a data-pane="${esc(s.pane)}">${licon("terminal", 14)}${esc(paneName(live))}</a>`
      : s.resumable ? `<button type="button" data-act="resume" title="That session ended: resume it in a new window">${licon("history", 14)}Resume ${esc(s.title || "its session")}</button>` : `${esc(s.title || "Its session")} (ended)`;
    return `${who}${opener ? `<span>opened by ${esc(opener)}</span>` : ""}${time(p.touched_at)}`;
  }
  // The files stay closed: the user judges what a PR does, not its code.
  function changed(p) {
    const key = keyOf(p), list = files.get(key);
    const rows = list && list.map((f, i) => { const name = `<span class="pr-path">${esc(f.path)}</span> <b class="pr-add">+${f.added}</b> <b class="pr-del">−${f.removed}</b>`;
      return f.diff ? `<details><summary>${name}</summary><pre>${f.diff.split("\n").map((l) => `<span class="${{ "+": "pr-add", "-": "pr-del", "@": "pr-hunk" }[l[0]] || ""}">${esc(l)}</span>`).join("\n")}</pre>${f.more ? `<p class="pr-quiet">${several(f.more, "more line")}</p>` : ""}</details>` : `<p>${name}</p>`; }).join("");
    return `<button type="button" class="pr-link" data-act="files" aria-expanded="${!!list}">${several(p.files, "file")}</button>${rows ? `<div class="pr-files">${rows}</div>` : ""}`;
  }
  function body(p) {
    const size = Object.keys(p.size), checks = [["CI", p.ci], ["Copilot", p.copilot], ["qs-review", p.qs, p.round && `round ${p.round}`], ["", p.review, p.reviewers.length && `by ${join(p.reviewers)}`]]
      .map(([who, word, more], i) => { const old = p.stale.includes(["", "copilot", "qs"][i]); return word === "none" && !old ? "" : [who, old && word === "none" ? "older commit" : word, more].filter(Boolean).join(" "); }).filter(Boolean);
    const others = ["tests", "docs"].filter((k) => size.includes(k)).map((k) => `${k} ${net(p.size[k])}`);
    const pages = p.pages.slice(0, 3).map((g) => `<a href="#view=scratch&open=${encodeURI(g.href)}">${licon("images", 14)}${esc(g.title)}${time(g.at)}</a>`).join("");
    const ready = p.group === "ready" || (p.group === "parked" && p.state === "ready");
    return `<p class="pr-size">${size.includes("code") ? `${lines(p, "code")} lines of code` : "<b>No code</b>"}${others.length ? `, ${others.join(", ")}` : ""}<br>${esc(footprint(p))}</p>
      ${p.flags.length ? `<p class="pr-flags">${p.flags.map((f) => `<span>${esc(f)}</span>`).join("")}</p>` : ""}
      ${impact(p)}${shots(p)}
      ${ready ? "" : `<p><b>${p.state === "call" ? "Ask" : "Next"}:</b> ${esc(p.why[0].toUpperCase() + p.why.slice(1))}</p>`}
      ${p.what && p.what !== p.title ? `<p>${code(p.what)}</p>` : ""}${p.test ? `<p><b>Test:</b> ${code(p.test)}</p>` : ""}
      <div class="pr-act">${ready ? `<button type="button" class="primary" data-act="merge">Merge…</button>` : ""}<span class="pr-who">${session(p)}</span></div>
      ${pages ? `<p class="pr-who">${pages}</p>` : ""}
      <p class="pr-quiet">${esc(checks.join(" · "))}${p.why.includes("behind") ? " · behind its base" : ""}</p>
      <div class="pr-more-of">${changed(p)}<a href="${esc(p.url)}" target="_blank" rel="noopener">Code on GitHub</a></div>`;
  }
  const title = (p) => `<b class="pr-title">${esc(p.title)}</b> <span class="pr-ref">${esc(ref(p))}${p.mine ? "" : ` by ${esc(p.author)}`}</span>`;
  function draw(p, full) {
    if (p.state === "merged") return `<a class="pr-row" href="${esc(p.url)}" target="_blank" rel="noopener"><span class="pr-name">${title(p)}</span>${time(p.merged_at)}</a>`;
    if (full) return `<p class="pr-name">${chip(p.state)} ${title(p)}</p>${body(p)}`;
    const isOpen = open.has(keyOf(p)), thumb = p.shots?.images[0], size = p.size.code ? `<span>${lines(p, "code")} lines</span>` : '<span class="muted">no code</span>';
    return `<button type="button" class="pr-row" data-act="open" aria-expanded="${isOpen}"><span class="pr-name">${p.group === "parked" ? `${chip(p.state)} ` : ""}${title(p)}</span><span class="pr-meta">${size}${p.flags.map((f) => `<span class="pr-flag">${esc(f)}</span>`).join("")}</span>${thumb && !isOpen ? img(thumb.after || thumb.before, "") : ""}</button>${isOpen ? `<div class="pr-body">${body(p)}</div>` : ""}`;
  }

  function tick() {
    for (const t of card.querySelectorAll("time")) text(t, ago(t.dataset.at));
    const fresh = $(".pr-fresh");
    fresh.classList.toggle("late", failed || !!data?.failed);
    text(fresh, !data ? failed ? "The daemon didn't answer. Trying again…" : "Reading your pull requests from GitHub…"
      : data.failed || failed ? `GitHub didn't answer. Last read ${data.read_at ? ago(data.read_at) : "never"}; trying again.`
        : !data.complete ? `Reading your pull requests from GitHub: ${data.prs.length} so far…` : `Read ${ago(data.read_at)}`);
  }
  function render() {
    tick();
    if (!data) return card;
    const { state, repo } = filter(), { shown, states, repos } = slice(data.prs, { state, repo });
    html($(".pr-needs"), data.complete ? `<b>Needs you:</b> ${esc(needs(shown))}` : "");
    html($(".pr-filter"), `${Object.keys(data.states).filter((s) => states[s] || s === state).map((s) =>
      `<button type="button" class="pr-s ${TONES[s]}" data-act="state" data-state="${s}" aria-pressed="${s === state}">${states[s] || 0} ${esc(names(s))}</button>`).join("")}${repos.length > 1
      ? `<select aria-label="Repository"><option value="">All repositories</option>${repos.map((r) => `<option value="${esc(r)}"${r === repo ? " selected" : ""}>${esc(r.split("/")[1])}</option>`).join("")}</select>` : ""}`);
    // A state picked is what the user came for: its groups open.
    const opens = sliced !== (state || "") && GROUPS.map(([g]) => [g, OPEN.includes(g) || (!!state && g === state)]);
    sliced = state || "";
    const seen = new Set();
    for (const [group] of GROUPS) {
      const list = shown.filter((p) => p.group === group), box = $(`[data-group="${group}"]`), into = box.querySelector(".pr-cards"), more = box.querySelector(".pr-more");
      if (opens) box.open = opens.find(([g]) => g === group)[1];
      box.hidden = !list.length;
      text(box.querySelector(".pr-n"), [list.length, NOTE[group]].filter(Boolean).join(", "));
      const full = OPEN.includes(group), cut = full && !all.has(group) ? list.slice(0, FIRST) : list;
      more.hidden = cut.length === list.length;
      text(more, `Show the other ${list.length - cut.length}`);
      if (!box.open) { into.replaceChildren(); continue; } // hundreds, drawn once asked for
      const cards = cut.map((p) => {
        const key = keyOf(p), node = nodes.get(key) || document.createElement("article");
        nodes.set(key, node); seen.add(key);
        node._pr = p; node.className = `pr-card ${full ? "full" : "slim"}`;
        html(node, draw(p, full));
        for (const a of node.querySelectorAll("a[data-pane]")) paneLink(a, a.dataset.pane);
        return node;
      });
      if (cards.length !== into.children.length || cards.some((c, i) => c !== into.children[i])) into.replaceChildren(...cards);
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

  const flip = (set, key) => set.delete(key) || set.add(key);
  const acts = {
    state: (b) => pick({ state: filter().state === b.dataset.state ? null : b.dataset.state }),
    all: (b) => { all.add(b.closest(".pr-group").dataset.group); render(); },
    open: (_, p) => { flip(open, keyOf(p)); render(); },
    shot: (b) => { flip(big, b.dataset.name); render(); },
    shots: (_, p) => { all.add(keyOf(p)); render(); },
    merge: (_, p) => send(p.session?.pane, `merge ${p.url}`, p.repo),
    files: async (_, p) => {
      if (!files.delete(keyOf(p))) files.set(keyOf(p), (await request(`/api/prs/files?repo=${encodeURIComponent(p.repo)}&number=${p.number}`, {}, 25000)).files);
      render();
    },
    resume: async (_, p) => opened((await post("/api/prs/resume", { session_id: p.session.session_id }, 30000)).pane_id),
  };
  card.addEventListener("toggle", (e) => { if (e.target.matches?.(".pr-group")) render(); }, true); // toggle doesn't bubble
  card.addEventListener("change", (e) => { if (e.target.matches("select")) pick({ repo: e.target.value || null }); });
  card.addEventListener("click", async (e) => {
    const button = e.target.closest("[data-act]");
    if (!button || button.disabled) return;
    const act = button.dataset.act;
    button.disabled = ["files", "resume"].includes(act); // asks the server: once
    try { await acts[act](button, button.closest(".pr-card")?._pr); }
    catch (error) { notice(act === "resume" ? `Couldn't resume that session: ${error.detail || error.message}` : `Couldn't read its files: ${error.detail || error.message}`); }
    button.disabled = false;
  });
  return { card, render, refresh };
}
