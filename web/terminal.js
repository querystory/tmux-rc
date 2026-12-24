// terminal.js — the ONE path from a tmux capture to display HTML.
//
// tmux is the terminal emulator; we read its composed framebuffer (capture-pane),
// never a raw pty stream. Two jobs live here so they can't drift apart the way the
// bolted-on linkify + inline colorizer were starting to:
//
//   1. Links — OSC 8 hyperlinks (materialized upstream into markdown [label](url))
//      render terminal-style (label only); bare URLs, including ones a TUI hard-wrapped
//      across lines, link themselves.
//   2. Color — SGR runs (only present when the caller kept escapes, i.e. the live
//      view) become styled spans. Plain captures skip this entirely.
//
// renderCapture(text, {color}) is the single entry point. Link anchoring is applied
// to the TEXT BETWEEN color runs, so a URL that a color change splits still anchors
// per-segment and decoloring never touches the <a> tags.

const _AMP = /[&<>"']/g;
const _ENT = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (s) => String(s).replace(_AMP, (c) => _ENT[c]);

// 0-15 tuned for the dark theme (not raw xterm defaults, which are muddy on #0b0f14).
const PALETTE = [
  "#484f58", "#ff7b72", "#3fb950", "#d29922", "#58a6ff", "#bc8cff", "#39c5cf", "#b1bac4",
  "#6e7681", "#ffa198", "#56d364", "#e3b341", "#79c0ff", "#d2a8ff", "#56d4dd", "#f0f6fc",
];
const clamp = (n) => (n < 0 ? 0 : n > 255 ? 255 : n | 0); // pane content is untrusted
function color256(n) {
  n = clamp(n); // a crafted \x1b[38;5;999m must not produce an out-of-range gray value
  if (n < 16) return PALETTE[n];
  if (n > 231) { const v = 8 + 10 * (n - 232); return `rgb(${v},${v},${v})`; } // gray ramp
  n -= 16;
  const c = [0, 95, 135, 175, 215, 255];
  return `rgb(${c[(n / 36) | 0]},${c[((n / 6) | 0) % 6]},${c[n % 6]})`;
}

// --- link anchoring (was app.js linkifyCapture; now the shared authority) ---
// Anchor URLs in a run of text. A URL a TUI hard-wrapped across full-width lines is
// rejoined into one href (wrapping heuristics computed inline per call) while the
// anchor keeps the visible line breaks. Markdown links match first — that's how the
// capture materializes OSC 8 — and show the label alone, URL hidden.
// A label is what one row (or a row tmux soft-wrapped, which -J joins) shows of the link,
// so it is as long as the pane is wide: a program that hard-wraps a long URL into
// hyperlinked rows fills each one. And it may hold "[" (even end in one). No label pattern
// can say that linearly: a failed match would rescan the row from every "[". So mdLinks
// finds each link by its "](url)" tail and opens the label at the first "[" since the last
// "]" or row break, which is what an unrestricted label would take, scanning each stretch
// of text once. An SGR's own "[" (after ESC) never opens one. Labels are found before bare
// URLs, so a URL shown inside a label links where the label does.
// URL char class: exclude whitespace, quotes/brackets, and ALL control + non-ASCII
// as explicit escapes — writing those ranges as literal bytes embedded raw control
// chars (incl. NUL) that tools read as binary. Non-ASCII exclusion also stops TUI
// box-drawing (│) gluing onto an href.
const _U = "[^\\s<>\"')\\]\\u0000-\\u001F\\u007F-\\uFFFF]";
const MD_TAIL = new RegExp(`\\]\\((https?:\\/\\/${_U}+)\\)`, "gi"); // "](url)" of [label](url)
const BARE_RE = new RegExp(`https?:\\/\\/${_U}+(?:\\n[ \\t]*${_U}+)*`, "gi"); // wrap-joined
function* mdLinks(text, tail) { // yields [index of the label's "[", tail match]
  let pos = 0, m;
  for (tail.lastIndex = 0; (m = tail.exec(text));) {
    const gap = text.slice(pos, m.index);
    let open = Math.max(gap.lastIndexOf("]"), gap.lastIndexOf("\n"));
    do open = gap.indexOf("[", open + 1); while (open > 0 && gap[open - 1] === "\x1b");
    if (open < 0 || open === gap.length - 1) { pos = m.index; continue; } // no label: plain text
    yield [pos + open, m];
    pos = tail.lastIndex;
  }
}
const anchor = (href, shown) =>
  `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(shown)}</a>`;

// `join` (default on) enables cross-line URL rejoining. It is a TERMINAL-GRID heuristic and
// must be off for prose — see linkifyText: prose lines are broken by the author, not by a
// fixed width, so "these two lines are the same length" carries no meaning there and the
// heuristic mistakes coincidence for wrapping.
function linkify(text, join = true) {
  if (!text.includes("://")) return esc(text);
  // Cross-line URL joining: a URL that reaches a full-width line's end continues on the
  // next line (that's wrapping). Only join when the frame shows real wrapping — a
  // plausible width (>=40) and >=2 full-width lines — so a lone long line ending in a
  // URL, or a uniform narrow pane, isn't mistaken for wrap. The href drops the breaks;
  // the shown text keeps them so every visual fragment is clickable.
  const lines = text.split("\n");
  const maxLen = Math.max(0, ...lines.map((l) => l.length));
  const fullLines = lines.filter((l) => l.length >= maxLen - 1).length;
  const canJoin = join && maxLen >= 40 && fullLines >= 2 && fullLines < lines.length;
  const joinWidth = maxLen - 1;
  const lineEndLen = new Map(); // offset of each \n -> length of the line it ends
  let off = 0;
  for (const l of lines) { lineEndLen.set(off + l.length, l.length); off += l.length + 1; }

  let out = "", pos = 0;
  const bare = (end) => { // anchor the bare URLs in text[pos, end), then move pos to end
    let m;
    for (BARE_RE.lastIndex = pos; (m = BARE_RE.exec(text)) && m.index < end;) {
      out += esc(text.slice(pos, m.index));
      const url = m[0].slice(0, end - m.index);
      // Accept newline-continuations only while the line being left was
      // full-width; cut at the first newline that isn't (or if joining is off).
      let cut = url.length, search = 0;
      for (;;) {
        const nl = url.indexOf("\n", search);
        if (nl === -1) break;
        const endedLine = lineEndLen.get(m.index + nl);
        if (canJoin && endedLine !== undefined && endedLine >= joinWidth) { search = nl + 1; continue; }
        cut = nl; break;
      }
      // Sentence punctuation trailing a URL is prose, not path: "see …/a.html, then" must
      // link …/a.html. So is a closing emphasis marker (**url**), but only when the same
      // marker opens it — a bare "…/resource_" is a valid path. Trimmed text stays as prose.
      const open = text[m.index - 1], em = open === "*" || open === "_" ? open : "";
      const shown = url.slice(0, cut).replace(new RegExp(`[\\s.,;:!?${em}]+$`), "");
      out += anchor(shown.replace(/\n[ \t]*/g, ""), shown);
      pos = m.index + shown.length; BARE_RE.lastIndex = pos;
    }
    out += esc(text.slice(pos, end)); pos = end;
  };
  for (const [open, m] of mdLinks(text, MD_TAIL)) { // markdown link: label shown, url hidden
    bare(open);
    out += anchor(m[1], text.slice(open + 1, m.index));
    pos = m.index + m[0].length;
  }
  bare(text.length);
  return out;
}

// --- the render ---
// color:false — plain capture (no escapes): just linkify. This is the peek/fullscreen
//   path when we didn't ask tmux to keep colors.
// color:true — live frame with SGR intact: split on SGR runs, style each segment,
//   linkify the text inside it. Non-SGR escapes (OSC/CSI/two-char) are dropped —
//   tmux already composed the screen, so nothing else is load-bearing.
const SGR_SPLIT = /(\x1b\[[0-9;]*m)/;
const SGR_ONE = /^\x1b\[([0-9;]*)m$/;

// Earlier history arrives in chunks (the live view's, web/m/app.js), each its own capture,
// and a line can run across the edge between two: wrapped by tmux (`wraps`: it comes back in
// two pieces) or by the app with its own newline (a TUI's long URL). besideHeld renders a
// new chunk, `rows`, against the chunk already shown beside it, `held` (above it when `below`),
// as one capture, so the line keeps its colors and a URL stays one link with the whole href.
// `held` is the raw text of the rows already shown at that end, up to KEEP of them (enough
// for any wrapped URL), so a URL that began rows before the edge still links whole. It
// returns the new chunk's own lines; `again`, the held rows the new ones change, as rendered
// now, nearest the edge first: the edge row when tmux's wrap merges it with the new chunk's
// first, and a URL running over the edge and on into the held rows. They are the run from
// the edge of rows that render differently beside the new ones than the held rows alone do,
// so whatever the held window lacks renders the same both ways and changes nothing shown.
// And `raw`, the rows now at that end, to hold next time (starting in the style they had
// there). Each capture states its style from the default, so the rest's leading SGR is
// dropped when it only restates the style the head left open (the usual case, and it keeps
// a wrapped URL in one run); otherwise a reset goes between.
const KEEP = 2000;
const SGR_ALL = /\x1b\[[0-9;]*m/g, SGR_LEAD = /^(?:\x1b\[[0-9;]*m)*/, NON_SGR_ESC = /\x1b(?!\[[0-9;]*m)/;
const MD_SGR_TAIL = new RegExp(`\\](?:\\x1b\\[[0-9;]*m)*\\((?:\\x1b\\[[0-9;]*m)*https?:\\/\\/[^)\\]\\s\\x1b]+(?:\\x1b\\[[0-9;]*m)*\\)`, "g");
const sgrOf = (text) => { // what is still in force: from the last reset on
  const all = text.match(SGR_ALL) || [];
  return all.slice(Math.max(0, all.findLastIndex((c) => c === "\x1b[0m" || c === "\x1b[m"))).join("");
};
const styleOf = (sgr) => renderCapture(`${sgr}x`, { color: true });
function joinWrapped(head, rest) {
  const lead = SGR_LEAD.exec(rest)[0];
  return styleOf(sgrOf(head)) === styleOf(lead) ? head + rest.slice(lead.length) : `${head}\x1b[0m${rest}`;
}
function trimHeld(raw, below) {
  const rawLines = raw.split("\n");
  if (rawLines.length <= KEEP) return { nextRaw: raw, trimmed: false };
  if (!below) return { nextRaw: rawLines.slice(0, KEEP).join("\n"), trimmed: true };
  const tail = rawLines.slice(-KEEP).join("\n");
  return { nextRaw: sgrOf(raw.slice(0, raw.length - tail.length)) + tail, trimmed: true };
}
// Cache the last two full held-window renders (head and tail) so URL-bearing scrollback
// avoids re-rendering `held` from scratch when the previous chunk was not trimmed.
const _aloneCache = new Map();
function cacheAlone(key, value) {
  if (_aloneCache.size >= 2 && !_aloneCache.has(key)) _aloneCache.delete(_aloneCache.keys().next().value);
  _aloneCache.set(key, value);
}
export function besideHeld(rows, held, below, wraps) {
  const sep = wraps ? "" : "\n", raw = held == null ? rows : below ? joinWrapped(held + sep, rows) : joinWrapped(rows + sep, held);
  const { nextRaw, trimmed } = trimHeld(raw, below);
  // Without URLs or non-SGR escapes, linkify() is pure escaping so only the single edge line
  // (when wrapped, or when an open color meets a mismatched style) can interact across chunks.
  if (held != null && !raw.includes("://") && !raw.includes("\r") && !NON_SGR_ESC.test(raw)) {
    const headStyle = styleOf(sgrOf(below ? held : rows));
    const restStyle = styleOf(SGR_LEAD.exec(below ? rows : held)[0]);
    if (!wraps && (headStyle === "x" || headStyle === restStyle)) {
      return { lines: renderCaptureLines(rows, { color: true }), again: [], raw: nextRaw };
    }
    const edgeHeld = below
      ? ((cut) => cut < 0 ? held : sgrOf(held.slice(0, cut + 1)) + held.slice(cut + 1))(held.lastIndexOf("\n"))
      : ((cut) => cut < 0 ? held : held.slice(0, cut))(held.indexOf("\n"));
    const edgeLines = renderCaptureLines(below ? joinWrapped(edgeHeld + sep, rows) : joinWrapped(rows + sep, edgeHeld), { color: true });
    const edgeAlone = renderCaptureLines(edgeHeld, { color: true })[0];
    const edgeNow = below ? edgeLines[0] : edgeLines.at(-1);
    return {
      lines: below ? edgeLines.slice(1) : edgeLines.slice(0, -1),
      again: edgeNow === edgeAlone ? [] : [edgeNow],
      raw: nextRaw,
    };
  }
  const lines = renderCaptureLines(raw, { color: true });
  const alone = held == null ? [] : (_aloneCache.get(held) ?? renderCaptureLines(held, { color: true }));
  const at = below ? 0 : lines.length - alone.length, now = lines.slice(at, at + alone.length);
  const [after, before] = below ? [now.reverse(), alone.slice().reverse()] : [now, alone];
  const same = after.findIndex((line, i) => line === before[i]), again = same < 0 ? after : after.slice(0, same);
  if (!trimmed) cacheAlone(nextRaw, lines);
  return { lines: below ? lines.slice(alone.length) : lines.slice(0, at), again, raw: nextRaw };
}

// A full-screen app in a tall window (500 rows, for scrollback) leaves most of it blank, so the
// live view shows any run of blank rows as its first one: the frame is what was drawn, not the
// gaps in it. A row of spaces is drawn (a colored bar, an underline), so only an empty one is blank.
// The indices of the rendered lines it keeps.
const blankRow = (markup) => /^(?:<[^>]*>)*$/.test(markup);
export const keptRows = (lines) => lines.flatMap((line, i) => blankRow(line) && i && blankRow(lines[i - 1]) ? [] : [i]);

// A frame row as plain text, escapes gone (openbus.tmux._ANSI, the same pattern): what a tap
// says was under the finger, which tmux.click compares with the screen's row.
export const plainRow = (raw) => raw.replace(/\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]/g, "");

// Linkify PROSE (card text: events, headlines, summaries). Same anchor treatment the
// terminal gets — markdown [label](url) and bare URLs — but with wrap-joining OFF, because
// that heuristic reads equal line lengths as evidence of a fixed-width grid. In prose the
// line breaks are the author's, so two coincidentally similar lines were enough to glue the
// following words onto the href: a summary line ending in a URL produced an anchor pointing
// at "https://ex.com/abc" + the next line's text, and swallowed that text into the link.
// Escapes everything it doesn't anchor, so it is a drop-in replacement for esc() on
// untrusted model text.
export function linkifyText(text) {
  return linkify(String(text ?? ""), false);
}

// renderCaptureLines(text, {color}) — the SAME render, delivered as one HTML string per
// screen line, so a caller can diff a streaming frame line-by-line instead of swapping the
// whole subtree (see paintLines in web/m/app.js).
//
// It is deliberately a thin wrapper around renderCapture rather than a second renderer:
// renderCapture stays the ONE authority on what a line's markup looks like, and — crucially
// — the parse stays WHOLE-CAPTURE. linkify's cross-line URL joining is a grid heuristic that
// reads every line's length (maxLen / fullLines) and joins a URL across a full-width line
// break; rendering line-at-a-time would destroy that (each line would be its own "capture"
// of one line, so maxLen==that line and fullLines==1 ⇒ never joins). So we render the frame
// once and split the RESULT.
//
// Splitting HTML on "\n" is not a plain String.split: renderCapture emits spans and anchors
// that STRADDLE newlines (a color run spanning three rows is one <span>; a wrap-joined URL is
// one <a> whose shown text keeps the breaks). Cutting mid-element would hand each line
// unbalanced markup. So we walk the string, keep a stack of open tags, and at every newline
// close the stack (innermost first) and re-open it verbatim on the next line. Rendered under
// `white-space: pre` with one block child per line, the result is visually identical to the
// single-string form: same spans, same styles, same hrefs. A wrap-joined URL becomes one
// <a> per visual fragment instead of one straddling <a> — same href on each, which is exactly
// the clickability contract linkify already documents ("every visual fragment is clickable").
const TAG_RE = /<(\/?)([a-z]+)([^>]*)>/gi;
export function renderCaptureLines(text, opts) {
  const html = renderCapture(text, opts);
  const lines = [];
  const open = []; // [{name, full}] — innermost last
  let cur = "", pos = 0, m;
  const reopen = () => open.length ? open.map((o) => o.full).join("") : "";
  const closeAll = () => open.length ? open.map((o) => `</${o.name}>`).reverse().join("") : "";
  TAG_RE.lastIndex = 0;
  // Walk tag boundaries; between them, text may contain newlines to break on.
  const flushText = (s) => {
    let i = 0;
    for (;;) {
      const nl = s.indexOf("\n", i);
      if (nl === -1) { cur += s.slice(i); return; }
      cur += s.slice(i, nl) + closeAll();
      lines.push(cur);
      cur = reopen();
      i = nl + 1;
    }
  };
  while ((m = TAG_RE.exec(html))) {
    flushText(html.slice(pos, m.index));
    pos = m.index + m[0].length;
    if (m[1]) { // closing tag: UNWIND to it — pop everything above the match too. Our own
      // output is well-nested (the tests assert balance), so the popped tail is normally
      // empty; actually unwinding keeps the reopen list a truthful mirror of the parser
      // state if renderCapture ever emits nesting this code didn't anticipate.
      for (let i = open.length - 1; i >= 0; i--)
        if (open[i].name.toLowerCase() === m[2].toLowerCase()) { open.length = i; break; }
    } else {
      open.push({ name: m[2], full: m[0] });
    }
    cur += m[0];
  }
  flushText(html.slice(pos));
  lines.push(cur);
  return lines;
}

export function renderCapture(text, { color = false } = {}) {
  text = text.replace(/\r/g, ""); // normalize CR for BOTH paths — progress bars etc.
  if (!color) return linkify(text);
  let clean = text
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?/g, "") // OSC (links already markdown)
    .replace(/\x1b\[[0-9;?]*[^0-9;?m]/g, "")            // CSI with non-SGR final
    .replace(/\x1b[^[\]]/g, "");                        // bare two-char escape
  // Drop SGR sequences that fall INSIDE a materialized markdown link — Claude Code
  // colors the label and URL separately, so an SGR often lands between ] and (,
  // splitting the token so the label renders as text AND the URL as a second bare
  // link (the "double link"). Stripping SGR within the token keeps it atomic for
  // linkify; the link's own CSS color applies regardless.
  // Match a markdown-link token even when SGR sequences are sprinkled through it
  // (\s* absorbs them between ]/( and anywhere inside), then strip that SGR so the
  // token is atomic for linkify. Anchor color comes from CSS, so dropping it is fine.
  // mdLinks finds the token linearly; its tail lets SGR sit around "](" and the URL.
  if (clean.includes("://")) {
    let atomic = "", at = 0;
    for (const [open, m] of mdLinks(clean, MD_SGR_TAIL)) {
      const end = m.index + m[0].length;
      atomic += clean.slice(at, open) + clean.slice(open, end).replace(SGR_ALL, "");
      at = end;
    }
    if (at) clean = atomic + clean.slice(at);
  }
  const st = { b: 0, d: 0, i: 0, u: 0, fg: "", bg: "" };
  const styleAttr = () => {
    let s = "";
    if (st.fg) s += `color:${st.fg};`;
    if (st.bg) s += `background:${st.bg};`;
    if (st.b) s += "font-weight:600;";
    if (st.d) s += "opacity:.55;";
    if (st.i) s += "font-style:italic;";
    if (st.u) s += "text-decoration:underline;";
    return s;
  };
  let html = "";
  for (const part of clean.split(SGR_SPLIT)) {
    const sgr = SGR_ONE.exec(part);
    if (!sgr) {
      if (!part) continue;
      const inner = linkify(part);
      const s = styleAttr();
      html += s ? `<span style="${s}">${inner}</span>` : inner;
      continue;
    }
    const a = (sgr[1] || "0").split(";").map(Number);
    for (let i = 0; i < a.length; i++) {
      const c = a[i];
      if (c === 0) { st.b = st.d = st.i = st.u = 0; st.fg = st.bg = ""; }
      else if (c === 1) st.b = 1;
      else if (c === 2) st.d = 1;
      else if (c === 3) st.i = 1;
      else if (c === 4) st.u = 1;
      else if (c === 22) st.b = st.d = 0;
      else if (c === 23) st.i = 0;
      else if (c === 24) st.u = 0;
      else if (c >= 30 && c <= 37) st.fg = PALETTE[c - 30];
      else if (c === 39) st.fg = "";
      else if (c >= 40 && c <= 47) st.bg = PALETTE[c - 40];
      else if (c === 49) st.bg = "";
      else if (c >= 90 && c <= 97) st.fg = PALETTE[c - 82];
      else if (c >= 100 && c <= 107) st.bg = PALETTE[c - 92];
      else if (c === 38 || c === 48) {
        // extended color — consume its args whole so 48;5;2 can't misread as faint
        const isFg = c === 38, mode = a[i + 1];
        if (mode === 5) { const col = color256(a[i + 2] || 0); isFg ? (st.fg = col) : (st.bg = col); i += 2; }
        else if (mode === 2) { const col = `rgb(${clamp(a[i + 2] || 0)},${clamp(a[i + 3] || 0)},${clamp(a[i + 4] || 0)})`; isFg ? (st.fg = col) : (st.bg = col); i += 4; }
        else i = a.length; // malformed: abandon this sequence
      }
    }
  }
  return html;
}
