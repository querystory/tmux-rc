import assert from "node:assert/strict";
import { test } from "node:test";
import { Composer, tooBig, uploads, sendBlock } from "../web/m/composer.js";

const MB = 2 ** 20;
const file = (name, size, type = "audio/mp4") => ({ name, size, type });

test("a draft within the limit can go", () => {
  assert.equal(tooBig([file("memo.m4a", 12 * MB), file("shot.png", 3 * MB, "image/png")], 30 * MB), "");
  assert.equal(tooBig([], 30 * MB), "");
});

test("one file over the limit is named with its size and the limit", () => {
  assert.equal(tooBig([file("memo.m4a", 14.04 * MB)], 10 * MB), "memo.m4a is 14 MB; the limit is 10 MB.");
  assert.equal(tooBig([file("shot.png", 1 * MB, "image/png"), file("memo.m4a", 31.5 * MB)], 30 * MB),
    "memo.m4a is 31.5 MB; the limit is 30 MB.");
});

test("files that only add up past the limit are totalled", () => {
  assert.equal(tooBig([file("memo.m4a", 18 * MB), file("shot.png", 3.2 * MB, "image/png")], 20 * MB),
    "These attachments total 21.2 MB; the limit is 20 MB.");
});

test("the limit defaults to the daemon's and follows what it reports", () => {
  assert.equal(uploads.limit, 50 * MB);
  const before = uploads.limit;
  uploads.limit = 30 * MB;
  try { assert.match(tooBig([file("memo.m4a", 31 * MB)]), /limit is 30 MB/); }
  finally { uploads.limit = before; }
});

test("Send says why a too-big draft can't go, and an empty one still can't", () => {
  const big = "memo.m4a is 60 MB; the limit is 50 MB.";
  assert.equal(sendBlock({ sending: false, empty: false, big }), big);
  assert.equal(sendBlock({ sending: false, empty: true, big: "" }), "Nothing to send yet.");
  assert.equal(sendBlock({ sending: true, empty: false, big }), "Still sending the last message…");
});

// attach() with no DOM: the editor stub and chip()/insert() record what was attached.
const fakeComposer = () => {
  const c = Object.create(Composer.prototype);
  Object.assign(c, { images: false, max: Infinity, files: new Map(), limit: () => uploads.limit, errors: [], inserted: [], editor: { contentEditable: "true" } });
  c.error = (m) => c.errors.push(m);
  c.chip = (f) => f; c.insert = (f) => c.inserted.push(f.name);
  return c;
};

test("a voice memo attaches to a pane's composer like any other file", () => {
  const c = fakeComposer();
  c.attach(file("New Recording.m4a", 9 * MB, "audio/x-m4a"));
  assert.deepEqual(c.inserted, ["New Recording.m4a"]);
  assert.deepEqual(c.errors, []);
});

test("a file over the limit is refused at attach, named, with the limit", () => {
  const c = fakeComposer();
  c.attach(file("New Recording.m4a", 51 * MB, "audio/x-m4a"));
  assert.deepEqual(c.inserted, []);
  assert.deepEqual(c.errors, ["New Recording.m4a is 51 MB; the limit is 50 MB. Not attached."]);
});

test("Chat's images keep their own guard, not the pane's upload cap", () => {
  const c = fakeComposer(); c.images = true;
  const before = uploads.limit; uploads.limit = 10 * MB;
  try { c.attach(file("photo.png", 20 * MB, "image/png")); } finally { uploads.limit = before; }
  assert.deepEqual(c.inserted, ["photo.png"]);
});

test("a composer for another machine's pane takes that machine's limit, not the hub's", () => {
  const c = fakeComposer(); c.limit = () => 100 * MB; // a peer with a larger cap than the hub's 50 MB
  c.attach(file("memo.m4a", 60 * MB));
  assert.deepEqual(c.inserted, ["memo.m4a"]);
  const small = fakeComposer(); small.limit = () => 10 * MB; // and a smaller one
  small.attach(file("memo.m4a", 20 * MB));
  assert.deepEqual(small.errors, ["memo.m4a is 20 MB; the limit is 10 MB. Not attached."]);
});
