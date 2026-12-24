import { liveClose } from "/live-close.js";
import { chatBubble, chatComposer, chatThumb } from "/live-chat.js";
import { appendChatMarkdown, renderChatText } from "/chat-markdown.js";
const esc = (text) => renderChatText(text); // no names: plain escaping
const KEYCAPS = { Up: "↑", Down: "↓", Left: "←", Right: "→", Escape: "Esc", Enter: "⏎ Enter", PageUp: "Page Up", PageDown: "Page Down", "C-c": "Ctrl C", "C-d": "Ctrl D" };
const keycap = (key) => `<kbd>${esc(KEYCAPS[key] || key)}</kbd>`;
import { chatStarters } from "/chat-starters.js";
import { since, paneName, sessionOf } from "/m/pane-model.js";
import { downsampler } from "/m/resample.js";
import { bargeIn, FRAME_S } from "/m/bargein.js";
// Audio wire contract: rates, resampling, PCM scaling and base64 chunk bounds must match
// what the server expects (see docs/design/live-mode.md).
const CAPTURE_RATE = 16000; // Wire rate the server expects for mic PCM.
const PLAYBACK_RATE = 24000; // Rate of the PCM the server streams back.
// A continuous voice (GPT-Live) sends its silence too, so it never pauses for a late queue
// to drain: past MAX_LAG_S behind, silent chunks are dropped until it has.
const MAX_LAG_S = 0.3; // Above ordinary network jitter, so that alone drops nothing.
const SILENT_PEAK = 100; // Of 32768 (-50 dBFS): no word, and too quiet for a join to click.
const CATCH_UP_S = 0.3; // Voice queued this far past now is backlog the user's speech drops.
const DUCK_GAIN = 0.2; // Live's voice while the user may be starting to talk (-14 dB).
const ECHO_TAIL_S = 0.15; // How long Live's voice can still be coming back into the mic.
const HOLD_MAX_S = 2; // The most held while waiting on the mic: a network burst, not a backlog.
const PAUSE_GAP_S = 0.3; // No audio from the voice this long is a pause in it.
const DISCARD_MAX_S = 1.5; // After the user stops, the longest a stopped reply is still dropped.
const DISCARD_CAP_S = 4; // Mic time since the stop after which a cut reply is dropped no more.
const MIN_FRAME_SAMPLES = 4096; // Batch mic samples so each WebSocket frame is worth its JSON overhead.
const MAX_SOCKET_BACKLOG = 65536; // Drop mic audio once this much is unsent, instead of piling up latency.
const CHAR_CHUNK = 0x8000; // fromCharCode argument-count bound.
const CONNECT_DEADLINE_MS = 30000; // Give up (retry, while a card waits) if the server never reports "listening".
const MAX_RECONNECT_TRIES = 5; // Exponential backoff attempts before declaring the session lost; its cap while a card waits.
const TRANSCRIPT_ROWS = 40; // Oldest transcript rows are dropped past this count.
const FOLLOW_SLACK_PX = 48; // Keep auto-scrolling while the log is within this distance of the bottom.
const CHAT_MODEL_KEY = "tmuxrc-chat-model"; // Chat's last model, apart from the voice picker's
// Where sw.js records a notification tap (named when it held only chat taps, which a page
// still running the old live.js under a new worker reads), where the page marks each tap it
// acted on, and how long the page acts on one.
const TAP_CACHE = "chat-tap", TAP_KEY = "/__tapped-chat", SPENT_KEY = "/__spent-tap", TAP_FRESH_MS = 60000;
const TAP_READS_MS = [0, 1000, 3000]; // when a page coming back reads it, the worker maybe not yet run

