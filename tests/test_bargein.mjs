// The phone's barge-in detector (web/m/bargein.js) on synthetic mic and playback levels.
import assert from "node:assert/strict";
import test from "node:test";
import { bargeIn, FRAME_S, pitched } from "../web/m/bargein.js";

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

test("Live's echo is not learned as the room's noise", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.001, 0);
  for (let i = 0; i < 60; i++) heard(0.035, 0.14);  // over a second of Live echoing back
  for (let i = 0; i < 20; i++) { const act = heard(0.065, 0.02); if (act) acts.push(act); }
  assert.deepEqual(acts, ["duck", "stop"]);  // speech over a quieter stretch is still heard
});

test("a steady room under Live's voice is not taken for its echo", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.01, 0);  // a room at 0.01
  for (let i = 0; i < 100; i++) heard(0.012, 0.1);  // two seconds of Live, mild echo
  for (let i = 0; i < 100; i++) { const act = heard(0.01, 0.02); if (act) acts.push(act); }
  assert.deepEqual(acts, []);  // the same room under quieter playback starts nothing
});

test("a room that goes quiet under Live's voice is followed down", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.04, 0);  // a fan at 0.04
  for (let i = 0; i < 40; i++) heard(0.004, 0.02);  // the fan stops, and stays off, under Live
  for (let i = 0; i < 20; i++) { const act = heard(0.055, 0.02); if (act) acts.push(act); }
  assert.deepEqual(acts, ["duck", "stop"]);
});

test("a brief dip in the room under Live's voice does not lower its floor", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.01, 0);  // a room at 0.01
  for (let i = 0; i < 10; i++) heard(0.001, 0.02);  // a 200 ms dip under a quiet reply
  for (let i = 0; i < 50; i++) { const act = heard(0.01, 0.02); if (act) acts.push(act); }
  assert.deepEqual(acts, []);  // the room's return starts nothing
});

test("separate short dips in the room under Live's voice do not add up", () => {
  const heard = bargeIn(), acts = [];
  for (let i = 0; i < 25; i++) heard(0.01, 0);
  for (let r = 0; r < 5; r++) {  // dips of 200 ms, each ended by a loud short sound
    for (let i = 0; i < 10; i++) heard(0.001, 0.02);
    heard(0.12, 0.02);
  }
  for (let i = 0; i < 50; i++) { const act = heard(0.01, 0.02); if (act) acts.push(act); }
  assert.ok(!acts.includes("duck") && !acts.includes("stop"), acts.join());  // a release at most
});

test("audio skipped as too late splits what must be heard throughout", () => {
  const frames = (heard, level, played, n) => {
    const acts = [];
    for (let i = 0; i < n; i++) { const act = heard(level, played); if (act) acts.push(act); }
    return acts;
  };
  // A burst, quiet, skipped audio, quiet and a burst: no two-part stop.
  let heard = bargeIn();
  frames(heard, 0.001, 0, 100);
  assert.deepEqual([...frames(heard, 0.1, 0.01, 8), ...frames(heard, 0.001, 0.01, 3)], ["duck"]);
  heard.skipped();
  assert.deepEqual([...frames(heard, 0.001, 0.01, 1), ...frames(heard, 0.1, 0.01, 5)], []);
  // Stopped: quiet before and after a skip is not the continuous quiet that ends it.
  heard = bargeIn();
  frames(heard, 0.001, 0, 100);
  assert.ok(frames(heard, 0.1, 0.01, 15).includes("stop"));
  assert.deepEqual(frames(heard, 0.001, 0.01, 12), []);  // 240 ms
  heard.skipped();
  assert.deepEqual(frames(heard, 0.001, 0.01, 4), []);  // 80 ms more: not yet
  assert.deepEqual(frames(heard, 0.001, 0.01, 12), ["ended"]);
  // Two dips below the room under Live's voice, parted by skipped audio, are not one long
  // enough to lower the room: its noise coming back is still the room.
  heard = bargeIn();
  frames(heard, 0.01, 0, 100);
  frames(heard, 0.002, 0.005, 19); heard.skipped(); frames(heard, 0.002, 0.005, 19);
  assert.deepEqual(frames(heard, 0.01, 0.005, 20), []);
});

test("breath after a cough in a near-silent room is not more talking", () => {
  // As on a call: a room near digital silence, a cough long enough to stop Live, then
  // breathing at a few times that silence. The user is done once the cough is.
  const frames = [...Array.from({length: 100}, () => [0.00016, 0]),
                  ...Array.from({length: 15}, () => [0.3, 0.05]),
                  ...Array.from({length: 20}, () => [0.0007, 0])];
  assert.deepEqual(run(frames), [["duck", 2000], ["stop", 2240], ["ended", 2580]]);
});

test("a cough is noise, not speech: it never stops Live, and a voice does", () => {
  // A cough is a burst of noise with no pitch; a vowel repeats at its pitch (here 150 Hz).
  const r = noise(7), rate = 16000, n = rate * FRAME_S;
  const cough = (k) => Float32Array.from({length: 2 * n}, () => 0.3 * (r() - 0.5) * Math.exp(-k / 40));
  const vowel = (k) => Float32Array.from({length: 2 * n}, (_, i) => 0.3 * Math.sin(2 * Math.PI * 150 * (k * n + i) / rate));
  const level = (x) => Math.sqrt(x.reduce((s, v) => s + v * v, 0) / x.length);
  for (const [sound, stops] of [[cough, false], [vowel, true]]) {
    const heard = bargeIn(), acts = [];
    for (let i = 0; i < 50; i++) heard(0.001, 0.05);  // a quiet room under Live's voice
    for (let k = 0; k < 40; k++) {  // most of a second of it
      const x = sound(k), act = heard(level(x), 0.05, FRAME_S, true, pitched(x, rate));
      if (act) acts.push(act);
    }
    assert.equal(acts.includes("stop"), stops, sound === cough ? "a cough" : "a voice");
  }
});
