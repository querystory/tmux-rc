// The scratch viewer's footer keeps its message box whatever the page's pane: with none open
// (it closed, or was never found) the To chip reads Choose a pane, the box still takes text,
// and what was typed stays with its page. Runs app.js's own viewer form, submit handler,
// compose and pruneDrafts on a stub DOM.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const app = readFileSync(new URL("../web/m/app.js", import.meta.url), "utf8");
const from = (start, end) => {
  const a = app.indexOf(start), b = app.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `app.js has ${start}`);
  return app.slice(a, b);
};
const block = from("function viewerDraft(", "// The To chip") + from("const viewerKey = ", 'enterSubmits($("viewer-form")')
  + from("async function compose(", '$("reply-form").onsubmit') + from("function pruneDrafts(", "function updateComposer(");

class Element {
  constructor(id) { this.id = id; this.attrs = {}; this.dataset = {}; this.kids = []; this.hidden = false; this.open = true; }
  setAttribute(k, v) { this.attrs[k] = v; }
  contains(el) { return this.kids.includes(el); }
  querySelector(sel) { return sel === "iframe" ? null : this.kids.find((k) => `#${k.id}` === sel) || null; }
  before(el) { form.kids.push(el); }
  remove() { form.kids = form.kids.filter((k) => k !== this); }
}
let form;
class Composer {
  constructor(changed, error, { id }) { this.changed = changed; this.editor = new Element(id); this.editor.composer = this; this.typed = ""; }
  segments() { return this.typed ? [{ text: this.typed }] : []; }
  replace(segments) { this.typed = segments.map((s) => s.text).join(""); this.changed(); }
  adopt(segments) { return segments; }
  type(typed) { this.typed = typed; this.changed(); }
}
function harness(panes) {
  const els = {}; form = new Element("viewer-form");
  const $ = (id) => id === "viewer-form" ? form : els[id] ||= new Element(id);
  const h = { $, panes, server: null, posted: [] };
  h.delivery = new Promise((resolve, reject) => { h.deliver = resolve; h.fail = reject; });
  const sandbox = { $, panes, Composer, viewer: $("scratch-viewer"), document: { documentElement: { classList: { contains: () => false } } },
    html() {}, text: (el, t) => { el.textContent = t; }, esc: (s) => s, paintMove() {}, formatHash: () => "", paneWhere: (p) => p.title,
    AGENT_TOOLS: new Set(["claude"]), onPeer: () => false, inApp: (f) => f, viewerShot: () => false,
    viewerDrafts: new Map(), viewerTo: null, moving: null, sending: false, active: null, launched: null,
    drafts: new Map(), renderSidebar: { drafts: new Map() }, KEPT: "Not sent", rawNeedsYou: () => false, notice() {}, startState() {},
    paneUrl: (id, path) => `${id}/${path}`, paneInput: { run: (id, f) => f() }, draftForm: async () => ({ append() {} }),
    request: async (url) => { if (url.startsWith("/api/scratch/")) return h.server; h.posted.push(url); return h.delivery; } };
  sandbox.render = () => sandbox.paintViewerForm();
  vm.runInNewContext(`${block}; this.useMaker = useMaker; this.paintViewerForm = paintViewerForm; this.pruneDrafts = pruneDrafts;`, sandbox);
  return Object.assign(h, { send: $("viewer-send"), useMaker: sandbox.useMaker, prune: sandbox.pruneDrafts,
    box: () => form.querySelector("#viewer-reply")?.composer,
    submit: () => form.onsubmit({ preventDefault() {} }) });
}
const agent = { pane_id: "%4", birth: "100", tool: "claude", title: "notes:draft" };
const other = { ...agent, pane_id: "%5", title: "notes:review" };
const to = (folder, pane) => ({ pane: pane?.pane_id ?? null, birth: pane?.birth ?? null, folder, about: `Re scratch ${folder}: ` });
const settle = () => new Promise((resolve) => setImmediate(resolve));

test("no open pane: the box stays, Send greyed until a pane is chosen", () => {
  const h = harness([agent]);
  h.useMaker(to("orchard-map", { pane_id: "%9", birth: "1" })); // its pane closed
  assert.equal(h.box().editor.contentEditable, "true");
  assert.equal(h.send.attrs["aria-disabled"], "true");
  assert.equal(h.$("viewer-to").hidden, true); // no pane to open
  h.submit();
  assert.equal(h.$("viewer-status").textContent, "Choose the pane to send to.");
});

