import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

// stale.js imports by its served path; point that at the file and load it as a module.
const model = new URL("../web/m/pane-model.js", import.meta.url).href;
const source = readFileSync(new URL("../web/m/stale.js", import.meta.url), "utf8").replace("/m/pane-model.js", model);
// Just enough DOM for render(): the card keeps the markup it was last given.
const node = () => ({ dataset: {}, listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; }, html: "", contains: () => false,
  set innerHTML(v) { this.html = v; }, querySelectorAll: () => [] });
globalThis.document = { createElement: node };
const { setupStale, ranked } = await import(`data:text/javascript,${encodeURIComponent(source)}`);

const pane = (id, verdict) => ({ pane_id: id, birth: "1", tool: "claude", activity: "idle", title: `s${id}`, headline: `ended ${id}`,
  stale: { since: 0, rss: 1e8, cwd: "/work/shop", session_id: id, ...(verdict && { verdict: { verdict, reason: `why ${id}` } }) } });
const fleet = [pane("%1", "loose"), pane("%2"), pane("%3", "done"), pane("%4", "unclear"), pane("%5", "done")];

test("rows run Done, then Unclear with those still being judged, then Loose end", () => {
  assert.deepEqual(ranked(fleet).map((p) => p.pane_id), ["%3", "%5", "%2", "%4", "%1"]);
});

test("Select them ticks only the Done rows, and Clear unticks just those", () => {
  const view = setupStale({ mount: node(), warning: node(), request() {}, licon: () => "", logos: {}, notice() {}, open() {}, link() {} });
  view.update({ panes: fleet });
  const ticked = () => [...view.card.html.matchAll(/data-pane="([^"]+)"[^>]*checked/g)].map((m) => m[1].split(" ")[0]).sort(); // a pick is "pane birth session"
  const tap = (act) => view.card.listeners.click({ target: { dataset: {}, closest: (s) => (s === "button" ? { dataset: { act } } : null) } });
  assert.match(view.card.html, /2 look done/);
  view.card.listeners.change({ target: { dataset: { pane: "%1 1 %1" }, checked: true } }); // one ticked by hand
  tap("done");
  assert.deepEqual(ticked(), ["%1", "%3", "%5"]);
  assert.match(view.card.html, />Clear</);
  tap("done");
  assert.deepEqual(ticked(), ["%1"]);
  assert.doesNotMatch(view.card.html, /data-act="stop" disabled/); // Stop waits for its own tap
});
