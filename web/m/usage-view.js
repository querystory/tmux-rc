// The usage view (#view=usage): every meter as a sawtooth over time, one chart per window
// (5-hour, Weekly), each account's quota a series in its chip's colour, its quotas by line pattern
// (DASHES: its primary solid, the others patterned and their rows tucked under it), and a tap on
// a row picks one out. Past
// windows are the earlier teeth, muted; the current one is bold, dashed on to its reset at
// the fitted pace. One range control over all of them, and they zoom and pan together.
// Under them, which sessions spent a Claude or Codex account's usage: the fullest account's at
// first, another's on a tap on its line, its row or its button there.
// See docs/design/plan-usage.md.
import { load } from './atlas-charts.js';
import { segmented } from './atlas.js';
import { dismissable } from './header-picker.js';
import { clock, countdown, logo, NAMES, percent, times, who } from './usage.js';
import { badge } from './accounts.js';
import { esc } from './pane-model.js';

const H = 3600e3, D = 24 * H, NARROW = 700;
const RANGES = { '1d': D, '7d': 7 * D, '30d': 30 * D, All: Infinity };
const SPAN = { '1d': 'last 24 hours', '7d': 'last 7 days', '30d': 'last 30 days', All: 'all history' };
// Windows: 5h, 7d; Gemini CLI's quotas are daily (1d).
const title = name => name.replace(/^5h\b/, '5-hour').replace(/^1d\b/, 'Daily').replace(/^7d\b/, 'Weekly');
const order = name => name === '5h' ? 0 : name === '7d' ? 1 : 2;
const day = t => new Date(t).toLocaleDateString([], { month: 'short', day: 'numeric' });
const stamp = t => new Date(t).toLocaleString([], { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const brief = (t, now) => clock(t, now).replace(/ ([AP])M$/, (_, x) => x.toLowerCase()); // a phone's: "Thu 10:10p"

// The view's choices outlive a visit: the range (a week until one is picked: enough 5h teeth
// to compare days, and this weekly window whole), and the span someone zoomed or panned to (null: the range's).
let picked = null, zoom = null, view = null;
// The quota each chart's bands follow, by window: the fullest, unless one is picked out by its
// row (`pickBy`, and the rest dim), till a second tap on it.
const focusBy = {}, pickBy = {};
// The accounts this view shows, by id (provider and dirs, or a Google login's email, whose
// dirs grow as panes run under new homes); none is all. Its own, per browser:
// the list's account filter scopes the list, and narrowing the charts should not hide panes.
// Saved by row (`rowOf`: a Google login's family too, "<id> Gemini"), as before quotas shared
// a chart, so a saved pick needs no migrating; the menu picks a login's rows together.
const KEY = 'tmuxrc-usage-accounts', idOf = a => `${a.provider} ${a.name || a.dirs}`, rowOf = a => `${idOf(a)}${a.family ? ` ${a.family}` : ''}`;
// Whether saved key r picks login k (of `ids`, its rows reported now `rows`): one of those, or for a
// Google login a family's not reported now. Of a login named by its dir, such a family has no "/"
// (a key going on into a path is another login's, a dir inside this one's name; a login named by
// email has no such neighbour), and of two logins whose ids both lead it, the longer claims it.
const GOOGLE = ['antigravity', 'gemini'];
const mine = (k, r, ids, rows) => r === k || rows.includes(r) || (GOOGLE.includes(k.split(' ')[0]) && r.startsWith(`${k} `)
  && !(k.includes('/') && r.slice(k.length).includes('/')) && !ids.some(i => i.length > k.length && (r === i || r.startsWith(`${i} `))));
// An account by name, without the model family a Google login's row carries (usage.js who()).
const nameOf = a => a.acct?.name || who({ ...a, family: null }) || a.provider;
// A window's chart and quota: a model's own quota is a row's family (an Antigravity pool) or
// the model after a window's length ("7d Fable", plan_usage.claude_samples); the plain one is ''.
const quotaOf = (a, w) => { const [span, ...model] = w.window.split(' '); return [span, a.family || model.join(' ')]; };
// An account's primary quota, solid and its rows' head: the plain one, or a Google login's own
// Gemini pool (google_quota.AGY_POOLS). The rest are a model's own ("Fable", Antigravity's
// "Claude & GPT"); where none is primary (Gemini CLI's Pro and Flash), the first is solid.
const byQuota = (a, b) => (a && a !== 'Gemini') - (b && b !== 'Gemini') || a.localeCompare(b);
// An account's quotas by line, primary first (byQuota): solid, dotted, dash-dot, long dashes,
// dash-dot-dot (a sixth repeats the first); each one's
// forecast the same pattern opened out, so it is still told apart, and still reads as a forecast.
const DASHES = [['solid', [6, 5]], [[2, 3], [2, 7]], [[8, 3, 2, 3], [8, 6, 2, 6]], [[14, 4], [14, 9]], [[6, 2, 1, 2, 1, 2], [6, 5, 1, 5, 1, 5]]];
const swatch = m => `<svg class="uv-dash" width="20" height="8" aria-hidden="true"><line x1="1" y1="4" x2="19" y2="4" stroke="${m.color}" stroke-width="2.5"${m.dash === 'solid' ? '' : ` stroke-dasharray="${m.dash.join(' ')}"`}/></svg>`;
// And beside them (KEY-rows), the rows each login was picked with, so dropping it drops them
// all, whatever it reports by then.
let chosen = [], rowsBy = {};
try { chosen = JSON.parse(localStorage.getItem(KEY)) || []; rowsBy = JSON.parse(localStorage.getItem(`${KEY}-rows`)) || {}; } catch {}
const save = () => { try { localStorage.setItem(`${KEY}-rows`, JSON.stringify(rowsBy)); localStorage.setItem(KEY, JSON.stringify(chosen)); } catch {} }; // the rows first: a pick never lands without them
// Each row's pressed state, and the rest dimmed behind it, set in place: rewriting the rows drops focus.
const mark = (head, type) => {
  head.querySelectorAll('.uv-pick').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.id === pickBy[type])));
  head.classList.toggle('uv-iso', !!pickBy[type]);
};
const rangeOf = () => picked || '7d';
// How many days of ended windows the view asks the server for: a month covers every range
// but All (every one, however old), so picking one does not wait on a fetch.
export const usageDays = () => picked === 'All' ? Infinity : 30;

