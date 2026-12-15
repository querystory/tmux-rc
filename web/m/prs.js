// The Pull requests view (#view=prs): a line for each pull request that comes from the panes
// (/api/prs), to compare at a glance: lines added and removed, what it does beyond that in a
// word, the screen before and after, how long it has waited, the session it came from, and the
// user's one move. The rest are under one folded line that counts them. A tap opens an entry in place. It is kept fresh only while it is on screen.
import { esc } from "/m/pane-model.js";

const GROUPS = [["call", "Your call"], ["ready", "Ready"], ["more", "more"]];
const TONES = { call: "call", ready: "ok", fix: "bad", wait: "wait", notlive: "" };
const POLL_MS = 30000, FIRST_MS = 2000; // the first look takes a few seconds

export const span = (s) => s < 3600 ? `${Math.max(1, Math.floor(s / 60))} min` : s < 172800 ? `${Math.floor(s / 3600)} h` : `${Math.floor(s / 86400)} d`;
const lines = ([added, removed]) => `<b class="pr-add">+${added}</b> <b class="pr-del">−${removed}</b>`;
// What the folded line holds, in counts: finished work in there stays visible as a number.
export function within(prs) {
  const of = (state) => prs.filter((p) => p.state === state).length, [ready, call, idle] = ["ready", "call", "notlive"].map(of);
  return [[ready, "ready"], [call, "your call"], [idle, "not live"], [prs.length - ready - call - idle, "in progress"]].filter(([n]) => n).map(([n, what]) => `${n} ${what}`).join(", ");
}
// What there is to weigh beyond size: qs-review's words, and what the changed files prove.
const WORDS = { Complexity: { lower: "Simpler", higher: "More complex" }, Irreversible: { yes: "Can't be undone" },
  LLM: { cheaper: "AI cost down", costlier: "AI cost up", mixed: "AI cost mixed" }, Performance: { better: "Faster", worse: "Slower", mixed: "Speed mixed" } };
const GOOD = ["Simpler", "AI cost down", "Faster"];
export const chips = (p) => [...(p.impact?.lines || []).flatMap((l) => WORDS[l.name]?.[l.word] || []), ...p.flags];
// How little it touches.
export function footprint({ files, areas }) {
  const named = areas.length > 3 ? [...areas.slice(0, 3), `${areas.length - 3} more`] : areas;
  return `${files} file${files === 1 ? "" : "s"} in ${named.join(", ")}`;
}

