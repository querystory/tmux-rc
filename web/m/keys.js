// Desktop key passthrough: a keydown on the focused terminal becomes a /send body.
//
// Named keys go as tmux key names (literal: false), printable characters as literal text.
// Browser names that differ from tmux's are mapped; Escape, Tab, Enter, Home, End and the
// F-keys are the same in both. PPage/NPage are what tmux's list-keys prints.
const NAMED = { ArrowUp: "Up", ArrowDown: "Down", ArrowLeft: "Left", ArrowRight: "Right", PageUp: "PPage", PageDown: "NPage", Backspace: "BSpace", Delete: "DC", Insert: "IC", Escape: "Escape", Tab: "Tab", Enter: "Enter", Home: "Home", End: "End" };

const MAC = /^Mac/.test(globalThis.navigator?.platform ?? "");
// A chord on the space bar needs tmux's name for it.
const spaced = (c) => (c === " " ? "Space" : c);

// Returns { keys, literal } or null for a key the browser keeps. Cmd is always the
// browser's (copy, paste, tabs), as are Ctrl-Shift chords (devtools, reopen tab, and the
// terminal-emulator paste, which arrives as a paste event), Ctrl-Tab and Ctrl-PgUp/PgDn
// (tab switching), and Ctrl-Esc and Alt-F4 (the OS's). Ctrl-C copies instead while text is
// selected, as Windows Terminal does.
// Plain Ctrl-V is the pane's C-v (literal-next, Claude Code's image paste), like a terminal.
// IME composition never reaches here: the terminal is not editable, so an input method
// has nothing to compose into, and CJK text goes through the composer, which is.
export function tmuxKey(e, selected = false, mac = MAC) {
  if (e.isComposing || e.metaKey) return null;
  const altGr = e.getModifierState?.("AltGraph"), ctrl = e.ctrlKey && !altGr, alt = e.altKey && !altGr;
  if (ctrl && e.shiftKey) return null;
  const name = NAMED[e.key] || (/^F([1-9]|1[0-2])$/.test(e.key) ? e.key : null);
  if (name) {
    if ((ctrl && (e.key === "Tab" || e.key === "Escape" || name.endsWith("Page"))) || (alt && name === "F4")) return null;
    // tmux has no name for Ctrl-Backspace (an unknown name is typed out as text); a
    // terminal's means delete-word, which is C-w to a shell and to an agent's prompt.
    if (ctrl && name === "BSpace") return { keys: "C-w", literal: false };
    if (name === "Tab" && e.shiftKey && !ctrl && !alt) return { keys: "BTab", literal: false };
    return { keys: `${ctrl ? "C-" : ""}${alt ? "M-" : ""}${e.shiftKey ? "S-" : ""}${name}`, literal: false };
  }
  if ([...e.key].length !== 1) return null; // a bare modifier, a dead key, Unidentified
  if (ctrl) {
    // A non-Latin layout reports its own letter; the chord means the key's Latin one.
    const letter = /^[\x20-\x7e]$/.test(e.key) ? e.key.toLowerCase() : /^Key([A-Z])$/.exec(e.code)?.[1].toLowerCase();
    // Off a Mac, Ctrl-W/T/N close and open tabs and windows, and no page can cancel them:
    // forwarding one would type into the pane as the tab goes. Ctrl-Backspace still gives
    // a C-w. A Mac's browser uses Cmd for those, so there they are the terminal's.
    if (!letter || alt || (!mac && "wtn".includes(letter)) || (selected && letter === "c")) return null;
    return { keys: `C-${spaced(letter)}`, literal: false };
  }
  // Option on a Mac is a character key (å, ∫, and @ on a German layout), so what it typed
  // is text, as in Terminal.app by default. Elsewhere Alt leaves the key alone: a Meta chord.
  if (alt && !mac && /^[\x20-\x7e]$/.test(e.key)) return { keys: `M-${spaced(e.key)}`, literal: false };
  return { keys: e.key, literal: true };
}

// Every input to a pane goes out through that pane's queue, one request at a time, in
// order: keystrokes, and as jobs (`run`) the composer, the key row and terminal clicks, so
// a draft submitted mid-burst cannot land between two keys, nor a key typed after Submit
// before it. Panes are independent, as the server's per-pane send locks are: a slow
// compose to one pane never holds up typing into another. Text typed while a request is
// in flight joins the queued literal, so fast typing costs a round trip per burst rather
// than per key. An auto-repeat (`op.repeat`, a held key) is dropped while anything is
// still queued, so holding Backspace or an arrow stops within a round trip of letting go
// instead of draining a backlog far past where the user meant to stop. A failure, of a
// key (`send(op)` resolves false) or of a job (it rejects), drops everything queued behind
// it, and dropped jobs reject: typing on, or submitting a draft, into a pane whose state
// is now unknown is worse than losing it.
export function inputQueue(send) {
  const lanes = new Map(); // pane id -> its queue, present while that pane's pump runs
  const pump = async (pane, queue) => {
    try {
      while (queue.length) {
        const op = queue.shift();
        const ok = op.run
          ? await op.run().then((value) => { op.resolve(value); return true; }, (error) => { op.reject(error); return false; })
          : await send(op);
        if (!ok) for (const dropped of queue.splice(0)) dropped.reject?.(new Error("dropped after a failed pane input"));
      }
    } finally { lanes.delete(pane); }
  };
  const push = (op) => {
    const queue = lanes.get(op.pane), last = queue?.[queue.length - 1]; // not .at(): older iOS Safari, which this UI supports, lacks it
    if (op.repeat && last) return;
    if (op.literal && last?.literal) last.keys += op.keys;
    else if (queue) queue.push({ ...op });
    else { const fresh = [{ ...op }]; lanes.set(op.pane, fresh); pump(op.pane, fresh); }
  };
  push.run = (pane, job) => new Promise((resolve, reject) => push({ pane, run: job, resolve, reject }));
  return push;
}

// Desk shortcuts outside the terminal: N opens the next pane that needs you, 1-9 press the
// open pane's answer in that place, Space shows its latest output. Never while typing (a
// text field, or anywhere in a composer, its chips and buttons too), in the terminal (its
// keys are the pane's), in a dialog (the live view, a sheet), on a held key or with Ctrl, Cmd
// or Alt (or Shift-Space, the browser's page up), so typing and chords stay where they were
// going. Shift on a digit is fine: it is how a French keyboard types one. Space on a focused
// control is that control's.
export function deskKey(e) {
  const t = e.target;
  if (e.defaultPrevented || e.isComposing || e.repeat || e.ctrlKey || e.metaKey || e.altKey || t.isContentEditable || t.closest?.("input, textarea, select, dialog, #composer, .sb-compose, #terminal-scroll")) return null;
  if (/^[1-9]$/.test(e.key)) return { answer: Number(e.key) - 1 };
  if (e.key === "n") return { next: true };
  if (e.key === " " && !e.shiftKey && !t.closest?.("button, a, summary")) return { latest: true };
  return null;
}