// One meter's sawtooth, in ms: the ended windows (each from 0% at its start, to where it
// stood at its reset, back to 0%), the current one to now, and its forecast to the reset,
// or to 100% and along it if it gets there first. Hits are the times windows reached 100%.
function teeth(w, now) {
  const past = [], hits = [];
  const ended = (p, hit) => {
    // Within the window's final bounds: a reset re-read up to an hour off groups samples
    // from either side, and the points must run forward in time.
    const pts = p.samples.filter(([t]) => t >= p.start && t <= p.resets_at), last = pts.length ? pts[pts.length - 1][1] : p.pct;
    past.push([p.start, 0], ...pts, [p.resets_at, last], [p.resets_at, 0]);
    if (hit >= p.start && hit <= p.resets_at) hits.push(hit);
  };
  for (const p of w.past || []) ended(p, p.limit_at);
  // The current window, unless it has none yet, or reset since this reading (an ended one till the next).
  if (w.resets_at != null && w.resets_at <= now) ended(w, w.hit_at);
  if (!(w.resets_at > now)) return { past, cur: [], fc: [], hits, drawn: past };
  const held = [Math.max(now, w.start), w.pct];
  past.push([w.start, 0]);
  if (w.hit_at) hits.push(w.hit_at);
  const cur = [[w.start, 0], ...w.samples, held];
  return { past, hits, cur, drawn: [...past, ...cur], // drawn: what the tooltip reads, built once
    fc: [held, ...(w.limit_at > held[0] ? [[w.limit_at, 100], [w.resets_at, 100]] : [[w.resets_at, Math.min(100, w.projected ?? w.pct)]])] };
}

// Usage at t, read off the points: the tooltip's one exact number per meter, rather than
// echarts' nearest sample per series.
function valueAt(points, t) {
  if (!points.length || t < points[0][0] || t > points[points.length - 1][0]) return null;
  let lo = 0, hi = points.length - 1;
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (points[mid][0] <= t) lo = mid; else hi = mid; }
  const [a, b] = [points[lo], points[hi]];
  return b[0] === a[0] ? b[1] : a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0]);
}

// The focused meter's windows as background bands: the current one blue, the ones before it
// clear, then grey, alternating back. A window ends at its reset, at the next one's start
// if that comes first, or where its usage fell to near 0 before either: a quota reset early,
// and what follows is a fresh one, banded on its own. Stretches with no window stay clear.
function bands(m, now) {
  const past = m.w.past || [], out = [];
  past.forEach((p, i) => {
    const next = Math.min(p.resets_at, past[i + 1]?.start ?? m.w.start ?? Infinity), pts = p.samples;
    const drop = pts.find(([t, v], k) => k && t > p.start && t < next && v <= 5 && pts[k - 1][1] - v >= 15)?.[0];
    if (next <= p.start) return;
    out.push([p.start, drop || next]);
    if (drop) out.push([drop, next]);
  });
  const grey = out.map(([a, b], k) => [a, b, (out.length - k) % 2 ? null : 'grey']).filter(b => b[2]); // the one before the current clear, for contrast
  return m.w.resets_at > now ? [...grey, [m.w.start, m.w.resets_at, 'now']] : grey;
}

// A meter's current window as numbers, for its chart's heading: the chip, the %, and either the
// forecast and the reset, two times to compare, or the reset and how long to it (not on a phone).
function readout(m, now, type) {
  const w = m.w, level = w.limit_at || w.pct >= 100 ? 'full' : (w.projected ?? 0) >= 90 ? 'warn' : '', { fill, reset } = times(w, now), dated = times(w, now, stamp);
  const status = fill ? `<span class="out">${fill}</span> · <span>${reset}</span>` : reset ? `${reset}<span class="uv-in">, in ${countdown(w.resets_at - now)}</span>` : w.resets_at ? 'reset since this reading' : 'not started';
  const tip = [dated.fill, dated.reset, m.as_of && `as of ${countdown(now - m.as_of)} ago`].filter(Boolean).join(' · ');
  // The row's key, its line then its chip (and a quota beside an account's name), picks that series out (on a phone, anywhere on its row).
  return `<span class="uv-read${m.sub ? ' uv-sub' : ''}" title="${esc(tip)}"><button type="button" class="uv-pick" data-type="${esc(type)}" data-id="${esc(m.id)}" aria-pressed="false" aria-label="Pick out ${esc(m.name)} (${esc([NAMES[m.provider], m.dirs].filter(Boolean).join(', '))})">${swatch(m)}${m.sub ? '' : m.chip}${(m.who || m.sub) && m.quota ? `<span class="uv-q"> · ${esc(m.quota)}</span>` : ''}</button><b class="${level}">${percent(w.pct)}%</b>`
    + `<span class="uv-status">${status}</span></span>`;
}

