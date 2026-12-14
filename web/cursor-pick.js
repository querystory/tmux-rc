// Picking a row in a "cursor" picker — a highlighted list you ARROW through, where
// neither a digit nor the row's own text selects anything (both land in the widget's
// search box, which is what made tapping a /resume session do nothing, issue #206).
//
// Everything surface-specific arrives as `io`, so the walk itself is one implementation
// with one set of tests (the classifier says "cursor" for a picker, and typing the row's
// text into its search box is the failure this exists to prevent):
//
//   io.question()   → the pane's current question object, or null if it is gone
//   io.parsedAt()   → parsed_at of the frame that question() came from (seconds, float)
//   io.sendKey(k, q) → send ONE tmux key-name, no Enter, only to the very picker screen
//                     question q was read off (the server compares q.picker, see /send).
//                     Resolves truthy only if DELIVERED: { picker, row }, the digest and
//                     highlighted row of the screen the key made (/send reads them back),
//                     or true where it read none. STALE if refused unsent because the
//                     card's picker lags the screen (the refusal asks for a reparse).
//   io.sendText(t, q) → type literal text, NO Enter appended. Same contract.
//   io.note(msg)    → say something to the user
//   io.committed()  → optional: the select was delivered (the walk then waits for the
//                     picker to close before it resolves)
//
// The delivery contract on sendKey/sendText is load-bearing, not politeness: a move that
// was never delivered leaves the highlight where it was, so every later step computed
// from "I moved once" is off by one and the walk commits the WRONG ROW. Both surfaces
// used to swallow POST failures and resolve anyway; they no longer do.
//
// An adapter may assume the pane still exists inside sendKey/sendText — question() is
// checked immediately before each of them with no await in between.

// What an option tap sends, for the two styles that take one send ("cursor" walks, above).
// "text" types the option as a reply, so it needs Enter. A "menu" acts on its shortcut
// alone — Codex commits on the digit itself — so an appended Enter lands on whatever
// comes NEXT (model picker → reasoning menu) and confirms that menu's default. Nothing
// follows the shortcut: a follow-up key can misfire into a live agent just the same, and
// if the tap changed nothing the card simply stays for the user to act on.
// A menu's shortcut is always its row's digit, even when the rows read Yes / No: Claude
// Code's "❯ 1. Yes / 2. No" permission box ignores a bare y, so a y/n shortcut left the
// tap doing nothing. Digits are what the classifier requires to call a widget a menu.
// Rows 10 and later have no one-key shortcut (Codex commits the "1" of "10" as row 1),
// so answerBody returns null for them and the caller sends nothing.
// A digit names a row, not an ask: a stale "1" would approve whatever prompt replaced
// the one on the card. So a menu answer carries its question's fingerprint (`fp`, from
// /api/state), and the server refuses it once the pane holds a different question.
// A "key" notice ("r retry  f fork") takes the option's own key from `keys`, the same way:
// a character typed as itself, a chord ("C-k") sent by its tmux name.
export function answerBody(q, opt, i) {
  const key = q.answer_style === "key" && q.keys?.[i];
  if (q.answer_style === "key") return key ? { keys: key, enter: false, literal: [...key].length === 1, question: q.fp } : null;
  if (q.answer_style !== "menu") return { keys: opt, enter: true, literal: true };
  return i < 9 ? { keys: String(i + 1), enter: false, literal: true, question: q.fp } : null;
}
// A chord answers a command its card never names, so it goes only while the live frame the
// phone painted shows that very card's question: /live's token beside it (`live`) is `q.fp`.
// A stalled stream's token is the old ask's; a stream that ran ahead pairs the old card's
// keys with the new ask's. Either way the tap waits for the two to agree.
export const shownChord = (q, live) => !!q.fp && q.fp === live;
// What a chord tap does. `seen` is the token the pane's terminal last painted beside its
// latest frame, kept when the view goes back to the card: on a phone the card and the
// terminal are never on screen together, so the tap that follows a look is always made
// from the card. "send" once that token is the card's (/send still refuses it if the
// screen has moved on since); "changed" while the terminal on screen (`showing`) pairs its
// frame with another one, so a fresh parse must bring the card up to it; else "look":
// open the terminal to show the command.
export const chordTap = (q, seen, showing) => shownChord(q, seen) ? "send" : showing ? "changed" : "look";

