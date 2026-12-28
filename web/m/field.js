// Activity by pane (#view=panes, docs/design/activity-by-pane.md): one row per pane over
// today, coloured by state, with a cursor that plays the day back. The runs are the history
// database's (GET /api/history/panes); a row's title is the live pane's, as none is recorded.
import { STATES, pageHead } from './atlas.js';
import { unchanged } from './atlas-charts.js';
import { paneName } from './pane-model.js';

const MIN = 60000, IDLE = 2, ORDER = [0, 1, 5, 4, 6, 2, 3]; // the counts' order: what needs you first
const clock = (ms, second) => new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', ...second && { second: '2-digit' }, hourCycle: 'h23' });
const el = (tag, cls = '', text = '') => Object.assign(document.createElement(tag), { className: cls, textContent: text });
const svg = (tag, attrs) => { const node = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const k in attrs) node.setAttribute(k, attrs[k]); return node; };
const state = (i, text) => { const node = el('span', `atlas-state s${i}`, text); node.style.setProperty('--state-color', `var(--chart-s${i})`); return node; };
const midnight = () => new Date().setHours(0, 0, 0, 0);
const within = (spans, s) => spans.find(([a, b]) => a <= s && s < b); // spans in seconds after midnight
// Today's runs, refetched at most once a minute (and at once for a new day) while the view is
// drawn and the tab shown. Under a playback or a drag nothing is redrawn until it ends. The
// cursor (seconds after midnight) outlives a refetch; -1 opens at the minute the most panes ran.
let data = null, at = 0, asked = 0, loading = false, busy = false, cursor = -1, inspected = null, selected = null; // inspected: the stretch a tip reads; selected: the row last read, the rows' tab stop