// Each meter's usage at t, read off its points: the tooltip's one exact number per meter, or
// only the picked one's.
const isolated = card => card.meters.find(m => m.id === pickBy[card.type]);
const readings = (card, t, now) => (isolated(card) ? [isolated(card)] : card.meters).map(m => ({ m, v: valueAt(t > now ? m.fc : m.drawn, t) })).filter(r => r.v != null);
// A meter's key, as its row leads: the provider's logo, then its line.
const key = m => `${logo(m.provider, true)} ${swatch(m)} `;
// A phone's reading, in the strip over the chart touched (its linked charts move their lines
// with it, but stay quiet): the time, short, and each account's %, named (truncated) and coloured.
function strip(c, e) {
  const t = e.axesInfo?.[0]?.value;
  const on = view.narrow && c === view.touched && t != null;
  c.tipEl.hidden = !on;
  if (on) c.tipEl.innerHTML = `<b>${brief(t, view.now)}</b>${t > view.now ? ' forecast' : ''}${c.read ? c.read(t).map(r => ` <span>${r}</span>`).join('') : readings(c, t, view.now).map(({ m, v }) => ` <span>${key(m)}${m.who ? `<em>${esc(m.who)}</em>${m.quota ? ` · ${esc(m.quota)}` : ''}` : esc(m.name)} ${percent(v)}%</span>`).join('')}`;
}

function option(card, extent, now, slider, css) {
  const color = n => css.getPropertyValue(n).trim(), muted = color('--muted'), line = color('--line');
  const fg = color('--fg'), surface = color('--surface'), red = color('--red'), accent = color('--accent');
  const height = card.chartEl.clientHeight, narrow = view.narrow, bottom = slider ? (narrow ? 66 : 70) : 28;
  const pick = isolated(card), focused = pick || card.meters.find(m => m.id === focusBy[card.type]);
  const fill = { grey: [color('--raised'), 0.6], now: [color('--chart-s5'), 0.16] };
  const series = card.meters.flatMap(m => {
    const base = { name: m.name, type: 'line', showSymbol: false, triggerLineEvent: true, emphasis: { disabled: true }, itemStyle: { color: m.color } }, on = m === focused;
    const fade = pick && !on ? 0.3 : 1; // the rest, dimmed behind a picked one
    return [
      { ...base, z: 2, data: m.past, lineStyle: { color: m.color, width: on ? 2 : 1.5, opacity: (on ? 0.5 : 0.2) * fade, type: m.dash } },
      { ...base, z: on ? 5 : 4, data: m.cur, lineStyle: { color: m.color, width: on ? 3.5 : 2, opacity: (on ? 1 : 0.5) * fade, type: m.dash } },
      { ...base, z: on ? 5 : 4, data: m.fc, lineStyle: { color: m.color, width: on ? 2.5 : 1.5, opacity: (on ? 1 : 0.5) * fade, type: m.fcDash } },
      // Clipped as a scatter clips: a mark off the visible span is left out, never drawn past the axis.
      { name: m.name, type: 'scatter', z: 6, symbol: 'triangle', symbolRotate: 180, symbolSize: 11, symbolOffset: [0, -9],
        itemStyle: { color: red, borderColor: surface, borderWidth: 1.5, opacity: fade }, tooltip: { show: false },
        data: [...m.hits.map(t => [t, 100]), ...(m.w.limit_at > now ? [{ value: [m.w.limit_at, 100], itemStyle: { color: surface, borderColor: red, borderWidth: 2 } }] : [])] },
    ];
  });
  series.push({ type: 'line', data: [], silent: true, z: 0, markArea: { silent: true, data: (focused ? bands(focused, now) : [])
    .map(([a, b, kind]) => [{ xAxis: a, itemStyle: { color: fill[kind][0], opacity: fill[kind][1] } }, { xAxis: b }]) } });
  series.push({ type: 'line', data: [], silent: true, markLine: { silent: true, symbol: 'none', data: [{ yAxis: 100 }],
    lineStyle: { color: red, type: 'dashed', width: 1.5, opacity: 0.8 }, label: { show: false } } }); // the limit: 100% says it
  const left = narrow ? 42 : 52, right = narrow ? 14 : 48;
  const range = zoom || windowOf(extent, now);
  return {
    animation: false, textStyle: { color: muted, fontFamily: 'sans-serif', fontSize: 12 },
    grid: { left, right, top: 22, bottom },
    // Wide, echarts' tooltip, kept inside the chart. A phone shows no box (it fell off the
    // screen's edge, one per linked chart): the line, and readings() in a strip over the chart.
    tooltip: { trigger: 'axis', renderMode: 'html', appendTo: 'body', confine: true, showContent: !narrow, axisPointer: { type: 'line', lineStyle: { color: muted } },
      backgroundColor: surface, borderColor: line, textStyle: { color: fg, fontSize: 13 },
      formatter: items => {
        const t = items[0].axisValue;
        return [`<b>${stamp(t)}</b>${t > now ? ' · forecast' : ''}`, ...readings(card, t, now).map(({ m, v }) => `${key(m)}${esc(m.name)}: <b>${percent(v)}%</b>`
          + (t >= m.w.start && t <= m.w.resets_at ? ` <span style="color:${muted}">this window, resets ${clock(m.w.resets_at, now)}</span>` : ''))].join('<br>');
      } },
    dataZoom: [
      // Not on a phone: a drag on a chart there is the page scrolling, not a pan (a stray one
      // had panned a phone's charts off into the empty forecast).
      { type: 'inside', xAxisIndex: 0, ...range, filterMode: 'none', disabled: narrow, zoomOnMouseWheel: true, moveOnMouseMove: true, moveOnMouseWheel: false },
      { type: 'slider', xAxisIndex: 0, show: slider, ...range, filterMode: 'none', height: narrow ? 32 : 28, bottom: narrow ? 6 : 10, left, right, handleSize: narrow ? '140%' : '100%', moveHandleSize: narrow ? 10 : 7, // a thumb's worth on a phone
        borderColor: line, fillerColor: color('--accent-bg'), textStyle: { color: muted, fontSize: 12 }, showDetail: !narrow, handleLabel: { show: !narrow }, labelFormatter: day, // dated ends: it spans all the history loaded, not the axis above it
        handleStyle: { color: accent, borderColor: accent }, moveHandleStyle: { color: accent },
        dataBackground: { lineStyle: { color: muted, width: 1 }, areaStyle: { color: muted, opacity: 0.25 } },
        selectedDataBackground: { lineStyle: { color: accent, width: 1 }, areaStyle: { color: accent, opacity: 0.3 } } },
    ],
    // One extent for every chart, so a shared zoom lines them up.
    xAxis: { type: 'time', ...extent, axisLine: { lineStyle: { color: line } }, axisTick: { show: false },
      splitLine: { show: true, lineStyle: { color: line, opacity: 0.6 } },
      axisLabel: { color: muted, fontSize: 12, hideOverlap: true, formatter: { month: '{MMM} {d}', day: '{ee} {MMM} {d}', hour: '{h} {A}', minute: '{h}:{mm} {A}' } } },
    yAxis: { type: 'value', min: 0, max: 100, interval: height - bottom - 22 < 160 ? 50 : 25,
      axisLabel: { color: muted, fontSize: 12, formatter: '{value}%' }, splitLine: { lineStyle: { color: line, opacity: 0.7 } } },
    series,
  };
}

