import assert from "node:assert/strict";
import { test } from "node:test";
import { quoteOf } from "../web/m/composer.js";

test("a selection is quoted as one clean line, ready for the remark after it", () => {
  assert.equal(quoteOf("  Ship on\n\tFriday.  "), '"Ship on Friday." ');
  assert.equal(quoteOf(" \n "), "");
  assert.equal(quoteOf("rm\u001b[2J -rf​\u0007 x"), '"rm [2J -rf x" '); // nothing a terminal acts on
  assert.equal(quoteOf("ab \u{1F469}\u200d\u{1F4BB}\u{1F600} cd", 4), '"ab \u{1F469}\u200d\u{1F4BB}…" '); // cut on whole characters
  for (const word of ["\u{1F469}\u200d\u{1F4BB}", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", "\u{1F3F4}\u{E0067}\u{E0062}\u{E0077}\u{E006C}\u{E0073}\u{E007F}", "\u06dd\u0661\u0662"]) assert.equal(quoteOf(word), `"${word}" `); // joiners, tags and visible marks stay
  assert.equal(quoteOf("co\u00ADoperate"), '"cooperate" '); // the invisible dropped, not spaced
  assert.equal(quoteOf(`ok${" ".repeat(5000)}more`), '"ok…" '); // a huge one is cut before it is cleaned, and says so
  const coder = "\u{1F469}\u200d\u{1F4BB}"; // cut there mid-sequence: it goes whole
  assert.equal(quoteOf(`${coder.repeat(223)}abcd${coder}`), `"${coder.repeat(223)}abcd…" `);
  assert.equal(quoteOf("a\u061cb"), '"ab" ');
});
