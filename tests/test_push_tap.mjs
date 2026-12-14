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

test("back from away: the newest push sent meanwhile whose notification is gone opens", () => {
  assert.equal(tappedPush(answer, 9000, ["block:%2"], [], away), PAGE);
  assert.equal(tappedPush(answer, 9000, ["scratch:wip"], [], away), PANE2);
  assert.equal(tappedPush(answer, 9000, ["block:%2", "scratch:wip"], [], away), null);
});

test("away is placed on the server's clock: a push before the hide or after the return is not one", () => {
  assert.equal(tappedPush({ sent: sent.slice(0, 1), now: 14000 }, 9000, [], [], away), null);
  const after = { sent: [{ tag: "block:%3", url: "/m#pane=%253", at: 9500 }], now: 14000 };
  assert.equal(tappedPush(after, 9000, [], [], away), null); // never listed, sent after the return
  // With no skew, %1 (5900) would have been sent while away.
  assert.equal(tappedPush({ sent: sent.slice(0, 1), now: 9000 }, 9000, [], [], { at: 1000, back: 6000 }), PANE1);
});

test("in view: a push whose notification was listed and is gone opens", () => {
  const listed = ["block:%2", "scratch:wip"];
  assert.equal(tappedPush(answer, 9000, ["block:%2"], listed), PAGE);
  assert.equal(tappedPush(answer, 9000, listed, listed), null);
  assert.equal(tappedPush(answer, 9000, [], []), null); // gone, but never seen listed
  assert.equal(tappedPush(answer, 9000, ["block:%2", "scratch:wip"], ["block:%1"], away), PANE1); // listed before away, tapped while away
});

test("a push sent in the last 3s may not be on the device yet, whatever names its tag", () => {
  const fresh = { sent: [...sent.slice(0, 1), { tag: "block:%1", url: "/m#pane=%251&compose=1", at: 13000 }], now: 14000 };
  assert.equal(tappedPush(fresh, 9000, [], ["block:%1"]), PANE1); // the older alert, not the newer ask
  assert.equal(tappedPush({ sent: fresh.sent.slice(1), now: 14000 }, 9000, [], [], { at: 1000, back: 9000 }), null);
});