// The range back from now, and on past now by a fifth of it (at least six hours), so a
// forecast shows without a short range spending most of its width on the future.
const windowOf = ({ min, max }, now) => {
  const span = RANGES[rangeOf()];
  return { startValue: Math.max(min, now - span), endValue: Math.min(max, now + Math.max(6 * H, Math.min(span, 30 * D) / 5)) };
};

// `all`: every account, named as app.js names them (acct, chip); the view shows `chosen`.
export function renderUsageView(root, all, options) {
  const { now = Date.now(), refetch, request, icon } = options;
  if (!view) view = setup(root, refetch, icon);
  view.request = request;
  view.again = () => renderUsageView(root, all, options);
  const ids = [...new Set(all.map(idOf))], solo = a => ids.filter(k => k.startsWith(`${a.provider} `)).length < 2;
  view.ids = ids; view.rowsOf = k => all.filter(a => idOf(a) === k).map(rowOf); // a login picked is its rows saved
  const on = ids.filter(k => chosen.some(r => mine(k, r, ids, view.rowsOf(k))));
  // An account's series colour, the same in the menu and the charts whatever the pick: its
  // profile's, else by its place among the rest, in a colour no profile has while one is left.
  const bare = ids.filter(k => !all.find(a => idOf(a) === k).acct), free = [0, 1, 2, 3, 4, 5].filter(c => !all.some(a => a.acct?.color === c)); // six colours (style.css)
  const colorOf = a => a.acct?.color ?? (free.length ? free[bare.indexOf(idOf(a)) % free.length] : bare.indexOf(idOf(a)) % 6);
  const accounts = on.length ? all.filter(a => on.includes(idOf(a))) : all;
  // The menu, drawn as the list's account filter draws its own (accounts.js), on this view's state.
  view.picker.hidden = ids.length < 2; // one account: nothing to pick
  const menu = '<div role="group" aria-label="Account"><div class="menu-sec">Account</div>'
    + '<button type="button" class="acct-opt" data-id=""><i class="acct-dot none"></i><span>All accounts</span></button>'
    + ids.map(k => { const a = all.find(x => idOf(x) === k);
      return `<button type="button" class="acct-opt" data-id="${esc(k)}">${logo(a.provider, true)}<i class="acct-dot" style="--a:var(--acct-${colorOf(a)})"></i><span>${esc(solo(a) ? NAMES[a.provider] : nameOf(a))}</span></button>`; }).join('') + '</div>';
  // Redrawn only when the accounts change, and the picks marked in place: a click on a redrawn
  // button would read as outside the menu, and close it.
  if (view.menuHtml !== menu) view.menu.innerHTML = view.menuHtml = menu;
  view.picker.firstChild.classList.toggle('on', on.length > 0); // a pick in force shows on the button
  view.menu.querySelectorAll('[data-id]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.id ? on.includes(b.dataset.id) : !on.length)));
  view.now = now;
  fit();
  const css = getComputedStyle(document.documentElement);
  // A meter per account, window and quota, grouped by window: Codex's week and Fable's sit in Weekly.
  const byType = {}, meters = accounts.flatMap(a => (a.windows || []).map(w => {
    const [span, quota] = quotaOf(a, w);
    // A provider's only account goes unnamed: its chip says the quota, or the provider.
    const shown = solo(a) ? '' : nameOf(a), name = [shown, quota].filter(Boolean).join(' · ') || NAMES[a.provider];
    return { span, w, as_of: a.as_of, provider: a.provider, acct: idOf(a), id: JSON.stringify([idOf(a), quota]), quota, dir: a.dirs?.[0], dirs: (a.dirs || []).join(', '), who: shown, name,
      chip: shown ? a.chip : badge({ color: colorOf(a), name, tilde: nameOf(a) }, '', logo(a.provider, true)), color: css.getPropertyValue(`--acct-${colorOf(a)}`).trim(), ...teeth(w, now) };
  }));
  const accts = [...new Set(meters.map(m => m.acct))];
  // The accounts whose sessions can be told apart (openbus/spend.py), the fullest first.
  const spend = meters.filter(m => SPENDS.includes(m.provider)), top = m => Math.max(...spend.filter(x => x.acct === m.acct).map(x => x.w.pct));
  view.spenders = [...new Map(spend.filter(m => !m.quota).map(m => [m.acct, m])).values()].sort((a, b) => top(b) - top(a)); // by their plain quota's chip
  for (const m of meters) {
    const mine = [...new Set(meters.filter(x => x.acct === m.acct).map(x => x.quota))].sort(byQuota); // one line per quota, the same in every chart
    const line = mine.indexOf(m.quota), [dash, fcDash] = DASHES[line % DASHES.length];
    (byType[m.span] ||= []).push({ ...m, line, dash, fcDash });
  }
  // An account's rows together, its primary first; the rest under it (`sub`) without its chip again.
  for (const ms of Object.values(byType)) ms.sort((a, b) => accts.indexOf(a.acct) - accts.indexOf(b.acct) || a.line - b.line)
    .forEach((m, i) => { m.sub = ms[i - 1]?.acct === m.acct; });
  // Every window of every account, picked or not, so a chart the pick empties says so.
  const types = [...new Set([...all.flatMap(a => (a.windows || []).map(w => quotaOf(a, w)[0])), ...Object.keys(byType)])].sort((a, b) => order(a) - order(b) || a.localeCompare(b));
  if (types.join() !== view.types.join()) build(types);
  view.empty.hidden = types.length > 0; view.root.classList.toggle('uv-blank', !types.length);
  const times = Object.values(byType).flat().flatMap(m => [m.past[0]?.[0], m.cur[0]?.[0], m.w.resets_at]).filter(Boolean);
  // At least the days loaded, so a new account's 30d still spans 30 days; All, what there is.
  view.extent = { min: Math.min(now - (usageDays() === Infinity ? D : usageDays() * D), ...times), max: Math.max(now + 6 * H, ...times) + H };
  if (zoom) zoomTo(zoom.startValue, zoom.endValue - zoom.startValue); // within the new extent: a filter can narrow it
  // An account that cannot be read has no windows to draw; it says so rather than vanish.
  view.errs.innerHTML = accounts.filter(a => a.error).map(a => `<span class="uv-read">${a.chip || esc(who(a) || a.provider)}<span>${esc(a.error)}</span></span>`).join('');
  for (const card of view.cards) {
    card.meters = byType[card.type] || []; // none: the account filter hides every account with this window
    card.el.classList.toggle('empty', !card.meters.length);
    if (card.meters.length) // the fullest shown now, as readings change; a pick (pickBy) overrides it
      focusBy[card.type] = card.meters.reduce((a, b) => b.w.pct > a.w.pct ? b : a).id; // by its dirs: names need not be unique
    if (!isolated(card)) delete pickBy[card.type]; // a pick the account filter hid
    // An account's rows as one group (`uv-acct`), so a wrapping legend never parts a quota from its account.
    const head = `<h3>${esc(title(card.type))} <small>${esc(card.type)}</small></h3>${card.meters.map((m, i, ms) => `${m.sub ? '' : '<span class="uv-acct">'}${readout(m, now, card.type)}${ms[i + 1]?.sub ? '' : '</span>'}`).join('')
      || '<span class="uv-none">Not reported for the accounts selected</span>'}`;
    if (card.head !== head) { // against what was written: the DOM re-spells entities, and a rewrite drops focus, so it is put back
      const was = card.headEl.contains(document.activeElement) && document.activeElement.dataset.id;
      card.headEl.innerHTML = card.head = head;
      if (was) [...card.headEl.querySelectorAll('.uv-pick')].find(b => b.dataset.id === was)?.focus({ preventScroll: true }); // never pulls the page back to it
    }
    mark(card.headEl, card.type);
    // The chart in words: what the canvas shows past the heading's numbers.
    card.chartEl.setAttribute('aria-label', `${title(card.type)} usage over time. ${card.meters.map(m => `${m.name}: ${(m.w.past || []).length} earlier windows loaded, `
      + `${m.hits.length ? `${m.hits.length} hit the limit, the last ${stamp(Math.max(...m.hits))}` : 'none hit the limit'}; now ${percent(m.w.pct)}%`
      + (m.w.projected != null ? `, ${Math.round(m.w.projected)}% by the reset at this pace` : '')).join('. ')}. Plus and minus zoom, left and right arrows pan.`);
  }
  paint();
}

function setup(root, refetch, icon) {
  root.innerHTML = '<div class="uv-bar"><div class="uv-errs"></div><span class="uv-span"><span></span><span hidden> · <button type="button" class="uv-jump">By session</button></span></span></div><div class="uv-stack"></div>'
    + '<section class="uv-card uv-by" hidden><div class="uv-head"><h3>By session <small>on this machine<span role="status"></span></small></h3><span class="uv-by-accts" role="group" aria-label="Account"></span></div>'
    + '<div class="uv-chart" role="img" aria-label="Usage over time by session, its shares listed below"></div><div class="uv-tip" hidden></div><ul></ul></section>'
    // No plan, no meters: say how to get them rather than show empty charts.
    + '<p class="uv-empty" hidden>No plan limits yet. Usage charts the limits of a Claude, Codex or Google (Antigravity, Gemini CLI) plan: '
    + 'start one of those CLIs signed in with a plan (not an API key) and its meters appear here within a few minutes.</p>'
    // What the shading and the dashes mean, once under the charts.
    + '<div class="uv-key" aria-hidden="true"><span><i class="now"></i>current window</span><span><i class="was"></i><i></i>earlier windows</span><span><i class="fc"></i>forecast</span></div>';
  const v = { root, types: [], cards: [], bar: root.firstChild, span: root.querySelector('.uv-span'), stack: root.querySelector('.uv-stack'), errs: root.querySelector('.uv-errs'), empty: root.querySelector('.uv-empty') };
  const by = v.root.querySelector('.uv-by');
  v.by = { el: by, meters: [], chartEl: by.querySelector('.uv-chart'), tipEl: by.querySelector('.uv-tip'), listEl: by.querySelector('ul'), acctsEl: by.querySelector('.uv-by-accts'), sayEl: by.querySelector('[role=status]') };
  v.by.chartEl.addEventListener('pointerdown', () => { view.touched = view.by; }, true);
  v.range = segmented('Time range', Object.keys(RANGES), rangeOf(), r => {
    const more = usageDays();
    picked = r; zoom = null;
    if (usageDays() > more) refetch();
    paint();
  });
  // Which accounts to chart: the header-picker menu the list's filter uses, several at once,
  // open while picking. None ticked is all.
  v.picker = document.createElement('details');
  v.picker.className = 'header-picker uv-filter';
  v.picker.innerHTML = `<summary title="Accounts to chart" aria-label="Accounts to chart">${icon}</summary><div class="header-picker-menu"></div>`;
  v.menu = v.picker.lastChild;
  v.menu.addEventListener('click', e => {
    const k = e.target.closest('[data-id]')?.dataset.id;
    if (k == null) return;
    const its = r => mine(k, r, view.ids, view.rowsOf(k)) || rowsBy[k]?.includes(r); // dropped with every family it has saved, reported now or not
    if (!k) [chosen, rowsBy] = [[], {}];
    else if (chosen.some(its)) { chosen = chosen.filter(r => !its(r)); delete rowsBy[k]; }
    else { rowsBy[k] = view.rowsOf(k); chosen = [...new Set([...chosen, k, ...rowsBy[k]])]; } // its id too: it holds with its rows gone
    save();
    view.again();
  });
  dismissable(v.picker);
  v.bar.append(v.range, v.picker);
  root.addEventListener('click', e => {
    const acct = e.target.closest('[data-acct]')?.dataset.acct;
    if (acct) { view.byAcct = acct; paint(); return; }
    if (e.target.closest('.uv-jump')) { view.by.el.scrollIntoView({ block: 'start', behavior: 'smooth' }); return; }
    const pick = e.target.closest('.uv-pick') || (view.narrow ? e.target.closest('.uv-read')?.querySelector('.uv-pick') : null);
    if (pick) choose(pick.dataset.type, pick.dataset.id);
  });
  new MutationObserver(paint).observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
  new ResizeObserver(() => { if (root.isConnected && root.clientWidth) fit() ? view.again() : paint(); }).observe(root); // not while away: a detached view measures 0
  return v;
}

// A meter picked out, by its row or its line: the rest dim, and its account's sessions show, in view.
function choose(type, id) {
  const card = view.cards.find(c => c.type === type), m = card.meters.find(x => x.id === id);
  pickBy[type] = pickBy[type] === id ? null : id; // a second tap lets go
  mark(card.headEl, type);
  const spends = pickBy[type] && view.spenders.some(s => s.acct === m?.acct);
  if (spends) view.byAcct = m.acct;
  paint().then(() => spends && view.by.el.scrollIntoView({ block: 'nearest', behavior: 'smooth' }));
}

// A phone's layout below NARROW; crossing it starts the zoom over, as the layout changes.
function fit() {
  if (!view.root.clientWidth) return false;
  const narrow = view.root.clientWidth < NARROW, crossed = view.narrow != null && narrow !== view.narrow;
  if (crossed) zoom = null;
  view.narrow = narrow;
  return crossed; // the headings change too (readout), so they are redrawn
}

const shut = c => { clearTimeout(c?.wait); c?.sized?.disconnect(); c?.chart?.dispose(); };
function build(types) {
  view.chart = null;
  view.cards.forEach(shut);
  view.types = types;
  view.cards = types.map(type => {
    const el = document.createElement('section');
    el.className = 'uv-card';
    el.innerHTML = '<div class="uv-head"></div><div class="uv-chart" role="img" tabindex="0"></div><div class="uv-tip" hidden></div>';
    const card = { type, el, headEl: el.firstChild, chartEl: el.children[1], tipEl: el.lastChild };
    card.chartEl.addEventListener('keydown', keys);
    for (const ev of ['pointerdown', 'pointerenter']) card.chartEl.addEventListener(ev, () => { view.touched = card; }, true); // capture: before echarts moves the line; a mouse's hover too
    return card;
  });
  view.stack.replaceChildren(...view.cards.map(c => c.el));
}

// The keyboard's zoom and pan, as the Activity chart's: + and − halve and double the span
// about its middle, the arrows move it by half, all within the loaded history.
function keys(e) {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const { startValue: s, endValue: t } = zoom || windowOf(view.extent, view.now), span = t - s, mid = (s + t) / 2;
  const next = { '+': [mid - span / 4, span / 2], '=': [mid - span / 4, span / 2], '-': [mid - span, span * 2],
    ArrowLeft: [s - span / 2, span], ArrowRight: [s + span / 2, span] }[e.key];
  if (!next) return;
  e.preventDefault();
  zoomTo(...next);
  paint();
}
// The span on screen: at least an hour, within the loaded history, and starting at least an
// hour before now. Past that it would be all forecast, an empty chart: a slider dragged to the
// end once left a phone showing two days ahead and "0 hours shown".
function zoomTo(from, span) {
  const { min, max } = view.extent, width = Math.min(max - min, Math.max(H, span));
  const start = Math.max(min, Math.min(max - width, view.now - H, from));
  zoom = { startValue: start, endValue: start + width };
}

// An echarts instance on this chart's element, made once.
function init(c) {
  if (c.chart) return;
  c.chart = window.echarts.init(c.chartEl);
  c.chart.group = 'usage'; // one zoom and one hover line for every chart (echarts.connect)
  c.chart.on('datazoom', () => {
    const z = c.chart.getOption().dataZoom?.[0];
    if (!z) return; // the sessions' chart, cleared while an account loads
    zoomTo(z.startValue, z.endValue - z.startValue);
    if (zoom.startValue !== z.startValue || zoom.endValue !== z.endValue) paint(); else { spanText(); ask(view.by); } // corrected: held back from all-forecast, or to an hour
  });
  // ECharts redraws on every resize: only a real new size, not the 0 of a page left and the same size back.
  (c.sized = new ResizeObserver(([{ contentRect: r }]) => { const size = r.width && `${r.width}x${r.height}`; if (size && size !== c.size) { c.size = size; c.chart.resize(); } })).observe(c.chartEl);
  c.chart.on('updateAxisPointer', e => strip(c, e));
  // A click on a line picks its meter, as its row does (a meter's 4 series, option()). Not a phone's tap: that reads the chart.
  c.chart.on('click', ({ seriesIndex: i }) => { const m = c.meters[Math.floor(i / 4)]; if (m && !view.narrow) choose(c.type, m.id); });
}

// Which sessions spent the account's usage: stacked bars on the charts' own axis and zoom, then
// the biggest ones' shares of the span on screen. Of every model: a model's own quota (Fable)
// is a part of the account's.
const SPENDS = ['claude', 'codex'], TOP = 5, LISTED = 10;
const folder = path => path?.split('/').filter(Boolean).pop() || '';
const label = s => s.headless ? `${folder(s.cwd) || 'Unknown folder'}, ${s.runs} run${s.runs > 1 ? 's' : ''} with no pane` : s.title || folder(s.cwd) || 'Untitled';
function sessions(css) {
  const { by } = view, m = view.spenders.find(s => s.acct === view.byAcct) || view.spenders[0];
  by.el.hidden = !m;
  if (!m) { clearTimeout(by.wait); by.wait = by.url = null; return; } // nothing asked for an account not shown
  const accts = view.spenders.length < 2 ? '' : view.spenders.map(s => `<button type="button" class="uv-pick" data-acct="${esc(s.acct)}" aria-pressed="${s === m}" aria-label="Sessions of ${esc(s.name)}">${s.chip}</button>`).join('');
  if (by.accts !== accts) by.acctsEl.innerHTML = by.accts = accts;
  if (by.acct !== m.acct) Object.assign(by, { acct: m.acct, provider: m.provider, dir: m.dir, got: null, url: null, list: null });
  ask(by);
  const { got } = by;
  if (!got || !by.chartEl.clientWidth) { by.listEl.textContent = by.list = ''; by.chart?.clear(); return; }
  const rest = got.sessions.slice(TOP), rows = got.sessions.slice(0, TOP).map((s, i) => ({ ...s, slot: i }));
  if (rest.length) rows.push({ slot: TOP, buckets: rest[0].buckets.map((_, i) => rest.reduce((n, s) => n + s.buckets[i], 0)) });
  const line = (name, slot, n, of) => `<i class="uv-dot" style="background:var(--sess-${slot})"></i> <span>${esc(name)}</span> <b>${Math.round(n / of * 100)}%</b>`;
  const more = got.sessions.slice(LISTED), listed = got.sessions.slice(0, LISTED).map((s, i) => [s, label(s), Math.min(i, TOP)]);
  if (more.length) listed.push([{}, `${more.length} more`, TOP, more.reduce((n, s) => n + s.total, 0)]);
  const list = listed.map(([s, name, slot, n = s.total]) => `<li><a${s.pane ? ` href="#pane=${encodeURIComponent(s.pane)}"` : ''}>${line(name, slot, n, got.total)}</a></li>`).join('');
  if (by.list !== list) by.listEl.innerHTML = by.list = list; // a rewrite drops focus
  by.read = t => {
    const i = Math.floor((t - got.start) / got.bucket_ms), its = rows.filter(r => r.buckets[i]), all = its.reduce((n, r) => n + r.buckets[i], 0);
    return its.map(r => line(r.slot < TOP ? label(r) : 'Other', r.slot, r.buckets[i], all));
  };
  init(by);
  by.tipEl.style.top = `${by.chartEl.offsetTop}px`;
  const opt = option(by, view.extent, view.now, false, css);
  by.chart.setOption({ ...opt, grid: { ...opt.grid, top: 8 }, yAxis: { type: 'value', show: false },
    tooltip: { ...opt.tooltip, formatter: ([{ axisValue: t }]) => [`<b>${stamp(t)}</b>`, ...by.read(t)].join('<br>') },
    series: rows.map(r => ({ type: 'bar', stack: 'sessions', barCategoryGap: '20%', itemStyle: { color: css.getPropertyValue(`--sess-${r.slot}`).trim() },
      data: r.buckets.map((v, i) => [got.start + (i + 0.5) * got.bucket_ms, v]) })) }, true);
}
// Fetch the breakdown for the span on screen, to the minute, once a zoom or pan settles. The
// daemon's first read of a week of transcripts takes seconds; what is shown stays till then.
function ask(by) {
  if (!by.dir || by.el.hidden) return;
  const { startValue, endValue } = zoom || windowOf(view.extent, view.now), minute = t => Math.floor(t / 6e4) * 6e4;
  const url = `/api/usage/sessions?provider=${by.provider}&dir=${encodeURIComponent(by.dir)}&since=${minute(startValue)}&until=${minute(Math.min(endValue, view.now))}`;
  if (by.url === url) return;
  by.url = url;
  clearTimeout(by.wait);
  const mine = by.wait = setTimeout(async () => {
    const slow = setTimeout(() => { if (by.wait === mine) by.sayEl.textContent = ' · adding up…'; }, 400);
    const got = await view.request(url, {}, 6e4).catch(() => null);
    clearTimeout(slow);
    if (by.wait !== mine) return; // the span or the account moved on
    const headless = got && got.sessions.filter(s => s.headless).reduce((n, s) => n + s.total, 0) / got.total;
    by.sayEl.textContent = !got ? ' · could not be read' : !got.sessions.length ? ' · none in this range' : headless >= 0.005 ? ` · ${Math.round(headless * 100)}% with no pane` : '';
    if (!got) { by.url = null; return; } // the next redraw asks again
    by.got = got;
    paint();
  }, 250);
}

// Draw every chart: stacked to fill the view, or on a phone stacked to scroll, each its own height.
let painting = null;
async function paint() {
  if (view) view.by.el.hidden = !view.types.length; // no meters: no shares
  if (!view?.types.length) return;
  const narrow = view.narrow;
  view.range.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b.textContent === rangeOf())));
  view.stack.style.gridTemplateRows = narrow ? '' : view.cards.map(c => c.meters?.length ? '1fr' : 'auto').join(' '); // an emptied chart is its one line
  let echarts;
  try { echarts = await (painting ||= load('echarts', 'vendor/echarts.min.js')); } catch { painting = null; view.stack.textContent = 'Chart unavailable. Reload to retry.'; return; }
  const css = getComputedStyle(document.documentElement), on = view.cards.filter(c => c.chartEl.clientWidth);
  for (const c of on) {
    init(c);
    c.el.classList.toggle('slid', c === on[on.length - 1]); // the slider's chart: a phone gives it the room
    c.tipEl.style.top = `${c.chartEl.offsetTop}px`;
    // How it moves, as the layout has it: a phone's drag scrolls the page, so it zooms by the range and the slider.
    c.chartEl.title = `${narrow ? 'Pick a range above, or drag the slider under the last chart' : 'Scroll to zoom, drag to pan'}; touch or hover for the exact %. Keyboard: + or − to zoom, arrows to pan.`;
    c.chart.setOption(option(c, view.extent, view.now, c === on[on.length - 1], css), true); // the observer above resizes it
  }
  sessions(css);
  echarts.connect('usage');
  spanText();
}

// The range in words, beside its control: the dates shown, and how far back that is.
function spanText() {
  const { startValue: s, endValue: e } = zoom || windowOf(view.extent, view.now), short = e - s < 2 * D;
  const when = t => short ? `${day(t)}, ${new Date(t).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}` : day(t);
  const back = Math.max(0, Math.min(e, view.now) - s), n = back >= 1.5 * D ? `${Math.round(back / D)} days` : `${Math.round(back / H)} hours`;
  view.span.firstChild.innerHTML = `<b>${when(s)} – ${when(e)}</b> · ${zoom ? `${n} shown` : SPAN[rangeOf()]}`;
  view.span.lastChild.hidden = view.by.el.hidden; // the link down to it, below the charts, a phone's screen or two away; kept, so it keeps focus
}
