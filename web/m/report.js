// The session report (docs/design/session-report.md), in a pane's overview: what its session
// was asked, where its last turns left the work, what became of that work on GitHub since, and
// how often you stepped in. Folded until opened, since the daemon writes it then
// (openbus/report.py), and written again once the pane goes quiet while it is open.
import { esc, isRunning, paneName, rawNeedsYou } from "/m/pane-model.js";
import { chip, plural, prRow, prWord, unknown, unread } from "/m/stale.js";

const SHOWN = 4; // the PRs listed before "Show all": what still needs someone comes first
const AGENTS = { claude: "Claude", codex: "Codex" };
const cell = (label, body) => `<div><span class="stale-k">${label}</span>${body}</div>`;

function became(prs, licon, all) {
  if (!prs.length) return unknown("no pull request is linked to this session.");
  const count = (word) => prs.filter((p) => prWord(p) === word).length, none = unread(prs);
  const states = ["Merged", "Closed", "Open", "Draft"].filter(count).map((w) => `${count(w).toLocaleString()} ${w.toLowerCase()}`);
  const line = prs.length > 1 && states.length ? `<p>${states.join(", ")}</p>` : "";
  const took = (p) => (p.by ? `<div class="report-by"><small>Its work moved to</small>${prRow(p.by, licon)}</div>` : "");
  return `${line}${none && `<p>${none}</p>`}
    ${(all ? prs : prs.slice(0, SHOWN)).map((p) => prRow(p, licon) + took(p)).join("")}
    ${prs.length > SHOWN ? `<button type="button" class="stale-more" data-all>${all ? "Show fewer" : `Show all ${prs.length.toLocaleString()}`}</button>` : ""}`;
}

// The suggested title, and the button that sends it as the agent's own /rename. `names`: what
// the pane is called now. `byHand`: the user's own name for it, which the list keeps showing.
// `why`: what greys the button; a tap then says it (app.js). `waiting`: accepted under a question.
function retitle(title, { licon, session, names = [], byHand = "", sent = "", why = "", waiting = false }) {
  const done = waiting ? "Sent when the question is answered" : names.includes(title) ? "Already its name" : sent === title ? "Sent" : "";
  if (done && byHand && byHand !== title) return `<b>${esc(title)}</b><p class="muted">${done}. The list still shows the name you set by hand.</p>`;
  return `<div class="report-title"><b>${esc(title)}</b>${done ? `<span class="muted">${done}</span>`
    : `<button type="button" data-retitle data-key="title ${esc(session)} ${esc(title)}" aria-disabled="${!!why}" data-why="${esc(why)}">${licon("check", 16)}Use this title</button>`}</div>`;
}

export function reportHtml(r, { licon, working = false, all = false, title = r.left?.title, ...naming }) {
  const { left } = r, why = "the model didn't answer. Open this again to retry.";
  const since = r.started ? ` since ${new Date(r.started).toLocaleDateString([], { month: "short", day: "numeric" })}` : "";
  return `<div class="stale-over">
    ${title ? cell("Suggested title", retitle(title, { licon, session: r.session_id, ...naming })) : ""}
    ${cell("Asked", left ? esc(left.asked) : unknown(why))}
    ${working ? cell("Where it is", "Still working.") : cell("Where it ended", left ? `${chip(left.state, licon)}${esc(left.left)}` : unknown(why))}
    ${cell("What became of it", became(r.prs, licon, all))}
    ${cell("You stepped in", r.stepped_in == null ? unknown("your messages to this session aren't indexed.") : r.stepped_in ? `${plural(r.stepped_in, "message")} after your first${since && `,${since}`}` : "Not once after your first message")}</div>`;
}

// `blocked(pane)` is why nothing can be sent to it now, or ""; `rename(pane, title, session)`
// resolves to whether the command went out to that session. A /rename typed under a question
// would land in its menu, so the title accepted is `queued` for its conversation until the pane
// is next on screen free, even after a visit elsewhere; one refused leaves the button to tap again.
// Whether a question may hold the keyboard: one shown, one the watcher is still confirming
// (`unconfirmed`), or a pane not read yet since the daemon started (`unknown`).
const asking = (pane) => rawNeedsYou(pane) || !!pane.unconfirmed || (pane.activity ?? "unknown") === "unknown";