// How many moves we will walk before handing over to the widget's own search box; each is
// read back by /send in well under a second. Further than NEAR, a picker with a search
// box is filtered instead: two keys, not twenty.
export const CURSOR_MAX_STEPS = 30;
const NEAR = 3;
const STALE_RETRIES = 3; // refusals a walk rides out (each waits for a reparse), uncharged
export const STALE = "stale";
const PARSE_WAIT_MS = 15000; // per move: a long list reparses in ~8s; a wedged parse must not strand the walk
const SETTLE_MS = 4000;     // after the commit, before the lock is handed back
const POLL_MS = 120;
// Claude Code drops an Enter that lands within 250ms of an arrow (its picker's misfire guard).
const ARM_MS = 300;

// One wording for every dead end. They are all the same thing from the user's side —
// this UI cannot drive that widget — and the alternative to saying it is the silent
// no-op the whole feature exists to remove.
const STUCK = "Can't select that row from here — use the keyboard.";
// An answer delivered to a screen that did not change: the widget ignored it.
export const UNTAKEN = "That didn't take; try Keys.";
// A walk spans several seconds and several sends. Each step releases the surface's own
// send guard while it waits for the next frame, which is exactly the gap a second tap
// falls into — and two interleaved walks commit on whichever row their mixed moves happen
// to reach. The surfaces can't cover this for us: the deck's spinner does it by accident
// (its reparse marker never clears mid-walk, since the prompt never changes) and the
// phone's does not. One at a time, anywhere, is the whole rule.
const BUSY = "Still picking a row — wait for that to finish.";
let walking = false;

// The question as a DRIVABLE cursor picker, or null. Checked before EVERY send, because
// the pane can move on to a different prompt between two frames and the remaining keys
// would be typed into whatever replaced it. `options` is guarded too: classify() pipes
// model JSON through unvalidated, so a malformed question can carry anything at all.
// The one row carrying this text, or -1 when there is no such row — or two of them, which
// for the purpose of identifying a row is the same answer. Only ever consulted once the
// tapped index has stopped naming the row, which a filter or a scroll does immediately.
function soleIndex(options, text) {
  const i = options.indexOf(text);
  return i === options.lastIndexOf(text) ? i : -1;
}

