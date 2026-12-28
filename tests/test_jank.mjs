import assert from "node:assert/strict";
import { test } from "node:test";
import "./helpers/web.mjs";
import { jankProbe, EVERY_MS, MOST } from "../web/m/jank.js";

// A probe on a hand-driven clock: `frames(...gaps)` runs one frame after each gap, `scroll(...gaps)` the
// same with the list scrolled in each (its scroll event comes before the frame's callbacks, as in a
// browser), and `idle()` lets the episode end, then runs what it left for later.
function probe() {
  let t = 1000, pending = null, observed = 0, stopped = 0, changed;
  const sent = [], queued = [];
  const p = jankProbe({ send: (line) => sent.push(JSON.parse(line)), during: () => ({ at: t }), after: (mutations) => ({ rowsAfter: 42, mutations }),
    observe: (count) => { observed++; count(3); changed = count; return () => { stopped++; count(2); }; },
    now: () => t, frame: (f) => { pending = f; }, later: (f) => queued.push(f) });
  const run = (scrolled) => (...gaps) => { for (const g of gaps) { t += g; if (scrolled) p.scrolled(); const f = pending; pending = null; f?.(t); } };
  const frames = run(false), idle = () => { for (let n = 0; pending; n++) { assert.ok(n < 1000, "the episode never ended"); frames(16); } };
  return { p, sent, frames, change: (n) => changed(n), scroll: run(true), idle: (late = () => {}) => { idle(); late(); queued.splice(0).forEach((f) => f()); }, at: (ms) => { t = ms; }, now: () => t, watched: () => [observed, stopped] };
}

test("smooth scrolling sends nothing", () => {
  const { p, sent, scroll, idle, watched } = probe();
  p.scrolled(); scroll(16, 17, 16, 16, 30); idle();
  assert.deepEqual(sent, []);
  assert.deepEqual(watched(), [1, 1]); // one episode: watched from its start, released at its end
});

test("a stutter reports its slowest frames, with what the app did during each", () => {
  const { p, sent, scroll, frames, idle, now, change } = probe();
  p.scrolled(); scroll(16);
  p.touch(true);
  const start = now();
  scroll(180); // a state arrived and rendered in this frame
  p.mark("state", start + 10, "40 panes"); p.mark("render", start + 100, "", start + 170);
  p.mark("parse", start + 180, "", start + 181); // begun as the stall ended: not its cause
  p.touch(false); // lifted after the stall began: it was a drag's
  scroll(16, 70, 16);
  p.mark("render", now() - 4000, "", now() - 3900); // before the episode began: not in it
  frames(16); change(4); // a repaint in the quiet after the scroll
  idle();
  assert.equal(sent.length, 1);
  const [r] = sent;
  assert.equal(r.slow, 2);
  assert.deepEqual(r.worst, [
    { at: 16, ms: 180, finger: true, did: ["state 170ms 40 panes", "render 70ms"] },
    { at: 212, ms: 70, finger: false, did: [] },
  ]);
  assert.deepEqual(r.totals, { state: [1, 170, 170], render: [1, 70, 70], parse: [1, 1, 1], scene: [1, 0, 0] }); // scene: the probe's own look at the page
  assert.deepEqual([r.frames, r.mutations], [5, 3]); // up to the last frame that scrolled, none of the quiet after
  assert.deepEqual([r.scene, r.rowsAfter], [{ at: start + 180 }, 42]); // the page as it stuttered, and the list after, told the count
});

test("time away from the page is no stutter; a long stall in sight is one", () => {
  const { p, sent, frames, scroll, idle, at, now } = probe();
  p.scrolled(); scroll(16, 150, 16); frames(16); p.mark("render", now(), "", now() + 600); frames(600); idle(); // work once it stopped
  assert.deepEqual([sent[0].totals, sent[0].ms], [{ scene: [1, 0, 0] }, 182]);
  sent.length = 0; at(now() + EVERY_MS);
  p.scrolled(); scroll(16, 150); p.mark("render", now() - 10, "", now() + 190); scroll(16); idle(); // runs on past the last scrolling frame
  assert.deepEqual(sent[0].totals.render, [1, 26, 26]);
  at(now() + EVERY_MS);
  p.scrolled(); scroll(16, 150, 16); idle(() => { p.cancel(); assert.equal(sent.length, 2); }); // a report waiting when the page went goes at once
  assert.equal(sent.length, 2); // and only once
  sent.length = 0; at(now() + EVERY_MS);
  p.scrolled(); scroll(16); p.cancel(); scroll(2000); // the page went hidden: no frames until it came back, scrolled
  p.scrolled(); scroll(16, 16); idle();
  assert.deepEqual(sent, []);
  p.scrolled(); scroll(16, 180, 16); p.cancel(); // a stall just before it went: that stands, sent at once
  assert.deepEqual(sent.map((r) => r.worst[0].ms), [180]);
  idle();
  at(now() + EVERY_MS);
  p.scrolled(); scroll(16, 8000); idle();
  assert.deepEqual(sent.map((r) => r.worst[0].ms), [180, 8000]);
});

