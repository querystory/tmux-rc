// The session list paints one answer in slate: the agent's own "(Recommended)" one, else the first.
import assert from "node:assert/strict";
import test from "node:test";
import { leadAnswer, recommended } from "../web/m/pane-model.js";

const demo = await import("../scripts/demo_browser.mjs").catch((e) => { if (process.env.NEED_BROWSER) throw e; return null; });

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
});

test("the list's card paints only that answer, and the first once the mark is gone", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const state = await (await fetch(`${api.base}/api/state`)).json(), ask = state.panes.find((p) => p.question?.options?.length > 1 && p.activity === "waiting");
    let labels = ["Skip the tide table", "Redraw the map (Recommended)", "Ask the harbour"], version = 100;
    const page = await api.open(demo.WIDE, "light", "", undefined, (page) => page.route("**/api/state*", (route) => route.fulfill({ json: { ...state, version: ++version,
      panes: state.panes.map((p) => p === ask ? { ...p, question: { ...p.question, options: labels } } : p) } }).catch(() => {})));
    const lit = (label) => page.waitForFunction(([id, label]) => {
      const card = [...document.querySelectorAll("#side-list > *")].find((n) => n.querySelector(`a[href*="${id}"]`));
      return [...card?.querySelectorAll(".sb-replies button.default") || []].map((b) => b.textContent).join("|") === label;
    }, [encodeURIComponent(ask.pane_id), label], { timeout: 8000 });
    await lit(labels[1]);
    labels = ["Skip the tide table", "Redraw the map", "Ask the harbour"];
    await lit(labels[0]);
  } finally { await api.close(); }
});
