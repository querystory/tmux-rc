// Moving sessions (docs/design/agent-accounts.md): what the pane menu's one-session sheet
// (app.js, Move to another account) and the several-at-once sheet here both use, then that sheet. It opens
// from a full account's usage card: tick its sessions, choose where they go, watch each row.
// Nothing is ticked for you, nothing moves before the last tap, and an old pane is exited
// only by its own button.
import { block } from "/m/composer.js";
import { FILTERS, esc, isRunning, markWorking, newestFirst, paneHeadline, paneName, sessionOf, since } from "/m/pane-model.js";

export const OTHER_AGENT = { claude: "codex", codex: "claude" }, AGENT = { claude: ["Claude Code", "Anthropic"], codex: ["Codex", "OpenAI"], antigravity: ["Antigravity", "Google"] };
// What crosses to the other vendor, for both sheets' consent step.
// Worded as handoff.js's Full transcript note: the new agent may read the original transcript.
export const carries = (to) => {
  const [name, vendor] = AGENT[to];
  return `Messages carry over word for word; tool calls and their output as notes, each cut to 4,000 characters; reasoning stays behind.${to === "claude" ? " A long conversation keeps its first request and the newest turns that fit, and a very long turn only its start." : " What Claude Code already compacted goes as its summary, not word for word."} The git branch and the names of uncommitted files go too. ${name} is told where the full transcript is and may search it right away, so uncut output and any saved reasoning it reads there also go to ${vendor}.`;
};
// No status means no answer at all: the server may have done it, so never just "could not".
export const failure = (what, maybe, error) => error.status === undefined ? `Connection lost; ${maybe}` : `${what}: ${error.detail || error.message}`;
export const MAYBE_MOVED = "the move may have completed. Look for its new window before trying again.";
// The requests. `look` names the session a pane runs now, which the other two are bound to: from Expunge's preview or, for
// another vendor, the handoff options, whose agent process and account (`bound`) also hold a move to the copy consented to.
export const bound = ({ agent_token, source_account }) => ({ agent_token, source_account });
export const mover = ({ request, post, paneUrl, slow }) => ({
  look: (pane, timeout, across) => request(`${paneUrl(pane.pane_id, across ? "handoff/options" : "expunge")}?birth=${encodeURIComponent(pane.birth ?? "")}`, {}, timeout),
  move: (pane, session_id, to, flags) => post(paneUrl(pane.pane_id, "move"), { dir: to.dir, birth: pane.birth, session_id, ...to.provider !== pane.tool && { agent: to.provider }, ...flags }, slow),
  exit: (pane, session_id) => post(paneUrl(pane.pane_id, "exit"), { birth: pane.birth, session_id }),
});

// One at a time, each row keeping its own outcome: a failure is said on its row and the rest go on.
export async function moveAll(rows, move, name, stopping, draw) {
  for (const r of rows) {
    if (!r.why) { // else refused before the line began, which a stop does not hide
      if (stopping()) continue;
      r.now = "moving"; draw();
      try { r.opened = (await move(r)).pane_id; } catch (e) {
        r.why = e.copied ? `Not moved: ${name} already has an older copy, from ${since({ state_since: e.copied })} ago. Move it from its own pane to replace${e.resumable ? " or resume" : ""} that copy.` : failure("Not moved", MAYBE_MOVED, e);
      }
    }
    r.now = r.why ? "refused" : "moved"; draw();
  }
}

const count = (k) => `${k} session${k === 1 ? "" : "s"}`;
const KEEP = "The old panes keep running until you exit them.";

