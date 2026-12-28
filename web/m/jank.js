// Scroll stutter on the session list, caught as it happens and sent home to be read later: a phone
// has no devtools, and the stutter comes and goes. A scroll starts an episode; frames are timed
// while it lasts, and the app marks what it did meanwhile (a render, a state arriving, a long task).
// An episode that lost frames sends one line: its slowest frames, what overlapped each, and totals.
// Nothing runs between scrolls but the marks, each one push onto a short list.
export const SLOW_MS = 50; // a frame this late means the page's thread was busy (Low Power Mode's 30 fps is not); the
// browser may have kept the scroll itself moving, so it is a lead to what stalls the list, not proof of a hitch
export const IDLE_MS = 300; // this long with no scroll ends the episode
export const REPORT_MS = 100; // an episode reports once its slow frames add up to this
export const EVERY_MS = 30000, MOST = 10; // at most one report this often, and so many a page load
const KEEP_MS = 5000, LATER_MS = 1000; // marks kept between episodes; a report waits for late ones (a long task's)

// `send(line)` gets each report. `during()` describes the page once its first stall counts, that frame or the next (what
// animates, say) and `after(mutations)` once it has ended (the list's size, say): both join the report. `observe(count)`
// watches the list's DOM for the episode, returning a stop.
export function jankProbe({ send, during, after, observe, now = () => performance.now(), frame = (f) => requestAnimationFrame(f), later = (f) => setTimeout(f, LATER_MS) }) {
  let episode = null, finger = false, sent = 0, sentAt = -Infinity;
  let marks = [], held = Infinity, flush = null; // [kind, start, end, note]; none ending after `held` is dropped; the report waiting
  const release = () => { if (!flush) held = episode ? episode.start : Infinity; };

  const tick = (e) => (t) => {
    if (episode !== e) return; // cancelled
    // A finger down at any time in the gap; the list scrolling as it began (a scroll event within
    // SLOW_MS) and still by its end or the frame after (a browser may send one only every other
    // frame; a frame's come before its callbacks), so no stall in a pause counts.
    const gap = t - e.prev, down = e.down, fresh = e.last > e.seen, began = e.seen >= e.prev - SLOW_MS;
    if (e.maybe && fresh && gap <= SLOW_MS) e.slow.push(e.maybe); // in the very next frame: no new gesture after a pause
    e.maybe = null;
    e.prev = Math.max(t, e.start); e.frames++; e.down = finger; e.seen = e.last; // a frame's time may be before its scroll event's
    if (fresh) e.moved = { t, frames: e.frames, mutations: e.mutations }; // the last frame that scrolled bounds the report: what follows is idle
    if (gap > SLOW_MS && began) { if (fresh) e.slow.push([t - gap, gap, down]); else e.maybe = [t - gap, gap, down]; }
    if (e.slow.length && !e.scene) { const look = now(); e.scene = during(); mark("scene", look); } // at the first stall that counts; its own cost marked
    if (t - e.last > IDLE_MS && !e.maybe) finish(); else frame(tick(e)); // a stall waits its frame for confirmation
  };
  // `now`: the page is going, so the report goes at once rather than waiting for late long tasks.
  const finish = (now = false) => {
    const e = episode, { t: stop, frames, mutations } = e.moved;
    episode = null; e.stop();
    const { slow } = e;
    const lost = slow.reduce((sum, [, gap]) => sum + gap, 0);
    if (lost < REPORT_MS || sent >= MOST || stop - sentAt < EVERY_MS) return release();
    sent++; sentAt = stop; flush?.(); // one still waiting goes first
    const size = { mutations, scene: e.scene, ...after(mutations) }; // taken now, not once the report has waited
    const report = flush = () => { // with the long tasks the browser tells of after the frame they delayed
      flush = null; release();
      const ms = (v) => Math.round(v), took = ([, start, until]) => ms(until - start), within = ([, start, until]) => Math.min(until, stop) - Math.max(start, e.start);
      const during = marks.filter(([, start, until]) => until > e.start && start < stop);
      const totals = {};
      for (const m of during) { const t = totals[m[0]] ||= [0, 0, 0]; t[0]++; t[1] += within(m); t[2] = Math.max(t[2], within(m)); } // the episode's, short pauses included
      const worst = [...slow].sort((a, b) => b[1] - a[1]).slice(0, 5).map(([at, gap, down]) => ({
        at: ms(at - e.start), ms: ms(gap), finger: down,
        did: during.map((m) => [m, Math.min(m[2], at + gap) - Math.max(m[1], at)]).filter(([, overlap]) => overlap > 0)
          .sort((a, b) => b[1] - a[1]).slice(0, 6).map(([m]) => `${m[0]} ${took(m)}ms${m[3] ? ` ${m[3]}` : ""}`), // what filled the frame most
      }));
      for (const t of Object.values(totals)) t.splice(1, 2, ms(t[1]), ms(t[2])); // rounded once summed: many short ones add up
      send(JSON.stringify({ ms: ms(stop - e.start), frames, slow: slow.length, lost: ms(lost), worst, totals,
        ...size, up: ms(stop / 1000) }));
    };
    held = Math.min(held, e.start); // its marks stay until it is sent
    if (now) report(); else later(() => { if (flush === report) report(); });
  };

  // Something the app did, from `start` to now (or `until`).
  const mark = (kind, start, note = "", until = now()) => {
    marks.push([kind, start, until, note]);
    const keep = Math.min(held, until - KEEP_MS);
    if (marks[0][2] < keep) marks = marks.filter((m) => m[2] >= keep);
  };
  return {
    mark,
    touch(down) { finger = down; if (down && episode) episode.down = true; },
    scrolled() {
      const t = now();
      if (episode) { episode.last = t; return; }
      if (sent >= MOST) return; // nothing more to send this load
      const e = episode = { start: t, last: t, seen: t, prev: t, moved: { t, frames: 0, mutations: 0 }, frames: 0, slow: [], mutations: 0, down: finger };
      held = Math.min(held, t);
      e.stop = observe((n) => { e.mutations += n; });
      frame(tick(e));
    },
    // The page went out of sight, or the list changed: what was measured so far stands and is sent
    // now, before the page may be gone, and the time away, with no frames, is no stutter.
    cancel() { if (episode) finish(true); flush?.(); },
  };
}
