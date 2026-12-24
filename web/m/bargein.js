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
const LONGEST_S = 10; // loud this long without a pause is the room, however it varies
const DIP_S = 0.05; // quiet no longer than this is a dip in a noise, not a pause in speech
const DIP_EVERY_S = 0.5; // dips closer together than this are speech's own rhythm

export function bargeIn() {
  let floor = null, echo = 0.25, speech = 0, gap = 0, idle = 0, state = "idle";
  let mean = 0, wobble = 0;  // the mic level's recent average, and how far it strays from it
  let unbroken = 0;  // seconds loud with no pause (a dip aside): speech always has pauses
  let sinceDip = Infinity;  // seconds since the last dip began
  // `level` is the RMS of one frame of mic, `seconds` long; `played`, of the voice Live
  // played just then; `armed`, whether Live is talking, so there is anything to talk over
  // (unarmed, it learns the room and follows an interruption to its end, and starts none).
  // Returns "duck", "release" (it was nothing), "stop", "ended" (the user has finished), or
  // nothing.
  // frame.quiet(): back to idle (a mute), keeping what it learned of the room and the echo.
  const frame = (level, played, seconds = FRAME_S, armed = true) => {
    floor ??= Math.max(level, MIN_LEVEL / OVER_FLOOR);
    sinceDip += seconds;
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
      speech += seconds; unbroken += seconds;
      if (state === "stopped" && unbroken > LONGEST_S) floor = Math.max(floor, mean);
      if (state === "idle") { state = "ducked"; return "duck"; }
      if (state === "ducked" && speech >= STOP_S && armed) { state = "stopped"; return "stop"; }
      return undefined;
    }
    // The room is learned between bursts: during one, the quieter syllables are still speech.
    if (level < floor || state === "idle") floor += (level < floor ? 0.3 : 0.02) * (level - floor);
    if (state === "idle" && played > MIN_LEVEL) echo += 0.05 * (Math.min(level / played, 1) - echo);
    // A pause resets the noise timer, and so do dips as often as syllables: a noise's
    // momentary dips are rare.
    if (!gap && sinceDip < DIP_EVERY_S) unbroken = 0;
    if (!gap) sinceDip = 0;
    gap += seconds;
    if (gap > DIP_S) unbroken = 0;
    if (state === "ducked" && gap > GAP_S) { state = "idle"; speech = 0; return "release"; }
    if (state === "stopped" && gap >= QUIET_S) { state = "idle"; speech = 0; return "ended"; }
    if (state === "idle") speech = 0;
    return undefined;
  };
  frame.quiet = () => { state = "idle"; speech = gap = idle = unbroken = 0; };
  frame.talking = () => state !== "idle" && gap === 0;  // the user audible this very frame
  return frame;
}
