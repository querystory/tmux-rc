import assert from "node:assert/strict";
import { test } from "node:test";
import { tappedPush } from "../web/push.js";

// The server's clock runs 5s ahead of the device's; the app hid at device time 1000.
const sent = [
  { tag: "block:%1", url: "/m#pane=%251", at: 5900 }, // before the hide
  { tag: "block:%2", url: "/m#pane=%252", at: 6100 },
  { tag: "scratch:wip", url: "/m#view=scratch&open=%2Fscratch%2Fwip%2F", at: 6200 },
];
const answer = { sent, now: 9300 }; // answered at device time 4300

test("the newest push sent while away whose notification is gone is the one to open", () => {
  assert.equal(tappedPush(answer, 1000, 4300, ["block:%2"]), "/m#view=scratch&open=%2Fscratch%2Fwip%2F");
  assert.equal(tappedPush(answer, 1000, 4300, ["scratch:wip"]), "/m#pane=%252");
});

test("nothing opens while every push sent while away is still listed", () => {
  assert.equal(tappedPush(answer, 1000, 4300, ["block:%2", "scratch:wip"]), null);
  assert.equal(tappedPush({ sent: [], now: 9000 }, 1000, 4000, []), null);
});

test("a push from before the hide never opens, on the server's clock", () => {
  // %1 went out at 5900 server time, 900 device time: before the hide at 1000.
  assert.equal(tappedPush({ sent: sent.slice(0, 1), now: 9000 }, 1000, 4000, []), null);
  // With no skew it would have been after the hide.
  assert.equal(tappedPush({ sent: sent.slice(0, 1), now: 9000 }, 1000, 9000, []), "/m#pane=%251");
});

test("in view, a push whose notification was listed and is gone is the one to open", () => {
  // Never away: only the list read last time names candidates.
  const shownBefore = ["block:%2", "scratch:wip"];
  assert.equal(tappedPush(answer, Infinity, 4300, ["block:%2"], shownBefore), "/m#view=scratch&open=%2Fscratch%2Fwip%2F");
  assert.equal(tappedPush(answer, Infinity, 4300, shownBefore, shownBefore), null);
  // Gone, but never listed while the app watched (it came and went unseen): not a tap it saw.
  assert.equal(tappedPush(answer, Infinity, 4300, [], []), null);
  // Listed before the app went away, tapped while away: opens on the way back.
  assert.equal(tappedPush({ sent: sent.slice(0, 1), now: 9000 }, 1000, 4000, [], ["block:%1"]), "/m#pane=%251");
});

test("a push sent just now may not be on the device yet: unlisted, it is not taken for a tap", () => {
  const fresh = { sent: [{ tag: "block:%3", url: "/m#pane=%253", at: 8000 }], now: 9000 };
  assert.equal(tappedPush(fresh, 1000, 4000, []), null);
  assert.equal(tappedPush(fresh, 1000, 4000, [], ["block:%3"]), "/m#pane=%253"); // once listed, it counts
});