test("a stall once scrolling has stopped is not counted", () => {
  const { p, sent, frames, scroll, idle, at, now } = probe();
  p.scrolled(); scroll(16, 16); frames(140); idle(); // a refresh blocked the page in the quiet after the last scroll
  p.scrolled(); scroll(16); frames(...Array(15).fill(16)); scroll(140, 16); idle(); // or in a pause, though the scroll went on after it
  p.scrolled(); scroll(16, 16); frames(120); frames(16); scroll(150, 16); idle(); // or in a short one
  p.scrolled(); scroll(16); frames(16, 16, 16, 16); scroll(160, 16); idle(); // or one the scroll resumed out of
  p.scrolled(); scroll(16, 16); frames(150); scroll(2000, 16); idle(); // or one a new gesture followed, seconds on
  at(now() + 1000); p.scrolled(); at(now() + 100); p.scrolled(); at(now() - 68); frames(0); // the last event ran late in its frame
  frames(116); idle(); // and none came since
  assert.deepEqual(sent, []);
});

test("the page is described at the first stall that counts", () => {
  const { p, sent, frames, scroll, idle, now } = probe();
  p.scrolled(); scroll(16, 16); frames(120, 16); scroll(16, 16); // a stall in a pause: not counted
  const counted = now() + 150; scroll(150, 16); idle();
  assert.deepEqual(sent.map((r) => [r.slow, r.scene]), [[1, { at: counted }]]);
});

test("a stall that ends between scroll events is confirmed by the next", () => {
  const { p, sent, frames, scroll, idle, at, now } = probe();
  p.scrolled(); scroll(16); frames(16); scroll(16); frames(160); scroll(16); frames(16); scroll(16); idle(); // events every other frame
  assert.deepEqual(sent.map((r) => r.worst[0].ms), [160]);
  at(now() + EVERY_MS);
  p.scrolled(); scroll(16); frames(400); scroll(16); idle(); // however long, past the quiet that ends an episode
  assert.deepEqual(sent.map((r) => r.worst[0].ms), [160, 400]);
});

test("timing starts with the scroll, though the frame's time came first", () => {
  const { p, sent, frames, idle, at } = probe();
  at(1025); p.scrolled(); frames(-25); // the first frame's time, read before its scroll event ran
  at(1105); p.scrolled(); frames(0); idle(); // 80 ms after the scroll began: no hitch
  assert.deepEqual(sent, []);
});

test("a long scroll keeps what the app did at its start, and a long task told of late", () => {
  const { p, sent, scroll, idle, now } = probe();
  p.scrolled();
  const start = now();
  scroll(150); p.mark("render", start, "", start + 140);
  scroll(...Array(450).fill(16)); // seven seconds more
  p.mark("state", now() - 5); // work since, which drops marks over five seconds old between episodes
  idle(() => p.mark("longtask", start + 5, "", start + 145)); // delivered after the last frame
  assert.deepEqual(sent[0].worst[0].did, ["render 140ms", "longtask 140ms"]);
});

test("a slow frame names the work that filled it most", () => {
  const { p, sent, scroll, idle, now } = probe();
  p.scrolled(); scroll(16);
  const start = now();
  scroll(160);
  for (let i = 0; i < 7; i++) p.mark("parse", start + i, "", start + i + 1);
  for (let i = 0; i < 25; i++) p.mark("tick", start + 150, "", start + 150.4); // too short to count alone
  p.mark("render", start + 10, "", start + 145);
  idle();
  assert.deepEqual(sent[0].worst[0].did.slice(0, 2), ["render 135ms", "parse 1ms"]);
  assert.equal(sent[0].worst[0].did.length, 6);
  assert.deepEqual(sent[0].totals.tick, [25, 10, 0]);
});

test("a report still waiting goes before the next", () => {
  const { p, sent, scroll, frames, at, now } = probe();
  const stutter = () => { p.scrolled(); scroll(200, 16); for (let i = 0; i < 25; i++) frames(16); }; // no flush of `later`
  stutter(); at(now() + EVERY_MS); stutter();
  assert.equal(sent.length, 1);
  p.cancel();
  assert.equal(sent.length, 2);
});

test("reports are spaced out and capped per page load", () => {
  const { p, sent, scroll, idle, at, now, watched } = probe();
  const stutter = () => { p.scrolled(); scroll(200); idle(); };
  stutter(); stutter();
  assert.equal(sent.length, 1); // the second came too soon
  for (let i = 0; i < MOST + 2; i++) { at(now() + EVERY_MS); stutter(); }
  assert.equal(sent.length, MOST);
  assert.equal(watched()[0], MOST + 1); // past the last report, a scroll watches nothing
});
