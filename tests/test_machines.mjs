import assert from "node:assert/strict";
import { test } from "node:test";
import { noteMachines, hasPeers, machineNames, peerOf, bareSession, onMachines, accountOnMachines, dirsOnMachines, machineChip, machineColor } from "../web/m/machines.js";
import { meterAccount } from "../web/m/accounts.js";
import { noteSessions, sessionOf } from "../web/m/pane-model.js";
import { formatHash, parseHash } from "../web/m/url-state.js";

const icon = (name) => `<svg data-i="${name}"></svg>`;
const FLEET = [{ name: "desk", online: true }, { name: "lab", online: true }, { name: "gpu", online: false, error: "timed out" }];
const hub = { pane_id: "%1", session: "main", machine: "desk" };
const lab = { pane_id: "lab:%3", session: "lab:main", machine: "lab" };

test("with no peers nothing draws and nothing filters", () => {
  noteMachines([]);
  assert.equal(hasPeers(), false);
  assert.deepEqual(machineNames(), []);
  assert.equal(machineChip("lab", icon), "");
  assert.equal(peerOf({ pane_id: "%1", session: "a:b" }), "");
  assert.equal(bareSession({ session: "a:b" }), "a:b"); // a colon nobody configured is no machine
  assert.ok(onMachines(hub, ["lab"])); // a stale mach= in a link narrows nothing
});

test("only a peer's pane gets a chip, and its session drops the machine", () => {
  noteMachines(FLEET);
  assert.deepEqual(machineNames(), ["desk", "lab", "gpu"]);
  assert.equal(peerOf(hub), "");
  assert.equal(peerOf(lab), "lab");
  assert.equal(bareSession(lab), "main");
  assert.equal(bareSession(hub), "main");
  noteSessions([hub, lab]);
  assert.equal(sessionOf(lab), "main");
  const chip = machineChip("lab", icon);
  assert.match(chip, /class="mach-chip" data-machine="lab"/);
  assert.doesNotMatch(machineChip("lab", icon, { tap: false }), /data-machine/); // inert inside the menu's own button
  assert.match(chip, /data-i="server"/);
  assert.match(chip, /--m:var\(--mach-0\)/);
  assert.equal(machineChip("desk", icon), ""); // the hub stays bare
});

test("a peer's colour is its place in the list, the hub's muted", () => {
  noteMachines(FLEET);
  assert.equal(machineColor("lab"), "var(--mach-0)");
  assert.equal(machineColor("gpu"), "var(--mach-1)");
  assert.equal(machineColor("desk"), "var(--muted)");
});

test("an offline machine's chip is dimmed and says so", () => {
  noteMachines(FLEET);
  const chip = machineChip("gpu", icon);
  assert.match(chip, /class="mach-chip off"/);
  assert.match(chip, /title="gpu is offline: timed out"/);
  assert.match(chip, /data-i="serverOff"/);
  assert.match(chip, /· offline/);
});

test("the machine filter composes: none is all, the hub by name", () => {
  noteMachines(FLEET);
  assert.ok(onMachines(lab, []));
  assert.ok(onMachines(lab, ["lab"]));
  assert.ok(!onMachines(hub, ["lab"]));
  assert.ok(onMachines(hub, ["desk", "lab"]));
  assert.ok(onMachines({ pane_id: "%9" }, ["desk"])); // no machine field: the hub's
  // An account is on the machines it has a dir on ("" the hub).
  const both = { on: { "": "/h/.claude", lab: "/h/.claude-w" } }, labOnly = { on: { lab: "/h/.claude" } };
  assert.ok(accountOnMachines(both, ["desk"]) && accountOnMachines(both, ["lab"]));
  assert.ok(!accountOnMachines(labOnly, ["desk"]));
  assert.ok(accountOnMachines(labOnly, []));
  // A meter on one login with two dirs here, lab sharing the second: filtered to lab it
  // takes that account rather than dropping with the first, the account filter still first.
  const first = { on: { "": "/h/.claude" } }, fits = (p) => accountOnMachines(p, ["lab"]);
  assert.equal(meterAccount([first, both], [], fits), both);
  assert.equal(meterAccount([first, both], [first], fits), both);
  assert.equal(meterAccount([first], [], fits), undefined);
  assert.equal(meterAccount([first, both], [both]), both);
  assert.equal(meterAccount([first, both], []), first);
  // A Google meter, which no profile names, is on the machines its own dirs are.
  assert.ok(dirsOnMachines(["lab:/h/.gemini"], ["lab"]) && !dirsOnMachines(["/h/.gemini"], ["lab"]));
  assert.ok(dirsOnMachines(["/h/.gemini", "lab:/h/.gemini"], ["desk"]));
});

test("the machine filter rides in the URL with the others", () => {
  const hash = formatHash({ acct: ["claude-work"], mach: ["desk", "lab"] });
  assert.equal(hash, "acct=claude-work&mach=desk,lab");
  assert.deepEqual(parseHash(hash).mach, ["desk", "lab"]);
  assert.deepEqual(parseHash("").mach, []);
});
