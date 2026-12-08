import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

// stale.js imports by its served path; point that at the file and load it as a module.
const model = new URL("../web/m/pane-model.js", import.meta.url).href;
const source = readFileSync(new URL("../web/m/stale.js", import.meta.url), "utf8").replace("/m/pane-model.js", model);

// Just enough DOM for render(): the card remembers its focused control and finds it again.
const focused = [];
const node = () => ({ dataset: {}, listeners: {}, addEventListener(t, fn) { this.listeners[t] = fn; },
  contains: (el) => !!el && el === document.activeElement, set innerHTML(html) { this.html = html; },
  querySelector: (sel) => ({ focus: () => focused.push(sel) }),
  querySelectorAll() { return [...this.html.matchAll(/data-go="([^"]*)"/g)].map(([, go]) => ({ dataset: { go } })); } });
globalThis.document = { createElement: node, activeElement: null };
globalThis.CSS = { escape: (s) => s };
const { setupStale } = await import(`data:text/javascript,${encodeURIComponent(source)}`);

const pane = (birth) => ({ pane_id: "%4", birth, tool: "claude", activity: "idle", title: "Tidy docs",
  stale: { session_id: "s-1", since: 0, rss: 3e8, cwd: "/work/docs" } });

function view() {
  const sent = [];
  const request = async (url, init) => { sent.push(JSON.parse(init.body)); return { stopped: [], refused: [] }; };
  const linked = [];
  const v = setupStale({ mount: node(), warning: node(), request, licon: () => "", logos: {}, notice() {}, open() {}, link: (a, id) => linked.push(id) });
  return { ...v, sent, linked };
}

const tick = (card, id) => card.listeners.change({ target: { dataset: { pane: id }, checked: true } });
const stop = (card) => card.listeners.click({ target: { closest: () => ({ dataset: { act: "stop" } }) } });

test("a pick is dropped when its pane is replaced under it", () => {
  const { card, update, sent } = view();
  update({ panes: [pane("100")] });
  tick(card, "%4 100 s-1");
  update({ panes: [pane("200")] }); // the same %4, another process
  stop(card);
  assert.deepEqual(sent, [{ panes: [] }]);
});

test("a redraw keeps the ticked checkbox focused", () => {
  const { card, update } = view();
  update({ panes: [pane("100")] });
  document.activeElement = { dataset: { pane: "%4 100 s-1" } };
  focused.length = 0;
  tick(card, "%4 100 s-1");
  assert.deepEqual(focused, ['[data-pane="%4 100 s-1"]']);
  document.activeElement = null;
});

test("a row's title opens its pane; only the checkbox picks it", () => {
  const { card, update, linked } = view();
  update({ panes: [pane("100")] });
  assert.deepEqual(linked, ["%4"]);
  assert.match(card.html, /<input type="checkbox" data-pane="%4 100 s-1"[^>]*>\s*<a class="stale-go" data-go="%4">.*Tidy docs/s);
  assert.doesNotMatch(card.html, /<label/); // a label would tick the box from a tap on the title
});
