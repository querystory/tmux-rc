import assert from "node:assert/strict";
import test from "node:test";
import { BRIEF_LIMIT, briefBytes, byteLabel, consent, reviewPrompt, targetChoices } from "../web/m/handoff.js";

const options = (over = {}) => ({
  source_label: "Claude", evidence_kind: "transcript", size: 84_000, native_targets: ["codex"],
  daemon_vendor: "Google Gemini (flash-lite)",
  targets: [
    { key: "codex", label: "Codex", vendor: "OpenAI", binary: "codex", available: true, profiled: true },
    { key: "antigravity", label: "Antigravity", vendor: "the provider Antigravity is set to use", binary: "agy", available: true, profiled: true },
    { key: "omp", label: "omp", vendor: "the provider omp is set to use", binary: "omp", available: false, profiled: false },
    { key: "gemini", label: "Gemini", vendor: "Google", binary: "gemini", available: true, profiled: false },
  ],
  ...over,
});

test("the consent line names what is read, its cut, the model and the target before anything is sent", () => {
  const codex = options().targets[0];
  const said = consent(options(), codex, { name: "Work" });
  for (const part of [/84 kB transcript/, /newest turns/, /saved summary of older turns/, /160,000 characters/, /from Claude to Google Gemini/, /Codex on Work, which sends it to OpenAI/, /may read it, so more of it can go to OpenAI/]) assert.match(said, part);
  assert.match(consent(options({ evidence_kind: "screen", size: 0 }), codex), /screen and up to 2,000 rows of scrollback \(at most 32,000 characters\)/);
  for (const paste of [false, true]) assert.doesNotMatch(consent(options({ evidence_kind: "screen", size: 0 }), codex, null, paste), /summary/);
  const pasted = consent(options({ daemon_vendor: null }), codex, null, true);
  for (const part of [/your messages and the replies \(and any saved summary of older turns\)/, /word for word, newest first until 10 kB is full/, /No AI writes it, and nothing is sent until you start/, /Codex, which sends it to OpenAI/]) assert.match(pasted, part);
});

test("a target can't be picked without its program, a signed-in account, or a way to move", () => {
  const signedInTo = (key) => (key === "antigravity" ? [{ dir: "/agy", name: "Work" }] : []);
  const [codex, agy, omp, gemini] = targetChoices(options(), signedInTo);
  assert.equal(codex.reason, "No signed-in Codex account");
  assert.deepEqual([agy.reason, agy.accounts.length], ["", 1]); // Antigravity's accounts count too
  assert.equal(omp.reason, "omp is not on PATH");
  assert.equal(gemini.reason, "");
  const off = targetChoices(options({ daemon_vendor: null }), () => [{ dir: "/c", name: "Work" }]);
  assert.deepEqual(off.map((t) => t.reason), ["", "", "omp is not on PATH", ""]); // Paste needs no model
});

test("the brief's size is what the server will start, heading included", () => {
  assert.equal(briefBytes("  go  "), 2);
  assert.equal(briefBytes("- go"), "Handoff:\n\n- go".length);
  assert.equal(briefBytes("é".repeat(BRIEF_LIMIT / 2)), BRIEF_LIMIT);
  assert.equal(byteLabel(1_500_000), "1.5 MB");
});

test("a second opinion asks for one review of this folder's work, read by the person", () => {
  const told = reviewPrompt(options());
  for (const part of [/^Second opinion: Claude has been working in this folder/, /uncommitted changes/, /most serious first/, /Only read/, /Then wait for me\.$/]) assert.match(told, part);
  assert.ok(briefBytes(told) < BRIEF_LIMIT);
});
