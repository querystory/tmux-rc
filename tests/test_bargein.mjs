// The phone's barge-in detector (web/m/bargein.js) on synthetic mic and playback levels.
import assert from "node:assert/strict";
import test from "node:test";
import { bargeIn, FRAME_S } from "../web/m/bargein.js";

// A repeatable wobble, so a "noisy" frame is never the same twice.
function noise(seed) {
  let x = seed;
  return () => ((x = (x * 1103515245 + 12345) % 2147483648) / 2147483648);
}
// Live's voice: syllables of 0.3 and pauses of 0.02, 100 ms each.
const voice = (i) => (Math.floor(i * FRAME_S * 10) % 2 ? 0.02 : 0.3);
const run = (frames) => {
  const heard = bargeIn(), acts = [];
  frames.forEach(([level, played], i) => {
    const act = heard(level, played);
    if (act) acts.push([act, Math.round(i * FRAME_S * 1000)]);
  });
  return acts;
};

test("Live's own voice leaking back into the mic never counts as the user", () => {
  const r = noise(1);
  for (const leak of [0.05, 0.3]) {  // a good echo canceller, and a poor one
    const frames = Array.from({length: 500}, (_, i) => [leak * voice(i) * (0.8 + 0.4 * r()) + 0.001, voice(i)]);
    assert.deepEqual(run(frames), []);
  }
});

test("a quiet speaker in a quiet room is heard at once and stops Live a quarter second in", () => {
  const frames = [...Array.from({length: 100}, () => [0.0008, 0]),
                  ...Array.from({length: 20}, () => [0.006, 0])];
  assert.deepEqual(run(frames), [["duck", 2000], ["stop", 2240]]);
});

test("a noisy room is the room: only someone talking over it counts", () => {
  const r = noise(2);
  const room = () => 0.03 * (0.5 + r());
  const frames = [...Array.from({length: 500}, () => [room(), 0]),
                  ...Array.from({length: 20}, () => [0.25 + room(), 0])];
  assert.deepEqual(run(frames), [["duck", 10000], ["stop", 10240]]);
});

test("the user talking over Live, through the leak, is heard", () => {
  const frames = [...Array.from({length: 250}, (_, i) => [0.1 * voice(i) + 0.001, voice(i)]),
                  ...Array.from({length: 20}, (_, i) => [0.3 + 0.1 * voice(i), voice(i)])];
  assert.deepEqual(run(frames).map(([act]) => act), ["duck", "stop"]);
});

test("a cough ducks Live and gives it back; the end of speech is told once", () => {
  const quiet = (n) => Array.from({length: n}, () => [0.001, 0]);
  const loud = (n) => Array.from({length: n}, () => [0.05, 0]);
  assert.deepEqual(run([...quiet(10), ...loud(3), ...quiet(10)]).map(([a]) => a), ["duck", "release"]);
  assert.deepEqual(run([...quiet(10), ...loud(20), ...quiet(20)]).map(([a]) => a), ["duck", "stop", "ended"]);
});

test("talking on through a gap in Live's voice stops it once its voice is back", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 10; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) {  // Live talks, falls quiet 100 ms (a streaming gap), talks on
    const act = heard(0.05, 0, FRAME_S, i < 10 || i >= 15);
    if (act) acts.push([act, i]);
  }
  assert.deepEqual(acts, [["duck", 0], ["stop", 15]]);
});

test("a very quiet speaker in a very quiet room still counts: no fixed loudness bar", () => {
  const frames = [...Array.from({length: 100}, () => [0.0001, 0]),
                  ...Array.from({length: 20}, () => [0.0015, 0])];
  assert.deepEqual(run(frames).map(([act]) => act), ["duck", "stop"]);
});

test("seconds of talking, loud and soft syllables, never read as the user having finished", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);  // a quiet room
  for (let i = 0; i < 250; i++) {  // five seconds, syllables of 0.05 and 0.02 every 100 ms
    const act = heard(Math.floor(i / 5) % 2 ? 0.02 : 0.05, 0, FRAME_S, i < 15);
    if (act) acts.push(act);
  }
  assert.deepEqual(acts, ["duck", "stop"]);  // and no "ended" while they talk
});

