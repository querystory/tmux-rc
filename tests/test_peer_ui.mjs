// With peers (docs/design/multi-machine.md): each machine's news on its own clock, and a picked
// account that outlives a refresh its machine missed. Runs app.js's scratchNews() and
// accounts.js's picker() alone, against stand-ins.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const read = (name) => readFileSync(new URL(`../web/m/${name}`, import.meta.url), "utf8");
const slice = (source, from, to) => source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)) + to.length);

test("a peer whose clock is fast hides no other machine's news", () => {
  const block = slice(read("app.js"), "const newsAt = new Map();", "\n}\n"), told = [];
  const news = new Function("notice", "openRecent", "parseHash", "location", "URL", `${block}; return scratchNews;`)(
    (title) => told.push(title), () => {}, () => ({}), { href: "http://x/" }, URL);
  const item = (title, at, machine) => ({ title, at, machine, url: "/m#" }), lab = { name: "lab", online: true }, desk = { name: "desk", online: true };
  news([item("old", 5)], [desk, { ...lab, online: false }]);
  news([item("old", 5), item("lab's old", 900, "lab")], [desk, lab]); // as lab comes online: old
  assert.deepEqual(told, []);
  news([item("lab's", 1000, "lab")], [desk, lab]);
  news([item("lab's", 1000, "lab"), item("mine", 6)], [desk, lab]);
  assert.deepEqual(told, ["lab's", "mine"]);
  news([item("lab's", 1000, "lab"), item("mine", 6)], [desk, lab]); // each told once
  assert.equal(told.length, 2);
});

test("Start keeps the account it shows, though a refresh has lost it", () => {
  const block = slice(read("accounts.js"), "  function picker(", "\n  }\n");
  const el = () => ({ addEventListener() {}, before() {}, querySelector: () => null });
  const box = el(), work = { dir: "/w", name: "Work", on: { "": "/w", lab: "/lw" }, provider: "claude" };
  const home = { dir: "lab:/h", name: "Home · lab", on: { lab: "/h" }, provider: "claude" };
  let profiles = [work, home];
  const names = { document: { createElement: () => box }, signedIn: () => profiles, dirOn: (p, m = "") => p.on[m], byDir: (d) => profiles.find((p) => p.dir === d),
    defaultOf: () => work, PROFILED: ["claude"], ENV: { claude: "X" }, title: String, esc: String, sub: String, dot: String, startsOn: String, set: () => false, btns: String };
  const picker = new Function(...Object.keys(names), `${block}; return picker;`)(...Object.values(names));
  const pick = picker(el(), { ...el(), value: "" }, () => "lab");
  let started;
  pick.pick("claude", () => { started = pick.account("claude"); });
  const tap = (attr, node) => box.onclick({ target: { closest: (sel) => sel === attr ? node : null } });
  tap("button[data-dir]", { dataset: { provider: "claude", dir: "lab:/h" } });
  profiles = [{ ...work, on: { "": "/w" } }]; // lab did not answer
  tap("[data-start]", {});
  assert.equal(started, "/h"); // never lab's default by silence
});