export function setupReport({ mount, live = (paint) => paint(), request, slow, licon, blocked, rename }) {
  let pane = null, key = "", open = false, all = false, got = null, error = "", asked = "", drawn = "", sent = null, loads = 0, loading = false, head = "";
  const queued = new Map(); // `${pane_id} ${birth}` -> { title, session, read }
  const [button, body] = ["button", "div"].map((t) => document.createElement(t));
  Object.assign(button, { type: "button", className: "report-open" });
  body.id = "report-body";
  button.setAttribute("aria-controls", body.id);
  mount.append(button, body);

  const failed = () => error && `<p class="muted">${esc(`Can't tell: ${error}`)}</p><button type="button" class="stale-more" data-retry>Try again</button>`;
  function render() {
    const working = !!pane && isRunning(pane);
    if (got && queued.get(key)?.session !== got.session_id) queued.delete(key); // another conversation now
    const q = queued.get(key), naming = q ? { title: q.title, waiting: true, names: [pane.agent_title] } : { names: [paneName(pane), pane.agent_title] };
    const html = !open ? "" : got ? reportHtml(got, { licon, working, all, sent: sent && sent.session === got.session_id ? sent.title : "", byHand: pane.name, why: blocked(pane), ...naming }) + failed()
      : failed() || `<p class="muted">Reading this ${AGENTS[pane.tool]} session...</p>`;
    // Drawn apart: the spinner would start over with every change to the report under it.
    const top = `${licon("fileText", 16)}<span>Session report</span>${open && loading ? '<i class="acct-spin"></i><small>Loading</small>' : licon(open ? "chevronUp" : "chevronDown", 16)}`;
    if (top !== head) { button.setAttribute("aria-expanded", String(open)); button.innerHTML = head = top; }
    if (html !== drawn) body.innerHTML = drawn = html;
  }
  // Asked for on opening, and again when the session goes quiet after more work. The daemon
  // keeps the model's part until the transcript changes, so a reopening costs a GitHub read.
  async function load() {
    const ask = asked = `${key} ${pane.state_since} ${isRunning(pane)}`, mine = ++loads; // a reopening asks the same
    let next = got, why = "";
    loading = true; error = "";
    try { next = await request(`/api/panes/${encodeURIComponent(pane.pane_id)}/report?birth=${encodeURIComponent(pane.birth)}`, {}, slow); }
    catch (err) { why = err.detail || "the report didn't arrive."; } // not "Request failed (504)"
    if (mine === loads) loading = false;
    if (asked === ask && mine === loads) { got = next; error = why; live(render); }
  }
  function send(at, title, session) {
    queued.delete(at);
    const read = pane.parsed_at ?? 0; // a hold waits for a newer reading than this one
    rename(pane, title, session).then((ok) => {
      if (ok === "held") queued.set(at, { title, session, read }); // a question there: it waits again
      else if (ok && key === at) sent = { title, session }; // shown only on that conversation's report
      if (key === at && !retry()) render(); // a reading that came meanwhile may have cleared it
    });
  }
  // A queued title goes once the pane on screen is free by a reading newer than its hold.
  function retry() {
    const q = queued.get(key), go = q && !asking(pane) && !blocked(pane) && (pane.parsed_at ?? 0) > q.read;
    if (go) send(key, q.title, q.session);
    return go;
  }
  button.onclick = () => { open = !open; sent = null; if (open) load(); else asked = ""; render(); };
  body.addEventListener("click", (e) => {
    if (e.target.closest("[data-all]")) { all = !all; render(); }
    if (e.target.closest("[data-retry]")) { load(); render(); }
    if (!e.target.closest("[data-retitle]") || blocked(pane)) return;
    const [title, session] = [got.left.title, got.session_id];
    if (!asking(pane)) send(key, title, session);
    else { queued.set(key, { title, session, read: pane.parsed_at ?? 0 }); render(); }
  });

  // Each render of the pane on screen; `fresh`, one with no conversation to report on yet.
  return (next, fresh) => {
    const was = key;
    pane = next; key = pane ? `${pane.pane_id} ${pane.birth}` : "";
    mount.hidden = !pane || fresh || !AGENTS[pane.tool];
    if (key !== was || mount.hidden) { open = all = false; got = sent = null; error = asked = ""; }
    retry();
    if (mount.hidden) return; // a new conversation in the same pane starts from here, folded
    if (open && !isRunning(pane) && asked !== `${key} ${pane.state_since} false`) load();
    render();
  };
}