test("a steady noise that starts during an interruption becomes the room within seconds", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push([act, i]); }
  for (let i = 0; i < 500; i++) {  // a fan comes on and stays: ten seconds of it
    const act = heard(0.02, 0, FRAME_S, false); if (act) acts.push([act, 20 + i]);
  }
  assert.deepEqual(acts.map(([act]) => act), ["duck", "stop", "ended"]);
  assert.ok(acts[2][1] * FRAME_S < 8, `ended at ${acts[2][1] * FRAME_S} s`);
});

test("talking on more softly after loud syllables keeps the interruption", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push(act); }
  for (let i = 0; i < 50; i++) {  // a second of louder syllables
    const act = heard(Math.floor(i / 5) % 2 ? 0.03 : 0.08, 0, FRAME_S, false); if (act) acts.push(act);
  }
  for (let i = 0; i < 100; i++) {  // then two seconds of a softer phrase, still syllables
    const act = heard(Math.floor(i / 5) % 2 ? 0.01 : 0.02, 0, FRAME_S, false); if (act) acts.push(act);
  }
  assert.deepEqual(acts, ["duck", "stop"]);
});

test("a fluctuating noise that outlasts any speech becomes the room", () => {
  const r = noise(3), heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push([act, i]); }
  for (let i = 0; i < 1000; i++) {  // twenty seconds of a noise varying by a quarter
    const act = heard(0.02 * (0.75 + 0.5 * r()), 0, FRAME_S, false);
    if (act) acts.push([act, 20 + i]);
  }
  assert.deepEqual(acts.map(([act]) => act), ["duck", "stop", "ended"]);
  assert.ok(acts[2][1] * FRAME_S < 12, `ended at ${acts[2][1] * FRAME_S} s`);
});

test("a long request with short pauses between its words is speech, not the room", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push(act); }
  for (let i = 0; i < 1000; i++) {  // twenty seconds: words of 0.06/0.025, 180 ms pauses
    const t = i % 30, level = t < 21 ? (Math.floor(t / 5) % 2 ? 0.025 : 0.06) : 0.001;
    const act = heard(level, 0, FRAME_S, false); if (act) acts.push(act);
  }
  assert.deepEqual(acts, ["duck", "stop"]);
});

test("a noise with a momentary dip every second still becomes the room", () => {
  const r = noise(4), heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push([act, i]); }
  for (let i = 0; i < 1000; i++) {
    const level = i % 50 === 49 ? 0.001 : 0.02 * (0.75 + 0.5 * r());  // a 20 ms dip each second
    const act = heard(level, 0, FRAME_S, false); if (act) acts.push([act, 20 + i]);
  }
  assert.deepEqual(acts.map(([act]) => act), ["duck", "stop", "ended"]);
  assert.ok(acts[2][1] * FRAME_S < 12, `ended at ${acts[2][1] * FRAME_S} s`);
});

test("a mute forgets how long the room was loud", () => {
  const heard = bargeIn(), acts = [];
  const talk = (i) => (i % 2 ? 0.04 : 0.06);  // speech-like: never steady
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) heard(talk(i), 0.01);  // an interruption...
  for (let i = 0; i < 475; i++) heard(talk(i), 0, FRAME_S, false);  // ...9.5 s of talking
  heard.quiet();  // a mute
  for (let i = 0; i < 20; i++) { const act = heard(talk(i), 0.01); if (act) acts.push(act); }
  for (let i = 0; i < 100; i++) {
    const act = heard(talk(i), 0, FRAME_S, false); if (act) acts.push(act);
  }
  assert.deepEqual(acts, ["duck", "stop"]);  // no early "ended" from loud time before the mute
});

test("a long request whose syllables are split by quick gaps is speech, not the room", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push(act); }
  for (let i = 0; i < 1000; i++) {  // 20 s: a 40 ms gap every 280 ms, loud and soft syllables
    const t = i % 14, level = t >= 12 ? 0.001 : (Math.floor(i / 14) % 2 ? 0.025 : 0.06);
    const act = heard(level, 0, FRAME_S, false); if (act) acts.push(act);
  }
  assert.deepEqual(acts, ["duck", "stop"]);
});

