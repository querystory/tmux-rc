// Send to another agent (docs/design/cross-harness-handoff.md): an AI-written brief, or the
// conversation pasted as it is, that the person edits, for any agent that takes an opening
// prompt, or the full transcript between Claude Code and Codex. The server's options name the targets, so the sheet never offers one it refuses.
import { esc } from "./pane-model.js";

export const BRIEF_LIMIT = 10_000;
export const byteLabel = (n) => (n < 1e6 ? `${Math.max(1, Math.ceil(n / 1e3))} kB` : `${(n / 1e6).toFixed(1)} MB`);
// What the server will start: a brief opening with "-" gets a heading (handoff.launch_argv).
export const briefBytes = (s) => { const t = s.trim(); return new TextEncoder().encode(t.startsWith("-") ? `Handoff:\n\n${t}` : t).length; };

// The consent line: what is read, who writes the brief, and who gets it, before anything is sent.
export function consent(o, t, account, paste) {
  const what = o.evidence_kind === "transcript"
    ? `the first request, any saved summary of older turns, your later messages and the newest turns of this ${byteLabel(o.size)} transcript (at most about 160,000 characters)`
    : "this pane's screen and up to 2,000 rows of scrollback (at most 32,000 characters)";
  const told = o.evidence_kind === "transcript" ? ` It is told where the full transcript is and may read it, so more of it can go to ${t.vendor}.` : "";
  const then = `Then starts ${t.label}${account ? ` on ${account.name}` : ""}, which sends it to ${t.vendor}.${told} No tokens are spent on the source account.`;
  return paste ? `Pastes the end of this conversation from ${o.source_label} into a message you can edit: ${o.evidence_kind === "transcript" ? "your messages and the replies (and any saved summary of older turns), each cut to 8,000 characters, tool output as short notes" : "the screen's text"}, word for word, newest first until ${byteLabel(BRIEF_LIMIT)} is full. No AI writes it, and nothing is sent until you start. ${then}`
    : `Sends ${what} from ${o.source_label} to ${o.daemon_vendor}, which writes a brief you can edit. ${then}`;
}

// Each target with its accounts and, when it can't be picked, why.
// The final step's option to close the source window, off unless the person ticks it.
export const closeBox = (label, on) => `<label class="acct-check"><input type="checkbox" data-close${on ? " checked" : ""}><span>Close this window after it starts<small>Only once ${esc(label)} is running; if it is not within a few seconds, this window stays open for you to close. Every pane in this window ends with it.</small></span></label>`;

export function targetChoices(o, signedInTo) {
  return o.targets.map((t) => {
    const accounts = t.profiled ? signedInTo(t.key) : [], native = o.native_targets.includes(t.key);
    const reason = !t.available ? `${t.binary} is not on PATH`
      : t.profiled && !accounts.length ? `No signed-in ${t.label} account` : "";
    return { ...t, accounts, native, reason };
  });
}

