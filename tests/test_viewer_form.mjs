// The scratch viewer's footer keeps its message box whatever the page's pane: with none open
// (it closed, or was never found) the To chip reads Choose a pane, the box still takes text,
// and what was typed follows where messages go (the pane picked, or the folder when it closes). Runs app.js's useMaker and paintViewerForm
// on a stub DOM.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";
import { block, tooManyFiles } from "../web/m/composer.js";

const app = readFileSync(new URL("../web/m/app.js", import.meta.url), "utf8");
const from = (start, end) => app.slice(app.indexOf(start), app.indexOf(end, app.indexOf(start)));
const code = from("const viewerDraft = ", "// The To chip") + from("const viewerKey = ", '$("viewer-to").onclick');

class Element {
  constructor(id) { this.id = id; this.attrs = {}; this.dataset = {}; this.kids = []; this.hidden = false; this.open = true; }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  contains(el) { return this.kids.includes(el); }
  querySelector(sel) { return sel === "iframe" ? null : this.kids.find((k) => `#${k.id}` === sel) || null; }
  before(el) { form.kids.push(el); }
  remove() { form.kids = form.kids.filter((k) => k !== this); }
}
let form;
class Composer {
  constructor(changed, error, { id }) { this.editor = new Element(id); this.typed = ""; }
  segments() { return this.typed ? [{ text: this.typed }] : []; }
}
function harness(panes) {
  const els = {}; form = new Element("viewer-form");
  const $ = (id) => id === "viewer-form" ? form : els[id] ||= new Element(id);
  const sandbox = { $, panes, Composer, block, tooManyFiles, document: { documentElement: { classList: { contains: () => false } } },
    html() {}, text() {}, esc: (s) => s, paintMove() {}, moveTo() {}, formatHash: () => "", paneWhere: (p) => p.title, AGENT_TOOLS: new Set(["claude"]), onPeer: () => false,
    viewerDrafts: new Map(), viewerTo: null, viewerShown: new Map(), viewerSent: null, moving: null, sending: false };
  vm.runInNewContext(`${code}; this.useMaker = useMaker; this.reply = () => $("viewer-form").querySelector("#viewer-reply"); this.drafts = viewerDrafts; this.pending = (value) => { viewerSent = value; };`, sandbox);
  return { ...sandbox, send: $("viewer-send") };
}
const agent = { pane_id: "%4", birth: "100", tool: "claude", session: "notes", title: "notes:draft" };

test("no open pane: the box stays, Send greyed until a pane is chosen", () => {
  const h = harness([agent]);
  h.useMaker({ pane: "%9", birth: "1", folder: "orchard-map", about: "Re scratch orchard-map: " }); // its pane closed
  const box = h.reply();
  assert.ok(box, "the message box is there");
  assert.equal(box.contentEditable, "true");
  assert.equal(h.send.attrs["aria-disabled"], "true");
  assert.equal(h.$("viewer-to").hidden, true); // no pane to open
});

test("what was typed before picking goes to the pane picked", () => {
  const h = harness([agent]);
  h.useMaker({ pane: null, birth: null, folder: "orchard-map", about: "Re scratch orchard-map: " });
  const loose = h.drafts.get("scratch:orchard-map");
  loose.typed = "label the pear rows";
  h.useMaker({ pane: "%4", birth: "100", folder: "orchard-map", about: "Re scratch orchard-map: " });
  assert.equal(h.drafts.get("%4@100"), loose);
  assert.equal(h.reply(), loose.editor);
  assert.equal(h.send.attrs["aria-disabled"], "false");
});

test("the pane closing keeps what was typed for it", () => {
  const h = harness([agent]), to = { pane: "%4", birth: "100", folder: "orchard-map", about: "Re scratch orchard-map: " };
  h.useMaker(to);
  const typed = h.drafts.get("%4@100");
  typed.typed = "and the plum rows";
  h.panes.length = 0; h.useMaker(to); // the feed no longer has it
  assert.equal(h.reply(), typed.editor);
  assert.equal(h.drafts.get("scratch:orchard-map"), typed);
});

test("a pane closing while the viewer is shut hands its draft over on the next visit", () => {
  const h = harness([agent]), to = { pane: "%4", birth: "100", folder: "orchard-map", about: "Re scratch orchard-map: " };
  h.useMaker(to); h.drafts.get("%4@100").typed = "and the cherry rows";
  const typed = h.drafts.get("%4@100");
  h.panes.length = 0; h.useMaker({ ...to, pane: null, birth: null }); // reopened: the server finds no pane
  assert.equal(h.reply(), typed.editor);
});

test("folders sharing a pane each find their own draft, wherever it went", () => {
  const h = harness([agent]), to = (folder, pane = "%4", birth = "100") => ({ pane, birth, folder, about: `Re scratch ${folder}: ` });
  h.useMaker(to("orchard-map")); h.useMaker(to("orchard-plan")); // both show %4's box
  const typed = h.drafts.get("%4@100"); typed.typed = "the walnut rows";
  h.panes.length = 0; h.useMaker(to("orchard-plan", null, null)); // %4 closes: the plan's box takes it
  assert.equal(h.drafts.get("scratch:orchard-plan"), typed);
  h.useMaker(to("orchard-map", null, null)); // the map's last box went with the plan: nothing to carry here
  assert.equal(h.drafts.get("scratch:orchard-plan"), typed);
  assert.notEqual(h.drafts.get("scratch:orchard-map"), typed);
});

// compose() empties a composer while its message is on the way and puts it back there on failure.
test("the pane closing mid-send keeps the sent composer in the box", () => {
  const h = harness([agent]), to = { pane: "%4", birth: "100", folder: "orchard-map", about: "Re scratch orchard-map: " };
  h.useMaker(to);
  const sent = h.drafts.get("%4@100");
  h.pending(sent); // emptied, delivery pending
  h.panes.length = 0; h.useMaker(to);
  assert.equal(h.reply(), sent.editor);
  assert.equal(h.drafts.get("scratch:orchard-map"), sent);
});

test("a draft typed for another pane mid-send never replaces the sent composer", () => {
  const other = { ...agent, pane_id: "%5", title: "notes:review" };
  const h = harness([agent, other]), to = { pane: "%4", birth: "100", folder: "orchard-map", about: "Re scratch orchard-map: " };
  h.drafts.set("%5@100", Object.assign(new Composer(null, null, { id: "viewer-reply" }), { typed: "prune first" })); // B's own draft
  h.useMaker(to);
  const sent = h.drafts.get("%4@100");
  h.pending(sent);
  h.useMaker({ ...to, pane: "%5" }); h.useMaker(to); // A → B → A
  assert.equal(h.drafts.get("%4@100"), sent);
  assert.equal(h.reply(), sent.editor);
  assert.equal(h.drafts.get("%5@100").typed, "prune first");
});

test("the sent composer follows a move made mid-send, and back", () => {
  const other = { ...agent, pane_id: "%5", title: "notes:review" };
  const h = harness([agent, other]), to = { pane: "%4", birth: "100", folder: "orchard-map", about: "Re scratch orchard-map: " };
  h.useMaker(to);
  const sent = h.drafts.get("%4@100");
  h.pending(sent);
  h.useMaker({ ...to, pane: "%5" });
  assert.equal(h.reply(), sent.editor);
  sent.typed = "and the quince"; h.useMaker(to);
  assert.equal(h.drafts.get("%4@100"), sent);
  assert.ok([...h.drafts.values()].includes(sent)); // where compose() looks for a viewer composer
});