export function setupLiveMode({ request, session, licon, wide, open, onLink = () => {}, report = () => {}, onVersion = () => {}, onUploadLimit = () => {}, onChat = () => {}, account = () => "", panes = () => [], logos = {} }) {
  const $ = (id) => document.getElementById(id);
  const mic = licon("mic"), dialog = $("voice-dialog"), log = $("voice-log");
  $("live-mode").innerHTML = $("voice-mute").innerHTML = mic;
  $("voice-end").innerHTML = licon("x");
  $("chat").innerHTML = licon("message");
  let run = null, ended = false, enabled = false, sequence = 0, fetching = false, modelSignature = null, menu = [], unread = false, composing = false;
  // Voice comes from the mic button, through the model picker. Chat (typed turns and
  // written replies, no mic and no playback) comes from the chat button, straight in.
  let mode = "voice";
  const status = (message) => { $("voice-status").textContent = message; };
  // "Live Mode" names only a voice session; the typed one is Chat, everywhere it shows.
  const name = (current) => (current.text ? "Chat" : "Live Mode");
  function paint() {
    const text = run ? run.text : mode === "text", title = name({ text });
    $("live-mode").classList.toggle("active", !!run && !run.text);
    $("chat").classList.toggle("active", !!run?.text);
    $("live-mode").title = $("live-mode").ariaLabel = run && !run.text ? "Voice active" : "Voice";
    $("voice-title").textContent = title;
    $("voice-start").textContent = `End ${title}`;
    $("voice-start").hidden = !run;
    $("voice-controls").hidden = !run || run.text; // a chat ends from the header X
    $("voice-end").hidden = !run?.text;
    $("voice-models").hidden = !!run || text;
    $("voice-switch").hidden = !run?.text || $("voice-switch").children.length < 2;
    $("voice-compose").hidden = !run && !text; // a chat starts with its first turn
    $("voice-mute").hidden = !run?.stream;
    $("voice-mute").setAttribute("aria-pressed", !!run?.muted);
    $("voice-mute").title = $("voice-mute").ariaLabel = run?.muted ? "Unmute microphone" : "Mute microphone";
    // Closing the sheet mid-conversation only minimizes it: say so, and show the bubble.
    $("voice-close").innerHTML = licon(run ? "minus" : "x");
    $("voice-close").title = $("voice-close").ariaLabel = run ? `Minimize ${title}` : "Close panel";
    const max = dialog.classList.contains("max");
    $("voice-max").innerHTML = licon(max ? "minimize" : "fullscreen");
    $("voice-max").title = $("voice-max").ariaLabel = max ? "Exit full screen" : "Full screen";
    $("voice-max").setAttribute("aria-pressed", max);
    paintStarters();
    badge();
  }
  const following = () => log.scrollHeight - log.scrollTop - log.clientHeight < FOLLOW_SLACK_PX;
  // Until a chat turn completes, an Assistant row of dots sits at the foot of the log and
  // rows that arrive meanwhile go above it. It stays up past a first reply, since a turn
  // can say something and then keep working (a find_sessions call shows nothing), and hides
  // while a consent card is open (the model is waiting on the user then).
  const typing = document.createElement("div");
  typing.className = "voice-entry model";
  typing.innerHTML = '<strong aria-hidden="true">Assistant</strong><span class="chat-dots" role="img" aria-label="Assistant is responding"><i></i><i></i><i></i></span>';
  function badge() {
    const working = run?.turns > 0 && !run.proposals.size;
    bubble({ shown: !!run && !dialog.open, voice: run && !run.text, unread, pending: run?.proposals.size, working });
    viewing();
    if (working === typing.isConnected) return;
    const follow = following();
    if (working) log.append(typing); else typing.remove();
    if (follow) log.scrollTop = log.scrollHeight;
  }
  // A card left waiting while nobody looks pushes "Chat needs you" (live._nudge), so the
  // daemon hears each change, and a fresh socket the view at connect, in its handshake.
  // Until a socket is first listening the daemon reads nothing from it, so a waiting card's
  // change then goes in a new socket's handshake. A provider reconnect's backoff is not that:
  // the daemon still reads the view meanwhile (live._hold), so it goes as a frame, and a
  // provider down never churns sockets. Its next "connecting" is again unread, and a frame
  // sent just as the backoff ended may sit unread through it: with a card waiting, that
  // "connecting" replaces the socket, whose handshake confirms the view.
  function viewing(current = run) {
    const on = dialog.open && !document.hidden;
    if (!current || current.viewing === on) return;
    if (current.listening || current.held) {
      current.dirty = current.held; current.viewing = on; current.ws.send(JSON.stringify({ action: "viewing", on }));
    }
    else if (current.viewing != null && current.proposals.size) revive(current, true);
  }
  const bubble = chatBubble({ licon, open: () => show() });
  const starters = chatStarters($("chat-starters"), sendText);
  const paintStarters = () => starters({ visible: (run ? run.text : mode === "text") && !run?.hasTurn,
    connected: !composing && (!run || (run.listening && run.ws?.readyState === WebSocket.OPEN)) });
  // A wide screen (`wide`, app.js's breakpoint) docks the panel beside the work area
  // instead: shown non-modally, so nothing is dimmed or made inert (style.css places it).
  const docked = () => dialog.open && !!wide?.matches;
  // Restoring puts the log back where minimizing left it: at the tail if it was following
  // there, else at the same offset (read before closing, since a closed log has no layout).
  function show() {
    if (!dialog.open) { wide?.matches ? dialog.show() : dialog.showModal(); dialog.focus(); } // not the first button: its ring would show on open
    if (run?.scroll) { log.scrollTop = run.scroll.follow ? log.scrollHeight : run.scroll.top; run.scroll = null; }
    unread = false; badge();
  }
  function minimize() {
    if (run) run.scroll = { top: log.scrollTop, follow: following() };
  }
  const hide = () => { minimize(); dialog.close(); };
  const typed = chatComposer($("voice-compose"), {
    session: () => run,
    licon, error: (message) => add("error", message),
    busy: (value) => { composing = value; paintStarters(); },
    send: sendText, why: () => !run && why(true),
  });
  function sendText(frame, thumbnails = []) {
    if (!run && mode === "text") { if (why(true)) return false; start(); }
    if (run?.text && !run.listening) { run.pending.push([frame, thumbnails]); run.hasTurn = true; paintStarters(); return; } // sent once it is
    if (!run?.listening || run.ws?.readyState !== WebSocket.OPEN) return false;
    run.ws.send(JSON.stringify(frame));
    run.thumbs.push(thumbnails); // for this turn's echo, or its refusal
    run.hasTurn = true; paintStarters(); // hide immediately, including on a double tap
    // Chat only: its daemon answers each queued turn with one turn_complete. A voice model
    // can fold queued typed turns into one reply, so a count there could stick.
    if (run.text) { run.turns++; badge(); }
  }
  async function capabilities() {
    if (fetching) return;
    fetching = true;
    try {
      const data = await request("/api/version");
      onVersion(data.version);
      if (Number.isFinite(data.upload_max_bytes)) onUploadLimit(data.upload_max_bytes);
      if (!run) { menu = data.live_models || [{ label: "Default", value: "" }]; renderModels(); }
      enabled = data.live_enabled;
      $("live-mode").hidden = !!why(false);
      const noChat = !!why(true);
      if (noChat !== $("chat").hidden) { $("chat").hidden = noChat; onChat(); } // the app offers Chat elsewhere too
      $("docs").hidden = !data.docs; // not live, but this is the boot capabilities fetch
      $("scratch-tab").hidden = $("scratch-nav").hidden = !data.scratch;
    } catch { /* Retain the last confirmed capabilities during a tunnel reconnect. */ }
    finally { fetching = false; }
  }
  const saved = (key) => { try { return localStorage.getItem(key); } catch { return null; } };
  const chatModels = () => menu.filter((model) => model.text && !model.unavailable);
  // Why Chat (text) or Voice can't open, "" when it can. Chat starts straight in, so it needs a
  // usable model; Voice opens its picker, which shows a keyless row greyed with what to set.
  const why = (text) => (run || (enabled && menu.some((model) => !!model.text === text && !(text && model.unavailable)))) ? ""
    : menu.find((model) => !!model.text === text && model.unavailable)?.hint || `No ${text ? "chat" : "voice"} model is set up`;
  // The voice picker (a keyless entry greyed, with why), and Chat's switcher options.
  function renderModels() {
    const models = menu.filter((model) => !model.text), last = saved("tmuxrc-live-model");
    const signature = JSON.stringify([menu, last]); // the whole menu: the switcher reads it too
    if (signature === modelSignature) return;
    modelSignature = signature;
    $("voice-switch").replaceChildren(...chatModels().map((model) => Object.assign(document.createElement("option"), { value: model.label, textContent: model.label })));
    $("voice-models").replaceChildren(...models.map((model) => {
      const button = document.createElement("button");
      const image = document.createElement("img"); image.alt = "";
      image.src = /gemini/i.test(model.label) ? "/gemini.svg" : /gpt|openai/i.test(model.label) ? "/openai.svg" : "/icon.svg";
      const label = document.createElement("span"), title = document.createElement("strong"), hint = document.createElement("small");
      title.textContent = model.label; hint.textContent = [model.hint, (model.value ?? model.label) === last ? "Last used" : ""].filter(Boolean).join(" / ");
      label.append(title, hint); button.append(image, label);
      button.insertAdjacentHTML("beforeend", mic);
      button.disabled = !!model.unavailable;
      button.onclick = () => { $("voice-model").value = model.value ?? model.label; start(); };
      return button;
    }));
  }
  // A reconnect opens a daemon session with no history (a restart loses it): hand back the
  // conversation this log shows, so a "yes" still answers the question above it. Text
  // only: approvals and tool results never come from here (live_chat.restore).
  function restore(current) {
    const transcript = [...log.children].filter((row) => ["user", "model", "typed"].includes(row.dataset.role))
      .map((row) => ({ role: row.dataset.role, text: row.said })).filter((row) => row.text.trim()); // an Open-only row says nothing
    if (!transcript.length) return;
    current.ws.send(JSON.stringify({ action: "resume", transcript }));
    // A quiet status line, not an error: nothing failed. One per run of reconnects.
    if (lastRow()?.dataset.role !== "note") add("note", "Reconnected: the assistant has the conversation above");
  }
  const lastRow = () => typing.isConnected ? typing.previousElementSibling : log.lastElementChild;
  // The open bubble a voice's next words join: its own latest, past any rows of the other
  // voice. Speech is full duplex (a backchannel under the user, both captions streaming at
  // once), so growing only the last row made a new bubble at every switch, a word in each.
  function voiceRow(role) {
    for (let row = lastRow(); ["user", "model"].includes(row?.dataset.role) && !row.dataset.done; row = row.previousElementSibling)
      if (row.dataset.role === role) return row;
  }
  function add(role, message, newSegment = false, images = []) {
    const follow = following();
    let row = !newSegment && voiceRow(role);
    if (!row) {
      row = document.createElement("div"); row.className = "voice-entry";
      row.dataset.role = role;
      row.classList.add(["user", "model", "typed", "error", "propose", "note"].includes(role) ? role : "model");
      const heading = document.createElement("strong");
      heading.textContent = { user: "You", model: "Assistant", typed: "Sent to terminal", error: "Connection", propose: "Wants to act" }[role] || "Assistant";
      row.append(heading, document.createElement("div")); log.insertBefore(row, typing.isConnected ? typing : null);
    }
    const body = row.querySelector(".voice-open")?.previousElementSibling || row.lastChild; // text over any Open buttons
    row.said = (row.said || "") + (message || ""); // the source, for restore: rendered Markdown loses it
    if (role === "model") appendChatMarkdown(body, message, () => { if (follow) log.scrollTop = log.scrollHeight; }, names());
    else if (role === "propose") body.innerHTML = renderChatText(message || "", names()); // one line, never grown
    else body.textContent += message || "";
    body.before(...images.map(chatThumb));
    if (!dialog.open && !["user", "note"].includes(role)) unread = true; // not the user's own echo, nor a status line
    // Oldest first, but never a proposal still waiting on the user: the daemon would wait
    // forever for a Send/Cancel that is no longer on screen.
    for (let old; log.children.length - typing.isConnected > TRANSCRIPT_ROWS && (old = [...log.children].find((r) => r !== typing && !r.querySelector(".voice-actions")));) old.remove();
    if (follow) log.scrollTop = log.scrollHeight;
    badge();
    return row;
  }
  // A pane-changing action in a text session waits for the user: Send runs it, Cancel
  // tells the model the user declined (live._approved), and so does typing a new message
  // instead (superseded: a card never holds the next turn hostage). The card shows a final
  // answer only once the daemon confirms it ("decided"). A dropped connection leaves it open:
  // the daemon keeps it for this chat a while, so a tap waits out the reconnect, hurried
  // along, and goes again on each new connection until answered (a socket can die with it
  // in flight); only a card the daemon no longer has comes back "expired".
  function propose(current, card) {
    heard.add(card.label);
    const { id, text, image, pane_id, session, warn } = card;
    const row = add("propose", text, false, image ? [image] : []), actions = document.createElement("div");
    if (drawn(card)) row.lastChild.innerHTML = action(card);
    if (session) row.lastChild.append(sessionMeta(session));
    // A reply that only agreed, or context restored after a reconnect: look twice.
    if (warn) row.lastChild.append(Object.assign(document.createElement("small"), { className: "voice-meta voice-warn", textContent: warn }));
    if (pane_id) row.lastChild.insertAdjacentHTML("beforeend", account(pane_id)); // which account it lands on, with several
    actions.className = "voice-actions";
    for (const [label, ok] of [["Send", true], ["Cancel", false]]) {
      const button = document.createElement("button"); button.type = "button"; button.textContent = label;
      if (ok) button.className = "primary";
      button.onclick = () => {
        actions.querySelectorAll("button").forEach((b) => { b.disabled = true; });
        row.firstChild.textContent = "Sending...";
        const frame = { action: "approve", id, ok };
        current.sending.set(id, frame); deliver(current, [frame]); revive(current);
      };
      actions.append(button);
    }
    // Look before approving: opening leaves the card pending, and the bubble brings it back.
    if (pane_id) actions.append(openButton(pane_id, "Open"));
    row.append(actions); current.proposals.set(id, { row, actions, card }); badge();
    actions.scrollIntoView?.({ block: "nearest" }); // a card waiting on the user is never left clipped
  }
  // Going to a pane from the chat, exactly where its row in the list goes (the caller's
  // navigate). A phone minimizes the sheet on the way, a docked panel stays put, out of full
  // screen. `at`: when the way there was offered, as one offered moments ago may name a
  // window state lacks yet.
  function go(pane_id, at) {
    if (!docked()) hide(); else if (dialog.classList.contains("max")) $("voice-max").click();
    open(pane_id, at);
  }
  function openButton(pane_id, label) {
    const button = document.createElement("button"); button.type = "button"; button.className = "open";
    button.textContent = label; button.insertAdjacentHTML("beforeend", licon("chevron", 16));
    button.dataset.pane = pane_id;
    const at = Date.now();
    button.onclick = () => go(pane_id, at);
    return button;
  }
  // A pane named on a card (paneTag) opens it too.
  log.addEventListener("click", (event) => {
    const tag = event.target.closest?.(".voice-pane[data-pane]");
    if (tag) go(tag.dataset.pane, +tag.dataset.at);
  });
  // This turn's replies (a delivery between two splits it), the last one if it has one yet,
  // and an Open button under it, once per pane in the whole turn.
  const turnReplies = () => [...log.children].filter((row) => row.dataset.role === "model" && !row.dataset.done);
  const turnReply = () => turnReplies().at(-1);
  function chip(row, pane_id, label) {
    const offered = turnReplies().flatMap((reply) => [...reply.querySelector(".voice-open")?.children || []]);
    const holder = () => row.querySelector(".voice-open") || row.appendChild(Object.assign(document.createElement("div"), { className: "voice-open" }));
    return offered.find((button) => button.dataset.pane === pane_id) || holder().appendChild(openButton(pane_id, `Open ${label}`));
  }
  // open_pane: the button goes under this turn's reply, in the same bubble, whether it lands
  // before the text (the usual order) or after. `auto` (a resume the user just tapped Send
  // on) also takes that path at once.
  function offer({ pane_id, label, auto }) {
    const button = chip(turnReply() || add("model", ""), pane_id, label);
    if (auto) button.click();
  }
  // A pane as its sidebar row shows it, never by tmux id: its tool's logo, its name, its
  // session dimmed. A pane the page has not seen yet (one just opened) shows the daemon's label.
  // The names to bold: the page's pane list, and every name the daemon has used for a pane,
  // since a pane just opened (a resume) can be in the reply before it is in the list; this
  // chat's only, as a later one may name an old pane's words in passing.
  const heard = new Set(), names = () => [...panes().map(paneName), ...heard];
  // `window`: the daemon's " · window N" for a pane another one reads the same as (live._pane_name).
  function paneTag(id, label, window = "") {
    const pane = panes().find((p) => p.pane_id === id);
    const logo = pane && (Object.hasOwn(logos, pane.tool) ? logos[pane.tool] : "/tmux-logomark.svg");
    const name = pane ? `<img src="${logo}" alt="${esc(pane.tool || "tmux")}"><strong>${esc(paneName(pane))}</strong>${sessionOf(pane) ? `<span> · ${esc(sessionOf(pane))}</span>` : ""}`
      : `<strong>${esc(label || id)}</strong>`;
    // A button: tapping the pane opens it (the log's click handler).
    return `<button type="button" class="voice-pane" data-pane="${esc(id)}" data-at="${Date.now()}" title="Open">${name}${window && `<span>${esc(window)}</span>`}</button>`;
  }
  // What a card or a typed line does to a pane, drawn rather than told: the verb, the pane,
  // a key as a keycap, typed text quoted under it. `done`: it happened (past tense). The
  // model's relay label ("From the user (via text):") is dimmed: how it came, not what goes in.
  // Only a well-formed call is drawn: a malformed one keeps its sentence, as the daemon refuses it.
  const drawn = ({ pane_id, key, payload }) => !!pane_id && (typeof key === "string" ? !!key : typeof payload === "string");
  function action({ pane_id, label, window, key, payload, enter }, done) {
    const [press, type] = done ? ["Pressed", "Typed into"] : ["Press", "Type into"];
    const tag = paneTag(pane_id, label, window);
    if (key) return `<div class="voice-act">${press} ${keycap(key)} in ${tag}</div>`;
    const via = /^From the user \(via \w+\):\s*/.exec(payload)?.[0] || "";
    // Enter goes where it is pressed: at the end of the text, as it would be typed.
    return `<div class="voice-act">${type} ${tag}` +
      `<blockquote>${via && `<span>${esc(via)}</span>`}${esc(payload.slice(via.length))}${enter ? ` ${keycap("Enter")}` : ""}</blockquote></div>`;
  }
  // Which session a resume card means, past a title several can share (live._approved).
  function sessionMeta({ tool, cwd, last_active, id }) {
    const at = Date.parse(last_active), meta = document.createElement("small");
    const when = at && `${new Date(at).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })} · ${since({ state_since: at / 1000 })} ago`;
    meta.className = "voice-meta";
    meta.textContent = [[tool, cwd], [when, id]].map((line) => line.filter(Boolean).join(" · ")).filter(Boolean).join("\n");
    return meta;
  }
  function settle(current, id, label) {
    const card = current.proposals.get(id);
    if (!card) return;
    current.sending.delete(id);
    card.row.firstChild.textContent = label; card.actions.remove();
    if (label === "Approved" && drawn(card.card)) card.row.querySelector(".voice-act").outerHTML = action(card.card, true); current.proposals.delete(id); badge();
  }
  function deliver(current, frames) {
    if (current.listening && current.ws?.readyState === WebSocket.OPEN) frames.forEach((frame) => current.ws.send(JSON.stringify(frame)));
  }
  // On each connection: the taps not yet answered go (again), and the untapped cards are
  // checked, since a new message may have superseded one with the answer lost in a drop.
  function resync(current) {
    const untapped = [...current.proposals.keys()].filter((id) => !current.sending.has(id));
    deliver(current, [...current.sending.values(), ...(untapped.length ? [{ action: "sync", ids: untapped }] : [])]);
  }
  // Reconnect now rather than at the backoff's end (or a connect begun offline): a tap waits
  // on it, or the phone is back. An open socket is kept unless `force`d: woken with a card
  // waiting, it may be half-open, and the daemon hands a replaced socket's cards over.
  function revive(current = run, force = false) {
    if (!current?.ws || (current.ws.readyState === WebSocket.OPEN && !force)) return;
    clearTimeout(current.retry); try { current.ws.close(); } catch {}
    connect(current);
  }
  // A finished turn's rows grow no more, nor take the next turn's Open buttons.
  const finish = () => [...log.children].forEach((row) => { row.dataset.done = "true"; });
  // A dropped connection takes the daemon's queued turns with it, and so ends the turn under
  // way; ending the chat, its cards too.
  function drop(current) { current.turns = 0; current.delivered.clear(); finish(); badge(); }
  function expire(current) {
    [...current.proposals.keys()].forEach((id) => settle(current, id, "Expired"));
    drop(current);
  }
  function silence(current) {
    current.queued.forEach((source) => { try { source.stop(); } catch {} });
    current.queued.clear(); current.playAt = 0;
    forget(current, current.play?.currentTime);
  }
  // The phone's own read of the user talking over Live (bargein.js), for a voice with no
  // interruption event of its own (the server says so: talk_over "phone"). Stopped, the reply
  // it cut keeps streaming in (GPT-Live never stops sending), so it is dropped until the user
  // has finished and the voice has fallen silent between sentences, or DISCARD_MAX_S passes.
  // Only playing voice is talked over: a question put to a quiet Live drops nothing.
  function talkedOver(current, level, seconds) {
    const now = current.play.currentTime;
    // What comes back into the mic: the voice heard just now, each piece at the volume it
    // played at (recent(): kept past its end for the echo).
    const heard = recent(current).filter((s) => s.at <= now);
    const played = Math.max(0, ...heard.map((s) => s.level));
    const voiced = heard.some((s) => s.voiced && now < s.end);  // Live talking this moment
    current.heardAt = Date.now(); current.holdOff = false;
    if (current.discard) current.cutFor += seconds;  // time since the stop, heard by the mic
    const act = current.bargeIn(level, played, seconds, voiced);
    // Voice that came while the user still talks is the cut reply going on, not an answer.
    if (current.opening?.length && current.bargeIn.talking()) { current.opening = []; current.openingS = 0; current.paused = 0; }
    if (act) logTalkOver(current, act);
    if (act === "duck") volume(current, DUCK_GAIN);
    else if (act === "release") volume(current, 1);
    else if (act === "stop") {
      volume(current, 1);
      if (voiced) {
        silence(current); current.discard = Infinity; current.paused = 0; current.opening = []; current.openingS = 0;
        current.cutFor = 0;
      }
    } else if (act === "ended") reopen(current);
  }
  // Into the call's recording, so a call shows how fast the phone acted (what played is never
  // on the server's side of the wire). mic_ms places it on mic.wav's clock (not the server's
  // t_ms): the PCM sent on this socket up to the triggering frame. A marker without it has no
  // place in the saved audio: its frame was never sent (mute, backpressure), or none caused it.
  function logTalkOver(current, act, fromMic = true) {
    // Held with the batch its triggering block is in, and told once that batch is sent.
    const mic_ms = Math.round((current.micSent + current.micPending) * 1000 / CAPTURE_RATE);
    // late_ms: how long after its triggering sample was captured the phone acted (the block
    // can wait behind a busy page); see live-mode.md for when mic_ms + late_ms places the act.
    const late_ms = Math.round(late(current) * 1000);
    // A change no mic block caused (a mute, a stall's reset) has no place and no delay.
    (current.marks ||= []).push(fromMic ? { act, mic_ms, late_ms } : { act });
  }
  // The held markers, with their place in mic.wav once their batch went out (`sent`), or
  // without it when the batch was discarded (mute, backpressure, a closing socket).
  function tellMarks(current, sent) {
    const marks = (current.marks || []).splice(0);
    if (current.ws?.readyState !== WebSocket.OPEN) return;
    const saved = Math.floor(current.micSent * 1000 / CAPTURE_RATE);  // never past mic.wav's end
    for (const { act, mic_ms, late_ms } of marks) {
      const timing = mic_ms === undefined ? {} : { late_ms, ...(sent ? { mic_ms: Math.min(mic_ms, saved) } : {}) };
      try { current.ws.send(JSON.stringify({ action: "talk_over", act, ...timing })); } catch {}
    }
  }
  // Back from a stall of the mic (capture suspended): what was held, paused or heard before it
  // is stale, and a hold can be trusted again; what was stopped stays so until the mic, heard
  // again, says the user is done.
  function resumed(current) {
    current.opening = []; current.openingS = 0; current.paused = 0; current.cutFor = 0;
    current.bargeIn.quiet(true); unduck(current); current.lastChunk = null;
    current.heardAt = Date.now();
  }
  function unduck(current) {  // full volume, said so if it was lowered
    if (!current.duck) return;
    if (current.duck.gain.value < 1) logTalkOver(current, "release", false);
    volume(current, 1);
  }
  // The user has finished (or muted): drop the cut reply only until its voice falls silent,
  // at once when it already has.
  function reopen(current) {
    if (current.discard !== Infinity) return;
    if (Date.now() - current.heardAt > HOLD_MAX_S * 1000) {  // from before a stall of the mic
      current.opening = []; current.openingS = 0; current.paused = 0; current.lastChunk = null;
    }
    // The voice gone quiet since before the user finished is a pause (it may stop sending
    // rather than send silence); a gap that starts later may be the network, and is not.
    if ((Date.now() - (current.lastChunk ?? Date.now())) / 1000 > PAUSE_GAP_S) current.paused ||= 1;
    const opening = current.opening.splice(0); current.openingS = 0;
    current.discard = opening.length || current.paused ? 0 : current.play.currentTime + DISCARD_MAX_S;
    for (const [data, rate] of opening) { try { playAudio(current, { data, sample_rate: rate }); } catch {} }
  }
  function volume(current, gain) {  // what has not played yet plays at the new volume
    const now = current.play.currentTime, was = current.duck.gain.value;
    current.rendered = current.rendered.flatMap((s) => s.end <= now ? [s] : s.at >= now
      ? [{ ...s, level: s.level * gain / was }]  // a piece playing now: split where it changed
      : [{ ...s, end: now }, { ...s, at: now, level: s.level * gain / was }]);
    current.duck.gain.value = gain;
  }
  // How long ago the mic block now being handled was captured.
  const late = (current) => Math.max(0, (current.capture?.currentTime ?? 0) - (current.capturedUntil ?? Infinity));
  function recent(current) {
    const now = current.play?.currentTime;
    return (current.rendered = current.rendered.filter((s) => now <= s.end + ECHO_TAIL_S));
  }
  // Muted, or on a new connection, nobody is talking over Live: nothing stays ducked or
  // dropped, and what the detector learned of the room stays.
  function unheard(current, fresh = false) {
    // Voice held while the user was audible is the old reply: neither it nor its pause opens.
    if (current.bargeIn.talking() && current.opening.length) {
      current.opening = []; current.openingS = 0; current.paused = 0;
    }
    current.bargeIn.quiet();
    if (fresh) {  // a new socket: a new recording, which owes nothing to the old one's markers
      current.marks = []; current.clearPending?.(); current.clearFrame?.();  // its mic audio too
      volume(current, 1); current.discard = 0; current.opening = [];
    } else {
      unduck(current); tellMarks(current, false);  // a mute: no mic frame placed it
      reopen(current);
    }
  }
  // The user is speaking (a provider with no interruption event of its own): drop the voice
  // queued beyond what is playing, the backlog a stall leaves. What is playing, and audio
  // that keeps pace, plays on; while muted, nothing the user says reaches the model.
  function catchUp(current) {
    // With the phone's own detector on, a late caption cannot tell a fresh reply from the cut
    // one; the detector, which hears the user as they speak, decides instead.
    if (current.muted || !current.play || current.talkOver) return;
    const keep = current.play.currentTime + CATCH_UP_S;
    current.queued.forEach((source) => {
      if (source.at > keep) { try { source.stop(); } catch {} current.queued.delete(source); }
    });
    current.playAt = Math.max(current.play.currentTime,
      ...[...current.queued].map((source) => source.at + source.buffer.duration));
  }
  // Everything stopped at `at`: what was heard until then still echoes a moment, the rest never.
  function forget(current, at) {
    if (!current.rendered) return;
    current.rendered = current.rendered.filter((s) => s.at <= at)
      .map((s) => ({ ...s, end: Math.min(s.end, at) }));
  }
  async function keepAwake(current) {
    if (run !== current || document.hidden || !navigator.wakeLock || current.wakePending ||
        (current.wakeLock && !current.wakeLock.released)) return;
    current.wakePending = true;
    try {
      const lock = await navigator.wakeLock.request("screen");
      if (run !== current || document.hidden) await lock.release();
      else current.wakeLock = lock;
    } catch { /* Optional: low-power mode or browser policy can deny wake locks. */ }
    finally { current.wakePending = false; }
  }
  function audioStatus(current) {
    if (run !== current) return;
    paintStarters();
    if (current.text) return status(current.listening ? "Connected" : current.connectionStatus || "Connecting...");
    const tracks = current.stream?.getAudioTracks() || [];
    const interrupted = current.capture?.state !== "running" ||
      tracks.some((track) => track.muted) || current.output?.paused || current.audioSession?.state === "interrupted";
    if (!interrupted && current.stream) current.resolveReady?.();
    if (!current.listening && !current.stream) return;
    status(interrupted ? "Audio interrupted. Return to the app and tap the microphone to resume." :
      current.muted ? "Microphone muted" : current.listening ? `Listening / ${current.model || "Default"}` : current.connectionStatus || "Connecting...");
  }
  function resumeAudio(current, userGesture = false) {
    // A stopped context's clock stands still: a live stream's queue would play late after it.
    if (current.continuous && current.capture?.state !== "running") silence(current);
    audioStatus(current);
    if (run !== current || (current.resuming && !userGesture) || !current.stream) return;
    const attempt = {}; current.resuming = attempt;
    // Try once per lifecycle/state event, including when backgrounded. WebKit
    // can permit resume while capturing; never spin if the OS denies it.
    const retries = [];
    if (current.capture.state !== "running" && current.capture.state !== "closed") retries.push(current.capture.resume());
    if (current.output.paused) retries.push(current.output.play());
    Promise.allSettled(retries).finally(() => {
      if (current.resuming === attempt) current.resuming = null;
      audioStatus(current);
    });
  }
  function watchAudio(current) {
    const changed = () => resumeAudio(current);
    current.capture.onstatechange = changed;
    current.output.onpause = changed;
    current.output.onplaying = changed;
    for (const track of current.stream.getAudioTracks()) {
      // A mute can come with capture paused, and no block to say so: the detector's runs and
      // its partial frame start over, as for a muted block (nothing is ended by it).
      track.onmute = () => { current.clearFrame?.(); current.bargeIn?.skipped(); changed(); };
      // Blocks captured while it was muted can still be on their way: not judged (the tap).
      track.onunmute = () => { current.unmutedAt = current.capture?.currentTime; changed(); };
      track.onended = () => { if (run === current) stop("Microphone disconnected. Start Live Mode again."); };
      if (track.readyState === "ended") { track.onended(); return; }
    }
    current.audioChanged = changed;
    current.audioSession?.addEventListener("statechange", changed);
    changed();
  }
  function stop(message = "Session ended") {
    const current = run; run = null; sequence++;
    if (current) {
      ended = spoken(current);
      expire(current);
      // Turns queued for a chat that never connected: shown, so nothing typed vanishes.
      for (const [frame, thumbs] of current.pending) add("error", `Not sent: ${frame.text}`, false, thumbs);
      clearTimeout(current.retry); clearTimeout(current.deadline);
      current.resolveReady?.();
      current.wakeLock?.release().catch(() => {});
      if (current.ws?.readyState === WebSocket.OPEN) {
        tellMarks(current, false);  // what the phone did before its last batch filled
        try { current.ws.send(JSON.stringify({ action: "stop" })); } catch {}
      }
      try { current.ws?.close(); } catch {}
      if (current.audioChanged) current.audioSession?.removeEventListener("statechange", current.audioChanged);
      // Release our audio category without overwriting a change made elsewhere.
      try {
        if (current.audioSession?.type === "play-and-record") current.audioSession.type = current.previousAudioType;
      } catch { /* Audio Session is optional. */ }
      current.stream?.getTracks().forEach((track) => {
        track.onmute = track.onunmute = track.onended = null; track.stop();
      });
      if (current.capture) current.capture.onstatechange = null;
      if (current.output) {
        current.output.onpause = current.output.onplaying = null;
        current.output.pause(); current.output.srcObject = null;
      }
      current.destination?.stream.getTracks().forEach((track) => track.stop());
      current.destination?.disconnect(); current.duck?.disconnect();
      current.nodes.forEach((node) => { try { node.disconnect(); } catch {} });
      silence(current);
      current.capture?.close().catch(() => {});
    }
    status(message); paint();
  }
  function playAudio(current, { data, sample_rate: sampleRate = PLAYBACK_RATE, continuous }) {
    const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
    const pcm = new Int16Array(bytes.buffer);
    if (!pcm.length) return;  // nothing to play, and no buffer can hold nothing
    const silent = pcm.every((s) => Math.abs(s) < SILENT_PEAK);
    current.continuous = continuous;
    if (continuous) {
      if (current.play.state !== "running") return silence(current);
      if (current.playAt - current.play.currentTime > MAX_LAG_S && silent) return;
    }
    // A gap between chunks is a pause too: the voice may stop sending instead of sending silence.
    const arrived = Date.now(), gap = current.lastChunk ? (arrived - current.lastChunk) / 1000 : 0;
    current.lastChunk = arrived;
    if (gap > PAUSE_GAP_S && current.discard === Infinity && !current.holdOff) current.paused += gap;
    if (current.discard) {
      // GPT-Live does not talk over a speaking user, and its own stop comes within about two
      // seconds of theirs: whatever it sends once the mic has listened DISCARD_CAP_S past the
      // stop is new, played even if the mic still hears something (a noise it cannot tell from
      // speech). Time the mic was stalled does not count: the stall rules cover that.
      const heard = Date.now() - current.heardAt <= HOLD_MAX_S * 1000;  // else the stall rules
      if (heard && current.cutFor > DISCARD_CAP_S) {  // the window too
        const opening = current.opening.splice(0);
        current.discard = 0; current.openingS = 0;
        for (const [d, r] of opening) { try { playAudio(current, { data: d, sample_rate: r }); } catch {} }
      }
      if (current.discard === Infinity) {  // the user still talking
        // GPT-Live stops its reply for the user and answers once they finish: voice after a
        // pause may be that answer, so it is held, pauses and all, until the mic says the user
        // has stopped (within QUIET_S), and then plays whole; heard over their speech, it is
        // the old reply going on, and dropped (talkedOver).
        if (current.opening.length || (!silent && current.paused && !current.holdOff)) {
          current.opening.push([data, sampleRate]);
          // More than a burst's worth, or longer than one, with no word from the mic (its
          // capture stalled): not an answer to wait for, and nothing more is held until the mic
          // is heard again (talkedOver).
          if ((current.openingS = (current.openingS || 0) + pcm.length / sampleRate) > HOLD_MAX_S
              || Date.now() - current.heardAt > HOLD_MAX_S * 1000) {
            current.opening = []; current.openingS = 0; current.paused = 0; current.holdOff = true;
          }
        } else if (silent && !current.holdOff && Date.now() - current.heardAt <= HOLD_MAX_S * 1000) {
          current.paused += pcm.length / sampleRate;
        }
        return;
      } else if (current.play.currentTime < current.discard && !silent) return;
      current.discard = 0;
    }
    const buffer = current.play.createBuffer(1, pcm.length, sampleRate);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 0x8000;
    const source = current.play.createBufferSource(); source.buffer = buffer;
    source.level = Math.sqrt(channel.reduce((sum, v) => sum + v * v, 0) / (channel.length || 1));
    source.connect(current.duck || current.destination); current.queued.add(source);
    source.onended = () => current.queued.delete(source);
    current.playAt = Math.max(current.playAt, current.play.currentTime);
    source.at = current.playAt; source.start(current.playAt); current.playAt += buffer.duration;
    if (current.talkOver) recent(current).push({ at: source.at, end: current.playAt, voiced: !silent,
      level: source.level * current.duck.gain.value });
  }
  async function capture(current) {
    // See lm-tap-at.js for why the tap worklet has to be a same-origin file rather than an inline blob: module.
    // A page loaded before a rollback finds no lm-tap-at.js: the unstamped tap does (its blocks
    // count as captured when handled).
    const name = await current.capture.audioWorklet.addModule("/lm-tap-at.js").then(() => "lm-tap-at",
      () => current.capture.audioWorklet.addModule("/lm-tap.js").then(() => "lm-tap"));
    if (run !== current) return;
    const source = current.capture.createMediaStreamSource(current.stream);
    const tap = new AudioWorkletNode(current.capture, name);
    const mute = current.capture.createGain(); mute.gain.value = 0;
    const rate = current.capture.sampleRate;
    let pending = new Float32Array(0), resample, energy = 0, counted = 0;
    current.clearFrame = () => { energy = counted = 0; };  // a partial detector frame
    current.bargeIn = bargeIn(); current.rendered = [];
    // A fresh downsampler too: its filter history would carry ~1 ms of pre-mute audio.
    current.clearPending = () => {
      pending = new Float32Array(0); resample = rate !== CAPTURE_RATE && downsampler(rate, CAPTURE_RATE);
      tellMarks(current, false);  // their batch is gone
    };
    current.clearPending();
    tap.port.onmessage = ({ data: message }) => {
      // The worklet stamps each block with when it was captured (a bare block, from an older
      // worklet or a test, counts as captured just now).
      const data = message.samples ?? message;
      current.capturedUntil = Number.isFinite(message.at) ? message.at : current.capture?.currentTime ?? 0;
      // Where this block will sit in what is sent: the triggering block counts (micPending).
      current.micPending = Math.round((pending.length + data.length) * CAPTURE_RATE / rate);
      // A track the browser muted sends zeros, which are not the user falling quiet.
      const heard = !current.stream?.getAudioTracks().some((track) => track.muted);
      // The detector's contract with a busy page: a block handled within ECHO_TAIL_S of its
      // capture is judged as if captured now, against what plays now (that much skew is
      // accepted); one handled later is sent but not judged, and the frame it would have
      // joined starts over. Nothing more is matched to past playback (live-mode.md).
      const stale = late(current) > ECHO_TAIL_S || current.capturedUntil <= (current.unmutedAt ?? -Infinity);
      if (run === current && current.listening && !current.muted && current.talkOver && heard && !stale) {
        if (Date.now() - (current.heardAt ?? Date.now()) > HOLD_MAX_S * 1000) {
          resumed(current); energy = counted = 0;  // a frame begun before the stall is not this
        }
        for (const v of data) energy += v * v;
        if ((counted += data.length) >= rate * FRAME_S) {  // as long as the blocks made it
          talkedOver(current, Math.sqrt(energy / counted), counted / rate); energy = counted = 0;
        }
      } else {
        energy = counted = 0;
        if (stale) current.bargeIn?.skipped();  // judged by nobody: not quiet either (a muted
        // track's blocks: its mute event has done the same)
      }
      const live = run === current && current.listening && !(current.muted && !current.frameMs);
      if (!live || current.ws?.readyState !== WebSocket.OPEN || current.ws.bufferedAmount > MAX_SOCKET_BACKLOG) {
        if (live) current.lost = (current.lost || 0) + pending.length + data.length; // told to the server's recording
        pending = new Float32Array(0); tellMarks(current, false); return;
      }
      const joined = new Float32Array(pending.length + data.length);
      joined.set(pending);
      // A worklet message captured before the toggle can arrive after mute.
      // Float32Array already appended data.length ZERO samples: the buffer still
      // grows while muted, preserving GPT-Live framing without copying mic audio.
      if (!current.muted) joined.set(data, pending.length);
      pending = joined; current.micPending = Math.round(pending.length * CAPTURE_RATE / rate);
      if (pending.length < (current.frameMs ? rate * current.frameMs / 1000 : MIN_FRAME_SAMPLES)) return;
      let samples = pending; pending = new Float32Array(0); current.micPending = 0;
      if (resample) samples = resample(samples);
      const pcm = new Int16Array(samples.length);
      for (let i = 0; i < samples.length; i++) pcm[i] = Math.max(-1, Math.min(1, samples[i])) * 0x7fff;
      const bytes = new Uint8Array(pcm.buffer);
      let binary = "";
      for (let i = 0; i < bytes.length; i += CHAR_CHUNK) binary += String.fromCharCode(...bytes.subarray(i, i + CHAR_CHUNK));
      current.ws.send(JSON.stringify({ action: "audio", data: btoa(binary), lost_ms: Math.round((current.lost || 0) * 1000 / rate) }));
      current.micSent += pcm.length;  // what reaches the recording (mic.wav holds no lost gaps)
      tellMarks(current, true);
      current.lost = 0;
    };
    source.connect(tap); tap.connect(mute); mute.connect(current.destination);
    current.nodes = [source, tap, mute];
  }
  function connect(current) {
    if (run !== current) return;
    const query = new URLSearchParams();
    if (session) query.set("session", session);
    if (current.model) query.set("model", current.model);
    if (current.text) query.set("mode", "text");
    if (!current.up) query.set("fresh", "1"); // a new chat: drop any cards an offline end left parked
    current.viewing = dialog.open && !document.hidden; query.set("viewing", current.viewing ? "1" : "0");
    let ws;
    try { ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/live-mode?${query}`); }
    catch { stop(`Could not connect to ${name(current)}.`); return; }
    // A new socket is not listening until it says so, even when it replaced an OPEN one,
    // and an echo lost with the old socket never comes.
    current.ws = ws; current.listening = false; current.held = false; current.thumbs = [];
    current.micSent = current.micPending = 0;  // a new socket: a new recording, its clock from zero
    if (current.bargeIn) unheard(current, true);  // a new provider session owes nothing to the old
    clearTimeout(current.deadline);
    current.deadline = setTimeout(() => {
      if (run !== current || current.listening) return;
      if (!current.proposals.size) return stop(`${name(current)} connection timed out. Try again.`);
      try { ws.close(); } catch {}
      connect(current);
    }, CONNECT_DEADLINE_MS);
    ws.onmessage = ({ data }) => {
      if (run !== current || current.ws !== ws) return;
      let message; try { message = JSON.parse(data); } catch { return; }
      if (message.type === "status") {
        if (current.held && current.dirty && current.proposals.size && message.status === "connecting") return revive(current, true);
        current.frameMs = message.frame_ms; current.talkOver = message.talk_over === "phone" && !!current.duck;
        current.up = true; current.listening = message.status === "listening";
        if (!current.listening) drop(current);
        current.held = message.status === "reconnecting"; current.dirty = false; // see viewing()
        if (current.listening) { clearTimeout(current.deadline); current.tries = 0; viewing(current); if (current.text) restore(current); resync(current);
          for (const turn of current.pending.splice(0)) sendText(...turn); }
        current.connectionStatus = message.status === "reconnecting" ? "Reconnecting..." : "Connecting...";
        audioStatus(current);
      } else if (message.type === "transcript") add(message.role, message.text, message.new_segment, "images" in message ? current.thumbs.shift() : []);
      else if (message.type === "turn_complete") {
        // The reply offers each pane the turn messaged, once its rows are all in, so the
        // buttons sit under its text whatever order the deliveries and the text came in.
        for (const [pane_id, label] of current.delivered) chip(turnReply() || add("model", ""), pane_id, label);
        current.delivered.clear(); finish();
        current.turns = Math.max(0, current.turns - 1); badge(); // a queued turn may follow
      }
      else if (message.type === "typed") {
        heard.add(message.label);
        add("typed", `${message.label}: ${message.text}`).lastChild.innerHTML = drawn(message)
          ? action({ ...message, enter: message.submitted }, true) : `${paneTag(message.pane_id, message.label)}: ${esc(message.text)}`;
        // A delivery out of any turn (a parked card approved after a reconnect) is its card alone.
        if (current.turns || !current.text) current.delivered.set(message.pane_id, message.label);
      }
      else if (message.type === "error") {
        // A refused turn gets no answer; any other error ends the session's turns.
        if (message.refused) current.thumbs.shift();
        current.turns = message.refused ? Math.max(0, current.turns - 1) : 0;
        add("error", message.message);
      }
      else if (message.type === "propose") propose(current, message);
      else if (message.type === "open_pane") offer(message);
      else if (message.type === "expired") settle(current, message.id, "Expired");
      else if (message.type === "decided") settle(current, message.id, message.ok ? "Approved" : message.ok === null ? "Cancelled — you sent a new message" : "Declined");
      else if (message.type === "interrupted") silence(current);
      else if (message.type === "user_speaking") catchUp(current);
      else if (message.type === "audio") { try { playAudio(current, message); } catch { add("error", "Could not play this audio chunk."); } }
    };
    ws.onclose = (event) => {
      if (run !== current || current.ws !== ws) return;
      clearTimeout(current.deadline); current.listening = false; drop(current);
      const { retry, refusal } = liveClose(event);
      // The daemon keeps a card for half an hour (live.PARKED_SECONDS), and the tunnel takes
      // a minute to come back from its hourly drop: while one waits, keep trying, capped,
      // whatever the close (a restart's is clean: the reconnect learns the card expired).
      const waiting = current.proposals.size && event.code !== 1008;
      if (current.up && (waiting || (retry && current.tries < MAX_RECONNECT_TRIES))) {
        current.connectionStatus = "Connection lost. Reconnecting...";
        audioStatus(current);
        current.retry = setTimeout(() => connect(current), 1000 * 2 ** Math.min(current.tries++, MAX_RECONNECT_TRIES - 1));
      // A refusal says whether to reload the tab or go set a key; "Try again" names the
      // one action that cannot help.
      } else if (refusal) stop(refusal);
      else stop(event.code === 1000 ? "Session ended" : `${name(current)} disconnected. Try again.`);
    };
  }
  async function start() {
    const token = ++sequence;
    const current = { model: $("voice-model").value, text: mode === "text", proposals: new Map(), sending: new Map(), delivered: new Map(), thumbs: [], pending: [], turns: 0, nodes: [], queued: new Set(), playAt: 0, tries: 0, up: false, listening: false, muted: false };
    run = current; dialog.classList.remove("beside"); log.replaceChildren(); heard.clear(); status(current.text ? "Connecting..." : "Connecting microphone..."); paint();
    if (current.text) {
      $("voice-switch").value = current.model;
      try { localStorage.setItem(CHAT_MODEL_KEY, current.model); } catch {}
      audioStatus(current); connect(current); return;
    }
    current.deadline = setTimeout(() => {
      if (run === current) stop("Microphone setup timed out. Start Live Mode again.");
    }, CONNECT_DEADLINE_MS);
    try {
      if (!navigator.mediaDevices?.getUserMedia) throw new Error("Microphone capture requires HTTPS and a supported browser.");
      // Tell supporting browsers this is a duplex conversation before opening
      // the mic. This requests appropriate audio focus, not background permission.
      try {
        const audioSession = navigator.audioSession;
        if (audioSession) {
          const previous = audioSession.type;
          audioSession.type = "play-and-record";
          current.audioSession = audioSession; current.previousAudioType = previous;
        }
      } catch { /* Browsers without Audio Session keep their default routing. */ }
      // WebKit's background exemption uses a processing context with a media
      // stream destination, not the hardware destination (WebKit bug 231105).
      // One duplex graph drives real assistant playback through an audio element.
      current.play = current.capture = new AudioContext();
      current.destination = current.capture.createMediaStreamDestination();
      current.duck = current.capture.createGain(); current.duck.connect(current.destination);
      current.output = new Audio(); current.output.srcObject = current.destination.stream;
      // A second resume/play can succeed while an earlier request stays pending.
      // Observe actual state changes instead of awaiting those original promises.
      const ready = new Promise((resolve) => { current.resolveReady = resolve; });
      current.capture.resume().catch(() => audioStatus(current));
      current.output.play().catch(() => audioStatus(current));
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
      if (sequence !== token) { stream.getTracks().forEach((track) => track.stop()); return; }
      current.stream = stream; watchAudio(current);
      if (run !== current) return;
      paint();
      keepAwake(current);
      await capture(current);
      if (run !== current) return;
      await ready;
      if (run !== current) return;
      try { localStorage.setItem("tmuxrc-live-model", current.model); } catch {}
      audioStatus(current); connect(current);
    } catch (error) {
      if (run !== current) return;
      report("mic", error);
      stop(`${error.name === "NotAllowedError" ? "Microphone access denied. Allow microphone access for this site." : "Live Mode could not start: " + error.message}`);
    }
  }
  const voice = () => { if (!run) mode = "voice"; paint(); show(); if (run) resumeAudio(run, true); };
  // Chat: a text session on the last chat model used (else the first), no picker and no mic.
  // `now` false (New session's Chat tab) only shows its composer: the first turn starts it.
  // A conversation already running (either mode) is just brought back.
  function openChat(now = true) {
    const models = chatModels(), model = models.find((entry) => entry.label === saved(CHAT_MODEL_KEY)) || models[0];
    show(); // first, so a new chat's handshake says it opened in view
    if (!run && model) { mode = "text"; $("voice-model").value = model.label; if (now) start(); else { ended = false; log.replaceChildren(); status(""); paint(); } } // not an ended chat's
  }
  $("live-mode").onclick = voice;
  $("chat").onclick = () => docked() ? hide() : openChat(); // a docked panel toggles: nothing covers the button
  // A question from elsewhere in the app: into the open conversation, else a new chat's
  // first turn once it is listening.
  function ask(text) {
    openChat();
    const frame = { action: "text", text, images: [] };
    if (sendText(frame) === false) run?.pending.push([frame]); // in order: none is dropped
  }
  $("voice-switch").onchange = () => {
    if (!run?.text || $("voice-switch").value === run.model) return;
    const pending = run.pending; $("voice-model").value = $("voice-switch").value; stop(); start();
    run.pending.push(...pending); // a first turn queued for the old model goes to the new one
  };
  $("voice-close").onclick = hide;
  // Docked, the chat can take the work column instead (app.js route() leaves it for a pane).
  $("voice-max").onclick = () => { dialog.classList.toggle("max"); paint(); };
  dialog.addEventListener("cancel", minimize); // Escape, modal only
  // Docked, Escape is no close request, so take it here: only from inside the panel.
  dialog.addEventListener("keydown", (event) => { if (event.key === "Escape" && docked()) hide(); });
  // Crossing the breakpoint reopens the same panel the other way: same session and log.
  wide?.addEventListener?.("change", () => { if (dialog.open) { hide(); dialog.classList.remove("beside"); show(); } }); // a sheet or the dock, never beside
  dialog.addEventListener("close", badge);
  // The X beside minimize: end the chat AND dismiss the sheet, so nothing is left to close.
  // (Voice keeps End Live Mode: its sheet stays up for the model picker to start again.)
  $("voice-end").onclick = () => { stop(); dialog.close(); };
  $("voice-start").onclick = () => run ? stop() : start();
  $("voice-mute").onclick = () => {
    if (!run?.stream) return;
    run.muted = !run.muted;
    run.clearPending?.(); run.clearFrame?.(); if (run.bargeIn) unheard(run);
    run.stream.getAudioTracks().forEach((track) => { track.enabled = !run.muted; });
    paint(); audioStatus(run); resumeAudio(run, true);
  };
  window.addEventListener("pagehide", () => stop());
  const wake = () => { capabilities(); revive(run, !!run?.proposals.size); };
  window.addEventListener("online", wake);
  // Switching apps is visibilitychange, not navigation: keep the microphone and
  // socket alive. pagehide still releases capture when leaving this document.
  window.addEventListener("pageshow", () => { if (run) { resumeAudio(run); keepAwake(run); } pullTaps(); });
  document.addEventListener("visibilitychange", () => {
    // Back in view, any forced reconnect goes first: its handshake carries the view, so
    // viewing() has nothing left to change, rather than reviving a socket wake() replaces.
    if (!document.hidden) { wake(); pullTaps(); }
    if (run) { resumeAudio(run); keepAwake(run); viewing(); }
  });
  // A notification tap (sw.js) has two triggers, since iOS can lose a message to the page
  // it is waking: the worker's message, and the tap the worker recorded, pulled whenever the
  // page comes back or boots. A "Chat needs you" tap brings back the chat holding its card,
  // even minimized; only that card's chat answers, and doing it twice is harmless. Any other
  // tap opens its address (onLink) in the window on screen, once, and never one older than a
  // tap already opened: both triggers carry the tap's `at`, and a slow read can land late. A
  // tap is spent once acted on, so a later return to the app never reopens what was left
  // since. iOS may show the page before the worker has even run, so each return reads again
  // shortly after.
  // A killed page has no chat left to bring back (it lived in the page): that tap does nothing.
  // The page never deletes or rewrites a shared entry, since another write (the worker's
  // next tap, another window's spend) could land between its read and its write: spending a
  // tap adds a key of the tap's own, named by its `at`.
  const spentKey = (tap) => `${SPENT_KEY}/${tap.at}`;
  const recorded = async (cache) => {
    const tap = await (await cache.match(TAP_KEY))?.json();
    return tap && !(await cache.match(spentKey(tap))) ? tap : undefined;
  };
  const spend = (mine) => caches.open(TAP_CACHE).then(async (cache) => {
    const tap = await recorded(cache);
    if (tap && mine(tap)) await cache.put(spentKey(tap), new Response(""));
  }).catch(() => {});
  function bringBack(id) {
    const card = run?.proposals.get(id);
    if (!card) return false;
    show(); card.actions.scrollIntoView?.({ block: "nearest" });
    spend((tap) => tap.chat === id);
    return true;
  }
  let followed = 0;
  const follow = ({ open, at }) => {
    if (at === undefined) onLink(open); // the previous worker's message, which records no address
    else if (at > followed) { followed = at; spend((tap) => tap.at === at); onLink(open); }
  };
  async function pullTap() {
    try {
      const tap = await recorded(await caches.open(TAP_CACHE));
      if (!tap || Date.now() - tap.at >= TAP_FRESH_MS) return;
      if (tap.chat) bringBack(tap.chat); else if (tap.open && !document.hidden) follow(tap);
    } catch { /* no Cache Storage (an insecure context): the message is the only path */ }
  }
  const pullTaps = () => TAP_READS_MS.forEach((ms) => setTimeout(pullTap, ms));
  navigator.serviceWorker?.addEventListener("message", ({ data, ports }) => {
    if (data?.chat) ports[0]?.postMessage(bringBack(data.chat));
    else if (data?.open) follow(data);
  });
  window.addEventListener("focus", pullTaps);
  paint(); capabilities(); pullTaps();
  // What a reload would lose, each with the way to it (app.js words a voice call itself). A conversation lives in this
  // page alone, so one with a turn in it goes for good; so does one that `ended` with its log
  // still on screen.
  const spoken = (chat) => chat.text && (chat.hasTurn || chat.pending.length > 0);
  function unsaved() {
    const chat = run ? spoken(run) : dialog.open && ended, doing = run?.proposals.size ? " (waiting for your OK)" : run?.turns ? " (still answering)" : "";
    // An ended chat is only brought back: openChat would clear its log. Unsent text shows with no chat model too.
    return [[chat && `your chat with the assistant${doing}`, show],
      [typed.unsent(" for the assistant"), run || chat ? show : () => { openChat(false); mode = "text"; paint(); status(why(true)); }]];
  }
  // kind: the mode a running conversation is in (open[] of the other one only brings it back).
  return { isActive: () => !!run, unsaved, kind: () => run && (run.text ? "chat" : "voice"), refresh: capabilities, ask, why, open: { chat: openChat, voice } };
}