export function setupHandoff({ request, post, accounts, licon, notice, paneUrl, openLaunched, NO_TIMEOUT }) {
  const $ = (id) => document.getElementById(id);
  const dlg = $("move-dialog"), list = $("move-choices"), box = document.createElement("div");
  box.id = "move-handoff";
  list.after(box);
  let S = null, seq = 0;
  const busy = (on) => { list.inert = box.inert = on; };
  const reset = () => { S = null; seq++; box.hidden = true; box.replaceChildren(); list.hidden = false; busy(false); };
  dlg.addEventListener("close", reset);
  reset();
  const title = (s) => { $("move-title").textContent = s; };
  const errorLine = () => (S.error ? `<p class="acct-msg err" role="alert">${esc(S.error)}</p>` : "");
  const why = (error, lost) => (error.status === undefined ? lost : error.detail || error.message);

  function choices(what, rows) {
    box.hidden = true;
    list.hidden = false;
    $("move-what").textContent = what;
    list.replaceChildren(...rows.map(([label, sub, act]) => {
      const b = document.createElement("button");
      b.type = "button";
      b.disabled = !act;
      b.innerHTML = `<span><strong>${label}</strong><small></small></span>${act ? licon("chevron") : ""}`;
      b.querySelector("small").textContent = sub || "";
      b.onclick = act;
      return b;
    }));
  }
  // A step drawn in the sheet's own box; `on` binds its buttons by data attribute.
  function panel(html, on) {
    $("move-what").textContent = "";
    list.hidden = true;
    box.hidden = false;
    box.innerHTML = html;
    for (const [sel, fn] of Object.entries(on)) box.querySelectorAll(`[data-${sel}]`).forEach((b) => { b.onclick = () => fn(b); });
  }
  // A request the sheet waits on, dropped if the sheet moved on meanwhile.
  async function run(call, done, failed) {
    const mine = seq;
    S.error = "";
    busy(true);
    try { const r = await call(); if (mine === seq) done(r); }
    catch (error) { if (mine === seq) failed(error); }
    finally { if (mine === seq) busy(false); }
  }

  function targets() {
    title("Send to another agent");
    choices("Pick the agent to continue this work in a new window. You can close this one once it starts.",
      targetChoices(S.options, accounts.signedInTo).map((t) => [esc(t.label), t.reason || (t.accounts.length === 1 ? `${t.vendor} · ${t.accounts[0].name}` : t.vendor), !t.reason && (() => pick(t))]));
  }

  function pick(t) {
    Object.assign(S, { target: t, account: t.accounts[0] || null, mode: S.options.daemon_vendor ? "handoff" : "paste", error: "" });
    if (t.accounts.length < 2) return configure();
    title(`Send to ${t.label}`);
    choices(`Which ${t.label} account should it go to?`, [
      ...t.accounts.map((p) => [accounts.chip(p), p.sub, () => { S.account = p; configure(); }]),
      ["Back", "Pick a different agent", targets],
    ]);
  }
  const back = () => (S.target.accounts.length > 1 ? pick(S.target) : targets());

  function configure() {
    const t = S.target, o = S.options, acct = S.account, native = S.mode === "native", paste = S.mode === "paste";
    title(`Send to ${t.label}`);
    const seg = (mode, label, ok) => `<button type="button" data-mode="${mode}" aria-pressed="${S.mode === mode}"${ok ? "" : " disabled"}>${label}</button>`;
    panel(`<div class="acct-seg">${seg("handoff", "AI Handoff", o.daemon_vendor)}${seg("paste", "Paste", true)}${t.native ? seg("native", "Full transcript", true) : ""}</div>`
      + `<p class="acct-note">${esc(native
        ? `Sends this conversation, tool output included (a ${byteLabel(o.size)} transcript), to ${t.vendor} and resumes it in ${t.label}${acct ? ` on ${acct.name}` : ""}, in a new window in ${S.pane.session}. Messages carry over word for word; tool calls and output as notes cut to 4,000 characters; reasoning stays behind.${t.key === "claude" ? " A long conversation keeps its first request and the newest turns that fit, and a very long turn only its start." : " What Claude Code already compacted goes as its summary, not word for word."} The git branch and the names of uncommitted files go too. ${t.label} is told where the full transcript is and may search it right away, so uncut output and any saved reasoning it reads there also go to ${t.vendor}. It is asked to check where things stand, which takes one turn, then do what you write below, or wait for you.`
        : consent(o, t, acct, paste))}</p>`
      + (native ? `<label class="hf-label" for="hf-ask">What should it do next? <small>Optional. It goes on a command line, which other users of this computer can see.</small></label><textarea id="hf-ask" class="hf-brief hf-ask" rows="3" maxlength="1000"></textarea>${closeBox(t.label, S.close)}` : "")
      + errorLine()
      + `<div class="acct-btns"><button type="button" class="ghost" data-back>Back</button><button type="button" class="primary" data-go>${native ? `Send to ${esc(t.vendor)} and start` : paste ? "Show the message" : "Write the brief"}</button></div>`,
    { mode: (b) => { S.mode = b.dataset.mode; S.error = ""; configure(); }, back, close: closed, go: native ? moveNative : writeBrief });
    const ask = box.querySelector("#hf-ask");
    if (ask) { ask.value = S.ask; ask.oninput = () => { S.ask = ask.value; }; }
  }
  const closed = (b) => { S.close = b.checked; };

  // What the sheet was drawn for: the server refuses if the pane holds anything else by now.
  const bound = () => ({ birth: S.pane.birth, agent: S.target.key, dir: S.account?.dir || "", agent_token: S.options.agent_token, session_id: S.options.session_id, source_account: S.options.source_account });

  const writeBrief = () => run(
    () => post(paneUrl(S.pane.pane_id, "handoff/preview"), { ...bound(), expected_evidence: S.options.evidence_kind, paste: S.mode === "paste", daemon_vendor: S.mode === "paste" ? "" : S.options.daemon_vendor || "" }, NO_TIMEOUT),
    (r) => { S.brief = r.brief; S.meta = r.used_screen ? "From the screen" : `From the transcript · ${r.source_turns} turns`; review(); },
    (error) => { S.error = why(error, "Connection lost while writing the brief."); configure(); });

  function review() {
    const t = S.target, paste = S.mode === "paste", noun = paste ? "message" : "brief";
    title(`Review the ${noun} for ${t.label}`);
    panel(`<p class="acct-note">${esc(S.meta)}</p><label class="hf-label" for="hf-brief">The ${noun} <small id="hf-size"></small></label>`
      + `<textarea id="hf-brief" class="hf-brief" rows="12" spellcheck="false"></textarea>${closeBox(t.label, S.close)}${errorLine()}`
      + `<div class="acct-btns"><button type="button" class="ghost" data-back>Back</button>${paste ? "" : "<button type=\"button\" data-again>Write again</button>"}<button type="button" class="primary" data-go>Start in ${esc(t.label)}</button></div>`,
    { back: configure, again: writeBrief, close: closed, go: start });
    const area = box.querySelector("#hf-brief"), go = box.querySelector("[data-go]");
    const count = () => {
      S.brief = area.value;
      const n = briefBytes(S.brief), over = n > BRIEF_LIMIT;
      box.querySelector("#hf-size").textContent = over ? `${byteLabel(n)}: shorten it to ${byteLabel(BRIEF_LIMIT)}` : `${byteLabel(n)} / ${byteLabel(BRIEF_LIMIT)}`;
      go.disabled = !S.brief.trim() || over;
    };
    area.value = S.brief;
    area.oninput = count;
    count();
  }

  const start = () => run(() => post(paneUrl(S.pane.pane_id, "handoff"), { ...bound(), brief: S.brief, close: S.close }, NO_TIMEOUT), done,
    (error) => { S.error = why(error, "Connection lost; look for a new window before trying again."); review(); });
  const moveNative = () => run(() => post(paneUrl(S.pane.pane_id, "move"), { ...bound(), ask: S.ask.trim(), close: S.close }, NO_TIMEOUT), done,
    (error) => { S.error = error.status === undefined ? "Connection lost; the move may have completed. Look for its new window before trying again." : `The transcript could not be carried over (${why(error)}).${S.options.daemon_vendor ? " AI Handoff may still work." : ""}`; configure(); });

  // The old pane is closed only by the server, once the new agent started, or by hand: typing
  // /exit into it could submit a draft left there.
  function done(r) {
    const t = S.target, on = S.account ? ` on ${S.account.name}` : "", started = r.started !== false;
    const old = r.closed ? "This window is closed." : S.close ? "This window was not closed: check it before you close it." : "Close this window once it has picked up the work.";
    title(started ? `Sent to ${t.label}` : `Starting ${t.label}`);
    choices(started ? `${t.label} is open${on} in a new window. It may first ask whether to trust this folder. ${old}`
      : `${t.label} was opened${on} in a new window but has not finished starting, so this window is still open. Check it before closing this one.`,
    [["Go to the new window", "", () => { dlg.close(); openLaunched(r.pane_id); }]]);
  }

  async function open(pane) {
    if (!pane) return;
    reset();
    const mine = seq;
    if (!await accounts.refresh()) return mine === seq && notice("Could not load the accounts.", 6000);
    let options;
    try { options = await request(`${paneUrl(pane.pane_id, "handoff/options")}?birth=${encodeURIComponent(pane.birth ?? "")}`); }
    catch (error) { return mine === seq && notice(`Could not open Send to another agent: ${why(error, "connection lost")}`, 6000); }
    if (mine !== seq) return;
    S = { pane, options, ask: "", close: false };
    targets();
    dlg.showModal();
  }

  return { open, reset };
}
