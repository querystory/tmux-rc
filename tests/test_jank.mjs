import assert from "node:assert/strict";
import { test } from "node:test";
import "./helpers/web.mjs";
import { jankProbe, EVERY_MS, MOST } from "../web/m/jank.js";

// A probe on a hand-driven clock: `frames(...gaps)` runs one frame after each gap, `idle()` lets the episode end.
function probe() {
  let t = 1000, pending = null, observed = 0, stopped = 0;
  const sent = [], queued = [];
  const p = jankProbe({ send: (line) => sent.push(JSON.parse(line)), rows: () => 42, nodes: () => 900,
    observe: (count) => { observed++; count(3); return () => { stopped++; count(2); }; },
    now: () => t, frame: (f) => { pending = f; }, later: (f) => queued.push(f) });
  const frames = (...gaps) => { for (const g of gaps) { t += g; const f = pending; pending = null; f(t); } };
  const idle = () => { while (pending) frames(16); };
  return { p, sent, frames, idle: (late = () => {}) => { idle(); late(); queued.splice(0).forEach((f) => f()); }, scrolling: (ms) => { for (let s = 0; s < ms; s += 16) { p.scrolled(); frames(16); } }, at: (ms) => { t = ms; }, now: () => t, watched: () => [observed, stopped] };
}

test("smooth scrolling sends nothing", () => {
  const { p, sent, frames, idle, watched } = probe();
  p.scrolled(); frames(16, 17, 16); p.scrolled(); frames(16, 30); idle();
  assert.deepEqual(sent, []);
  assert.deepEqual(watched(), [1, 1]); // one episode: watched from its start, released at its end
});

test("a stutter reports its slowest frames, with what the app did during each", () => {
  const { p, sent, frames, idle, now } = probe();
  p.scrolled(); frames(16);
  p.touch(true);
  const start = now();
  frames(180); // a state arrived and rendered in this frame
  p.mark("state", start + 10, "40 panes"); p.mark("render", start + 100, "", start + 170);
  p.touch(false);
  p.scrolled(); frames(16); p.scrolled(); frames(70); p.scrolled(); frames(16);
  p.mark("render", now() - 4000, "", now() - 3900); // before the episode began: not in it
  idle();
  assert.equal(sent.length, 1);
  const [r] = sent;
  assert.equal(r.slow, 2);
  assert.deepEqual(r.worst, [
    { at: 16, ms: 180, finger: true, did: ["state 170ms 40 panes", "render 70ms"] },
    { at: 212, ms: 70, finger: false, did: [] },
  ]);
  assert.deepEqual(r.totals, { state: [1, 170, 170], render: [1, 70, 70] });
  assert.equal(r.mutations, 5);
  assert.deepEqual([r.rows, r.nodes], [42, 900]);
});

test("time away from the page is no stutter; a long stall in sight is one", () => {
  const { p, sent, frames, idle } = probe();
  p.scrolled(); frames(16); p.cancel(); frames(2000); // the page went hidden: no frames until it came back
  p.scrolled(); frames(16, 16); idle();
  assert.deepEqual(sent, []);
  p.scrolled(); frames(16, 8000); p.scrolled(); idle();
  assert.deepEqual(sent.map((r) => r.worst[0].ms), [8000]);
});

test("a stall once scrolling has stopped is not counted", () => {
  const { p, sent, frames, idle } = probe();
  p.scrolled(); frames(16, 16, 140); idle(); // a refresh blocked the page in the quiet after the scroll
  assert.deepEqual(sent, []);
});

test("a long scroll keeps what the app did at its start, and a long task told of late", () => {
  const { p, sent, frames, idle, scrolling, now } = probe();
  p.scrolled();
  const start = now();
  frames(150); p.mark("render", start, "", start + 140);
  scrolling(7000);
  idle(() => p.mark("longtask", start + 5, "", start + 145)); // delivered after the last frame
  assert.deepEqual(sent[0].worst[0].did, ["render 140ms", "longtask 140ms"]);
});

test("reports are spaced out and capped per page load", () => {
  const { p, sent, frames, idle, at, now } = probe();
  const stutter = () => { p.scrolled(); frames(200); idle(); };
  stutter(); stutter();
  assert.equal(sent.length, 1); // the second came too soon
  for (let i = 0; i < MOST + 2; i++) { at(now() + EVERY_MS); stutter(); }
  assert.equal(sent.length, MOST);
});
