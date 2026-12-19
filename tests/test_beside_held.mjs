import assert from "node:assert/strict";
import { test } from "node:test";
import { besideHeld, linkifyText, renderCapture, renderCaptureLines } from "../web/terminal.js";

const render = (text) => renderCaptureLines(text, { color: true });
// What the live view shows once a chunk lands beside the held rows (app.js loadEarlier): the
// rows as shown with those in `again` redrawn, from the edge in, and the new chunk's lines.
function landed(shown, r, gap) {
  return gap ? [...shown.slice(0, shown.length - r.again.length), ...[...r.again].reverse(), ...r.lines]
    : [...r.lines, ...r.again, ...shown.slice(r.again.length)];
}
const shown = (above, below, gap) => gap ? landed(render(above), besideHeld(below, above, true, false), true)
  : landed(render(below), besideHeld(above, below, false, false), false);
const hrefs = (lines) => lines.map((l) => l.match(/href="([^"]*)"/)?.[1]);

// A URL a TUI wrapped with its own newline, cut at a chunk edge: each side, rendered against
// the other, links the whole href, as one capture of the same rows does, in its colors too.
for (const color of ["", "\x1b[31m"]) {
  test(`a hard-wrapped URL across a chunk edge stays one link${color && " in color"}`, () => {
    const above = `${color}${"a".repeat(42)} https://ex.com/very/long/pa`;
    const below = `${color}th/continues/here/${"x".repeat(41)}\nshort\n${"z".repeat(71)}`;
    const one = render(besideHeld(below, above, true, false).raw);
    assert.match(one[1], /href="https:\/\/ex.com\/very\/long\/path\/continues/);
    assert.deepEqual(shown(above, below, true), one);
    assert.deepEqual(shown(above, below, false), one);
  });
}

// Over three lines, the held fragments away from the edge change too, and `again` has them.
test("a URL wrapped over several lines relinks every held fragment", () => {
  const lines = [`${"x".repeat(30)} https://ex.com/${"a".repeat(14)}`, "b".repeat(60), `${"c".repeat(20)} tail`, "short"];
  const one = render(lines.join("\n")), href = `https://ex.com/${"a".repeat(14)}${"b".repeat(60)}${"c".repeat(20)}`;
  assert.deepEqual(hrefs(one).slice(0, 3), [href, href, href]);
  assert.deepEqual(shown(lines.slice(0, 2).join("\n"), lines.slice(2).join("\n"), true), one);
  assert.deepEqual(shown(lines[0], lines.slice(1).join("\n"), false), one);
});

// Loads one after another: each holds the raw rows `besideHeld` hands back, as loadEarlier
// does, so a URL that began rows before the edge still links whole when the next chunk lands.
test("a URL rejoined by one load survives the next, either way", () => {
  const url = [`${"x".repeat(30)} https://ex.com/${"a".repeat(14)}`, "b".repeat(60), `${"c".repeat(20)} tail`];
  const other = ["short", "z".repeat(61), "row"];
  const one = render([...url, ...other].join("\n"));
  const append = (s, rows) => { const r = besideHeld(rows, s.tail, true, false); return { lines: landed(s.lines, r, true), tail: r.raw }; };
  let s = { lines: render(url.slice(0, 2).join("\n")), tail: url.slice(0, 2).join("\n") };
  s = append(s, url[2]);
  s = append(s, other.join("\n"));
  assert.deepEqual(s.lines, one);
  // An earlier chunk prepended, then one appended against the rows held at the bottom.
  const top = besideHeld(url[0], url.slice(1, 3).join("\n"), false, false);
  assert.equal(top.raw, url.join("\n")); // every row: loadEarlier holds it at both ends then
  const next = besideHeld(other.join("\n"), top.raw, true, false);
  assert.deepEqual(landed(landed(render(url.slice(1, 3).join("\n")), top, false), next, true), one);
});

// Only rows the new ones change are redrawn: an unchanged edge row stays as shown, and so do
// rows linking the same address on their own, whatever the held window lacks.
test("rows the new ones do not change are left as shown", () => {
  const held = Array.from({ length: 6 }, (_, i) => `H${i} https://example.com`).join("\n");
  assert.deepEqual(besideHeld("next", held, true, false).again, []);
  assert.deepEqual(besideHeld("prev", held, false, false).again, []);
});

// tmux wrapped the edge row on into the new chunk: the merged row is redrawn in place.
test("a row tmux wrapped across the edge is redrawn whole", () => {
  for (const gap of [true, false]) {
    const r = gap ? besideHeld("tail\nnext", "a\nhead", true, true) : besideHeld("prev\nhead", "tail\nb", false, true);
    assert.deepEqual(r.again, ["headtail"]);
    assert.deepEqual(r.lines, gap ? ["next"] : ["prev"]);
  }
});

// Wider output changes linkify's width evidence: every fragment of the URL changes with it.
test("a URL the new rows unjoin is redrawn on every fragment", () => {
  const url = [`${"x".repeat(30)} https://ex.com/${"a".repeat(14)}`, "b".repeat(60), `${"c".repeat(20)} tail`].join("\n");
  const wide = `${"w ".repeat(50)}\nshort`, r = besideHeld(wide, url, true, false);
  assert.equal(r.again.length, 3);
  assert.deepEqual(landed(render(url), r, true), render(`${url}\n${wide}`));
});

// The rows held at an end are all of them, a blank first row too.
test("the held raw rows keep a blank first row", () => {
  assert.equal(besideHeld("\nL11", null, true, false).raw, "\nL11");
  assert.equal(besideHeld("L1\n", null, false, false).raw, "L1\n");
});

// linkify fast-path preserves escaping and case-insensitive scheme matching.
test("linkify fast-path matches exact escaping and case-insensitive schemes", () => {
  assert.equal(linkifyText('a < b & "c" \'d\' http:not-a-url'), "a &lt; b &amp; &quot;c&quot; &#39;d&#39; http:not-a-url");
  assert.match(linkifyText("see HTTPS://EXAMPLE.COM/path"), /href="HTTPS:\/\/EXAMPLE\.COM\/path"/);
  assert.equal(renderCapture("\x1b[32mplain & <ok>\x1b[0m", { color: true }), '<span style="color:#3fb950;">plain &amp; &lt;ok&gt;</span>');
  assert.match(renderCapture("\x1b[32m[lbl\x1b[0m](\x1b[34mhttps://ex.com/a\x1b[0m)", { color: true }), /href="https:\/\/ex\.com\/a"/);
});

// First 500-row scrollback chunk retains all rows so loadEarlier's whole() initializes both
// edges, and distant full-width evidence (76 rows back) still joins a wrapped URL across chunks.
test("500-row chunk keeps both edges ready and preserves distant width evidence for wrapped URLs", () => {
  const first = Array.from({ length: 500 }, (_, i) => `row ${i}`).join("\n");
  assert.equal(besideHeld(first, null, false, false).raw.split("\n").length, 500);
  assert.equal(besideHeld(first, null, true, false).raw.split("\n").length, 500);

  const w = 72;
  const head = [
    "x".repeat(w),
    ...Array.from({ length: 75 }, (_, i) => `short ${i}`),
    `${"a".repeat(w - 25)} https://ex.com/long/part`,
  ].join("\n");
  const suffix = `suffix-here\nshort`;
  const r = besideHeld(suffix, head, true, false);
  const combined = landed(render(head), r, true);
  assert.deepEqual(combined, render(`${head}\n${suffix}`));
  assert.equal(hrefs(combined).at(-2), "https://ex.com/long/partsuffix-here");
});

// Multi-chunk scroll covering open colors, wraps=true/false, URLs split across chunk joins
// (including `://` formed across a wraps=true edge), and verifying `again` via landed().
test("multi-chunk besideHeld preserves colors, wraps, and boundary URLs with exact parity", () => {
  for (const below of [true, false]) {
    for (const openColor of [false, true]) {
      for (const wraps of [false, true]) {
        const mk = (base, count) => Array.from({ length: count }, (_, i) => {
          const n = base + i;
          if (openColor) return i === 0 ? `\x1b[31mline ${n}` : `line ${n}`;
          return `\x1b[32mline ${n}\x1b[0m plain ${n}`;
        }).join("\n");
        const chunks = [mk(0, 80), mk(80, 80), mk(160, 80)];
        let held = null, displayed = [], accRaw = null;
        for (const chunk of chunks) {
          const res = besideHeld(chunk, held, below, wraps);
          displayed = held == null ? res.lines : landed(displayed, res, below);
          const sep = wraps ? "" : "\n";
          accRaw = accRaw == null ? chunk : below ? `${accRaw}${sep}${chunk}` : `${chunk}${sep}${accRaw}`;
          held = res.raw;
        }
        // Independent full render of all joined chunks matches the incrementally landed output
        // (with openColor, joinWrapped drops duplicate leading SGR; compare against final res.raw).
        assert.deepEqual(displayed, render(held), `below=${below} openColor=${openColor} wraps=${wraps}`);
        assert.ok(displayed.length === (wraps ? 238 : 240));
      }
    }
  }

  // Open color meeting a default-style chunk in both directions (wraps=false and wraps=true)
  // must reset at the boundary (preserving joinWrapped's separator side); compare against
  // a hand-built capture with explicit reset.
  const red = "\x1b[31mred-0\nred-1";
  const plain = "plain-0\nplain-1";
  for (const wraps of [false, true]) {
    const sep = wraps ? "" : "\n";
    const expected = render(`${red}${sep}\x1b[0m${plain}`);
    // Append default-style chunk below open-red held rows.
    const down = besideHeld(plain, red, true, wraps);
    assert.deepEqual(landed(render(red), down, true), expected, `append default after red wraps=${wraps}`);
    // Prepend open-red chunk above default-style held rows.
    const up = besideHeld(red, plain, false, wraps);
    assert.deepEqual(landed(render(plain), up, false), expected, `prepend red before default wraps=${wraps}`);
    // Also verify the returned `raw` carries the reset when rendered independently.
    assert.deepEqual(render(down.raw), expected);
    assert.deepEqual(render(up.raw), expected);
  }

  // Preserving separator before `\x1b[0m` keeps URL-wrap heuristics identical across color
  // changes: prepending a 2-row colored wrapped URL stays linked, and appending 2 full-width
  // plain rows after colored text does not glue row 2 onto row 1's complete URL.
  const twoRowRedUrl = `\x1b[31m${"a".repeat(36)} https://ex.com/part1\n${"b".repeat(57)}`;
  const prep = besideHeld(twoRowRedUrl, "plain tail", false, false);
  const prepShown = landed(render("plain tail"), prep, false);
  assert.equal(hrefs(prepShown)[0], `https://ex.com/part1${"b".repeat(57)}`);
  assert.equal(hrefs(prepShown)[1], `https://ex.com/part1${"b".repeat(57)}`);

  const twoRowPlain = `${"a".repeat(36)} https://ex.com/exact\n${"b".repeat(57)}`;
  const app = besideHeld(twoRowPlain, "\x1b[31mcolored header", true, false);
  const appShown = landed(render("\x1b[31mcolored header"), app, true);
  assert.equal(hrefs(appShown)[1], "https://ex.com/exact");
  assert.equal(hrefs(appShown)[2], undefined);

  // A URL whose "://" is split across a wraps=true join OR contains a carriage return
  // (stripped by renderCapture) must still linkify rather than taking the no-URL fast path.
  const split = besideHeld("\x1b[33m//ex.com/path\nnext", "\x1b[33msee https:", true, true);
  assert.deepEqual(landed(render("\x1b[33msee https:"), split, true), render("\x1b[33msee https://ex.com/path\nnext"));
  assert.equal(hrefs(split.again)[0], "https://ex.com/path");

  const crHead = `${"x".repeat(72)}\nshort\n${"a".repeat(44)} https:\r//ex.com/very/long/pa`;
  const crTail = "th/continues\nshort";
  const crRes = besideHeld(crTail, crHead, true, false);
  const crOut = landed(render(crHead), crRes, true);
  assert.deepEqual(crOut, render(`${crHead}\n${crTail}`));
  assert.equal(hrefs(crOut)[2], "https://ex.com/very/long/path/continues");
  assert.equal(hrefs(crOut)[3], "https://ex.com/very/long/path/continues");

  // A hard-wrapped colored URL split across an actual chunk boundary updates `again` cleanly.
  const c1 = `\x1b[31m${"x".repeat(72)}\nshort\n${"a".repeat(44)} https://ex.com/very/long/pa`;
  const c2 = `\x1b[31mth/continues\nshort`;
  for (const below of [true, false]) {
    const res = below ? besideHeld(c2, c1, true, false) : besideHeld(c1, c2, false, false);
    assert.ok(res.again.length >= 1);
    const out = landed(render(below ? c1 : c2), res, below);
    const expected = render(besideHeld(c2, c1, true, false).raw);
    assert.deepEqual(out, expected);
    assert.equal(hrefs(out)[2], "https://ex.com/very/long/path/continues");
    assert.equal(hrefs(out)[3], "https://ex.com/very/long/path/continues");
  }
});
