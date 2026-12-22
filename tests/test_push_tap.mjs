import assert from "node:assert/strict";
import { test } from "node:test";
import { tappedPush } from "../web/push.js";

// The server's clock runs 5s ahead of the device's. The app hid at device time 1000 and came
// back at 4000 (server 6000 to 9000); the log answered at device 9000 (server 14000).
const PANE1 = "/m#pane=%251", PANE2 = "/m#pane=%252", PAGE = "/m#view=scratch&open=%2Fscratch%2Fwip%2F";
const sent = [
  { tag: "block:%1", url: PANE1, at: 5900 }, // before the hide
  { tag: "block:%2", url: PANE2, at: 6100 },
  { tag: "scratch:wip", url: PAGE, at: 6200 },
];
const answer = { sent, now: 14000 }, away = { at: 1000, back: 4000 };
const read = (tags, at = 8000) => ({ tags, at }); // a read of the list, at device time `at`

test("back from away: the newest push sent meanwhile whose notification is gone opens", () => {
  assert.equal(tappedPush(answer, 9000, ["block:%2"], undefined, away).url, PAGE);
  assert.equal(tappedPush(answer, 9000, ["scratch:wip"], undefined, away).url, PANE2);
  assert.equal(tappedPush(answer, 9000, ["block:%2", "scratch:wip"], undefined, away).url, null);
});

test("away is placed on the server's clock: a push before the hide or after the return is not one", () => {
  assert.equal(tappedPush({ sent: sent.slice(0, 1), now: 14000 }, 9000, [], undefined, away).url, null);
  const after = { sent: [{ tag: "block:%3", url: "/m#pane=%253", at: 9500 }], now: 14000 };
  assert.equal(tappedPush(after, 9000, [], undefined, away).url, null); // never listed, sent after the return
  // With no skew, %1 (5900) would have been sent while away.
  assert.equal(tappedPush({ sent: sent.slice(0, 1), now: 9000 }, 9000, [], undefined, { at: 1000, back: 6000 }).url, PANE1);
});

test("in view: a push whose notification was listed and is gone opens", () => {
  const listed = read(["block:%2", "scratch:wip"]);
  assert.equal(tappedPush(answer, 9000, ["block:%2"], listed).url, PAGE);
  assert.equal(tappedPush(answer, 9000, listed.tags, listed).url, null);
  assert.equal(tappedPush(answer, 9000, [], read([])).url, null); // gone, but never seen listed
  assert.equal(tappedPush(answer, 9000, ["block:%2", "scratch:wip"], read(["block:%1"], 950), away).url, PANE1); // listed just before the hide
});

test("a push sent in the last 3s and never seen listed may not be on the device yet", () => {
  const fresh = { sent: [{ tag: "block:%3", url: "/m#pane=%253", at: 12000 }], now: 14000 };
  assert.equal(tappedPush(fresh, 9000, [], undefined, { at: 1000, back: 9000 }).url, null);
  assert.equal(tappedPush(fresh, 9000, [], read(["block:%3"], 7500)).url, "/m#pane=%253"); // seen listed: a tap, however fresh
});

test("a listed tag opens the send it was listed for, not a newer ask under the same tag", () => {
  const two = { sent: [sent[0], { tag: "block:%1", url: "/m#pane=%251&compose=1", at: 13500 }], now: 14000 };
  assert.equal(tappedPush(two, 9000, [], read(["block:%1"], 8000)).url, PANE1); // the newer one came after that read
});

test("a push sent while away that is still too young says so, for another read", () => {
  const young = { sent: [{ tag: "block:%3", url: "/m#pane=%253", at: 12000 }], now: 14000 };
  assert.deepEqual(tappedPush(young, 9000, [], undefined, { at: 1000, back: 9000 }), { url: null, fresh: true });
  const later = { ...young, now: 16000 }; // read again 2s on: old enough, and still gone
  assert.deepEqual(tappedPush(later, 11000, [], undefined, { at: 1000, back: 9000 }), { url: "/m#pane=%253", fresh: false });
});
