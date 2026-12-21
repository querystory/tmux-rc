import assert from "node:assert/strict";
import { test } from "node:test";
import { answerBody, chordTap, shownChord } from "../web/cursor-pick.js";

const menu = (...options) => ({ answer_style: "menu", options, fp: "q1" });
// A menu answer names the question it was tapped on, so the server can refuse a stale one.
const digit = (keys) => ({ keys, enter: false, literal: true, question: "q1" });

test("a menu tap sends only its shortcut, never Enter", () => {
  // Codex commits on the digit: an Enter would confirm the reasoning menu that follows.
  const models = menu("GPT-6.1-Sol (current)", "GPT-6-Astra", "GPT-6-Sol", "GPT-6-Luna");
  assert.deepEqual(answerBody(models, "GPT-6-Astra", 1), digit("2"));
  const approval = menu("Yes", "Yes, and don't ask again", "No, and tell Codex what to do");
  assert.deepEqual(answerBody(approval, "Yes", 0), digit("1"));
  // Claude Code's "❯ 1. Yes / 2. No" box ignores a bare y/n: Yes/No rows get digits too,
  // whatever cursor fields the classifier attached to the menu.
  const proceed = { ...menu("Yes", "No"), selected: 0, keymap: { next: "Down", prev: "Up", select: "Enter" } };
  assert.deepEqual(answerBody(proceed, "Yes", 0), digit("1"));
  assert.deepEqual(answerBody(proceed, "No", 1), digit("2"));
  // Two options that are not yes/no still get their digit, not the typed label.
  assert.deepEqual(answerBody(menu("Retry", "Abort"), "Abort", 1), digit("2"));
  // Row 10 has no one-key shortcut: Codex commits the "1" of "10" as row 1.
  const long = menu(...Array.from({ length: 12 }, (_, i) => `Model ${i + 1}`));
  assert.deepEqual(answerBody(long, "Model 9", 8), digit("9"));
  assert.equal(answerBody(long, "Model 10", 9), null);
});

test("a typed reply keeps its Enter", () => {
  assert.deepEqual(answerBody({ answer_style: "text", options: ["Ship it"] }, "Ship it", 0),
    { keys: "Ship it", enter: true, literal: true });
});

test("a key notice sends the option's own key, never Enter", () => {
  const notice = { answer_style: "key", options: ["Retry", "Fork"], keys: ["r", "f"], fp: "q1" };
  assert.deepEqual(answerBody(notice, "Retry", 0), digit("r"));
  assert.deepEqual(answerBody(notice, "Fork", 1), digit("f"));
  assert.equal(answerBody({ ...notice, keys: [] }, "Retry", 0), null);
});

test("a chord goes by its tmux name, not typed", () => {
  const box = { answer_style: "key", options: ["Approve", "Manage"], keys: ["C-k", "M-j"], fp: "q1" };
  assert.deepEqual(answerBody(box, "Approve", 0), { ...digit("C-k"), literal: false });
  assert.deepEqual(answerBody(box, "Manage", 1), { ...digit("M-j"), literal: false });
  // One character outside the BMP is two UTF-16 units, and still typed as itself.
  assert.deepEqual(answerBody({ ...box, keys: ["𝒜", "M-j"] }, "Approve", 0), digit("𝒜"));
});

test("a chord goes only while the painted frame shows its card's question", () => {
  const box = { answer_style: "key", options: ["Approve"], keys: ["C-k"], fp: "q1" };
  assert.equal(shownChord(box, "q1"), true);
  assert.equal(shownChord(box, "q0"), false); // live stalled on the ask before
  assert.equal(shownChord(box, "q2"), false); // live ran ahead of a card still drawn
  assert.equal(shownChord(box, ""), false); // the new ask's frame, not parsed yet
  assert.equal(shownChord({ ...box, fp: undefined }, undefined), false);
});

test("a chord the terminal showed goes from the card, though the terminal is hidden again", () => {
  // A phone shows the card or the terminal, never both: the tap after a look is made from
  // the card, with the terminal's stream stopped.
  const box = { answer_style: "key", options: ["Approve"], keys: ["C-k"], fp: "q1" };
  assert.equal(chordTap(box, "", false), "look"); // never painted: open the terminal
  assert.equal(chordTap(box, "q1", false), "send"); // painted beside its frame, then back to the card
  assert.equal(chordTap(box, "q1", true), "send"); // card and terminal side by side
  assert.equal(chordTap(box, "q0", true), "changed"); // the terminal on screen pairs another ask
  assert.equal(chordTap(box, "q2", false), "look"); // the last look was at a newer ask
  assert.equal(chordTap({ ...box, fp: undefined }, "", true), "changed");
});
