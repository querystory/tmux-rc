// Activity by pane (#view=panes, docs/design/activity-by-pane.md): one row per pane over
// today, coloured by state, with a cursor that plays the day back. The runs are the history
// database's (GET /api/history/panes); a row's title is the live pane's, as none is recorded.
import { STATES, pageHead } from './atlas.js';
import { unchanged } from './atlas-charts.js';
import { paneName } from './pane-model.js';

const MIN = 60000, IDLE = 2, ORDER = [0, 1, 5, 4, 6, 2]; // the counts' order: what needs you first
const clock = ms => new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const el = (tag, cls = '', text = '') => Object.assign(document.createElement(tag), { className: cls, textContent: text });
const svg = (tag, attrs) => { const node = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const k in attrs) node.setAttribute(k, attrs[k]); return node; };
const state = (i, text) => { const node = el('span', `atlas-state s${i}`, text); node.style.setProperty('--state-color', `var(--chart-s${i})`); return node; };
// Today's runs, refetched at most once a minute while the view is drawn; the cursor's minute
// outlives a refetch, and -1 opens at the minute the most panes were running.
let data = null, at = 0, loading = false, cursor = -1;

export function renderPanesView(root, live, { request, icon, logos, back, scope, changed }) {
  if (!loading && Date.now() - at > MIN) {
    loading = true; at = Date.now();
    request(`/api/history/panes?since=${new Date().setHours(0, 0, 0, 0)}`).then(d => { data = d; }, () => { at -= MIN / 2; }).finally(() => { loading = false; changed(); });
  }
  const key = p => !p.machine && `${p.pane_id}:${p.birth ?? 'unknown'}`, names = new Map(live.map(p => [key(p), paneName(p)]));
  if (unchanged(root, [data, String(scope.tools), scope.session, ...names.values()])) return;
  const head = root.querySelector(':scope > .landing-head') || pageHead('Activity by pane', icon, back);
  if (!data) return root.replaceChildren(head, el('p', 'muted', loading ? 'Loading today…' : 'History unavailable. Retrying automatically.'));
  const N = Math.max(1, Math.floor((data.now - data.since) / MIN)), time = k => clock(data.since + k * MIN);
  const all = data.panes.filter(p => (!scope.tools?.length || scope.tools.includes(p.tool)) && (!scope.session || p.session === scope.session)).map(p => {
    const states = new Array(N).fill(null);
    for (const [a, b, s] of p.runs) states.fill(s, Math.round(a / 60), Math.min(N, Math.round(b / 60)));
    const busy = p.runs.reduce((t, [a, b, s]) => t + (s === IDLE ? 0 : b - a), 0);
    return { ...p, states, busy, title: names.get(p.uid.split(':').slice(-2).join(':')), end: data.since + p.runs.at(-1)[1] * 1000 };
  });
  // Panes idle all day fold into one line; the rest by session, the busiest first.
  const rows = all.filter(r => r.busy).sort((a, b) => a.session.localeCompare(b.session) || b.busy - a.busy), idle = all.length - rows.length;
  const countsAt = k => { const n = STATES.map(() => 0); for (const r of all) if (r.states[k] !== null) n[r.states[k]]++; return n; };
  if (cursor < 0 || cursor >= N) { let best = -1; for (let k = 0; k < N; k++) { const n = countsAt(k)[1]; if (n > best) { best = n; cursor = k; } } }

  const panel = el('section', 'atlas-panel af-panel'), field = el('div', 'af-field'), axis = el('div', 'af-axis'), tip = el('div', 'af-tip');
  const phone = matchMedia('(max-width: 699px)').matches, every = phone ? 180 : N > 960 ? 120 : 60;
  for (let m = 0; m < N - every / 2; m += every) { const t = el('span', '', phone ? time(m).slice(0, 2) : time(m)); t.style.left = `${m / N * 100}%`; axis.append(t); }
  const nowTick = el('span', 'now', 'now'); nowTick.style.left = '100%'; axis.append(nowTick);
  let group = null;
  rows.forEach((r, i) => {
    if (r.session !== group) field.append(el('div', 'af-group', (group = r.session)));
    const label = el('div', 'af-label'), logo = Object.hasOwn(logos, r.tool) && logos[r.tool], bar = svg('svg', { class: 'af-row', viewBox: `0 0 ${N} 1`, preserveAspectRatio: 'none', 'shape-rendering': 'crispEdges' });
    r.name = `${r.session} · ${r.tool}${r.title ? ` · ${r.title}` : ''}`;
    label.title = r.title ? r.name : `${r.name} · ended ${clock(r.end)}`;
    if (logo) label.append(Object.assign(el('img'), { src: logo, alt: '' }));
    label.append(el('b', logo ? 'af-tool' : '', r.tool), r.title ? el('span', '', r.title) : el('i', '', `ended ${clock(r.end)}`), r.dot = el('span', 'af-dot'));
    for (let k = 0, e; k < N; k = e) {
      for (e = k + 1; e < N && r.states[e] === r.states[k];) e++;
      if (r.states[k] !== null) bar.append(svg('rect', { x: k, y: 0, width: e - k, height: 1, fill: `var(--chart-s${r.states[k]})` }));
    }
    bar.dataset.row = i;
    r.bar = bar;
    field.append(label, bar);
  });
  tip.hidden = true;

  // The cursor: a slider, a tap or drag across the rows (which reads the stretch tapped), or play.
  const now = el('div', 'af-now'), readout = el('time'), counts = el('div', 'af-counts'), play = el('button', 'af-play'), line = el('div', 'af-cursor');
  const range = Object.assign(el('input', 'af-range'), { type: 'range', min: 0, max: N - 1, step: 1, ariaLabel: 'Time of day' });
  const set = k => {
    cursor = Math.max(0, Math.min(N - 1, k));
    range.value = cursor;
    line.style.left = `calc(var(--label) + (100% - var(--label)) * ${(cursor + 0.5) / N})`;
    readout.textContent = time(cursor);
    const n = countsAt(cursor);
    counts.replaceChildren(...ORDER.filter(i => n[i]).map(i => { const c = state(i, ` ${STATES[i]}`); c.prepend(el('b', '', String(n[i]))); return c; }));
    if (!n.some(Boolean)) counts.append(el('span', 'muted', 'No observation'));
    for (const r of rows) r.dot.style.setProperty('--state-color', r.states[cursor] === null ? 'transparent' : `var(--chart-s${r.states[cursor]})`);
  };
  const read = (r, k) => {
    const v = r.states[k];
    let a = k, b = k + 1;
    while (a > 0 && r.states[a - 1] === v) a--;
    while (b < N && r.states[b] === v) b++;
    tip.textContent = `${r.name}\n${v === null ? 'No observation' : STATES[v]} ${time(a)}–${b === N ? 'now' : time(b)}`;
    tip.hidden = false;
    const fb = field.getBoundingClientRect(), box = r.bar.getBoundingClientRect();
    tip.style.top = `${box.bottom - fb.top + 6}px`;
    tip.style.left = `${Math.max(0, Math.min(fb.width - tip.offsetWidth, box.left - fb.left + (k + 0.5) / N * box.width - tip.offsetWidth / 2))}px`;
  };
  let timer = null, held = null;
  const stop = () => { clearInterval(timer); timer = null; play.innerHTML = icon('play', 16); play.ariaLabel = 'Play the day'; };
  const minute = e => { const box = rows[0].bar.getBoundingClientRect(); return Math.floor((e.clientX - box.left) / box.width * N); };
  range.oninput = () => { stop(); tip.hidden = true; set(+range.value); };
  field.onpointerdown = e => {
    const bar = e.target.closest?.('.af-row');
    if (!bar) return void (tip.hidden = true);
    held = rows[bar.dataset.row];
    field.setPointerCapture(e.pointerId);
    stop(); set(minute(e)); read(held, cursor);
  };
  field.onpointermove = e => { if (held) { set(minute(e)); read(held, cursor); } };
  field.onpointerup = field.onpointercancel = () => { held = null; };
  play.onclick = () => {
    if (timer) return stop();
    if (cursor >= N - 1) set(0);
    tip.hidden = true;
    play.innerHTML = icon('pause', 16); play.ariaLabel = 'Pause';
    timer = setInterval(() => (!play.isConnected || cursor >= N - 1 ? stop() : set(cursor + 5)), 45); // the day in about 13 s
  };
  stop();
  now.append(play, readout, counts);
  if (rows.length) { field.append(line, tip); panel.append(range, axis, field); set(cursor); }
  if (idle) panel.append(el('p', 'muted af-idle', `${idle} ${rows.length ? 'more ' : ''}panes idle all day`));
  if (!all.length) panel.append(el('p', 'muted', 'No panes on record today.'));
  root.replaceChildren(head, el('p', 'muted af-sub', `Today to ${clock(data.now)} · ${rows.length} panes, one row each`), ...rows.length ? [now] : [], panel);
}
