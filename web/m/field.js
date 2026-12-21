// Activity by pane (#view=panes, docs/design/activity-by-pane.md): one row per pane over
// today, coloured by state, with a cursor that plays the day back. The runs are the history
// database's (GET /api/history/panes); a row's title is the live pane's, as none is recorded.
import { STATES, pageHead } from './atlas.js';
import { unchanged } from './atlas-charts.js';
import { paneName } from './pane-model.js';

const MIN = 60000, IDLE = 2, ORDER = [0, 1, 5, 4, 6, 2, 3]; // the counts' order: what needs you first
const clock = ms => new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const el = (tag, cls = '', text = '') => Object.assign(document.createElement(tag), { className: cls, textContent: text });
const svg = (tag, attrs) => { const node = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const k in attrs) node.setAttribute(k, attrs[k]); return node; };
const state = (i, text) => { const node = el('span', `atlas-state s${i}`, text); node.style.setProperty('--state-color', `var(--chart-s${i})`); return node; };
const midnight = () => new Date().setHours(0, 0, 0, 0);
const within = (spans, s) => spans.find(([a, b]) => a <= s && s < b); // spans in seconds after midnight
// Today's runs, refetched at most once a minute while the view is drawn and the tab shown, never
// under a playback or a drag; the cursor's minute outlives a refetch, and -1 opens at the minute
// the most panes were running.
let data = null, at = 0, loading = false, busy = false, cursor = -1;

