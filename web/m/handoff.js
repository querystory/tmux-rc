// Move to another agent (docs/design/cross-harness-handoff.md): an AI-written brief, or the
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

// A second opinion's opening message: one review of this folder's work, read by the person, who
// decides what goes back. No model writes it (docs/design/second-opinion.md).
export const reviewPrompt = (o) => `Second opinion: ${o.source_label} has been working in this folder. Review its work: the uncommitted changes, and the commits this branch adds over its base: its pull request's base branch if it has a pull request, else the default branch. List the problems you find, most serious first, each with where it is and why it matters, then say whether you would ship it as it is. Only read: leave the files, the branch and any pull request as they are, since I decide what goes back. Then wait for me.`;

// Each target with its accounts and, when it can't be picked, why.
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
    title(S.review ? "Second opinion" : "Move to another agent");
    choices(S.review ? "Pick the agent to review this work, in a new window in the same folder. You read what it finds and decide what to send back."
      : "Pick the agent to continue this work in a new window. This window keeps running until you exit it.",
      targetChoices(S.options, accounts.signedInTo).map((t) => [esc(t.label), t.reason || (t.accounts.length === 1 ? `${t.vendor} · ${t.accounts[0].name}` : t.vendor), !t.reason && (() => pick(t))]));
  }

  function pick(t) {
    Object.assign(S, { target: t, account: t.accounts[0] || null, mode: S.options.daemon_vendor && !S.review ? "handoff" : "paste", error: "" });
    if (t.accounts.length < 2) return next();
    title(`${S.review ? "Second opinion from" : "Move to"} ${t.label}`);
    choices(`Which ${t.label} account should ${S.review ? "review it" : "it move to"}?`, [
      ...t.accounts.map((p) => [accounts.chip(p), p.sub, () => { S.account = p; next(); }]),
      ["Back", "Pick a different agent", targets],
    ]);
  }
  const back = () => (S.target.accounts.length > 1 ? pick(S.target) : targets());
  // A second opinion skips the brief: its message is reviewPrompt's, editable before it starts.
  const next = () => (S.review ? (Object.assign(S, { brief: S.brief || reviewPrompt(S.options), meta: `${S.target.label}${S.account ? ` on ${S.account.name}` : ""} starts in this folder with this message.` }), review()) : configure());

  function configure() {
    const t = S.target, o = S.options, acct = S.account, native = S.mode === "native", paste = S.mode === "paste";
    title(`Move to ${t.label}`);
    const seg = (mode, label, ok) => `<button type="button" data-mode="${mode}" aria-pressed="${S.mode === mode}"${ok ? "" : " disabled"}>${label}</button>`;
    panel(`<div class="acct-seg">${seg("handoff", "AI Handoff", o.daemon_vendor)}${seg("paste", "Paste", true)}${t.native ? seg("native", "Full transcript", true) : ""}</div>`
      + `<p class="acct-note">${esc(native
        ? `Sends this conversation, tool output included (a ${byteLabel(o.size)} transcript), to ${t.vendor} and resumes it in ${t.label}${acct ? ` on ${acct.name}` : ""}, in a new window in ${S.pane.session}. Messages carry over word for word; tool calls and output as notes cut to 4,000 characters; reasoning stays behind.${t.key === "claude" ? " A long conversation keeps its first request and the newest turns that fit, and a very long turn only its start." : " What Claude Code already compacted goes as its summary, not word for word."} The git branch and the names of uncommitted files go too. ${t.label} is told where the full transcript is and may search it right away, so uncut output and any saved reasoning it reads there also go to ${t.vendor}. It is asked to check where things stand, which takes one turn, then wait for you. This window keeps running until you exit it.`
        : consent(o, t, acct, paste))}</p>${errorLine()}`
      + `<div class="acct-btns"><button type="button" class="ghost" data-back>Back</button><button type="button" class="primary" data-go>${native ? `Send to ${esc(t.vendor)} and start` : paste ? "Show the message" : "Write the brief"}</button></div>`,
    { mode: (b) => { S.mode = b.dataset.mode; S.error = ""; configure(); }, back, go: native ? moveNative : writeBrief });
  }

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
      + `<textarea id="hf-brief" class="hf-brief" rows="12" spellcheck="false"></textarea>${errorLine()}`
      + `<div class="acct-btns"><button type="button" class="ghost" data-back>Back</button>${paste ? "" : "<button type=\"button\" data-again>Write again</button>"}<button type="button" class="primary" data-go>Start in ${esc(t.label)}</button></div>`,
    { back: S.review ? back : configure, again: writeBrief, go: start });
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

  const start = () => run(() => post(paneUrl(S.pane.pane_id, "handoff"), { ...bound(), brief: S.brief, review: !!S.review }, NO_TIMEOUT), done,
    (error) => { S.error = why(error, "Connection lost; look for a new window before trying again."); review(); });
  const moveNative = () => run(() => post(paneUrl(S.pane.pane_id, "move"), bound(), NO_TIMEOUT), done,
    (error) => { S.error = error.status === undefined ? "Connection lost; the move may have completed. Look for its new window before trying again." : `The transcript could not be carried over (${why(error)}).${S.options.daemon_vendor ? " AI Handoff may still work." : ""}`; configure(); });

  // The old pane is closed by hand: typing /exit into it could submit a draft left there.
  function done(r) {
    const t = S.target, on = S.account ? ` on ${S.account.name}` : "", started = r.started !== false;
    title(!started ? `Starting ${t.label}` : S.review ? `${t.label} is reviewing` : `Moved to ${t.label}`);
    choices(!started ? `${t.label} was opened${on} in a new window but has not finished starting. Check it${S.review ? "" : " before closing the old window"}.`
      : `${t.label} is open${on} in a new window. It may first ask whether to trust this folder. ${S.review ? "Its findings show there; send back what you agree with." : "Close the old window once it has picked up the work."}`,
    [["Go to the new window", "", () => { dlg.close(); openLaunched(r.pane_id); }]]);
  }

  async function open(pane, review = false) {
    if (!pane) return;
    reset();
    const mine = seq;
    if (!await accounts.refresh()) return mine === seq && notice("Could not load the accounts.", 6000);
    let options;
    try { options = await request(`${paneUrl(pane.pane_id, "handoff/options")}?birth=${encodeURIComponent(pane.birth ?? "")}${review ? "&review=true" : ""}`); }
    catch (error) { return mine === seq && notice(`Could not open ${review ? "Second opinion" : "Move"}: ${why(error, "connection lost")}`, 6000); }
    if (mine !== seq) return;
    S = { pane, options, review };
    targets();
    dlg.showModal();
  }

  return { open, reset };
}
