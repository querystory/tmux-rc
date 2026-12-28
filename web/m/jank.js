// Scroll stutter on the session list, caught as it happens and sent home to be read later: a phone
// has no devtools, and the stutter comes and goes. A scroll starts an episode; frames are timed
// while it lasts, and the app marks what it did meanwhile (a render, a state arriving, a long task).
// An episode that lost frames sends one line: its slowest frames, what overlapped each, and totals.
// Nothing runs between scrolls but the marks, each one push onto a short list.
export const SLOW_MS = 50; // a frame this late is a visible hitch, even at Low Power Mode's 30 fps
export const IDLE_MS = 300; // this long with no scroll ends the episode
export const REPORT_MS = 100; // an episode reports once its slow frames add up to this
export const EVERY_MS = 30000, MOST = 10; // at most one report this often, and so many a page load
const KEEP_MS = 5000; // marks older than this can't overlap an episode still running

// `send(line)` gets each report, `rows()` and `nodes()` count the list's rows and the page's elements
// at its end, and `observe(count)` watches the list's DOM for the episode, returning a stop.
export function jankProbe({ send, rows, nodes, observe, now = () => performance.now(), frame = (f) => requestAnimationFrame(f), later = (f) => setTimeout(f, 1000) }) {
  let episode = null, finger = false, sent = 0, sentAt = -Infinity;
  let marks = []; // [kind, start, end, note]

  const tick = (t) => {
    const e = episode;
    const gap = t - e.prev;
    if (gap > KEEP_MS) { episode = null; return e.stop?.(); } // no frames while the page was hidden
    e.prev = t; e.frames++;
    if (gap > SLOW_MS) e.slow.push([t - gap, gap, finger]);
    if (t - e.last > IDLE_MS) finish(t); else frame(tick);
  };
  const finish = (end) => {
    const e = episode;
    episode = null;
    e.stop?.();
    const lost = e.slow.reduce((sum, [, gap]) => sum + gap, 0);
    if (lost < REPORT_MS || sent >= MOST || end - sentAt < EVERY_MS) return;
    sent++; sentAt = end;
    const during = marks.filter(([, start, stop]) => stop >= e.start && start <= end);
    const totals = {};
    for (const [kind, start, stop] of during) { const t = totals[kind] ||= [0, 0, 0]; t[0]++; t[1] += stop - start; t[2] = Math.max(t[2], stop - start); }
    const ms = (v) => Math.round(v);
    const worst = [...e.slow].sort((a, b) => b[1] - a[1]).slice(0, 5).map(([at, gap, held]) => ({
      at: ms(at - e.start), ms: ms(gap), finger: held,
      did: during.filter(([, start, stop]) => stop >= at && start <= at + gap).map(([kind, start, stop, note]) => `${kind} ${ms(stop - start)}ms${note ? ` ${note}` : ""}`),
    }));
    const report = { ms: ms(end - e.start), frames: e.frames, slow: e.slow.length, lost: ms(lost), worst,
      totals: Object.fromEntries(Object.entries(totals).map(([kind, [n, sum, most]]) => [kind, [n, ms(sum), ms(most)]])),
      mutations: e.mutations, rows: rows(), nodes: nodes(), up: ms(end / 1000) };
    later(() => send(JSON.stringify(report)));
  };

  return {
    // Something the app did, from `start` to now (or `end`).
    mark(kind, start, note = "", end = now()) {
      marks.push([kind, start, end, note]);
      if (marks[0][2] < end - KEEP_MS) marks = marks.filter(([, , stop]) => stop >= end - KEEP_MS);
    },
    touch(down) { finger = down; },
    scrolled() {
      const t = now();
      if (episode) { episode.last = t; return; }
      episode = { start: t, last: t, prev: t, frames: 0, slow: [], mutations: 0 };
      const e = episode;
      e.stop = observe((n) => { e.mutations += n; });
      frame(tick);
    },
  };
}