export function setupMoves({ dialog, agent, accounts, panes, usage, states, licon, logos, bytes, slow, notice, go }) {
  const [title, shut, back, body, foot] = ["h2", "#close-moves", "#moves-back", ".panel-body", ".mv-foot"].map((s) => dialog.querySelector(s));
  // The list's sections, every one of them: the stuck first, those a move cuts mid-turn last.
  const order = ["blocked", ...Object.keys(states).filter((s) => !["blocked", "working"].includes(s)), "working"];
  let from, to, targets, rows = [], list = [], step = 0, exits = 0, running = false, stopping = false;
  const mine = (p) => panes().filter((q) => q.tool === p.provider && p.panes.includes(q.pane_id) && !q.ending);
  // Offered while the agent has another signed-in account, and this one sessions to move.
  const offered = (p) => { const [first] = p ? mine(p) : []; return !!first && accounts.moveTargets(first).length > 0; };
  const vendor = () => to && to.provider !== from.provider && AGENT[to.provider][1];
  const midTurn = (on) => { const k = on.filter((r) => isRunning(r.pane)).length; return k ? `${k === 1 ? "1 is" : `${k} are`} working: ${k === 1 ? "its copy stops" : "their copies stop"} mid-turn.` : ""; };
  // An account's room is its fullest window's; one on the same login has none to offer.
  const room = (p) => {
    const w = usage().filter((a) => a.dirs?.includes(p.dir)).flatMap((a) => a.windows || []); // every quota's row (Antigravity has one per family)
    return [from.same_as?.includes(p.dir) ? `Same login as ${from.name}` : w?.length && `${Math.round(Math.max(...w.map((x) => x.pct)))}% used`, p.provider !== from.provider && AGENT[p.provider][1]].filter(Boolean).join(" · ");
  };

  // The foot: a line of what to expect, the reason a button can't go yet, and the one button.
  const footer = (act, label, text = "", kind = "primary") => `<p>${text}</p><p class="why" role="status" data-why-line></p><button type="button" class="${kind}" data-act="${act}">${label}</button>`;
  function sheet(heading, content, below, onBack) {
    step++;
    title.innerHTML = heading; body.innerHTML = content; foot.innerHTML = below;
    dialog.scrollTop = body.scrollTop = 0; body.inert = false;
    back.hidden = !onBack; back.onclick = onBack;
    body.querySelectorAll("img[data-i]").forEach((img) => markWorking(img, rows[img.dataset.i].pane, logos));
    if (!dialog.open) dialog.showModal();
    dialog.focus({ preventScroll: true });
  }
  const note = (text) => { foot.querySelector("p").textContent = text; why(""); };
  const why = (text) => { foot.querySelector("[data-why-line]").textContent = text; }; // where a greyed button's reason shows too (app.js)
  const logo = (r) => `<img data-i="${rows.indexOf(r)}" alt="">`;
  const words = (r, small) => `<span><b>${esc(paneName(r.pane))}</b><small>${esc(small)}</small></span>`;
  const where = (r, more) => [sessionOf(r.pane), more].filter(Boolean).join(" · ");
  const refused = (r) => `<div class="mv-s refused">${licon("circleAlert")}${words(r, r.why)}</div>`;

  function pick() {
    sheet(`Move from ${accounts.chip(from)}`, order.map((state) => {
      const of = rows.filter((r) => r.state === state);
      return of.length ? `<div class="mv-group"><span>${states[state]}</span><span class="acct-badge" data-s="${state}">${of.length}</span><button type="button" data-all="${state}"></button></div>
        ${state === "working" ? '<p class="mv-note">Moving one copies it mid-turn. The old pane carries on.</p>' : ""}
        ${of.map((r) => `<label class="mv-s" data-s="${state}"><input type="checkbox" data-i="${rows.indexOf(r)}">${logo(r)}${words(r, where(r, paneHeadline(r.pane)))}<time>${isRunning(r.pane) ? "now" : since(r.pane)}</time></label>`).join("")}` : "";
    }).join(""), `<h3>Move to</h3><div class="acct-pick" role="group" aria-label="Move to">${targets.map((p, i) => `<button type="button" data-to="${i}" style="--a:var(--acct-${p.color})" title="${esc(p.sub)}"><i class="acct-dot"></i><span><strong>${esc(p.name)}</strong><small>${esc(room(p))}</small></span></button>`).join("")}</div>${footer("move", "Move")}`);
    paint();
  }
  const group = (state) => rows.filter((r) => r.state === state);
  function paint() {
    const on = rows.filter((r) => r.on), n = count(on.length), button = foot.querySelector("[data-act]");
    body.querySelectorAll("input").forEach((i) => { i.checked = rows[i.dataset.i].on; });
    body.querySelectorAll("[data-all]").forEach((b) => { b.textContent = group(b.dataset.all).every((r) => r.on) ? "Select none" : "Select all"; });
    foot.querySelectorAll("[data-to]").forEach((b) => b.setAttribute("aria-pressed", String(targets[b.dataset.to] === to)));
    note(vendor() ? `Next you see what goes to ${vendor()}. ${midTurn(on)}` : midTurn(on) || KEEP);
    button.textContent = !on.length ? "Move" : !to ? `Move ${n}` : vendor() ? `Review ${n} to send` : `Move ${n} to ${to.name}`;
    block(button, !on.length ? "Tick the sessions to move first." : !to ? `Choose ${new Intl.ListFormat("en", { type: "disjunction" }).format(targets.map((p) => p.name))} first.` : "");
  }
  // The go: name each ticked pane's session now, so what moves is what was chosen however long the line is.
  async function start(button) {
    list = rows.filter((r) => r.on);
    body.inert = true; block(button, "Reading the sessions you ticked."); button.textContent = "Checking…";
    const asked = step;
    await Promise.all(list.map(async (r) => {
      r.why = "";
      try { Object.assign(r, { session_id: null }, await agent.look(r.pane, slow, !!vendor())); } catch (e) { r.why = failure("Not moved", "nothing was moved.", e); }
      if (!r.why && !r.session_id) r.why = "Not moved: this window has no saved conversation.";
    }));
    if (asked !== step || !dialog.open) return; // closed meanwhile: nothing starts behind it
    if (vendor() && list.some((r) => !r.why)) consent(); else run();
  }
  // To the other vendor: nothing is sent before this names every conversation that goes.
  function consent() {
    const ok = list.filter((r) => !r.why), one = ok.length === 1, name = AGENT[to.provider][0];
    sheet(`Send ${count(ok.length)} to ${vendor()}?`, `<p>Sends ${one ? "this conversation" : `these ${ok.length} conversations`}, tool output included, from ${AGENT[from.provider][1]} to ${vendor()}, and resumes ${one ? "it" : "each"} in ${name}${to.name === name ? "" : ` on ${esc(to.name)}`} in a new window.</p>
      ${list.map((r) => r.why ? refused(r) : `<div class="mv-s">${logo(r)}${words(r, where(r, isRunning(r.pane) && "working, copied mid-turn"))}<time>${r.size == null ? "" : bytes(r.size)}</time></div>`).join("")}`,
      footer("send", `Send to ${vendor()} and start`, `${carries(to.provider)} ${KEEP}`), pick);
  }
  const result = (r, i) => r.now === "refused" ? refused(r)
    : r.now === "moving" ? `<div class="mv-s"><i class="mv-spin"></i>${words(r, "Moving…")}</div>`
    : r.now !== "moved" ? `<div class="mv-s later">${licon("circle")}${words(r, running ? "Not started" : "Not moved: you stopped first")}</div>`
    : running ? `<div class="mv-s moved">${licon("check")}${words(r, "Moved")}</div>`
    : `<div class="mv-s moved">${licon("check")}<button type="button" class="mv-open" data-open="${i}">${words(r, "Moved · go to its new window")}${licon("chevron", 16)}</button>
      <div class="mv-old">${r.left || `<button type="button" data-exit="${i}"${r.leaving ? ' aria-disabled="true" data-why="Typing /exit in the old pane."' : ""}>${r.leaving ? "Exiting…" : "Exit the old pane"}</button>`}${r.stays ? `<small>${esc(r.stays)}</small>` : ""}</div></div>`;
  // A redraw keeps the focus on its button, or on the row's other one once an exit is done.
  const draw = () => {
    const was = body.contains(document.activeElement) ? document.activeElement.dataset : {};
    body.innerHTML = list.map(result).join("");
    body.querySelector(".mv-spin")?.parentNode.scrollIntoView({ block: "nearest" });
    (body.querySelector(`[data-exit="${was.exit}"]`) || body.querySelector(`[data-open="${was.open ?? was.exit}"]`))?.focus({ preventScroll: true });
  };
  async function run() {
    if (running) return;
    running = true; stopping = false;
    list.forEach((r) => { r.now = "later"; });
    sheet(`Moving ${count(list.length)} to ${esc(to.name)}`, "", footer("stop", "Stop after this one", "One at a time. Keep this open until it is done.", ""));
    draw();
    await moveAll(list, (r) => agent.move(r.pane, r.session_id, to, vendor() ? bound(r) : {}), to.name, () => stopping, draw);
    running = false;
    const ok = list.filter((r) => r.now === "moved").length;
    sheet(ok === list.length ? `${count(ok)} moved to ${esc(to.name)}` : `${ok} of ${list.length} moved to ${esc(to.name)}`, "", footer("done", "Done"));
    settled();
  }
  // The results, and which old panes will carry on by themselves beside their copies.
  function settled() {
    draw();
    const back = list.filter((r) => r.now === "moved" && !r.left && r.state === "blocked"), at = new Set(back.map((r) => r.pane.resets));
    note(`${KEEP}${back.length ? ` ${back.length === 1 ? "1 was" : `${back.length} were`} quota blocked and will carry on by ${back.length === 1 ? "itself" : "themselves"}${at.size === 1 && back[0].pane.resets ? ` (resets ${back[0].pane.resets})` : ""}.` : ""}`);
  }
  async function exit(r) {
    exits++; r.leaving = true; r.stays = ""; settled();
    try { await agent.exit(r.pane, r.session_id); r.left = "Typed /exit in the old pane"; } catch (e) { r.stays = failure("Old pane not exited", "the old pane may have exited.", e); }
    exits--; r.leaving = false; settled();
    if (r.stays) why(`${paneName(r.pane)}: ${r.stays}`); // also where a screen reader hears it: the row was just redrawn
    if (r.stays && !dialog.open) dialog.showModal(); // closed by the browser meanwhile: the row still says why
  }
  // The sheet stays while a request is out: its row is where the answer shows.
  const held = () => stopping && running ? "One is still being moved. Close this once it is done." : running ? "One is being moved. Stop after it, then close." : exits ? "Still typing /exit in an old pane. Close this once it has answered." : "";
  const close = () => { const reason = held(); if (reason) why(reason); else dialog.close(); return !reason; };
  shut.onclick = close;
  dialog.addEventListener("cancel", (e) => { if (held()) { e.preventDefault(); close(); } });
  body.onchange = (e) => { rows[e.target.dataset.i].on = e.target.checked; paint(); };
  dialog.addEventListener("click", (e) => {
    const b = e.target.closest(".panel-body button, .mv-foot button"), d = b?.dataset;
    if (!b) return;
    if (d.all) { const of = group(d.all), on = !of.every((r) => r.on); of.forEach((r) => { r.on = on; }); paint(); }
    if (d.to && !body.inert) { to = targets[d.to]; paint(); }
    if (d.act === "move") start(b);
    if (d.act === "send") run();
    if (d.act === "stop") { stopping = true; block(b, "It stops once this move is done."); b.textContent = "Stopping after this one"; }
    if (d.act === "done") close();
    if (d.open && close()) go(list[d.open].opened);
    if (d.exit) exit(list[d.exit]);
  });

  async function open(dir) {
    if (!held() && !await accounts.refresh()) return notice("Could not load the accounts.", 6000); // a stale list offers an account its own panes
    if (dialog.open) return;
    if (held()) return dialog.showModal(); // a browser may close it over our refusal
    from = accounts.profile(dir); to = null;
    if (!offered(from)) return notice("There is nothing to move off it now, or nowhere to move it.", 6000);
    const now = Date.now(); // one clock, so each pane is in exactly one section
    rows = mine(from).sort(newestFirst).map((pane) => ({ pane, state: order.find((s) => FILTERS[s](pane, now)), on: false }))
      .sort((a, b) => order.indexOf(a.state) - order.indexOf(b.state)); // the sheet's order, so the moves' too
    targets = [...accounts.moveTargets(rows[0].pane), ...OTHER_AGENT[from.provider] ? accounts.signedInTo(OTHER_AGENT[from.provider]) : []];
    pick();
  }
  return { offered, open, busy: () => !!held() };
}