export function renderPanesView(root, live, { request, icon, logos, back, scope, changed }) {
  if (data && data.since !== midnight()) { data = null; at = 0; cursor = -1; busy = false; inspected = null; } // a new day ends yesterday's
  if (!root.querySelector('.af-field')) busy = false; // a fresh visit: no drag or playback outlives its view
  if (!loading && !busy && !document.hidden && (Date.now() - at > MIN || asked !== midnight())) {
    loading = true; at = Date.now(); asked = midnight();
    request(`/api/history/panes?since=${midnight()}`).then(d => { if (d.since === midnight()) data = d; }, () => { at -= MIN / 2; })
      .finally(() => { loading = false; changed(); });
  }
  // A live pane by its uid after the tmux server's (history.pane_key), which the fetch names:
  // after a reboot an ended pane can share a live one's id and pid on another server.
  const key = p => !String(p.pane_id).includes(':') && `${p.pane_id}:${p.birth ?? 'unknown'}`; // a peer's ids carry its name
  const names = new Map(live.map(p => [key(p), paneName(p)]));
  const phone = matchMedia('(max-width: 699px)').matches;
  if (busy || unchanged(root, [phone, data, !data && loading, String(scope.tools), scope.session, ...[...names].flat()])) return;
  // The head stays put across rebuilds, so Back or the filter in it keeps the keyboard.
  const head = root.querySelector(':scope > .landing-head') || pageHead('Activity by pane', icon, back);
  const body = (...nodes) => { if (head.parentNode !== root) root.prepend(head); [...root.children].forEach(n => n !== head && n.remove()); root.append(...nodes); };
  if (!data) return body(el('p', 'muted', loading ? 'Loading today…' : 'History unavailable. Retrying automatically.'));
  const d = data; // this view's day: a later fetch or midnight reaches its handlers only by a rebuild
  // Drawn and read to the second; the slider steps by the minute, read at its middle, and playback
  // by five, so the day plays in about 13 s.
  const E = Math.max(1, (d.now - d.since) / 1000), N = Math.ceil(E / 60), sample = k => Math.min(k * 60 + 30, E - 0.5);
  // A run under two pixels wide also gets a 2px tick at its middle, drawn over the bars once laid
  // out; a tap on a tick reads its run, the last drawn first, as the eye sees it.
  // drawn: the seconds a pixel is, as the ticks were last drawn (on every resize); a tap reaches a
  // tick by that same geometry.
  let drawn = 0;
  const tick = (r, s) => r.runs.findLast(([a, b]) => b - a < 2 * drawn && Math.abs((a + b) / 2 - s) <= drawn);
  const ticks = () => {
    if (matchMedia('(max-width: 699px)').matches !== phone) changed(); // resized past it: the axis and labels are drawn for one side
    drawn = rows.length && E / rows[0].bar.getBoundingClientRect().width; // every bar is as wide
    for (const r of rows) {
      r.bar.querySelectorAll('line').forEach(n => n.remove());
      for (const [a, b, v] of r.runs) if (b - a < 2 * drawn) r.bar.append(svg('line', { x1: (a + b) / 2, x2: (a + b) / 2, y1: 0, y2: 1, stroke: `var(--chart-s${v})`, 'stroke-width': 2, 'vector-effect': 'non-scaling-stroke' }));
    }
  };
  const time = (s, second) => clock(d.since + s * 1000, second);
  const all = d.panes.filter(p => (!scope.tools?.length || scope.tools.includes(p.tool)) && (!scope.session || p.session === scope.session)).map(p => ({
    ...p, busy: p.runs.reduce((t, [a, b, s]) => t + (s === IDLE ? 0 : b - a), 0),
    title: p.uid.startsWith(`${d.server}:`) && names.get(p.uid.slice(d.server.length + 1)) || '', end: p.runs.at(-1)[1],
  }));
  // A row per pane in each session and tool it had, by session, the busiest first. Panes idle
  // all day fold into one line.
  const ran = new Set(all.filter(r => r.busy).map(r => r.uid)), panes = new Set(all.map(r => r.uid));
  const rows = all.filter(r => ran.has(r.uid)).sort((a, b) => a.session.localeCompare(b.session) || b.busy - a.busy), idle = panes.size - ran.size;
  const stateAt = (r, s) => within(r.runs, s)?.[2] ?? null;
  const countsAt = s => { const n = STATES.map(() => 0); for (const r of all) { const v = stateAt(r, s); if (v !== null) n[v]++; } return n; };
  // Opening: the moment the most panes ran, from one sweep of every Running run's start and end
  // (an end before a start at the same second); else now.
  if (cursor < 0 || cursor >= E) {
    const edges = all.flatMap(r => r.runs.filter(x => x[2] === 1).flatMap(([a, b]) => [[a, 1], [b, -1]])).sort((x, y) => x[0] - y[0] || x[1] - y[1]);
    let n = 0, best = 0; cursor = E - 0.5;
    for (const [t, step] of edges) if ((n += step) > best) { best = n; cursor = t + 0.5; }
  }

  const panel = el('section', 'atlas-panel af-panel'), field = el('div', 'af-field'), axis = el('div', 'af-axis'), tip = el('div', 'af-tip');
  const every = (phone ? 180 : E > 57600 ? 120 : 60) * 60;
  for (let s = 0; s < E - every / 2; s += every) { const t = el('span', '', phone ? time(s).slice(0, 2) : time(s)); t.style.left = `${s / E * 100}%`; axis.append(t); }
  const nowTick = el('span', 'now', 'now'); nowTick.style.left = '100%'; axis.append(nowTick);
  let group = null;
  rows.forEach((r, i) => {
    if (r.session !== group) field.append(el('div', 'af-group', (group = r.session)));
    const label = el('div', 'af-label'), logo = Object.hasOwn(logos, r.tool) && logos[r.tool];
    r.bar = svg('svg', { class: 'af-row', viewBox: `0 0 ${E} 1`, preserveAspectRatio: 'none', 'shape-rendering': 'crispEdges' });
    r.name = `${r.session} · ${r.tool}${r.title ? ` · ${r.title}` : ''}`;
    label.title = r.title ? r.name : `${r.name} · ended ${time(r.end)}`;
    if (logo) label.append(Object.assign(el('img'), { src: logo, alt: '' }));
    label.append(el('b', logo ? 'af-tool' : '', r.tool), r.title ? el('span', '', r.title) : el('i', '', `ended ${time(r.end)}`), r.dot = el('span', 'af-dot'));
    // Each run at its recorded width, never widened into time no run covered (ticks: below).
    for (const [a, b, s] of r.runs) r.bar.append(svg('rect', { x: a, y: 0, width: b - a, height: 1, fill: `var(--chart-s${s})` }));
    Object.assign(r.bar.dataset, { row: i, key: `row:${r.uid}:${r.session}:${r.tool}` });
    r.bar.setAttribute('tabindex', i ? -1 : 0); // one tab stop; the arrows move (onkeydown)
    r.bar.setAttribute('aria-label', label.title);
    field.append(label, r.bar);
  });
  tip.hidden = true;
  tip.setAttribute('role', 'status'); // a keyboard's reading is spoken

  // The cursor: a slider, a tap or drag across the rows (which reads the stretch tapped), or play.
  const now = el('div', 'af-now'), readout = el('time'), counts = el('div', 'af-counts'), play = el('button', 'af-play'), line = el('div', 'af-cursor');
  const range = Object.assign(el('input', 'af-range'), { type: 'range', min: 0, max: N - 1, step: 1, ariaLabel: 'Time of day' });
  const set = s => {
    cursor = Math.max(0, Math.min(E - 0.5, s));
    range.value = Math.floor(cursor / 60);
    line.style.left = `calc(var(--label) + (100% - var(--label)) * ${cursor / E})`;
    readout.textContent = time(cursor);
    range.setAttribute('aria-valuetext', readout.textContent); // spoken, for the minute's number
    const n = countsAt(cursor);
    counts.replaceChildren(...ORDER.filter(i => n[i]).map(i => { const c = state(i, ` ${STATES[i]}`); c.prepend(el('b', '', String(n[i]))); return c; }));
    if (!n.some(Boolean)) counts.append(el('span', 'muted', within(d.covered, cursor) ? 'No panes' : 'No observation'));
    for (const r of rows) { const v = stateAt(r, cursor); r.dot.style.setProperty('--state-color', v === null ? 'transparent' : `var(--chart-s${v})`); }
  };
  // The stretch under second s of a row: its run, or the gap between two, split where the
  // daemon's watch began or ended (watched, the pane was not open in this row's session and tool,
  // closed or moved; else nothing was seen).
  const read = (r, s) => {
    inspected = [r.uid, r.session, r.tool, s]; selected = r.bar.dataset.key; // a tap's or the keyboard's: a rebuild reopens it
    const run = within(r.runs, s), watched = within(d.covered, s);
    const a = run ? run[0] : Math.max(0, ...r.runs.filter(x => x[1] <= s).map(x => x[1]), ...d.covered.flat().filter(t => t <= s));
    const b = run ? run[1] : Math.min(E, ...r.runs.filter(x => x[0] > s).map(x => x[0]), ...d.covered.flat().filter(t => t > s));
    const short = b - a < 120; // a stretch under two minutes reads to the second
    tip.textContent = `${r.name}\n${run ? STATES[run[2]] : watched ? 'Not open here' : 'No observation'} ${time(a, short)}–${b >= Math.floor(E) ? 'now' : time(b, short)}`;
    tip.hidden = false;
    const fb = field.getBoundingClientRect(), box = r.bar.getBoundingClientRect();
    tip.style.top = `${box.bottom - fb.top + 6}px`;
    tip.style.left = `${Math.max(0, Math.min(fb.width - tip.offsetWidth, box.left - fb.left + s / E * box.width - tip.offsetWidth / 2))}px`;
  };
  // busy: a playback or a drag (the slider's too) is on; when the last ends, what arrived is drawn.
  let timer = null, held = null, sliding = false;
  const settle = () => { if (busy && !timer && !held && !sliding) { busy = false; changed(); } };
  const stop = () => { clearInterval(timer); timer = null; play.innerHTML = icon('play', 16); play.ariaLabel = 'Play the day'; settle(); };
  const second = e => { const box = held.bar.getBoundingClientRect(); return Math.max(0, Math.min(E - 0.5, (e.clientX - box.left) / box.width * E)); };
  const point = e => { const t = tick(held, second(e)), s = t ? (t[0] + t[1]) / 2 : second(e); set(s); read(held, s); };
  const unread = () => { tip.hidden = true; inspected = null; };
  range.oninput = () => { unread(); set(sample(+range.value)); stop(); }; // the time first: stopping may redraw from it
  range.onpointerdown = () => { sliding = busy = true; };
  range.onpointerup = range.onpointercancel = () => { sliding = false; settle(); };
  field.onpointerdown = e => {
    const bar = e.target.closest?.('.af-row');
    if (!bar) return unread();
    held = rows[bar.dataset.row]; busy = true;
    field.setPointerCapture(e.pointerId);
    stop(); point(e);
  };
  field.onpointermove = e => { if (held) point(e); };
  field.onpointerup = field.onpointercancel = () => { held = null; settle(); };
  // The keyboard: Left and Right move the cursor a minute and read the focused row there, Up and
  // Down move between rows; focusing a row reads it at the cursor.
  field.onkeydown = e => {
    const i = +e.target.dataset?.row, step = { ArrowLeft: -60, ArrowRight: 60 }[e.key], to = { ArrowUp: i - 1, ArrowDown: i + 1 }[e.key];
    if (Number.isNaN(i) || (!step && to === undefined)) return;
    e.preventDefault();
    if (step) { set(cursor + step); read(rows[i], cursor); stop(); } // the time first: stopping may redraw from it
    else rows[to]?.bar.focus();
  };
  // A row focused, by the arrows or a click, becomes the rows' one tab stop and reads at the cursor.
  field.addEventListener('focusin', e => {
    const r = rows[e.target.dataset?.row];
    if (!r) return;
    for (const x of rows) x.bar.setAttribute('tabindex', x === r ? 0 : -1);
    read(r, cursor);
  });
  play.onclick = () => {
    if (timer) return stop();
    if (cursor >= E - 0.5) set(0);
    unread(); busy = true;
    play.innerHTML = icon('pause', 16); play.ariaLabel = 'Pause';
    timer = setInterval(() => (!play.isConnected || cursor >= E - 0.5 ? stop() : set(cursor + 300)), 45); // the day in about 13 s, to its last second
  };
  play.innerHTML = icon('play', 16); play.ariaLabel = 'Play the day';
  now.append(play, readout, counts);
  if (rows.length) field.append(line, tip);
  const timeline = d.covered.length > 0; // a day the daemon watched, panes or none
  if (timeline) { panel.append(range, axis, field); set(cursor); }
  if (idle) panel.append(el('p', 'muted af-idle', `${idle} ${rows.length ? 'more ' : ''}panes idle all day`));
  if (!all.length) panel.append(el('p', 'muted', timeline ? 'No panes today.' : 'Nothing recorded today.'));
  const active = document.activeElement, focused = root.contains(active) && (active.dataset?.key || (active.matches('.af-range, .af-play') && `.${active.className}`));
  body(el('p', 'muted af-sub', `Today to ${clock(d.now)} · ${panes.size} panes`), ...timeline ? [now] : [], panel);
  root._ticks?.disconnect();
  (root._ticks = new ResizeObserver(ticks)).observe(field); // it calls ticks once at the start too
  // A refetch keeps the keyboard's place (the slider, Play, or a row; a row gone, the first, or the slider if none is left), the row last read as the
  // group's tab stop, and an open tip on the time it read, which a restored focus must not move.
  const kept = inspected, tabStop = rows.find(r => r.bar.dataset.key === selected), reading = kept && rows.find(r => [r.uid, r.session, r.tool].every((v, i) => v === kept[i]));
  if (tabStop) { rows[0].bar.setAttribute('tabindex', -1); tabStop.bar.setAttribute('tabindex', 0); }
  if (focused && !head.contains(active)) (rows.find(r => r.bar.dataset.key === focused)?.bar || !focused.startsWith('.') && rows[0]?.bar || root.querySelector(focused.startsWith('.') ? focused : '.af-range'))?.focus({ preventScroll: true });
  if (reading) read(reading, Math.min(kept[3], E - 0.5));
}