export function renderPanesView(root, live, { request, icon, logos, back, scope, changed }) {
  if (data && data.since !== midnight()) { data = null; at = 0; cursor = -1; } // a new day
  if (!loading && !busy && !document.hidden && Date.now() - at > MIN) {
    loading = true; at = Date.now();
    request(`/api/history/panes?since=${midnight()}`).then(d => { if (d.since === midnight()) data = d; }, () => { at -= MIN / 2; })
      .finally(() => { loading = false; changed(); });
  }
  const key = p => !String(p.pane_id).includes(':') && `${p.pane_id}:${p.birth ?? 'unknown'}`; // a peer's ids carry its name
  const names = new Map(live.map(p => [key(p), paneName(p)]));
  if (unchanged(root, [data, !data && loading, String(scope.tools), scope.session, ...names.values()])) return;
  const head = root.querySelector(':scope > .landing-head') || pageHead('Activity by pane', icon, back);
  if (!data) return root.replaceChildren(head, el('p', 'muted', loading ? 'Loading today…' : 'History unavailable. Retrying automatically.'));
  // Drawn to the second; the cursor steps by the minute, reading each at its middle.
  const E = Math.max(1, (data.now - data.since) / 1000), N = Math.ceil(E / 60), sample = k => Math.min(k * 60 + 30, E - 0.5);
  const time = s => clock(data.since + s * 1000), seen = Array.from({ length: N }, (_, k) => !!within(data.covered, sample(k)));
  const all = data.panes.filter(p => (!scope.tools?.length || scope.tools.includes(p.tool)) && (!scope.session || p.session === scope.session)).map(p => ({
    ...p, states: Array.from({ length: N }, (_, k) => within(p.runs, sample(k))?.[2] ?? null),
    busy: p.runs.reduce((t, [a, b, s]) => t + (s === IDLE ? 0 : b - a), 0),
    title: names.get(p.uid.split(':').slice(-2).join(':')), end: p.runs.at(-1)[1],
  }));
  // Panes idle all day fold into one line; the rest by session, the busiest first.
  const rows = all.filter(r => r.busy).sort((a, b) => a.session.localeCompare(b.session) || b.busy - a.busy), idle = all.length - rows.length;
  const countsAt = k => { const n = STATES.map(() => 0); for (const r of all) if (r.states[k] !== null) n[r.states[k]]++; return n; };
  if (cursor < 0 || cursor >= N) { let best = -1; for (let k = 0; k < N; k++) { const n = countsAt(k)[1]; if (n > best) { best = n; cursor = k; } } }

  const panel = el('section', 'atlas-panel af-panel'), field = el('div', 'af-field'), axis = el('div', 'af-axis'), tip = el('div', 'af-tip');
  const phone = matchMedia('(max-width: 699px)').matches, every = (phone ? 180 : E > 57600 ? 120 : 60) * 60;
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
    for (const [a, b, s] of r.runs) r.bar.append(svg('rect', { x: a, y: 0, width: b - a, height: 1, fill: `var(--chart-s${s})` }));
    r.bar.dataset.row = i;
    field.append(label, r.bar);
  });
  tip.hidden = true;

  // The cursor: a slider, a tap or drag across the rows (which reads the stretch tapped), or play.
  const now = el('div', 'af-now'), readout = el('time'), counts = el('div', 'af-counts'), play = el('button', 'af-play'), line = el('div', 'af-cursor');
  const range = Object.assign(el('input', 'af-range'), { type: 'range', min: 0, max: N - 1, step: 1, ariaLabel: 'Time of day' });
  const set = k => {
    cursor = Math.max(0, Math.min(N - 1, k));
    range.value = cursor;
    line.style.left = `calc(var(--label) + (100% - var(--label)) * ${sample(cursor) / E})`;
    readout.textContent = time(cursor * 60);
    const n = countsAt(cursor);
    counts.replaceChildren(...ORDER.filter(i => n[i]).map(i => { const c = state(i, ` ${STATES[i]}`); c.prepend(el('b', '', String(n[i]))); return c; }));
    if (!n.some(Boolean)) counts.append(el('span', 'muted', seen[cursor] ? 'No panes' : 'No observation'));
    for (const r of rows) r.dot.style.setProperty('--state-color', r.states[cursor] === null ? 'transparent' : `var(--chart-s${r.states[cursor]})`);
  };
  // The stretch under second s of a row: its run, or the gap between two.
  const read = (r, s) => {
    const run = within(r.runs, s), a = run ? run[0] : Math.max(0, ...r.runs.filter(x => x[1] <= s).map(x => x[1]));
    const b = run ? run[1] : Math.min(E, ...r.runs.filter(x => x[0] > s).map(x => x[0]));
    tip.textContent = `${r.name}\n${run ? STATES[run[2]] : 'No observation'} ${time(a)}–${b >= Math.floor(E) ? 'now' : time(b)}`;
    tip.hidden = false;
    const fb = field.getBoundingClientRect(), box = r.bar.getBoundingClientRect();
    tip.style.top = `${box.bottom - fb.top + 6}px`;
    tip.style.left = `${Math.max(0, Math.min(fb.width - tip.offsetWidth, box.left - fb.left + s / E * box.width - tip.offsetWidth / 2))}px`;
  };
  let timer = null, held = null;
  const stop = () => { clearInterval(timer); timer = null; busy = !!held; play.innerHTML = icon('play', 16); play.ariaLabel = 'Play the day'; };
  const second = e => { const box = rows[0].bar.getBoundingClientRect(); return Math.max(0, Math.min(E - 0.5, (e.clientX - box.left) / box.width * E)); };
  const point = e => { const s = second(e); set(Math.floor(s / 60)); read(held, s); };
  range.oninput = () => { stop(); tip.hidden = true; set(+range.value); };
  field.onpointerdown = e => {
    const bar = e.target.closest?.('.af-row');
    if (!bar) return void (tip.hidden = true);
    held = rows[bar.dataset.row]; busy = true;
    field.setPointerCapture(e.pointerId);
    stop(); point(e);
  };
  field.onpointermove = e => { if (held) point(e); };
  field.onpointerup = field.onpointercancel = () => { held = null; busy = !!timer; };
  play.onclick = () => {
    if (timer) return stop();
    if (cursor >= N - 1) set(0);
    tip.hidden = true; busy = true;
    play.innerHTML = icon('pause', 16); play.ariaLabel = 'Pause';
    timer = setInterval(() => (!play.isConnected || cursor >= N - 1 ? stop() : set(cursor + 5)), 45); // the day in about 13 s
  };
  stop();
  now.append(play, readout, counts);
  if (rows.length) field.append(line, tip);
  if (all.length) { panel.append(range, axis, field); set(cursor); }
  if (idle) panel.append(el('p', 'muted af-idle', `${idle} ${rows.length ? 'more ' : ''}panes idle all day`));
  if (!all.length) panel.append(el('p', 'muted', 'No panes on record today.'));
  const focused = root.contains(document.activeElement) && document.activeElement.matches('.af-range, .af-play') && document.activeElement.className;
  root.replaceChildren(head, el('p', 'muted af-sub', `Today to ${clock(data.now)} · ${rows.length} panes, one row each`), ...all.length ? [now] : [], panel);
  if (focused) root.querySelector(`.${focused}`).focus({ preventScroll: true }); // a refetch keeps the keyboard's place
}
