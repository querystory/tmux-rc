// Barge-in from the phone's own echo-cancelled mic, for a voice that sends no interruption
// event (GPT-Live): the user starting to talk ducks Live at once, and talking on stops it.
// A caption of their words arrives only once they are transcribed, after the words.
//
// Speech is a 20 ms frame well above the room's noise floor, which it learns between words
// (no fixed loudness, so a quiet speaker counts), and well above what Live's own voice leaks
// back through the speaker, which it learns while Live talks and the user does not.
export const FRAME_S = 0.02;
const OVER_FLOOR = 4; // 12 dB over the room
const OVER_ECHO = 4; // 12 dB over Live's own voice coming back
const MIN_LEVEL = 0.0002; // -74 dBFS: below it is a dead mic, not a quiet room
const STOP_S = 0.25; // talking on this long stops Live; a cough or a word less only ducks it
const GAP_S = 0.1; // a pause this short is still the same burst
const QUIET_S = 0.3; // this long without speech, the user has stopped
const LONGEST_S = 10; // held stopped this long by a level that hardly swings: the room

export function bargeIn() {
  let floor = null, echo = 0.25, speech = 0, gap = 0, idle = 0, state = "idle";
  let mean = 0, wobble = 0;  // the mic level's recent average, and how far it strays from it
  let stopped = 0;  // seconds Live has been held stopped for the user
  // `level` is the RMS of one frame of mic, `seconds` long; `played`, of the voice Live
  // played just then; `armed`, whether Live is talking, so there is anything to talk over
  // (unarmed, it learns the room and follows an interruption to its end, and starts none).
  // Returns "duck", "release" (it was nothing), "stop", "ended" (the user has finished), or
  // nothing.
  // frame.quiet(): back to idle (a mute), keeping what it learned of the room and the echo.
  const frame = (level, played, seconds = FRAME_S, armed = true) => {
    floor ??= Math.max(level, MIN_LEVEL / OVER_FLOOR);
    // Stopped this long by a level that varies only so much (speech swings from syllable to
    // pause to syllable): it is the room.
    stopped = state === "stopped" && gap < 0.1 ? stopped + seconds : 0;  // a clear pause resets it
    if (stopped > LONGEST_S && wobble < 0.35 * mean) floor = Math.max(floor, mean);
    wobble += 0.1 * (Math.abs(level - mean) - wobble); mean += 0.1 * (level - mean);
    const loud = level > Math.max(MIN_LEVEL, floor * OVER_FLOOR, echo * played * OVER_ECHO);
    // Live falling quiet for long while ducked: whatever was starting was not over its voice.
    idle = armed ? 0 : idle + seconds;
    if (state === "ducked" && idle >= QUIET_S) { state = "idle"; speech = 0; return "release"; }
    if (loud) {
      // A noise that lasts (a fan) becomes the room, over some seconds. Mid-interruption only a
      // steady one does: speech rises and falls from syllable to syllable, a fan does not.
      if (state === "idle" || wobble < 0.15 * mean) floor += 0.001 * (level - floor);
      gap = 0;
      if (!armed && state === "idle") return undefined;
      speech += seconds;
      if (state === "idle") { state = "ducked"; return "duck"; }
      if (state === "ducked" && speech >= STOP_S && armed) { state = "stopped"; return "stop"; }
      return undefined;
    }
    // A quiet frame: the room is learned between bursts (during one, the quieter syllables
    // are still speech), and it rises only with Live silent too, its leak not being the room.
    // (The slow rise on loud frames, above, is separate.)
    if (level < floor) floor += 0.3 * (level - floor);
    else if (state === "idle" && played <= MIN_LEVEL) floor += 0.02 * (level - floor);
    // Learned against voice that played (the caller counts none of its silence). Under it,
    // either way; in the tail just after a syllable, where a delayed leak lands, only up:
    // once the leak has died away there, a quiet tail frame is not a smaller echo.
    const share = Math.min(Math.max(level - floor, 0) / played, 1);  // what it hears over the room
    if (state === "idle" && played > MIN_LEVEL && (armed || share > echo)) echo += 0.05 * (share - echo);
    gap += seconds;
    if (state === "ducked" && gap > GAP_S) { state = "idle"; speech = 0; return "release"; }
    if (state === "stopped" && gap >= QUIET_S) { state = "idle"; speech = 0; return "ended"; }
    if (state === "idle") speech = 0;
    return undefined;
  };
  frame.quiet = () => { state = "idle"; speech = gap = idle = stopped = 0; };
  frame.talking = () => state !== "idle" && gap === 0;  // the user audible this very frame
  return frame;
}