function picker(io) {
  const q = io.question();
  return q && q.answer_style === "cursor" && Array.isArray(q.options) ? q : null;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Wait for a frame that is both NEWER than the one we sent from and DIFFERENT in the way
// this send should have changed things.
//
// Newer is needed because the card's ordinary reparse marker is no signal here: it clears
// when the question's PROMPT changes, which a cursor move never does, so waiting on it
// returned false after every single move and the walk stopped after one step. parsed_at
// is what actually moves — the server forces a reparse on every send.
//
// Newer is not SUFFICIENT, though, and that is the subtle half. parsed_at is read before
// the POST, and an ordinary watcher tick can land a parse in the gap before the key is
// even accepted. Taking that pre-key frame as the answer would have the next step computed
// from the old anchor: an overshoot at best, and at worst a commit fired on a highlight
// that has already moved past the row. So each caller also says what its send was supposed
// to change, and nothing counts until that has happened too.
async function waitForFrame(io, after, changed) {
  const deadline = Date.now() + PARSE_WAIT_MS;
  while (Date.now() < deadline) {
    await sleep(POLL_MS);
    const q = picker(io);
    if (!q) return false; // picker closed under us — stop, don't keep typing
    if (io.parsedAt() > after && changed(q)) return true;
  }
  return false;
}

// MOVE, VERIFY, THEN SELECT — returns true only once the row is committed, null when the
// select was delivered and the screen did not change.
//
// The anchor (question.selected) comes from a frame that is already stale by the time a
// tap arrives, so each pass re-reads the screen instead of firing move+move+Enter in one
// burst. That burst would be faster and would silently pick the wrong session whenever
// the anchor had moved, which is the same class of bug in a new costume.
// The only key names this will ever hand to tmux. `keymap` is model output read off
// TERMINAL CONTENT, which is attacker-influenced — an agent that cats a hostile file can
// be talked into reporting whatever that file asks for — and a key name goes to send-keys
// with literal:false, so it is executed as a key, not typed. "C-c" would interrupt the
// agent; "C-b" is worse, arming tmux's prefix so that the walk's very next arrow becomes a
// tmux command. The parser prompt translates every binding it understands into this
// handful of names, so a value outside the set is not a binding we forgot to support — it
// is not a binding, and the walk already knows how to proceed without one.
const KEYS = new Set([
  "Up", "Down", "Left", "Right", "Enter", "Tab", "BTab",
  "Space", "Home", "End", "PageUp", "PageDown",
]);

// What the widget currently advertises, reduced to what is safe and meaningful. Recomputed
// from the live question on every pass rather than captured once: a reparse can report
// different bindings for the same list, and the walk should press what the widget says NOW
// — pressing a binding it has stopped advertising is the failure this file exists to stop.
// `search` takes the literal boolean only, since it is declared one and bool("false") is
// true; typing into a list that does not filter is stray keystrokes.
function bindings(q) {
  const km = (q && q.keymap) || {};
  // A direction that is also the select key would commit, not move: no direction at all.
  const key = (name, dir) => (KEYS.has(name) && !(dir && name === km.select) ? name : null);
  return {
    next: key(km.next, 1), prev: key(km.prev, 1), select: key(km.select), search: km.search === true,
  };
}

// A row as drawn that is option o beside a value column or a " · description", or o with
// its description cut where the row wraps ("Pro plan ·"), which only a separator drawn on
// the row evidences; never more words of a longer label (classify's _beside).
const beside = (drawn, o) => (drawn.startsWith(`${o} `) && !/^[\p{L}\p{N}]/u.test(drawn.slice(o.length + 1)))
  || (o.startsWith(`${drawn} `) && drawn.split(/\s+/).some((w) => w && !/[\p{L}\p{N}]/u.test(w)));

// The one option a highlighted row as drawn names, else null, as classify's highlighted_row
// grounds it: the option it is exactly, or failing that the one it is beside. Identical
// duplicates stay unresolved: a label alone can't say which one it is. A stepper row's
// value sits between ‹ › arrows its option leaves out, read so only where the row as drawn
// names no option. Any exact match wins first, so "Wait ‹ 30s ›" is "Wait 30s", not "Wait";
// a looser match reads both forms at once, and two options it could be name nothing.
function rowIndex(options, label) {
  if (typeof label !== "string") return null;
  const at = (named) => options.flatMap((o, i) => (typeof o === "string" && named(o) ? [i] : []));
  const forms = [label, label.replace(/‹ (.*?) ›/g, "$1")];
  const named = [at((o) => o === forms[0]), at((o) => o === forms[1]),
    at((o) => forms.some((drawn) => beside(drawn, o)))].find((found) => found.length);
  return named?.length === 1 ? named[0] : null;
}

// The next frame a walk plans off: the screen a delivered key made, as /send read it back,
// so no step waits on the model's parse. An unchanged digest is a key that moved nothing.
// Null where it read none, or a row this list does not name (scrolled past it): then the
// walk waits for the parse instead.
function after(q, sent) {
  if (!sent?.picker) return null;
  if (q.picker_layout) {
    if (sent.layout !== q.picker_layout || !Number.isInteger(sent.line)) return null;
    return { ...q, picker: sent.picker, picker_line: sent.line,
      selected: q.selected + (sent.line - q.picker_line) };
  }
  const at = sent.picker === q.picker ? q.selected : rowIndex(q.options, sent.row);
  return at === null ? null : { ...q, picker: sent.picker, selected: at };
}

// A delivered select: true, or null where /send read the very screen it went to back
// (the widget ignored it, which the user is told and nothing retries).
const took = (sent, picker) => (sent?.picker && sent.picker === picker ? null : !!sent);

// A control character typed into a search box would act, not filter (Enter submits, Esc
// cancels, ^C interrupts), so a row carrying one is never typed.
const typable = (text) => !/[\x00-\x1f\x7f]/.test(text);

// Same rows, same order — i.e. the list has not renumbered under us.
const sameRows = (a, b) => a.length === b.length && a.every((row, i) => row === b[i]);

async function walk(io, targetText, targetIndex, bound) {
  // The rows as of the previous pass. A long picker shows a WINDOW onto its list and
  // scrolls it as the highlight leaves the edge, so the options array can renumber between
  // two passes of this loop — see the identity check below for why that matters.
  let rows = null;
  // One pass more than the budget, because the budget counts MOVES and the arrival check
  // runs before each one: a row exactly CURSOR_MAX_STEPS away is reached by the last move,
  // and without a final check-only pass the loop spends its whole budget arriving and then
  // reports failure with the highlight sitting on the requested row. That last pass may
  // only LOOK — see the bail below — or the budget would quietly be one larger than the
  // constant says.
  let read = null; // the screen the last key made, read back by /send
  let stale = 0, arrowed = false; // the last delivered key was a move
  for (let moves = 0; moves <= CURSOR_MAX_STEPS; moves++) {
    const live = picker(io);
    if (!live) return false;
    const q = read || live;
    // A reparse can quote a different span of the same screen, including duplicate titles.
    if (bound && (q.picker_layout !== bound.picker_layout
        || q.picker_line - q.selected !== bound.picker_line - bound.selected
        || !sameRows(q.options, bound.options))) return false;
    // A read-back grounds the row, never the bindings: those are the widget's, not its
    // highlight's, so no move changes them, and the latest parse is the one to trust.
    const km = bindings(live);
    // The tapped index identifies the row only while the list has not moved under it.
    // "Same text at the same index" is not proof on its own: two sessions can share a
    // title, and after a scroll index 2 can be a DIFFERENT session wearing the same name.
    // Comparing the rows themselves is the proof — unchanged list, index still good;
    // changed list, the row's text is all it has left, and that is nothing at all when it
    // matches twice, so that case refuses rather than resuming a coin-flip. Selecting the
    // wrong session confidently is worse than not selecting. (The first pass has nothing
    // to compare against: the tap was made against that frame, and the text check below is
    // the only corroboration available.)
    const steady = rows === null || sameRows(rows, q.options);
    rows = q.options;
    const want = steady && q.options[targetIndex] === targetText
      ? targetIndex
      : soleIndex(q.options, targetText);
    // `selected` is model JSON too, so "a number" is not enough: -1, 2.5 and an index off
    // the end of the list all arrive as numbers and all make the walk step a wrong
    // distance in a confident direction. Anything that isn't a real row is the
    // unknown-anchor case, which already has an honest answer below.
    const at = Number.isInteger(q.selected) && q.selected >= 0 && q.selected < q.options.length
      ? q.selected
      : null;
    if (want < 0) return false; // gone, or two rows wear the title and neither is "the" one
    if (at === null) return false; // no trustworthy anchor — walking blind picks a row
    if (at !== want && moves === CURSOR_MAX_STEPS) return false; // budget spent; only looked
    // Arrived by moving: let the last arrow age past the widget's misfire guard, then re-read.
    if (at === want && arrowed) { arrowed = false; await sleep(ARM_MS); moves--; continue; }
    const key = at === want ? km.select : at < want ? km.next : km.prev;
    if (!key) return false; // the widget never advertised this key — don't invent one
    const before = io.parsedAt();
    const sent = await io.sendKey(key, q);
    // Refused and unsent: the card lags the screen (the reparse after a move takes a few
    // seconds, a tap can beat it). Plan again off the frame that refusal's reparse brings.
    if (sent === STALE) { // unsent, so no move is charged for it
      read = null;
      if (++stale <= STALE_RETRIES && await waitForFrame(io, before, () => true)) { moves--; continue; }
      return false;
    }
    if (!sent) return false; // undelivered: the anchor is now a lie
    if (at === want) return took(sent, q.picker);
    read = after(q, sent);
    arrowed = true;
    if (read) {
      // A positional move must reach the adjacent visible row in the same layout.
      if (bound ? read.selected !== at + Math.sign(want - at) : read.selected === at) return false;
      continue;
    }
    if (bound) return false; // the position is no longer corroborated by the screen
    // A move that landed MOVED the highlight. A frame still reporting the old anchor is
    // either one that predates the key or a move that did nothing (the end of the list, a
    // binding the widget doesn't really have) — and both mean this walk cannot continue.
    // A reparse can also list the rows anew (the model adding or dropping a group header),
    // which can renumber the moved highlight back onto the old index: that is a new
    // reading too, and the next pass finds the row by its text.
    const moved = (f) => f.selected !== at || !sameRows(rows, f.options);
    if (!(await waitForFrame(io, before, moved))) return false;
  }
  return false;
}

// Drive the picker to `targetText` and commit it. `targetIndex` is where the row sat in
// the frame the user tapped.
export async function pickCursorRow(io, targetText, targetIndex) {
  if (walking) { io.note(BUSY); return false; }
  walking = true;
  try {
    // Bound to the question that was tapped: a replacement with the same rows is another ask.
    // One under the same prompt is not told apart, and need not be: an agent's dialog stays
    // until it is answered, the walk's moves answer nothing, and its select ends the walk,
    // so a same-prompt replacement mid-walk would take someone else answering at the desk.
    const read = io.question, asked = read()?.prompt;
    io = { ...io, question: () => { const q = read(); return q?.prompt === asked ? q : null; } };
    const done = await pick(io, targetText, targetIndex);
    if (done === null) io.note(UNTAKEN);
    // Hold the lock PAST the commit, until a frame arrives that has noticed it. The picker
    // does not vanish the instant Enter is delivered — the phone goes on rendering the
    // stale question with live buttons until the next parse — and a second tap in that
    // window starts a walk against a list that is no longer on screen, firing arrows and
    // an Enter into whatever the selection just opened. (The deck escapes it only by
    // accident: its reparse spinner happens to cover the same window.) Bounded, and only
    // ever best-effort — the row is already selected either way, so a screen that never
    // settles must not leave picking disabled for the life of the page.
    if (done) {
      io.committed?.();
      const deadline = Date.now() + SETTLE_MS;
      while (Date.now() < deadline && picker(io)) await sleep(POLL_MS);
    }
    return !!done;
  } finally {
    walking = false;
  }
}

async function pick(io, targetText, targetIndex) {
  const first = picker(io), sole = first ? soleIndex(first.options, targetText) : -1;
  // A repeated title is identified by its index alone, so its walk stays tied to the same
  // layout throughout, stale retries included. A unique title keeps its search below.
  if (first?.picker_layout && sole < 0) {
    const done = await walk(io, targetText, targetIndex, first);
    if (done === false) io.note(STUCK);
    return done;
  }
  const far = sole >= 0 && bindings(first).search && typable(targetText)
    && !(Math.abs(sole - first.selected) <= NEAR);
  // Each walk's answer stands unless it is false: null, an ignored select, is final too.
  const walked = !far && await walk(io, targetText, targetIndex);
  if (walked !== false) return walked;
  // Fallback: the widget's own search box. It needs BOTH bindings advertised — typing
  // filters the list but does not commit it, so the obvious shortcut of appending Enter
  // is precisely the unadvertised guess this file exists to stop. A picker that binds Tab
  // to select, or binds nothing, gets told rather than guessed at.
  //
  // Re-read the picker: walk() can have spent seconds waiting, and if the pane has moved
  // on to a DIFFERENT prompt in that time, typing the old row's text and the old picker's
  // select key into it is worse than doing nothing.
  //
  // The ambiguity check applies BEFORE typing, not after: a filter can only remove rows,
  // so a title that matches twice here still matches twice once filtered, and typing it in
  // would leave the user's picker filtered for a walk that was never going to commit.
  const q = picker(io);
  const km = bindings(q);
  if (!q || !km.search || !km.select || soleIndex(q.options, targetText) < 0 || !typable(targetText)) {
    io.note(STUCK);
    return false;
  }
  const before = io.parsedAt();
  // Typing into the search box changes the LIST, and usually the highlight with it —
  // either is proof the filter took. Neither changing means the box did not filter, which
  // is the one thing this fallback assumed and must not commit on.
  const was = q.options, wasAt = q.selected;
  const typed = await io.sendText(targetText, q);
  // Refused unsent: walk from the frame the refusal's reparse brings instead.
  if (typed === STALE && await waitForFrame(io, before, () => true)) {
    const again = await walk(io, targetText, targetIndex);
    if (again !== false) return again;
  }
  // Read back on the row already: commit it off that read, with no parse in between.
  // Named against the whole list, so "Fix  login bug" is never taken for "Fix".
  if (typed?.picker && rowIndex(q.options, typed.row) === soleIndex(q.options, targetText)) {
    const done = await io.sendKey(km.select, { ...q, picker: typed.picker });
    if (done !== STALE) return took(done, typed.picker); // undelivered: never press it twice
  }
  const filtered = typed && typed !== STALE
    && await waitForFrame(io, before, (f) => !sameRows(was, f.options) || f.selected !== wasAt);
  // Re-walk the filtered list rather than trusting the filter to have landed on the row.
  // -1, not 0: the filter renumbered everything, so the tapped index is spent and no index
  // we pass here means anything. An index that can never match says that plainly and sends
  // walk() down the by-text path, which is the only identity the row still has.
  const refiltered = filtered ? await walk(io, targetText, -1) : false;
  if (refiltered !== false) return refiltered;
  io.note(STUCK);
  return false;
}
