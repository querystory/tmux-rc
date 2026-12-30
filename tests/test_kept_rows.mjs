import assert from "node:assert/strict";
import { test } from "node:test";
import { keptRows, renderCaptureLines, tappedRow } from "../web/terminal.js";

const kept = (text) => keptRows(renderCaptureLines(text, { color: true }));

test("a run of blank rows shows as its first one, wherever it is", () => {
  assert.deepEqual(kept("\n\n\n\nprompt"), [0, 4]);
  assert.deepEqual(kept("head\n\n\n\nprompt"), [0, 1, 4]);
  assert.deepEqual(kept("a\nb\n\nc"), [0, 1, 2, 3]);
});

test("a row of spaces that shows nothing is blank: Codex's gap in a tall window", () => {
  assert.deepEqual(kept(["reply", ...Array(424).fill(" "), "prompt"].join("\n")), [0, 1, 425]);
  assert.deepEqual(kept("a\n \n\n  \nb"), [0, 1, 4]);
  assert.deepEqual(kept("\x1b[2m \n \n\x1b[0mb"), [0, 2]); // dim spaces show nothing
  assert.deepEqual(kept("\x1b[41m  \n\x1b[0m \n \nb"), [0, 1, 3]); // the bar's style ends on the next row
});

test("a styled row of other blanks, or a blank link, is drawn", () => {
  for (const cell of ["\u00a0", "\u3000", "\t", "\u00a0 "]) for (const sgr of ["41", "4", "48;5;236", "48;2;9;9;9", "100"])
    assert.deepEqual(kept(`a\n\x1b[${sgr}m${cell}\n${cell}\x1b[0m\nb`), [0, 1, 2, 3]);
  assert.deepEqual(kept("a\n\x1b[41m[  ](https://ex.com/a)\n[  ](https://ex.com/a)\x1b[0m\nb"), [0, 1, 2, 3]);
  assert.deepEqual(kept("a\n[  ](https://ex.com/a)\n[  ](https://ex.com/a)\nb"), [0, 1, 2, 3]);
});

test("a blank link stays visible even with many style names in its URL", () => {
  // A style search inside the href would rescan its tail from every "underline".
  const link = `[\u00a0](https://example.org/${"underline".repeat(10000)})`;
  assert.deepEqual(kept(`a\n\n${link}\nb`), [0, 1, 2, 3]);
});

test("an empty row is blank whatever markup it carries; a colored or underlined row of spaces is drawn", () => {
  assert.deepEqual(kept("\x1b[31mred\n\n\n\x1b[0mend"), [0, 1, 3]);
  assert.deepEqual(kept("\x1b[2m\n\n\x1b[0mend"), [0, 2]);
  assert.deepEqual(kept("\x1b[41m  \n  \x1b[0m\n\x1b[4m \n \x1b[0m"), [0, 1, 2, 3]);
});

test("a tap below a squeezed blank run, beside a link, names its row as the frame carries it and as shown", () => {
  const frame = "\x1b[1mmenu\x1b[0m\n\n\n\nhead\nx \x1b[34m[Guide](https://example.org/a)\x1b[0m [Keep] &\nend";
  const all = renderCaptureLines(frame, { color: true }), kept = keptRows(all);
  assert.deepEqual(kept, [0, 1, 4, 5, 6]);
  // The painted lines' textContent: their markup with the tags gone and the entities read.
  const ENT = { amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" };
  const lines = kept.map((i) => ({ textContent: `${all[i].split("<").map((s, j) => j ? s.slice(s.indexOf(">") + 1) : s).join("").replace(/&(\w+|#39);/g, (_, e) => ENT[e])}\n` }));
  assert.deepEqual(tappedRow({ kept, count: all.length, raw: frame.split("\n") }, lines, 3),
    { from_bottom: 1, text: "x [Guide](https://example.org/a) [Keep] &", shown: "x Guide [Keep] &" });
});