test("a noise whose dips come in a close pair now and then still becomes the room", () => {
  const r = noise(5), heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push([act, i]); }
  for (let i = 0; i < 1000; i++) {  // two 20 ms dips 280 ms apart, every four seconds
    const t = i % 200, level = t === 0 || t === 14 ? 0.001 : 0.02 * (0.75 + 0.5 * r());
    const act = heard(level, 0, FRAME_S, false); if (act) acts.push([act, 20 + i]);
  }
  assert.deepEqual(acts.map(([act]) => act), ["duck", "stop", "ended"]);
  assert.ok(acts[2][1] * FRAME_S < 12, `ended at ${acts[2][1] * FRAME_S} s`);
});

test("an even phrase late in a long request with pauses is still speech", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 20; i++) { const act = heard(0.05, 0.01); if (act) acts.push(act); }
  for (let i = 0; i < 1000; i++) {  // 20 s of words 0.05/0.03 with 200 ms pauses, then even
    const t = i % 25, even = i > 600;
    const level = t >= 20 ? 0.001 : even ? 0.03 : (Math.floor(t / 5) % 2 ? 0.03 : 0.05);
    const act = heard(level, 0, FRAME_S, false); if (act) acts.push(act);
  }
  assert.deepEqual(acts, ["duck", "stop"]);
});

test("Live's leak is not learned as the room: a quiet speaker after a loud stretch is heard", () => {
  const frames = [...Array.from({length: 50}, () => [0.001, 0]),
                  ...Array.from({length: 150}, () => [0.011, 0.2]),   // three seconds of leak
                  ...Array.from({length: 20}, () => [0.007, 0.02])];  // speech over softer voice
  assert.deepEqual(run(frames), [["duck", 4000], ["stop", 4240]]);
});

test("a pause in Live's voice does not teach the room as echo", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 100; i++) heard(0.011, 0.2);
  for (let i = 0; i < 50; i++) heard(0.001, 0, FRAME_S, false);  // a second's pause: its silence plays nothing
  for (let i = 0; i < 20; i++) { const act = heard(0.03, 0.1); if (act) acts.push([act, i]); }
  assert.deepEqual(acts, [["duck", 0], ["stop", 12]]);
});

test("Live's leak landing after its syllables, short delay or long, never reads as the user", () => {
  // 80 ms syllables, 160 ms silences (and 100/100); the leak reaches the mic 20 or 80 ms late,
  // and the caller's playback history keeps each syllable 140 ms past its end.
  for (const [on_ms, off_ms, delay_ms] of [[100, 100, 80], [80, 160, 20], [80, 160, 80]]) {
    const period = (on_ms + off_ms) / 20, on = (i) => i >= 0 && i % period < on_ms / 20;
    const heard = bargeIn(), acts = [];
    for (let i = 0; i < 500; i++) {
      const played = Array.from({length: 8}, (_, k) => (on(i - k) ? 0.3 : 0));
      const act = heard(0.3 * (on(i - delay_ms / 20) ? 0.3 : 0) + 0.001, Math.max(...played),
                        FRAME_S, on(i));
      if (act) acts.push(act);
    }
    assert.deepEqual(acts, [], `${on_ms}/${off_ms} ms, leak ${delay_ms} ms late`);
  }
});

test("steady room noise around faint syllables is not taken for their echo", () => {
  // A room at 0.003 and syllables played at 0.004 with pauses, then a loud syllable the user
  // talks over: the room heard in the pauses taught no echo that would mask them.
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 100; i++) heard(0.003, 0);
  for (let i = 0; i < 100; i++) heard(0.003, i % 12 < 4 ? 0.004 : i % 12 < 11 ? 0.004 : 0,
                                      FRAME_S, i % 12 < 4);
  for (let i = 0; i < 20; i++) { const act = heard(0.2, 0.1); if (act) acts.push(act); }
  assert.deepEqual(acts, ["duck", "stop"]);
});
