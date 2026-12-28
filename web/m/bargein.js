// Barge-in from the phone's own echo-cancelled mic, for a voice that sends no interruption
// event (GPT-Live): talking on for a quarter second stops it; anything shorter (a cough, a
// word to someone else) changes nothing, and is only marked in the recording.
// A caption of their words arrives only once they are transcribed, after the words.
//
// Speech is a 20 ms frame well above the room's noise floor, which it learns between words
// (no fixed loudness, so a quiet speaker counts), and well above what Live's own voice leaks
// back through the speaker, which it learns while Live talks and the user does not.
export const FRAME_S = 0.02;
const OVER_FLOOR = 4; // 12 dB over the room
const OVER_ECHO = 4; // 12 dB over Live's own voice coming back
const MIN_LEVEL = 0.001; // -60 dBFS: quieter is breath or a dead mic, never speech (a
// near-silent room's floor sits far below it, and 12 dB over that alone is not talking)
const STOP_S = 0.25; // talking on this long stops Live
const GAP_S = 0.1; // a pause this short is still the same burst
const QUIET_S = 0.3; // this long without speech, the user has stopped
const LONGEST_S = 10; // held stopped this long by a level that hardly swings: the room

const PITCHED = 0.5; // a frame this periodic at a voice's pitch is speech; a cough, breath or rustle is not

// How periodic `x` is at a voice's pitch (80-400 Hz): its strongest normalized
// autocorrelation there, on the samples thinned to about 16 kHz. Vowels score 0.5-0.95; a
// cough, a breath or a rustle is noise, and scores far lower.
export function pitched(x, rate) {
  const step = Math.max(1, Math.round(rate / 16000)), r = rate / step;
  const s = x.filter((_, i) => i % step === 0);
  let best = 0;
  for (let lag = Math.floor(r / 400); lag <= Math.ceil(r / 80) && lag < s.length - 1; lag++) {
    let ab = 0, aa = 0, bb = 0;
    for (let i = 0; i + lag < s.length; i++) { ab += s[i] * s[i + lag]; aa += s[i] * s[i]; bb += s[i + lag] * s[i + lag]; }
    if (aa && bb) best = Math.max(best, ab / Math.sqrt(aa * bb));
  }
  return best >= PITCHED;
}

export function bargeIn() {
  let floor = null, echo = 0.25, speech = 0, gap = 0, idle = 0, state = "idle";
  let mean = 0, wobble = 0;  // the mic level's recent average, and how far it strays from it
  let stopped = 0;  // seconds Live has been held stopped for the user
  let low = 0;  // seconds the mic has been below the room's floor
  let heard = 0;  // seconds of quiet heard in a row, with no skipped audio between
  // `level` is the RMS of one frame of mic, `seconds` long; `played`, of the voice Live
  // played just then; `armed`, whether Live is talking, so there is anything to talk over
  // (unarmed, it learns the room and follows an interruption to its end, and starts none).
  // Returns "duck" (a burst begins), "release" (it was nothing), "stop", "ended" (the user
  // has finished), or nothing.
  // frame.quiet(): back to idle (a mute), keeping what it learned of the room and the echo.
  // `voice`: whether the frame is pitched like speech; only such frames count toward a stop.
  const frame = (level, played, seconds = FRAME_S, armed = true, voice = true) => {
    floor ??= Math.max(level, MIN_LEVEL / OVER_FLOOR);
    // Stopped this long by a level that varies only so much (speech swings from syllable to
    // pause to syllable): it is the room.
    stopped = state === "stopped" && gap < 0.1 ? stopped + seconds : 0;  // a clear pause resets it
    if (stopped > LONGEST_S && wobble < 0.35 * mean) floor = Math.max(floor, mean);
    wobble += 0.1 * (Math.abs(level - mean) - wobble); mean += 0.1 * (level - mean);
    const loud = level > Math.max(MIN_LEVEL, floor * OVER_FLOOR, echo * played * OVER_ECHO);
    // The room is learned only while Live is quiet: under its voice the mic hears its echo too.
    const quietLive = played <= MIN_LEVEL;
    low = level < floor ? low + seconds : 0;  // uninterrupted quiet below the room
    // Live falling quiet for long while ducked: whatever was starting was not over its voice.
    idle = armed ? 0 : idle + seconds;
    if (state === "ducked" && idle >= QUIET_S) { state = "idle"; speech = 0; return "release"; }
    if (loud) {
      // A noise that lasts (a fan) becomes the room, over some seconds. Mid-interruption only a
      // steady one does: speech rises and falls from syllable to syllable, a fan does not.
      if (quietLive && (state === "idle" || wobble < 0.15 * mean)) floor += 0.001 * (level - floor);
      gap = heard = 0;
      if (!armed && state === "idle") return undefined;
      if (voice) speech += seconds;  // a cough holds the burst open but never adds to it
      if (state === "idle") { state = "ducked"; return "duck"; }
      if (state === "ducked" && speech >= STOP_S && armed) { state = "stopped"; return "stop"; }
      return undefined;
    }
    // The room is learned between bursts: during one, the quieter syllables are still speech.
    // Down when the room goes quiet (under Live's voice, only once it stays so: a dip is not
    // a change), up only while Live is quiet.
    if ((level < floor && (quietLive || low > 0.5)) || (quietLive && state === "idle")) {
      floor += (level < floor ? 0.3 : 0.02) * (level - floor);
    }
    // The echo is what the mic hears over the room while Live plays, not the room itself.
    if (state === "idle" && played > MIN_LEVEL) {
      echo += 0.05 * (Math.min(Math.max(level - floor, 0) / played, 1) - echo);
    }
    gap += seconds; heard += seconds;
    if (state === "ducked" && gap > GAP_S) { state = "idle"; speech = 0; return "release"; }
    if (state === "stopped" && heard >= QUIET_S) { state = "idle"; speech = 0; return "ended"; }
    if (state === "idle") speech = 0;
    return undefined;
  };
  // keepStopped: a stall, after which quiet from the mic still ends what was stopped.
  frame.quiet = (keepStopped = false) => {
    state = keepStopped && state === "stopped" ? "stopped" : "idle";
    speech = gap = heard = idle = stopped = low = 0;
  };
  frame.talking = () => state !== "idle" && gap === 0;  // the user audible this very frame
  // frame.skipped(): audio the caller could not judge (handed over too late). Nothing that
  // needs the mic heard throughout spans it: a burst toward a stop, quiet toward the end of an
  // interruption, a dip toward a lower room all start over. Nothing is released or ended by it.
  frame.skipped = () => { speech = heard = low = 0; };
  return frame;
}