test("a page's text stays in its box through a pick, a move and a close", () => {
  const h = harness([agent, other]);
  h.useMaker(to("orchard-map")); h.box().type("label the pear rows");
  for (const pane of [agent, other]) {
    h.useMaker(to("orchard-map", pane));
    assert.equal(h.box().typed, "label the pear rows");
    assert.equal(h.send.attrs["aria-disabled"], "false");
  }
  h.panes.length = 0; h.useMaker(to("orchard-map", other)); // the feed no longer has it
  assert.equal(h.box().typed, "label the pear rows");
  assert.equal(h.send.attrs["aria-disabled"], "true");
});

test("pages sharing a pane never show each other's text, whichever moves", () => {
  const h = harness([agent, other]);
  h.useMaker(to("orchard-map", agent)); h.useMaker(to("orchard-plan", agent));
  h.box().type("the walnut rows");
  h.useMaker(to("orchard-map", agent)); assert.equal(h.box().typed, "");
  h.useMaker(to("orchard-map", other)); assert.equal(h.box().typed, "");
  h.useMaker(to("orchard-plan", agent)); assert.equal(h.box().typed, "the walnut rows");
});

test("text written before picking a pane at a password prompt is kept, and can't go meanwhile", () => {
  const asking = { ...agent, secret: true }, h = harness([asking]);
  h.useMaker(to("orchard-map")); h.box().type("prune the plums");
  h.useMaker(to("orchard-map", asking)); h.prune();
  assert.equal(h.box().typed, "prune the plums");
  assert.equal(h.box().editor.contentEditable, "false");
  assert.equal(h.send.attrs["aria-disabled"], "true");
  asking.secret = false; h.useMaker(to("orchard-map", asking));
  assert.equal(h.send.attrs["aria-disabled"], "false");
});

test("text typed for a pane whose password prompt then appears is cleared, on screen or not", () => {
  for (const next of ["orchard-map", "orchard-plan"]) {
    const pane = { ...agent }, h = harness([pane]);
    h.useMaker(to("orchard-map", pane));
    const typed = h.box(); typed.type("hunter-two");
    h.useMaker(to(next, pane)); pane.secret = true; h.prune();
    assert.equal(typed.typed, "");
  }
});

test("text typed for a pane is still cleared at its password prompt after a move away and back", () => {
  const pane = { ...agent }, h = harness([pane, other]);
  h.useMaker(to("orchard-map", pane)); h.box().type("hunter-two");
  h.useMaker(to("orchard-map", other)); h.useMaker(to("orchard-map", pane));
  pane.secret = true; h.prune();
  assert.equal(h.box().typed, "");
});

test("a message written before picking survives a send that fails as its pane asks for a password", async () => {
  const pane = { ...agent }, h = harness([pane]);
  h.useMaker(to("orchard-map")); h.box().type("thin the apples");
  h.useMaker(to("orchard-map", pane));
  h.server = { pane: "%4", birth: "100" };
  const sent = h.submit(); await settle();
  assert.equal(h.box().typed, "");
  pane.secret = true; h.fail(new Error("offline")); await sent; h.prune();
  assert.equal(h.box().typed, "thin the apples");
});

for (const [name, change] of [
  ["closes", (h) => { h.panes.length = 0; h.useMaker(to("orchard-map", agent)); }],
  ["is swapped for another", (h) => h.useMaker(to("orchard-map", other))],
]) {
  test(`a send that fails after its pane ${name} comes back to the box on screen`, async () => {
    const h = harness([agent, other]);
    h.useMaker(to("orchard-map", agent)); h.box().type("and the quince");
    h.server = { pane: "%4", birth: "100" };
    const sent = h.submit(); await settle();
    assert.deepEqual(h.posted, ["%4/compose"]);
    assert.equal(h.box().typed, ""); // on its way
    change(h);
    h.fail(new Error("offline")); await sent;
    assert.equal(h.box().typed, "and the quince");
    assert.equal(h.$("viewer-status").textContent, "Not sent");
  });
}