// `pane` gives a live agent pane by id; `send` opens the send sheet on one.
export function setupPrs({ request, post, notice, html, text, pane, paneName, paneLink, send, opened }) {
  const card = document.createElement("section"), nodes = new Map(), open = new Set();
  card.className = "prs-view";
  card.innerHTML = `<p class="pr-fresh" role="status"></p><div class="pr-head" aria-hidden="true"><span>State</span><span>Pull request</span><span>Code</span><span>Tests</span><span>Docs</span><span>Impact</span><span>Screen</span><span>Session</span><span>Waited</span></div>${GROUPS.map(([g, title]) =>
    `<details class="pr-group" data-group="${g}"${g === "more" ? "" : " open"} hidden><summary><h3>${title}</h3> <span class="pr-n"></span></summary><div></div></details>`).join("")}<p class="pr-none muted" hidden>No pull requests from your open panes.</p>`;
  const $ = (sel) => card.querySelector(sel);
  let data = null, timer, asking = false, failed = false;

  // The user's one move, where its session is open to make it: each drafts a line in the send sheet.
  const move = (p) => !pane(p.pane) ? null : p.state === "ready" ? ["Merge", `merge ${p.url}`] : p.state === "call" ? ["Ask again", `ask ${p.people.join(" and ")} to review ${p.url} again`] : null;
  const img = (p, side, name, wide) => `<img src="/api/prs/shot?${esc(new URLSearchParams({ repo: p.repo, number: p.number, side, name, ...wide && { wide } }))}" alt="${{ base: "Before", head: "After", diff: "Changed pixels" }[side]}" loading="lazy">`;
  const pair = ([, sides]) => ["base", "head"].filter((side) => sides.includes(side));
  function effects({ impact }) {
    if (!impact) return '<p class="muted">Impact: not reported</p>';
    const quiet = impact.lines.filter((l) => ["none", "same"].includes(l.word));
    return `${impact.lines.filter((l) => !quiet.includes(l)).map((l) => `<p><b>${esc(l.name)}: ${esc(l.word)}</b> ${esc(l.why)}</p>`).join("")}<p class="muted">${esc([...quiet.map((l) => `${l.name}: ${l.word}${l.name === "Irreversible" ? " found" : ""}`), ...impact.older ? ["judged on an older commit"] : []].join(" · "))}</p>`;
  }
  const screens = (p) => p.moved === 0 ? '<p class="muted">No visual change</p>' : `${p.shots.map((shot) =>
    `<details class="pr-shot"><summary><span>${pair(shot).map((side) => img(p, side, shot[0], 1)).join("")}</span>${esc(shot[0].replaceAll("-", " "))}</summary>${shot[1].includes("diff") ? img(p, "diff", shot[0], 1) : ""}</details>`).join("")}${p.moved > p.shots.length ? `<p class="muted">${p.moved - p.shots.length} more screenshots changed</p>` : ""}`;
  function draw(p) {
    const key = p.url, isOpen = open.has(key), live = pane(p.pane), { code, tests, docs, all } = p.size, act = move(p), ended = !live && p.session_id, resumes = ended && p.group !== "more";
    const size = code || all ? lines(code || all) : p.files ? '<span class="muted">no code</span>' : "";
    const row = `<div class="pr-row"><button type="button" class="pr-name" data-act="open" aria-expanded="${isOpen}"><span class="muted"><span class="pr-wide">${esc(p.repo.split("/")[1])}</span>#${p.number}</span> <b>${esc(p.title)}</b></button>
      <span class="pr-meta"><span class="pr-s ${TONES[p.state]}">${esc(data.states[p.state])}</span><span class="pr-code">${size}</span><span class="pr-wide pr-tests">${tests ? lines(tests) : ""}</span><span class="pr-wide pr-docs">${docs ? lines(docs) : ""}</span><span class="pr-wait muted"></span><span class="pr-from">${live ? `${p.listed ? "listed in " : ""}<a data-pane="${esc(p.pane)}">${esc(paneName(live))}</a>` : p.session_id ? "closed" : ""}</span></span>
      ${chips(p).length ? `<span class="pr-chips">${chips(p).map((c) => `<span class="${GOOD.includes(c) ? "good" : ""}">${esc(c)}</span>`).join("")}</span>` : ""}${p.shots[0] ? `<span class="pr-thumb">${pair(p.shots[0]).map((side) => img(p, side, p.shots[0][0])).join("")}</span>` : ""}<span class="pr-do">${resumes ? '<button type="button" data-act="resume">Resume</button>' : act ? `<button type="button" class="${p.state === "ready" ? "primary" : ""}" data-act="send">${act[0]}</button>` : ""}</span></div>`;
    if (!isOpen) return row;
    const others = [["tests", tests], ["docs", docs]].filter(([, n]) => n).map(([kind, n]) => `${kind} ${lines(n)}`).join(", ");
    return `${row}<div class="pr-body"><p><b>${esc(data.states[p.state])}:</b> ${esc(p.why)}</p>${effects(p)}${screens(p)}${p.files ? `<details class="pr-files"><summary>${esc(footprint(p))}${others ? ` · ${others}` : ""}</summary>${p.changed.map(([path, ...n]) => `<p>${esc(path)} ${lines(n)}</p>`).join("")}</details>` : ""}
      <p class="muted">CI: not in this data · <a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.repo)}#${p.number}</a></p>${ended && !resumes ? `<button type="button" data-act="resume">Resume ${p.listed ? "the session that listed it" : "its session"}</button>` : ""}</div>`;
  }
  function tick() { // apart from the markup, so a minute passing redraws no line
    const now = Date.now() / 1000;
    for (const [url, node] of nodes) text(node.querySelector(".pr-wait"), node._pr.since ? span(now - node._pr.since) : "");
    $(".pr-fresh").classList.toggle("late", failed || !!data?.failed || data?.configured === false);
    text($(".pr-fresh"), failed ? "The daemon didn't answer. Trying again…" : !data?.complete ? "Reading the pull requests from your panes…"
      : !data.configured ? "States and sizes need an export of your pull requests: set TMUXRC_PR_EXPORT (docs/design/pull-requests.md)."
        : `${data.failed ? `Not refreshed: ${data.failed}. ` : ""}${data.read_at ? `As of ${span(now - data.read_at)} ago` : ""}`);
  }
  function render() {
    const old = new Map(nodes);
    nodes.clear();
    for (const [group] of data ? GROUPS : []) {
      const list = data.prs.filter((p) => p.group === group), box = $(`[data-group="${group}"]`), into = box.lastElementChild;
      box.hidden = !list.length;
      if (group === "more") text(box.querySelector("h3"), `${list.length} more`);
      text(box.querySelector(".pr-n"), group === "more" ? within(list) : list.length);
      const cards = (box.open ? list : []).map((p) => {
        const node = old.get(p.url) || document.createElement("article");
        nodes.set(p.url, node); node._pr = p;
        html(node, draw(p));
        for (const a of node.querySelectorAll("a[data-pane]")) paneLink(a, p.pane);
        return node;
      });
      if (cards.length !== into.children.length || cards.some((c, i) => c !== into.children[i])) into.replaceChildren(...cards);
    }
    $(".pr-none").hidden = !data?.complete || data.prs.length > 0;
    tick();
    return card;
  }
  async function refresh() {
    clearTimeout(timer);
    if (!card.isConnected || document.hidden || asking) return;
    asking = true;
    try { data = await request("/api/prs"); failed = false; } catch { failed = true; } finally { asking = false; }
    render();
    timer = setTimeout(refresh, data?.complete || failed ? POLL_MS : FIRST_MS);
  }
  document.addEventListener("visibilitychange", refresh);
  card.addEventListener("toggle", () => data && render(), true); // it doesn't bubble
  card.addEventListener("click", async (e) => {
    const button = e.target.closest("[data-act]"), p = button?.closest("article")._pr;
    if (button?.dataset.act === "open") { open.delete(p.url) || open.add(p.url); render(); }
    if (button?.dataset.act === "send") send(pane(p.pane), move(p)[1], p.repo);
    if (button?.dataset.act !== "resume" || button.disabled) return;
    button.disabled = true;
    try { opened((await post("/api/prs/resume", { session_id: p.session_id }, 30000)).pane_id); }
    catch (error) { button.disabled = false; notice(`Couldn't resume that session: ${error.detail || error.message}`); }
  });
  return { card, render, refresh };
}
