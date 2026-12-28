// The session list paints one answer in slate: the agent's own "(Recommended)" one, else the first
// (tests/test_live_lists.mjs checks the paint).
import assert from "node:assert/strict";
import test from "node:test";
import { leadAnswer, recommended } from "../web/m/pane-model.js";

const answers = (...labels) => labels.map((option, index) => ({ option, index }));

test("the agent's (Recommended) answer leads, wherever it sits", () => {
  const options = answers("Skip the tide table", "Redraw the map (Recommended) ", "Ask the harbour");
  assert.equal(leadAnswer(options), options[1]);
  assert.equal(recommended("Recommended reading list"), false); // the mark ends the label
});

test("with no mark the first answer leads, and no answers lead nothing", () => {
  const options = answers("Yes, re-uploading now and checking again", "No");
  assert.equal(leadAnswer(options), options[0]);
  assert.equal(leadAnswer([]), undefined);
  assert.equal(leadAnswer([{ option: "ship it", index: -1, offer: true }]), undefined); // a reply offered beside a question is not its answer
  assert.equal(leadAnswer([{ option: "ship it", index: -1, offer: true }, ...options]), options[0]);
});
