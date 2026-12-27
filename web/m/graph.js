// The Fleet graph (#view=graph, docs/design/fleet-graph.md): every pane a node on a canvas
// you pan, pinch and zoom, its running sub-agents as satellites, grouped by a lens (Session,
// Account, Repo / dir, Worktree, Tool / model) whose hubs fold. Switching lens glides each
// node to its new place; a poll that changes nothing structural only recolours, and one that
// adds a pane eases it in from its hub, so live updates never jump the layout.
import { AGENTS } from './agents.js';
import { STATES, stateOf, segmented } from './atlas.js';
import { esc, paneName, paneHeadline, records, since, shownAt, home, modelProvider } from './pane-model.js';
import * as hist from './history-graph.js';
import { dismissable } from './header-picker.js';

const LENSES = [['session', 'Session'], ['account', 'Account'], ['repo', 'Repo / dir'], ['worktree', 'Worktree'], ['tool', 'Tool / model']];
const LEGEND = {
  session: 'A ring is a tmux session, coloured by its panes’ states. Tap a ring to fold it.',
  account: 'The account each agent runs under. Shells, and agents with their own login, apart.',
  repo: 'Repository, then the directory the pane works in.',
  worktree: 'Panes in one git worktree share a ring. Amber: two agents busy in one checkout.',
  tool: 'Tool, then model.',
};
const K_MIN = 0.05; // the farthest zoom out, Fit's and the user's alike
const MAX_SUBS = 8; // satellites drawn per pane; the popover still counts them all
const motion = () => !matchMedia('(prefers-reduced-motion: reduce)').matches;
const phone = () => matchMedia('(max-width: 699px), (max-height: 500px)').matches; // a phone in landscape too, as style.css
const busy = s => s === 1 || s === 4 || s === 5;
const frac = x => x - Math.floor(x), hash = i => frac(Math.sin(i * 127.1 + 311.7) * 43758.5453);
const costOf = p => (String(p.cost || '').match(/\d[\d,]*(\.\d+)?/g) || []).reduce((t, x) => t + parseFloat(x.replace(/,/g, '')), 0); // "$0.09 (+$0.18) (sub)" is $0.27
const ageOf = p => Math.max(0, Date.now() / 1000 - (shownAt(p) || Date.now() / 1000)); // the age the list's "idle 3d" shows
const fade = p => { const a = ageOf(p); return a < 600 ? 1 : a < 3600 ? 0.8 : a < 86400 ? 0.6 : 0.42; }; // idle recedes with age: fresh, an hour, a day, older
const cut = (t, n) => { t = String(t || '').replace(/\s+/g, ' ').trim(); return t.length > n ? `${t.slice(0, n - 1)}…` : t; };
const tokens = t => { const m = /([\d.]+)\s*([km]?)/i.exec(String(t || '')); return m ? m[1] * ({ k: 1e3, m: 1e6 }[m[2].toLowerCase()] || 1) : 0; };
const MAX_PARTS = 2400; // particles a frame, at most
// Idle within, picked in the card's heading and the view's filter menu (app.js), per device:
// a pane idle longer is left out, so a fleet of months-old shells doesn't bury the live work.
const IDLE_KEY = 'tmuxrc-graph-idle-within', IDLE_DAYS = { '1d': 1, '3d': 3, '7d': 7, All: Infinity };
export const IDLE_PICKS = Object.keys(IDLE_DAYS);
let within = '3d';
try { within = IDLE_DAYS[localStorage.getItem(IDLE_KEY)] ? localStorage.getItem(IDLE_KEY) : within; } catch {}
export const idleWithin = v => { if (v) { within = v; try { localStorage.setItem(IDLE_KEY, v); } catch {} } return within; };
// Live (the panes now) or History (your sessions, history-graph.js), and History's range, per device.
const kept = (key, ok, fallback) => { try { const v = localStorage.getItem(key); return ok.includes(v) ? v : fallback; } catch { return fallback; } };
const keep = (key, v) => { try { localStorage.setItem(key, v); } catch {} return v; };
let mode = kept('tmuxrc-graph-mode', ['Live', 'History'], 'Live'), days = kept('tmuxrc-graph-days', IDLE_PICKS, '7d');
// What the sessions picture's top row breaks down by: one or more of who, account and tool.
let top = (() => { try { const v = (localStorage.getItem('tmuxrc-graph-top') || '').split(',').filter(d => hist.TOPS.some(t => t[0] === d)); return v.length ? v : ['who']; } catch { return ['who']; } })();
// The top-row menu: a checkbox per dimension, staying open while several are ticked; the last
// one ticked cannot be unticked. One per picture (card and view), kept as each redraws.
function topMenu(redraw) {
  const menu = el('details', 'fg-top', `<summary></summary><div class="fg-top-menu">${hist.TOPS.map(([v, t]) => `<label><input type="checkbox" value="${v}"> ${t}</label>`).join('')}</div>`);
  const boxes = [...menu.querySelectorAll('input')];
  menu.onclick = e => e.stopPropagation(); // a tick stays in it, never opening the view
  menu.onchange = e => {
    const on = boxes.filter(b => b.checked).map(b => b.value);
    if (!on.length) { e.target.checked = true; return; } // the row always shows something
    top = on; keep('tmuxrc-graph-top', on.join(',')); redraw();
  };
  menu.sync = () => {
    boxes.forEach(b => { b.checked = top.includes(b.value); b.disabled = top.length === 1 && b.checked; });
    menu.firstChild.textContent = `Top: ${top.map(d => hist.TOPS.find(t => t[0] === d)[1].replace(' started', '')).join(' + ')}`;
  };
  dismissable(menu); // Escape, a tap elsewhere or a resize closes it, as every menu here
  return menu;
}
let group = kept('tmuxrc-graph-group', hist.GROUPS.map(g => g[0]), 'repo'); // and how it groups its circles
// Each mode drawn as the radial or as the sessions picture, Live as the radial and History as
// the picture until picked otherwise.
const STYLES = [['Radial', 'Radial'], ['Sessions', 'Sessions']];
const styles = { Live: kept('tmuxrc-graph-style-live', ['Radial', 'Sessions'], 'Radial'), History: kept('tmuxrc-graph-style-history', ['Radial', 'Sessions'], 'Sessions') };
const style = () => styles[mode];
// The mode switch and the range menu, one pair for the card and one for the view. The menu means
// "panes idle within" in Live and "sessions from the last" in History, and its second group
// picks the style, so the card gains no row for it. A tap stays put.
function modeControls(redraw) {
  const seg = segmented('Graph mode', ['Live', 'History'], mode, v => { mode = keep('tmuxrc-graph-mode', v); redraw(); });
  const range = el('select', 'atlas-range'), when = el('optgroup'), drawn = el('optgroup');
  when.label = 'Range'; drawn.label = 'Draw as';
  IDLE_PICKS.forEach(v => when.append(new Option(v === 'All' ? 'All' : `${v.slice(0, -1)} day${v === '1d' ? '' : 's'}`, v)));
  STYLES.forEach(([v, t]) => drawn.append(new Option(t, `style:${v}`)));
  range.append(when, drawn);
  range.onchange = () => {
    const v = range.value;
    if (v.startsWith('style:')) styles[mode] = keep(`tmuxrc-graph-style-${mode.toLowerCase()}`, v.slice(6));
    else if (mode === 'Live') idleWithin(v); else days = keep('tmuxrc-graph-days', v);
    redraw();
  };
  for (const c of [seg, range]) c.onclick = e => e.stopPropagation();
  return { nodes: [seg, range], sync() {
    seg.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b.textContent === mode)));
    range.value = mode === 'Live' ? within : days; // the menu shows its range; the style is what is drawn
    drawn.querySelectorAll('option').forEach(o => { o.textContent = `${o.value.slice(6) === style() ? '• ' : ''}${STYLES.find(x => `style:${x[0]}` === o.value)[1]}`; }); // the one drawn, marked
    range.ariaLabel = `${mode === 'Live' ? 'Show panes idle within' : 'Sessions from the last'}, and how to draw them`;
  } };
}
// The panes now as sessions, for the sessions picture: a pane is a session you started, sized by
// the context it has used and coloured by its state; its working sub-agents are pale sessions
// it started.
const fill = i => idle(i) ? 'var(--muted)' : `var(--chart-s${i})`;
const fromPanes = (panes, ctx) => { let at = 0; return { areas: [], links: [], sessions: panes.flatMap(p => {
  const dir = ctx.owner(p.pane_id)?.dir || '', about = `${[STATES[paneState(p)], p.context_pct != null && `${p.context_pct}% context`].filter(Boolean).join(' · ')}`;
  const base = { area: p.worktree?.repo || home(p.cwd || '').split('/').pop() || 'no folder', tool: p.tool || 'shell', branch: p.worktree?.branch || '', last: shownAt(p) || 0,
    runs: 1, messages: 0, account: dir.split('/').pop().replace(/^\./, '') || (agent(p) ? 'Own login' : 'No agent'), account_dir: dir };
  // The size is only for layout: a pane's card says its context and state (`about`), never bytes.
  const mine = [{ ...base, id: p.pane_id, title: paneName(p), steered: true, parent: -1, size: 2e4 * 2 ** ((Number.isFinite(Number(p.context_pct ?? NaN)) ? Number(p.context_pct) : 20) / 10), fill: fill(paneState(p)), about },
    ...Array.from({ length: subsOf(p) }, (_, j) => ({ ...base, id: `${p.pane_id}/${j}`, title: '', steered: false, parent: at, size: 4e4, fill: fill(subState(subsList(p)[j])), about: 'A sub-agent, at work in its pane' }))];
  at += mine.length;
  return mine;
}) }; };
// What a picture draws: Live's panes, or History's sessions scoped by the app's filters as the
// panes are, as panes for the radial or as sessions for the picture. History with nothing to
// draw yet (loading, empty, failed) says so on the picture's stage whatever the style.
function source(panes, ctx, redraw) {
  if (mode === 'Live') { const shown = recent(panes); return { shown, radial: style() === 'Radial', data: style() === 'Sessions' && hist.regroup(fromPanes(shown, ctx), group === 'repo' ? 'repo' : group) }; }
  // Radial History draws the sessions you typed into; with none in range, the picture says so.
  const raw = hist.load(days, redraw), data = raw && hist.scoped(raw, ctx.filters?.() || {}), radial = style() === 'Radial' && !!data?.sessions.some(s => s.steered);
  if (radial && !asPanes.has(data)) asPanes.set(data, hist.asPanes(data)); // one set of pane objects per answer: the radial keeps its places
  const why = style() === 'Radial' && data?.sessions.length && !radial ? 'None you typed into in this range for the radial to draw: draw as Sessions to see your agents’.' : '';
  return { raw, data: data && !radial ? hist.regroup(data, group) : data, shown: radial ? asPanes.get(data) : [], radial, why };
}
const asPanes = new WeakMap();
const LIVE_KEY = 'Circle: a pane, coloured by its state, sized by the context it has used; pale: a sub-agent it runs.';
// Details' key for Live drawn as sessions: the circles' colours are the states.
const liveKey = () => `<p>${LIVE_KEY}</p><div class="fg-key">${[1, 0, 6, 2, 4, 5].map(i => `<span><i style="background:${fill(i)}"></i>${STATES[i]}</span>`).join('')}</div>`;
const el = (tag, cls = '', html = '') => Object.assign(document.createElement(tag), { className: cls, innerHTML: html });
const agent = p => p.tool && p.tool !== 'shell';
// Every sub-agent not finished or idle, waiting ones too (the sidebar lists only the busy):
// a parent waiting on six background agents should show six. `agents` is the backend's busy
// count, which can exceed the busy rows listed: the shortfall is busy workers off the roster. A satellite takes its state's colour.
const subsList = p => agent(p) ? records(p.subagents).filter(a => !['done', 'idle'].includes(a.state)) : [];
const subCount = p => { const l = subsList(p), busy = l.filter(a => a.state === 'running' || a.state === 'compacting').length; return agent(p) ? l.length + Math.max(0, (Number(p.agents) || 0) - busy) : 0; };
const subsOf = p => Math.min(MAX_SUBS, subCount(p));
const ACTIVE = { running: 1, compacting: 1, waiting: 1 };
const idle = s => s === 2 || s === 3; // drawn as the legend's grey Idle (ring)
// A pane whose sub-agents are at work is not idle, whatever its own prompt shows: it is waiting on them.
const paneState = p => { const s = stateOf(p); return idle(s) && agent(p) && (subsList(p).some(a => ACTIVE[a.state]) || Number(p.agents) > 0) ? 5 : s; };
// The panes drawn: every one at work or asking, the idle only within the pick. A hub is built from its panes, so an all-hidden one goes too.
export const recent = panes => panes.filter(p => !idle(paneState(p)) || ageOf(p) < IDLE_DAYS[within] * 86400);
const subState = a => a ? { running: 1, compacting: 4, waiting: 5, quota_blocked: 6 }[a.state] ?? 3 : 1; // one counted, not listed, is a busy one
// A path segment is its label, or [identity, label] where two hubs could share a label: two
// clones on the same branch, two accounts given one name.
// Where a pane sits: its repository (the daemon's worktree scan, /api/state's `worktree`) and
// the directories below the worktree's root, else the folder it is in.
const below = ({ cwd = '', worktree: w }) => cwd.startsWith(`${w.path}/`) ? cwd.slice(w.path.length + 1).split('/') : [];
const outside = p => ['no repository', home(p.cwd || '') || 'unknown'];
const PATHS = {
  session: p => [p.session || 'no session'],
  account: (p, owner) => { const a = owner(p.pane_id); return [a ? [a.dir, a.name] : p.account_dir ? [p.account_dir, p.account] : agent(p) ? 'Own login' : 'No agent']; }, // a History session brings its own
  repo: p => p.worktree ? [[p.worktree.key, p.worktree.repo], ...below(p)] : outside(p),
  worktree: ({ worktree: w, ...p }) => w ? [[w.key, w.repo], [w.path, w.branch || w.path.split('/').pop()]] : outside(p),
  tool: p => [AGENTS[p.tool]?.label || (p.tool === 'shell' ? 'Shell' : p.tool) || 'Other', p.model],
};
// The app's tokens as the graph sees them.
function colors(box) {
  const cs = getComputedStyle(box), v = n => cs.getPropertyValue(n).trim();
  return { s: STATES.map((_, i) => v(`--chart-s${i}`)), acct: [0, 1, 2, 3, 4, 5].map(i => v(`--acct-${i}`)), fg: v('--fg'), muted: v('--muted'), line: v('--line'),
    surface: v('--surface'), amber: v('--amber'), accent: v('--accent'), font: cs.fontFamily, mono: v('--mono'), dark: v('color-scheme') !== 'light' }; // amber, accent: state colours safe for text
}
// Idle reads as a quiet grey ring, not the chart's near-invisible idle fill.
const ring = (C, s) => idle(s) ? C.muted : C.s[s];

// The graph on `box`. `mini` is the Dashboard card's: no labels but the hubs', no input.
// ctx: { icon, logos, open(paneId), owner(paneId) -> account profile, onChange() }.
export function fleetGraph(box, mini, ctx) {
  const cv = document.createElement('canvas'), dc = cv.getContext('2d');
  box.append(cv);
  let W = 0, H = 0, C = null, theme = null, hover = null, sel = null, raf = 0, lens = 'session', model = null, anim = null, panes = [], pop = null, flowed = false;
  let listNodes = () => {}, touched = false, roomAt = null; // touched: panned or zoomed since the last fit // the full view's node buttons (below)
  const PAD = mini ? 52 : 60, view = { k: 1, x: 0, y: 0 }, collapsed = new Set(), imgs = {}, cache = new Map();
  // The renderer's: glow sprites, the ground, the particle budget and what a draw costs (ms).
  const sprites = new Map(), spacing = 'letterSpacing' in dc, TAIL = [0, 1, 2, 3, 4, 5].map(() => new Float32Array(4 * MAX_PARTS)), HEAD = new Float32Array(4 * MAX_PARTS), tn = [0, 0, 0, 0, 0, 0];
  let bg = null, budget = 1, cost = 3, particles = 0;
  // Nodes keep their identity across lenses and polls, so a pane glides to its new place.
  const node = (id, init) => { let n = cache.get(id); if (!n) cache.set(id, n = { id, x: NaN, y: NaN, ...init() }); return n; };
  const paneNode = p => Object.assign(node(p.pane_id, () => ({ kind: 'pane' })), { p, r: mini ? 11 : p.context_pct == null ? 8 : 7 + 9 * p.context_pct / 100 }); // its size: the context it has used
  const subNodes = pn => Array.from({ length: subsOf(pn.p) }, (_, j) => Object.assign(node(`${pn.id}/${j}`, () => ({ kind: 'sub' })), { parent: pn, a: subsList(pn.p)[j] })).map(x => Object.assign(x, { r: !x.a || ACTIVE[x.a.state] ? Math.max(5, x.parent.r * 0.6) : 3.5 }));
  const stateOf_ = n => n.kind === 'pane' ? paneState(n.p) : n.kind === 'sub' ? subState(n.a) : null;
  const logo = src => { if (src && !imgs[src]) { const i = imgs[src] = new Image(); i.onload = () => draw(); i.src = src; } return imgs[src]; };
  // A Tool hub wears its tool's logo; a model hub its vendor's, only under a tool that drives any vendor's (pane-model's model badge).
  const hubLogo = n => lens === 'tool' && (n.depth === 1 ? ctx.logos[n.panes[0].tool] : modelProvider(n.panes[0])?.[1]);

  // A lens is a tree: the root, a hub per path segment, then the panes and their satellites.
  function build() {
    const root = node('root', () => ({ kind: 'root', r: mini ? 22 : 30 })), nodes = [root], edges = [], groups = new Map();
    root.children = [];
    for (const p of panes) {
      let up = root, key = `g:${lens}`;
      PATHS[lens](p, ctx.owner).filter(Boolean).forEach((part, d) => {
        const [id, seg] = Array.isArray(part) ? part : [part, part];
        key += `/${encodeURIComponent(id)}`; // a key can hold slashes; segments must not merge
        let g = groups.get(key);
        if (!g) { g = Object.assign(node(key, () => ({ kind: 'group', depth: d + 1, r: d ? 11 : 16 })), { label: seg, children: [], panes: [], up }); groups.set(key, g); up.children.push(g); nodes.push(g); }
        g.panes.push(p); up = g;
      });
      const pn = paneNode(p);
      pn.up = up; pn.children = []; up.children.push(pn); nodes.push(pn);
      (pn.subs = subNodes(pn)).forEach(s => { s.up = pn; nodes.push(s); }); // kept: layout and draw read them, never rebuild them
    }
    // Worktree lens: a checkout with two agents busy in it is where edits collide.
    for (const g of groups.values()) {
      g.busy = g.panes.filter(p => busy(paneState(p))).length; g.subs = g.panes.reduce((t, p) => t + subCount(p), 0); g.need = g.panes.filter(p => paneState(p) === 0).length;
      g.warn = lens === 'worktree' && g.depth === 2 && g.panes.filter(p => p.worktree && agent(p) && busy(paneState(p))).length > 1; // a real checkout, not a folder
    }
    const hidden = n => { for (let u = n.up; u; u = u.up) if (collapsed.has(u.id)) return true; return false; };
    const vis = nodes.filter(n => !hidden(n));
    vis.forEach(n => { if (n.up) edges.push({ a: n.up, b: n }); });
    const live = new Set(nodes.map(n => n.id));
    for (const id of cache.keys()) if (!live.has(id)) cache.delete(id); // gone panes, other lenses' hubs
    return { root, nodes: vis, edges, sig: `${lens}|${vis.map(n => `${n.id}<${n.up?.id}`).join()}` }; // a move between hubs is a change
  }
  // Leaves (panes, folded hubs) share the circle by slot, with a gap between groups.
  function layout({ root }) {
    let s = 0, D = 0;
    const walk = n => {
      if (n.kind === 'group') D = Math.max(D, n.depth);
      if (n.kind === 'pane' || collapsed.has(n.id) || !n.children.length) { n.slot = s++; return [n.slot, n.slot]; } // a leaf, an empty fleet's root too
      let lo = Infinity, hi = -Infinity;
      n.children.forEach((c, i) => { if (i) s += n.kind === 'root' ? 1.4 : 0.6; const [a, b] = walk(c); lo = Math.min(lo, a); hi = Math.max(hi, b); });
      n.slot = (lo + hi) / 2;
      return [lo, hi];
    };
    walk(root); s += 1.4;
    const RL = Math.max(120 * (D + 1), s * 30 / (2 * Math.PI)), ang = slot => -Math.PI / 2 + (slot + 0.5) / s * 2 * Math.PI;
    // An ellipse shaped like the room Fit frames it in (padding included), so a tall phone fills.
    const { w, h } = room(), ax = Math.max(1, Math.min(mini ? 2.6 : 1.35, w / h || 1)), ay = Math.max(1, Math.min(2, ((h / w || 1) * (2 * RL * ax + 2 * PAD) - 2 * PAD) / (2 * RL)));
    const place = (n, d) => {
      const a = ang(n.slot), r = n.kind === 'root' ? 0 : n.kind === 'pane' ? RL : RL * d / (D + 0.6);
      Object.assign(n, { tx: r * Math.cos(a) * ax, ty: r * Math.sin(a) * ay, out: a });
      if (n.kind === 'pane') n.subs.forEach((x, m, all) => { const c = a + (m - (all.length - 1) / 2) * 0.55, d = n.r + x.r + 26; Object.assign(x, { tx: n.tx + d * Math.cos(c), ty: n.ty + d * Math.sin(c), out: c }); });
      if (!collapsed.has(n.id)) (n.children || []).forEach(c => place(c, d + 1));
    };
    place(root, 0);
    listNodes();
  }
  const rad = n => n.kind === 'sub' ? (n.r < 5 ? Math.max(n.r, 2.5 / view.k) : Math.max(n.r, 0.6 * rad(n.parent), 3.5 / view.k)) // a working one stays six tenths of its pane
    : Math.max(n.r, (n.kind === 'group' ? 7 : n.kind === 'root' ? (mini ? 14 : 20) * 1.04 : 4.5) / view.k); // the hub's as drawn, breathing included
  function near(n) { // what a hovered or selected node lights: itself, its edges, a hub's subtree
    if (!n || n.kind === 'root') return null;
    const s = new Set([n.id]), down = x => (x.children || []).forEach(c => { s.add(c.id); down(c); });
    model.edges.forEach(e => { if (e.a === n) s.add(e.b.id); if (e.b === n) s.add(e.a.id); });
    if (n.kind === 'group') down(n);
    if (n.kind === 'pane') n.subs.forEach(x => s.add(x.id));
    return s;
  }

  // A soft round glow, drawn once per colour and stamped with drawImage: far cheaper than
  // shadowBlur or a gradient per particle. `hot` gives it a white-hot centre.
  function sprite(color, hot) {
    let s = sprites.get(color + hot);
    if (!s) {
      s = Object.assign(document.createElement('canvas'), { width: 64, height: 64 });
      const g = s.getContext('2d'), r = g.createRadialGradient(32, 32, 0, 32, 32, 32);
      if (hot) r.addColorStop(0, C.dark ? '#fffaf0' : color);
      r.addColorStop(hot ? 0.18 : 0, color); r.addColorStop(hot ? 0.45 : 0.35, color + (C.dark ? '55' : '33')); r.addColorStop(1, `${color}00`);
      g.fillStyle = r; g.fillRect(0, 0, 64, 64);
      sprites.set(color + hot, s);
    }
    return s;
  }
  const stamp = (s, x, y, size, a) => { dc.globalAlpha = a; dc.drawImage(s, x - size / 2, y - size / 2, size, size); };
  // The ground, drawn once per size and theme: the surface, a glow around the hub, a faint dot grid.
  function ground(dpr) {
    const key = `${W}|${H}|${dpr}|${theme}`;
    if (bg?._key === key) return bg;
    bg = Object.assign(document.createElement('canvas'), { width: Math.round(W * dpr), height: Math.round(H * dpr), _key: key });
    const g = bg.getContext('2d'), r = g.createRadialGradient(W / 2, H * 0.48, 0, W / 2, H * 0.48, Math.hypot(W, H) * 0.62);
    g.scale(dpr, dpr); r.addColorStop(0, `${C.s[1]}${C.dark ? '14' : '0d'}`); r.addColorStop(0.6, `${C.s[1]}00`);
    g.fillStyle = C.surface; g.fillRect(0, 0, W, H); g.fillStyle = r; g.fillRect(0, 0, W, H);
    g.fillStyle = C.dark ? 'rgba(140,165,220,0.07)' : 'rgba(40,60,50,0.07)';
    for (let x = 16; x < W; x += 28) for (let y = 16; y < H; y += 28) g.fillRect(x, y, 1, 1);
    return bg;
  }
  // An edge is a cubic curve: it leaves the parent turned a little (one consistent swirl, so the
  // fleet reads as a galaxy, not a sea urchin) and arrives along the child's outward direction.
  function curve(e) {
    const { a, b } = e, dx = b.x - a.x, dy = b.y - a.y, L = Math.hypot(dx, dy) || 1;
    const ox = Math.cos(b.out || 0), oy = Math.sin(b.out || 0), sw = b.kind === 'sub' ? 0 : 0.55, cs = Math.cos(sw), sn = Math.sin(sw), c = e.c ||= new Float32Array(8);
    c[0] = a.x; c[1] = a.y; c[2] = a.x + (dx * cs - dy * sn) * 0.36; c[3] = a.y + (dx * sn + dy * cs) * 0.36;
    c[4] = b.x - ox * L * 0.36; c[5] = b.y - oy * L * 0.36; c[6] = b.x; c[7] = b.y;
    return c;
  }
  let PX = 0, PY = 0, NX = 0, NY = 0; // the last bz() point and its unit normal
  function bz(c, t) {
    const u = 1 - t, w0 = u * u * u, w1 = 3 * u * u * t, w2 = 3 * u * t * t, w3 = t * t * t;
    PX = w0 * c[0] + w1 * c[2] + w2 * c[4] + w3 * c[6]; PY = w0 * c[1] + w1 * c[3] + w2 * c[5] + w3 * c[7];
    const dx = u * u * (c[2] - c[0]) + 2 * u * t * (c[4] - c[2]) + t * t * (c[6] - c[4]), dy = u * u * (c[3] - c[1]) + 2 * u * t * (c[5] - c[3]) + t * t * (c[7] - c[5]);
    const l = Math.hypot(dx, dy) || 1; NX = -dy / l; NY = dx / l;
  }
  const path = c => { dc.beginPath(); dc.moveTo(c[0], c[1]); dc.bezierCurveTo(c[2], c[3], c[4], c[5], c[6], c[7]); dc.stroke(); };
  const disc = (x, y, r) => { dc.beginPath(); dc.arc(x, y, r, 0, 7); };
  // A logo in a node's disc, once loaded and big enough to read; false leaves the node its dot.
  const mark = (src, n, r, a) => { const img = logo(src); if (!img?.complete || !img.naturalWidth || r * view.k <= 8) return false;
    dc.globalAlpha = a; dc.save(); disc(n.x, n.y, r * 0.72); dc.clip(); dc.drawImage(img, n.x - r * 0.72, n.y - r * 0.72, r * 1.44, r * 1.44); dc.restore(); return true; };

  function draw(now = performance.now()) {
    if (!model || !W || !box.isConnected) return; // a view off the page has no palette to read
    const t0 = performance.now();
    if (theme !== document.documentElement.className || !C?.fg) { theme = document.documentElement.className; C = colors(box); sprites.clear(); } // an empty palette is read again
    if (anim) { // a lens change, a fold, a new pane or a jump: everything glides from where it was
      const t = Math.max(0, Math.min(1, (now - anim.t0) / anim.dur)), e = t < 0.5 ? 4 * t ** 3 : 1 - (-2 * t + 2) ** 3 / 2;
      model.nodes.forEach(n => { n.x = n.fx + (n.tx - n.fx) * e; n.y = n.fy + (n.ty - n.fy) * e; n.alpha = n.fresh ? e : 1; });
      Object.assign(view, { k: anim.v0.k + (anim.v1.k - anim.v0.k) * e, x: anim.v0.x + (anim.v1.x - anim.v0.x) * e, y: anim.v0.y + (anim.v1.y - anim.v0.y) * e });
      if (t >= 1) { anim = null; model.nodes.forEach(n => { n.fresh = false; n.alpha = 1; }); }
    }
    const dpr = devicePixelRatio || 1, k = view.k, moving = motion(), add = C.dark ? 'lighter' : 'source-over'; // additive light only reads on a dark ground
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) Object.assign(cv, { width: Math.round(W * dpr), height: Math.round(H * dpr) }); // a resize, or another display's ratio
    dc.setTransform(1, 0, 0, 1, 0, 0); dc.globalAlpha = 1; dc.globalCompositeOperation = 'source-over';
    dc.drawImage(ground(dpr), 0, 0);
    dc.setTransform(dpr * k, 0, 0, dpr * k, dpr * view.x, dpr * view.y);
    const lit = near(hover || sel), dim = (...ids) => lit && !ids.every(i => lit.has(i)) ? 0.12 : 1;
    const font = (size, weight, track, mono) => { dc.font = `${weight} ${size / k}px ${mono ? C.mono : C.font}`; if (spacing) dc.letterSpacing = `${track / k}px`; };
    const label = (text, x, y, align, color, size, weight = 400, base = 'middle', track = 0, mono = false) => { // mono: a machine's words, as in the HUD
      font(size, weight, track, mono); dc.textAlign = align; dc.textBaseline = base;
      dc.lineJoin = 'round'; dc.lineWidth = 4 / k; dc.strokeStyle = C.surface; dc.strokeText(text, x, y); dc.fillStyle = color; dc.fillText(text, x, y);
    };
    // Words are blocks of lines ([text, colour, size, weight, track]) anchored at a node, queued
    // by rank and drawn after every mark, most wanted first: the selection and needs you (always
    // drawn), hub names, hub sums, working panes, the rest. A block stays inside the canvas, cut
    // to its width and slid in from an edge while its anchor is on screen; one that would land
    // on a block already drawn, or under the HUD, is dropped, so a crowd sheds the quiet ones.
    const tags = [], tag = (rank, A, ...a) => tags.push([rank, A, a]), R0 = roomAt || room();
    const outward = (n, away, rank, A, lines) => { // words beside a node, away from its hub, or on the far side if they would cover it
      const ux = Math.cos(n.out || 0), uy = Math.sin(n.out || 0), side = Math.abs(ux) < 0.3;
      tag(rank, A, lines, n.x + ux * away, n.y + uy * away, side ? 'center' : ux > 0 ? 'left' : 'right', side ? (uy > 0 ? 'top' : 'bottom') : 'middle', n.x - ux * away);
    };
    const taken = [[0, 0, W, R0.top], [0, R0.top + R0.h, W, H], [0, 0, R0.left, H], [W - R0.right, 0, W, R0.tools]]; // the HUD's bands, and the controls' column
    // `fx`: where a pane's block goes, on the far side of its node, when sliding it in would cover the node.
    // A screen rectangle [l, t, r, b] taken for words, unless it lands on one already taken (`force` takes it anyway).
    const claim = (q, force) => { if (!force && taken.some(b => q[0] < b[2] + 4 && q[2] + 4 > b[0] && q[1] < b[3] + 2 && q[3] + 2 > b[1])) return false; taken.push(q); return true; };
    const words = (force, lines, x, y, align, vb, fx) => {
      let sx = x * k + view.x;
      const ns = (fx != null ? (x + fx) / 2 : x) * k + view.x, // the node's own place decides whether it is on screen
 sy = y * k + view.y, R = sy < R0.tools + 20 ? W - R0.right : W - 6; // beside the controls, stop short of them
      let bw = 0, bh = 0;
      for (const l of lines) {
        font(l[2], l[3], l[4] || 0, l[5]);
        let w = dc.measureText(l[0]).width * k;
        if (w > R - 6) { l[0] = cut(l[0], Math.floor(l[0].length * (R - 6) / w)); w = R - 6; }
        bw = Math.max(bw, w); bh += l[2] + 3;
      }
      const on = ns > 0 && ns < W && sy > R0.top && sy < R0.top + R0.h; // its node is in view, not off the canvas or under the HUD
      if (on && fx != null && (align === 'left' ? R - bw < ns : align === 'right' && 6 + bw > ns)) { x = fx; sx = x * k + view.x; align = align === 'left' ? 'right' : 'left'; } // slid in, it would cover its node
      let L = align === 'center' ? sx - bw / 2 : align === 'left' ? sx : sx - bw;
      const T0 = vb === 'top' ? sy : vb === 'bottom' ? sy - bh : sy - bh / 2, T = on ? Math.max(R0.top, Math.min(R0.top + R0.h - bh, T0)) : T0, dx = on ? Math.max(6, Math.min(R - bw, L)) - L : 0;
      L += dx;
      if (!claim([L, T, L + bw, T + bh], force)) return;
      let ly = (T - view.y) / k;
      for (const [t, c, z, w, tr, m] of lines) { label(t, x + dx / k, ly, align, c, z, w, 'top', tr, m); ly += (z + 3) / k; }
      return true;
    };
    const zs = Math.min(2, Math.max(0.55, k)) / k; // a particle grows a little with zoom, and never vanishes
    let parts = 0, hn = 0, pulsing = false, live = false; // live: an edge with work behind it, dimmed or not
    tn.fill(0);
    dc.lineCap = 'round';

    // ---- edges, and the particle streams along the ones leading to work ----
    const verbs = [];
    for (const e of model.edges) {
      const { a, b } = e, s = stateOf_(b), c = curve(e), A = Math.min(a.alpha ?? 1, b.alpha ?? 1) * dim(a.id, b.id);
      const bn = b.kind === 'group' ? b.busy : busy(s) ? 1 : 0, need = b.kind === 'group' ? b.need > 0 : s === 0;
      const color = b.kind === 'group' ? (bn ? C.s[1] : need ? C.s[0] : C.line) : ring(C, s);
      if (bn || need) { dc.globalCompositeOperation = add; dc.globalAlpha = A * (C.dark ? 0.07 : 0.1); dc.strokeStyle = color; dc.lineWidth = (b.kind === 'group' ? 7 : 4.5) / k; path(c); dc.globalCompositeOperation = 'source-over'; }
      dc.globalAlpha = A * (bn || need ? (C.dark ? 0.42 : 0.6) : C.dark ? 0.22 : 0.4); dc.strokeStyle = bn || need ? color : C.dark ? C.line : C.muted; dc.lineWidth = (bn ? 1.1 : 0.8) / k; path(c);
      if (!mini && b.kind === 'pane' && (bn || need) && k > 0.75 && A > 0.5) verbs.push([c, b]);
      live ||= bn || need;
      if (!moving || !(bn || need) || A < 0.5) continue;
      // Density follows the work behind the edge, and a needs-you edge flows back toward you.
      // A particle is stateless: its place is a hash of its index and the time, so nothing is allocated.
      const n = Math.round((b.kind === 'group' ? Math.min(90, 18 + 14 * bn) : b.kind === 'sub' ? 8 : 20) * budget * (mini ? 0.45 : 1)), L = Math.hypot(c[6] - c[0], c[7] - c[1]) + 1;
      const period = (b.kind === 'group' ? 3600 : b.kind === 'sub' ? 1500 : 2600) * Math.max(0.6, Math.min(1.6, L / 180));
      const fan = b.kind === 'group' ? 16 : b.kind === 'sub' ? 3 : 9, inward = !bn && need, seed = b.id.length * 13.7 + b.id.charCodeAt(b.id.length - 1);
      for (let i = 0; i < n && hn < MAX_PARTS; i++) {
        const h1 = hash(seed + i), h2 = hash(seed + i * 3.1 + 7), h3 = hash(seed + i * 5.7 + 3), lane = (h3 - 0.5) * 2, wob = Math.sin(now / 650 + h1 * 30) * 1.4;
        let t = frac(now / period * (0.65 + 0.7 * h2) + h1); if (inward) t = 1 - t;
        const off = u => (1.5 + fan * u * u) * lane + wob * u; // thin at the hub, fanning out toward the work
        const t2 = Math.max(0, Math.min(1, t - (0.05 + 0.09 * h2) * (inward ? -1 : 1)));
        bz(c, t); const hx = PX + NX * off(t), hy = PY + NY * off(t);
        bz(c, t2);
        const bk = (h2 > 0.82 ? 2 : h2 > 0.45 ? 1 : 0) + (inward ? 3 : 0), T = TAIL[bk], j = tn[bk]++ * 4, m = hn++ * 4; // tails batch by brightness, and running or needs-you
        T[j] = PX + NX * off(t2); T[j + 1] = PY + NY * off(t2); T[j + 2] = hx; T[j + 3] = hy;
        HEAD[m] = hx; HEAD[m + 1] = hy; HEAD[m + 2] = Math.sin(Math.PI * t) ** 0.7 * (0.45 + 0.55 * h3); HEAD[m + 3] = (inward ? 0 : 1) + (b.kind === 'sub' ? 2 : 0);
      }
      parts += n;
    }
    if (hn) {
      dc.globalCompositeOperation = add;
      [0.16, 0.3, 0.55, 0.16, 0.3, 0.55].forEach((a, bk) => {
        if (!tn[bk]) return;
        dc.strokeStyle = C.s[bk > 2 ? 0 : 1]; dc.globalAlpha = a * (C.dark ? 1 : 1.3); dc.lineWidth = (0.6 + bk % 3 * 0.45) * zs; dc.beginPath();
        for (let i = 0; i < tn[bk] * 4; i += 4) { dc.moveTo(TAIL[bk][i], TAIL[bk][i + 1]); dc.lineTo(TAIL[bk][i + 2], TAIL[bk][i + 3]); }
        dc.stroke();
      });
      const go = sprite(C.s[1], true), wait = sprite(C.s[0], true);
      for (let i = 0; i < hn * 4; i += 4) stamp(HEAD[i + 3] % 2 ? go : wait, HEAD[i], HEAD[i + 1], (HEAD[i + 3] >= 2 ? 4 : 6.5) * zs, HEAD[i + 2]);
    }
    // ---- nodes ----
    dc.globalCompositeOperation = 'source-over';
    const breathe = moving ? 1 + 0.035 * Math.sin(now / 1100) : 1;
    for (const n of model.nodes) {
      const s = stateOf_(n), A = dim(n.id) * (n.alpha ?? 1) * (!mini && n.kind === 'pane' && s === 2 ? fade(n.p) : 1);
      if (n.kind === 'root') { // the hub: a glow, a turning tick ring, a lit core
        const R = Math.max(n.r, (mini ? 14 : 20) / k) * breathe;
        dc.globalCompositeOperation = add;
        stamp(sprite(C.s[1], false), n.x, n.y, R * 6, A * (C.dark ? 0.55 : 0.35)); stamp(sprite(C.s[1], true), n.x, n.y, R * 2.2, A * 0.9);
        dc.globalCompositeOperation = 'source-over';
        dc.globalAlpha = A * 0.5; dc.strokeStyle = C.s[1]; dc.lineWidth = 1 / k; disc(n.x, n.y, R * 1.5); dc.stroke();
        dc.globalAlpha = A * 0.35; dc.lineWidth = 5 / k; dc.setLineDash([1 / k, 7 / k]); dc.lineDashOffset = moving ? -now / 160 / k : 0; disc(n.x, n.y, R * 1.5); dc.stroke(); dc.setLineDash([]);
        const g = dc.createRadialGradient(n.x, n.y - R * 0.2, 0, n.x, n.y, R * 0.75);
        g.addColorStop(0, C.dark ? '#eafff3' : C.s[1]); g.addColorStop(0.55, C.s[1]); g.addColorStop(1, `${C.s[1]}00`);
        dc.globalAlpha = A; dc.fillStyle = g; disc(n.x, n.y, R * 0.75); dc.fill();
        dc.globalAlpha = A * 0.9; dc.lineWidth = 1.4 / k; disc(n.x, n.y, R); dc.stroke();
        if (!mini && k > 0.5) tag(2, A, [[lens === 'session' ? `TMUX · ${new Set(panes.map(p => p.session)).size} SESSIONS` : `${n.children.length} × ${LENSES.find(l => l[0] === lens)[1].toUpperCase()}`, C.fg, 12, 600, 2.4, true],
          [`${panes.length} panes · ${panes.filter(p => busy(paneState(p))).length} running`, C.muted, 10, 400, 1, true]], n.x, n.y + R * 1.5 + 9 / k, 'center', 'top'); // small: the HUD says it too
      } else if (n.kind === 'group') { // a hub ring, the share of its panes at work as an arc on it; folded, it grows and counts
        const fold = collapsed.has(n.id), r = (fold ? 1.35 : 1) * Math.max(n.r, (n.depth === 1 ? 9 : 6) / k), { busy: bn, need: nd } = n, tot = n.panes.length, col = nd ? C.s[0] : bn ? C.s[1] : C.muted;
        if (bn || nd) { dc.globalCompositeOperation = add; stamp(sprite(col, false), n.x, n.y, r * 6, A * (C.dark ? 0.5 : 0.3)); dc.globalCompositeOperation = 'source-over'; }
        if (n.warn) { dc.globalAlpha = A; dc.strokeStyle = C.amber; dc.lineWidth = 1.5 / k; dc.setLineDash([4 / k, 3 / k]); disc(n.x, n.y, r + 7 / k); dc.stroke(); dc.setLineDash([]); }
        dc.globalAlpha = A; dc.fillStyle = C.surface; disc(n.x, n.y, r); dc.fill();
        dc.globalAlpha = A * (bn || nd ? 0.9 : 0.6); dc.strokeStyle = col; dc.lineWidth = 1.2 / k; dc.stroke();
        let a0 = -Math.PI / 2; dc.lineWidth = 2.6 / k; dc.globalAlpha = A;
        for (const [cnt, cc] of [[nd, C.s[0]], [bn, C.s[1]]]) if (cnt) { const a1 = a0 + cnt / tot * Math.PI * 2; dc.strokeStyle = cc; dc.beginPath(); dc.arc(n.x, n.y, r + 3 / k, a0, a1); dc.stroke(); a0 = a1; }
        if (fold) label(String(tot), n.x, n.y, 'center', C.fg, 11, 700, 'middle', 0, true);
        else if (!mark(hubLogo(n), n, r, A)) { dc.fillStyle = col; disc(n.x, n.y, r * 0.34); dc.fill(); }
        dc.globalAlpha = A;
        if (n.depth === 1) { // its name, and what it adds up to
          const cost = n.panes.reduce((t, p) => t + costOf(p), 0);
          tag(2, A, [[String(n.label).toUpperCase(), C.fg, mini ? 9.5 : 11, 600, 2]], n.x, n.y + r + 8 / k, 'center', 'top');
          const sums = [nd && `${nd} need you`, bn && `${bn} running`, n.subs && `${n.subs} sub-agent${n.subs > 1 ? 's' : ''}`, cost && `$${cost.toFixed(2)}`].filter(Boolean), line = t => [[t, nd ? C.amber : C.muted, 9.5, 400, 0, true]];
          if (!mini) { tag(nd ? 2.5 : 3, A, line(sums.join(' · ') || `${tot} idle`), n.x, n.y + r + 25 / k, 'center', 'top'); if (sums.length > 1) tags.at(-1).push(line(sums[0])); }
        } else if (!mini) tag(n.warn ? 1 : 3, A, [[n.label + (n.warn ? ' · 2 agents busy' : ''), n.warn ? C.amber : C.muted, 10, 400, 0.5, true]], n.x, n.y + r + (n.warn ? 9 : 6) / k, 'center', 'top');
      } else if (n.kind === 'pane') {
        const r = rad(n), col = ring(C, s), on = busy(s) || s === 0, p = n.p;
        if (on) { dc.globalCompositeOperation = add; stamp(sprite(col, false), n.x, n.y, r * 5, A * (C.dark ? 0.75 : 0.45)); dc.globalCompositeOperation = 'source-over'; }
        if (s === 0) { pulsing = moving; const q = moving ? frac(now / 1600) : 0.35; dc.globalAlpha = A * (1 - q) * 0.8; dc.strokeStyle = col; dc.lineWidth = 1.2 / k; disc(n.x, n.y, r + (3 + q * 12) / k); dc.stroke(); }
        dc.globalAlpha = A; dc.fillStyle = C.surface; disc(n.x, n.y, r); dc.fill();
        dc.globalAlpha = A * (on ? 1 : 0.75); dc.strokeStyle = col; dc.lineWidth = (on ? 1.6 : 1) / k; dc.stroke();
        if (!mark(ctx.logos[p.tool], n, r, A * (on ? 1 : 0.7))) { dc.globalAlpha = A * (on ? 1 : 0.8); dc.fillStyle = col; disc(n.x, n.y, r * (on ? 0.5 : 0.28)); dc.fill(); }
        if (n === sel) { // brackets, as a sight picks its target
          const q = r + 7 / k, l = 5 / k; dc.globalAlpha = 1; dc.strokeStyle = C.fg; dc.lineWidth = 1.4 / k; dc.beginPath();
          for (const [sx, sy] of [[-1, -1], [1, -1], [1, 1], [-1, 1]]) { dc.moveTo(n.x + sx * q, n.y + sy * (q - l)); dc.lineTo(n.x + sx * q, n.y + sy * q); dc.lineTo(n.x + sx * (q - l), n.y + sy * q); }
          dc.stroke();
        }
        if (!mini) paneWords(n, r, s, on, A, marks(n, r, s, on, A), outward);
      } else { // a sub-agent: a small pane of its own, lit while it works, its job and time beside it where they fit
        const r = rad(n), col = ring(C, s), on = busy(s), fa = A * (on ? 1 : 0.6);
        if (on) { dc.globalCompositeOperation = add; stamp(sprite(col, false), n.x, n.y, r * 5, fa * (C.dark ? 0.7 : 0.4)); dc.globalCompositeOperation = 'source-over'; }
        dc.globalAlpha = fa; dc.fillStyle = C.surface; disc(n.x, n.y, r); dc.fill(); dc.strokeStyle = col; dc.lineWidth = 1.3 / k; dc.stroke();
        dc.fillStyle = col; disc(n.x, n.y, r * 0.42); dc.fill();
        const close = n === hover || n === sel;
        if (!mini && n.a?.label && (close || k > 0.6)) outward(n, r + 5 / k, close ? 0 : 4.5, fa, [[[cut(n.a.label, 22), n.a.elapsed].filter(Boolean).join(' · '), on ? C.accent : C.muted, 9, 500]]);
      }
    }
    tags.sort((a, b) => a[0] - b[0]).forEach(([rank, A, a, b]) => { dc.globalAlpha = A; if (!words(rank < 2, ...a) && b) words(false, b, ...a.slice(1)); }); // b: a shorter say, where the long one has no room
    // Last, what each running pane is doing, along its edge, where the edge and the words around it leave room (the popover says it either way).
    for (const [c, b] of verbs) {
      const p = b.p, s = stateOf_(b), w = p.working, text = s === 0 ? 'needs you' : w?.verb ? [w.verb, w.elapsed].filter(Boolean).join(' · ') : cut(p.status_line || p.headline, 30);
      font(9, 500, 0.3);
      const tw = dc.measureText(text).width;
      if (!text || Math.hypot(c[6] - c[0], c[7] - c[1]) * 0.8 < tw + 30 / k) continue;
      bz(c, 0.55); let ang = Math.atan2(NX, -NY); if (Math.cos(ang) < 0) ang += Math.PI;
      const cs = Math.cos(ang), sn = Math.sin(ang), hw = tw * k / 2, hh = 6, cx = PX * k + view.x + sn * 11, cy = PY * k + view.y - cs * 11; // its rotated box, centred above the edge
      const ex = Math.abs(cs) * hw + Math.abs(sn) * hh, ey = Math.abs(sn) * hw + Math.abs(cs) * hh;
      if (!claim([cx - ex, cy - ey, cx + ex, cy + ey])) continue; // under the HUD or on other words
      dc.save(); dc.translate(PX, PY); dc.rotate(ang); dc.globalAlpha = 0.9;
      label(text, 0, -5 / k, 'center', s === 0 ? C.amber : C.accent, 9, 500, 'bottom', 0.3);
      dc.restore();
    }
    dc.globalAlpha = 1;
    if (spacing) dc.letterSpacing = '0px';
    flowed = moving && (live || pulsing); // frames keep coming while a hover dims the streams, so they flow again after
    // Adapt: past ~7ms of drawing, shed particles (to a quarter at most); well under, win them back.
    cost += (performance.now() - t0 - cost) * 0.1; particles = parts;
    budget = cost > 7 ? Math.max(0.25, budget * 0.92) : cost < 3.5 ? Math.min(1, budget * 1.03) : budget;
  }
  // A pane's marks: its size is the context it has used (build), an arc round it the same share,
  // hot past 80%; a badge counts its sub-agents; a dashed ring is its account when there are several.
  function marks(n, r, s, on, A) {
    const p = n.p, k = view.k, ctxPct = p.context_pct, acc = k > 0.6 && ctx.several() && agent(p) && ctx.owner(p.pane_id), subs = subCount(p);
    if (ctxPct != null && k * r > 5) { dc.globalAlpha = A * 0.9; dc.strokeStyle = ctxPct >= 80 ? C.amber : C.muted; dc.lineWidth = 1.8 / k; dc.beginPath(); dc.arc(n.x, n.y, r + 3 / k, -Math.PI / 2, -Math.PI / 2 + ctxPct / 50 * Math.PI); dc.stroke(); }
    if (acc) { dc.globalAlpha = A * 0.7; dc.strokeStyle = C.acct[(acc.color || 0) % C.acct.length]; dc.lineWidth = 1 / k; dc.setLineDash([2 / k, 2 / k]); disc(n.x, n.y, r + 6.5 / k); dc.stroke(); dc.setLineDash([]); }
    if (subs) {
      const bx = n.x + r * 0.78, by = n.y - r * 0.78;
      dc.globalAlpha = A; dc.fillStyle = C.s[1]; disc(bx, by, 6.5 / k); dc.fill(); dc.strokeStyle = C.surface; dc.lineWidth = 1.5 / k; dc.stroke();
      dc.font = `700 ${8.5 / k}px ${C.mono}`; dc.textAlign = 'center'; dc.textBaseline = 'middle'; dc.fillStyle = C.dark ? C.surface : C.fg; dc.fillText(String(subs), bx, by + 0.5 / k);
    }
    return acc;
  }
  // Its words, outward from the hub, arriving by zoom: working names from 0.3 (where they fit),
  // the headline or question from 1.25, idle names from 1.3, the numbers from 2. A pane that
  // needs you always says who it is and how long it has waited.
  function paneWords(n, r, s, on, A, acc, outward) {
    const p = n.p, k = view.k, close = n === hover || n === sel;
    if (!(close || s === 0 || k > 1.3 || (k > 0.3 && on))) return;
    const lines = [[paneName(p), on ? C.fg : C.muted, 10.5, on ? 600 : 400]];
    if (s === 0 || s === 5) lines.push([`waiting ${since(p) || 'now'}`, s === 0 ? C.amber : C.muted, 9.5, 600, 0, true]);
    const head = (k > 1.25 || close) && (s === 0 ? p.question?.prompt : paneHeadline(p));
    if (head) lines.push([cut(head, k > 2 ? 54 : 34), C.muted, 9.5, 400]);
    if (k > 2) lines.push([[p.model, p.context_pct != null && `ctx ${p.context_pct}%`, p.working?.tokens, s === 2 && `idle ${since(p)}`, p.cost, acc?.name].filter(Boolean).join(' · '), C.muted, 9, 400, 0, true]);
    const sat = n.subs.reduce((m, x) => Math.max(m, n.r + 3 * rad(x) + 26), 0); // past its satellites, which sit the same way out
    outward(n, Math.max(r + (acc ? 10 : 7) / k, sat), close ? 0 : s === 0 ? 1 : on ? 4 : 5, A, lines);
  }
  // Frames run while something moves and the canvas is on screen; a hidden page costs nothing.
  let seen = false; // on screen: a hidden page or a card scrolled away costs nothing
  new IntersectionObserver(([e]) => { seen = e.isIntersecting; if (seen) animate(); }).observe(cv);
  const loop = t => { raf = 0; if (!seen) return; draw(t); if (anim || flowed) raf = requestAnimationFrame(loop); };
  const animate = () => { if (!raf) raf = requestAnimationFrame(loop); };
  matchMedia('(prefers-reduced-motion: reduce)').addEventListener?.('change', () => { draw(); animate(); });
  new MutationObserver(() => draw()).observe(document.documentElement, { attributes: true, attributeFilter: ['class'] }); // the theme: draw() rereads the palette

  // The canvas less the HUD's chrome (ctx.inset), kept for draw() to keep words out from under it.
  function room() { const { top = 10, bottom = 0, left = 0, right = 0, tools = 0 } = ctx.inset?.() || {}; return roomAt = { top, left, right, tools, w: W - left - right, h: H - top - bottom }; }
  // The room less an open popover: a desktop's card takes the right, a phone's sheet the foot;
  // a tall sheet (a long question, a landscape phone) leaves the room above it, the HUD's band too.
  function clear() {
    const R = room(), sheet = pop?.classList.contains('sheet'), foot = sheet ? pop.offsetTop - 6 : R.top + R.h, top = foot - R.top >= 80 ? R.top : 0;
    return { ...R, top, w: R.w - (pop && !sheet ? 300 : 0), h: Math.max(1, Math.min(R.top + R.h, foot) - top) };
  }
  // The view framing `ns` inside the HUD's chrome (ctx.inset) and beside any popover, not under
  // them; zoomed in no further than `kMax`.
  function frame(ns, pad, kMax) {
    const xs = ns.map(n => n.tx), ys = ns.map(n => n.ty), { top, left, w, h } = clear();
    const x0 = Math.min(...xs) - pad, x1 = Math.max(...xs) + pad, y0 = Math.min(...ys) - pad, y1 = Math.max(...ys) + pad;
    const k = Math.max(K_MIN, Math.min(kMax, w / (x1 - x0), h / (y1 - y0)));
    return { k, x: left + w / 2 - (x0 + x1) / 2 * k, y: top + h / 2 - (y0 + y1) / 2 * k };
  }
  const fitView = () => frame(model.nodes, PAD, 3);
  // The camera flies to `v1`, panning and zooming together (a jump without motion); nodes mid-glide keep gliding.
  function fly(v1) { anim = { t0: performance.now(), dur: motion() ? 500 : 1, v0: { ...view }, v1 }; model.nodes.forEach(n => { if (!Number.isNaN(n.x)) { n.fx = n.x; n.fy = n.y; } }); animate(); } // one not yet drawn keeps its start
  // Rebuild and glide to it. A structure unchanged since the last poll only redraws; `refit`
  // re-frames the view too (a lens change), where a poll or a fold keeps the user's pan and zoom.
  function relayout(refit) {
    const next = build();
    if (!W) { model = next; return; }
    if (model?.sig === next.sig && !refit) { model = next; layout(model); draw(); return animate(); }
    const old = new Map(model ? model.nodes.filter(n => !Number.isNaN(n.x)).map(n => [n.id, n]) : []); // placed ones
    model = next; layout(model);
    const first = old.size < 2; // nothing placed but the root (an empty fleet): frame what arrives
    const v1 = refit || first || mini ? fitView() : { ...view }; // the card has no camera of its own to keep
    const fromOf = n => { if (old.has(n.id)) return [n.x, n.y, false];
      const u = n.up && old.has(n.up.id) ? n.up : null; return u ? [u.x, u.y, true] : [n.tx, n.ty, true]; };
    model.nodes.forEach(n => { const [fx, fy, fresh] = fromOf(n); Object.assign(n, { fx, fy, fresh }); });
    if (first || !motion()) { model.nodes.forEach(n => Object.assign(n, { x: n.tx, y: n.ty, alpha: 1, fresh: false })); Object.assign(view, v1); anim = null; draw(); return animate(); }
    anim = { t0: performance.now(), dur: 650, v0: { ...view }, v1 };
    animate();
  }
  // The user (or a resize) takes the camera mid-glide: the nodes land where they were going, the view stays put.
  function land() { if (!anim) return; anim = null; model.nodes.forEach(n => Object.assign(n, { x: n.tx, y: n.ty, alpha: 1, fresh: false })); }
  function size() {
    const b = box.getBoundingClientRect();
    if (b.width < 20 || b.height < 60) return;
    const first = !W;
    if (b.width === W && b.height === H) { draw(); return animate(); } // reattached as it was
    const dx = (b.width - W) / 2, dy = (b.height - H) / 2;
    W = b.width; H = b.height;
    if (first) return relayout(true);
    land(); // a glide's endpoints were for the old size
    refreshPop(true); // placed, and sheet or not, for the new size
    // A view the user framed keeps its pan and zoom, recentred; an untouched one refits.
    layout(model); model.nodes.forEach(n => { n.x = n.tx; n.y = n.ty; });
    Object.assign(view, touched ? { x: view.x + dx, y: view.y + dy } : fitView()); draw(); animate();
  }
  new ResizeObserver(size).observe(box);
  const close = () => { pop?.remove(); pop = null; sel = null; draw(); };
  const api = {
    update(list) {
      panes = list; relayout(false);
      // A node gone takes its hover, selection and popover with it; an open popover follows the
      // live data, in place, focus kept.
      if (hover && !model.nodes.includes(hover)) { hover = null; draw(); }
      if (sel && !model.nodes.includes(sel)) return close();
      if (!pop) return;
      refreshPop();
    },
    fit() { touched = false; size(); fly(fitView()); },
    setLens(l) { lens = l; close(); relayout(true); ctx.onChange?.(); }, lens: () => lens,
    zoom(f) { touched = true; fly(zoomed(W / 2, H / 2, f, anim?.v1)); }, // quick taps compound on the target
    // Unfold a pane's hubs and tap it: its popover opens and the camera flies to it.
    focus(id) {
      const n = cache.get(id);
      if (!n) return;
      let fold = false;
      for (let u = n.up; u; u = u.up) fold = collapsed.delete(u.id) || fold;
      if (fold) relayout(false);
      tap(scr(n), n);
    },
    hud() { room(); draw(); }, // the HUD changed shape (callouts folded): words keep clear of it, the camera stays
    perf: () => ({ cost, budget, particles }),
    view: () => ({ ...view }), // the camera, for scripts/screenshots.mjs
  };
  if (mini) return api;

  // Every node as a button too, for the keyboard and screen readers: focus selects it on the
  // canvas, Enter does what a tap does (a pane's popover, a hub's fold).
  const buttons = el('div', 'fg-nodes');
  box.append(buttons);
  const say = n => n.kind === 'group' ? `${n.label}: ${n.panes.length} panes, ${collapsed.has(n.id) ? 'folded' : 'unfolded'}`
    : n.kind === 'pane' ? `${paneName(n.p)}: ${STATES[paneState(n.p)]}` : `Sub-agent of ${paneName(n.parent.p)}`;
  listNodes = () => {
    if (buttons._sig !== model.sig) {
      const had = document.activeElement?._n?.id;
      buttons._sig = model.sig;
      buttons.replaceChildren(...model.nodes.filter(n => n.kind !== 'root').map(n => Object.assign(el('button'), { _n: n,
        onfocus: () => { if (sel !== n) { pop?.remove(); pop = null; } sel = n; draw(); }, // another node's popover goes
        onclick: () => { tap(scr(n), n); (pop?.querySelector('[data-open]') || pop?.querySelector('.fg-x'))?.focus(); } }))); // a History session's card has only Close
      [...buttons.children].find(b => b._n.id === had)?.focus(); // a fold rebuilt the list: stay on its hub
    }
    for (const b of buttons.children) b.textContent = say(b._n);
  };

  // ---- pan, pinch, wheel, hover, tap ----
  function zoomed(x, y, f, v = view) { const k = Math.max(K_MIN, Math.min(4, v.k * f)); return { k, x: x - (x - v.x) * k / v.k, y: y - (y - v.y) * k / v.k }; } // (x, y) stays put
  function zoomAt(x, y, f) { touched = true; land(); Object.assign(view, zoomed(x, y, f)); draw(); }
  const scr = n => ({ x: n.x * view.k + view.x, y: n.y * view.k + view.y }), world = (x, y) => ({ x: (x - view.x) / view.k, y: (y - view.y) / view.k });
  function hit(x, y) {
    const w = world(x, y), slop = n => Math.max(rad(n), (phone() ? 18 : 10) / view.k);
    let best = null, bd = Infinity;
    for (const n of model.nodes) { const d = Math.hypot(w.x - n.x, w.y - n.y); if (d < slop(n) && d < bd) { best = n; bd = d; } }
    return best;
  }
  const pts = new Map();
  let start = null, pinch = null, moved = false;
  const pos = e => { const b = cv.getBoundingClientRect(); return { x: e.clientX - b.left, y: e.clientY - b.top }; };
  cv.addEventListener('pointerdown', e => {
    cv.setPointerCapture(e.pointerId); moved = pts.size > 0; pts.set(e.pointerId, pos(e)); land(); // a second finger is never a tap
    const [p, q] = [...pts.values()];
    start = { ...p, vx: view.x, vy: view.y };
    pinch = q && { d: Math.hypot(p.x - q.x, p.y - q.y), k: view.k, mx: (p.x + q.x) / 2, my: (p.y + q.y) / 2, vx: view.x, vy: view.y };
  });
  cv.addEventListener('pointermove', e => {
    const at = pos(e);
    if (!pts.has(e.pointerId)) { if (e.pointerType === 'mouse') { const h = hit(at.x, at.y); if (h !== hover) { hover = h; cv.style.cursor = h ? 'pointer' : 'grab'; draw(); } } return; }
    pts.set(e.pointerId, at); land(); // a glide begun mid-gesture (a poll's relayout) yields the camera
    const [p, q] = [...pts.values()];
    if (pinch && q) {
      const k = Math.max(K_MIN, Math.min(4, pinch.k * Math.hypot(p.x - q.x, p.y - q.y) / pinch.d)), mx = (p.x + q.x) / 2, my = (p.y + q.y) / 2;
      view.x = mx - (pinch.mx - pinch.vx) / pinch.k * k; view.y = my - (pinch.my - pinch.vy) / pinch.k * k; view.k = k; moved = touched = true;
    } else if (start) {
      if (Math.abs(at.x - start.x) + Math.abs(at.y - start.y) > 6) moved = true;
      if (moved) { touched = true; view.x = start.vx + at.x - start.x; view.y = start.vy + at.y - start.y; cv.style.cursor = 'grabbing'; }
    }
    draw();
  });
  const up = e => {
    const at = pos(e), wasTap = !moved && pts.size === 1;
    pts.delete(e.pointerId); cv.style.cursor = 'grab';
    const rest = [...pts.values()][0];
    start = rest ? { ...rest, vx: view.x, vy: view.y } : null; pinch = null;
    if (wasTap && e.type === 'pointerup') tap(at);
  };
  cv.addEventListener('pointerup', up); cv.addEventListener('pointercancel', up);
  cv.addEventListener('pointerleave', () => { if (hover && !pts.size) { hover = null; draw(); } });
  cv.addEventListener('wheel', e => { e.preventDefault(); const at = pos(e); zoomAt(at.x, at.y, Math.exp(-e.deltaY * [1, 16, H][e.deltaMode] * (e.ctrlKey ? 0.01 : 0.0015))); }, { passive: false }); // deltaY in px, ~16px lines, or pages
  // A drag on the graph pans it: not the app's edge swipe back (app.js), which listens on window.
  for (const t of ['touchstart', 'touchend']) box.addEventListener(t, e => e.stopPropagation());

  // The open popover redrawn from its node's latest data, keyboard focus kept; `moved` redraws
  // it even unchanged, to place it again.
  function refreshPop(moved) {
    if (!pop) return;
    const focused = pop.contains(document.activeElement) && document.activeElement.className;
    if (moved) pop._html = null;
    tap(pop._at, sel, true);
    if (focused) pop.querySelector(`.${focused.split(' ')[0]}`)?.focus();
  }
  function popover(html, at, n) {
    if (pop?._html === html && sel === n) return; // a poll that changed nothing in it
    pop?.remove();
    pop = Object.assign(el('div', `fg-pop${phone() ? ' sheet' : ''}`, html), { _html: html });
    box.append(pop); place(at);
    pop.querySelector('.fg-x').onclick = () => { // the keyboard goes back to the node it came from
      const back = pop.contains(document.activeElement) && [...buttons.children].find(b => b._n === sel);
      close(); back?.focus();
    };
    const open = pop.querySelector('[data-open]'); // none on a History session
    if (open) open.onclick = () => ctx.open(n.kind === 'sub' ? n.parent.id : n.id);
    sel = n; draw();
  }
  const place = at => { pop._at = at; if (!phone()) { pop.style.left = `${Math.min(W - 292, Math.max(8, at.x + 18))}px`; pop.style.top = `${Math.max(8, Math.min(H - pop.offsetHeight - 8, at.y - 30))}px`; } };
  // A pane and its satellites flown to, legible, in the room the HUD and the popover leave; a desktop popover waits beside them.
  function flyTo(n) {
    const c = n.kind === 'sub' ? n.parent : n, v1 = frame([c, ...c.subs], 48, Math.max(view.k, 1.8)), R = clear();
    touched = true; place({ x: R.left + R.w, y: n.ty * v1.k + v1.y }); fly(v1);
  }
  const head = (lead, title) => `<div class="fg-pop-head">${lead}<b>${esc(title)}</b><button class="fg-x" aria-label="Close">${ctx.icon('x', 16)}</button></div>`;
  const stLine = (s, extra) => `<span class="fg-st"><i style="background:${ring(C, s)}"></i>${STATES[s]}${extra ? ` · ${esc(extra)}` : ''}</span>`;
  const dl = rows => `<dl>${rows.filter(([, v]) => v).map(([t, v, m]) => `<dt>${t}</dt><dd${m ? ' class="fg-m"' : ''}>${esc(v)}</dd>`).join('')}</dl>`;
  // "3 running, 1 waiting": the satellites name them; the ones counted but not listed are busy.
  const agentTally = (p, subs) => { const t = {}, list = subsList(p); [...list, ...Array(subs - list.length).fill(null)].forEach(a => { const k = STATES[subState(a)].toLowerCase(); t[k] = (t[k] || 0) + 1; });
    return Object.entries(t).map(([k, n]) => `${n} ${k}`).join(', '); };
  const openBtn = '<button class="fg-btn" data-open>Open pane</button>';
  function tap(at, n = hit(at.x, at.y), still) { // still: a refresh, the camera stays
    if (!still) ctx.onTap?.(n?.id); // an explicit open, or a tap away
    tapped(at, n);
    if (!still && pop && sel === n) flyTo(n);
  }
  function tapped(at, n) {
    if (!n) return close();
    if (n.kind === 'root') { close(); return api.fit(); }
    if (n.kind === 'group') { collapsed.has(n.id) ? collapsed.delete(n.id) : collapsed.add(n.id); close(); return relayout(false); }
    if (n.kind === 'sub') {
      const a = n.a || {}, st = subState(n.a);
      return popover(`${head(`<i class="fg-dot" style="background:${ring(C, st)}"></i>`, a.label || 'Sub-agent')}${stLine(st, 'sub-agent')}
        ${dl([['Pane', paneName(n.parent.p)], ['Tokens', a.tokens, 1], ['Time', a.elapsed, 1]])}${openBtn}`, at, n);
    }
    const p = n.p, s = paneState(p), w = p.worktree, subs = subCount(p), src = ctx.logos[p.tool], q = s === 0 && p.question?.prompt && p.question;
    popover(`${head(src ? `<img class="fg-logo" src="${esc(src)}" alt="">` : '', paneName(p))}${stLine(s, p.session)}
      ${q ? `<div class="fg-q">${esc(q.prompt)}${Array.isArray(q.options) && q.options.length ? `<div>${q.options.map(o => `<span>${esc(o)}</span>`).join('')}</div>` : ''}</div>` : ''}
      ${dl([['Model', p.model], ['Context', p.context_pct != null && `${p.context_pct}% used`, 1], ['Cost', p.cost, 1], ['Account', ctx.owner(p.pane_id)?.name], ['Tokens', p.working?.tokens, 1], ['Agents', subs && agentTally(p, subs)],
        ['Now', paneHeadline(p)], ['Time', (busy(s) && p.working?.elapsed) || (since(p) && `${s === 2 ? 'idle' : 'for'} ${since(p)}`), 1],
        ['Where', `${home(p.cwd || '')}${w?.branch ? ` @ ${w.branch}` : ''}`, 1]])}${String(p.pane_id).startsWith('hist:') ? '' : openBtn}`, at, n); // a History session has no pane to open
  }
  return api;
}

// The view: the graph filling it, under a HUD of lens chips, the counts, jump-to callouts and the
// key. Built once and kept, so a visit back finds the lens, folds and places it left.
export function renderGraphView(root, panes, ctx) {
  if (!root._g) {
    const lenses = el('div', 'fg-lenses', '<span>Group by</span>'), box = el('div', 'fg-box'), tools = el('div', 'fg-tools'), hud = el('div', 'fg-hud');
    const stats = el('div', 'fg-stats'), legend = el('div', 'fg-legend'), call = el('details', 'fg-call', '<summary>Jump to</summary><div></div>');
    const modes = el('div', 'fg-modes'), stage = el('div', 'fg-stage'), ctl = root._ctl = modeControls(() => { root._drawn = null; renderGraphView(root, root._panes, ctx); });
    const topSel = root._topSel = topMenu(() => { root._drawn = null; renderGraphView(root, root._panes, ctx); }); // the sessions picture's top row, with the grouping
    topSel.classList.add('fg-top-sel');
    modes.append(...ctl.nodes);
    call.open = true;
    call.addEventListener('toggle', () => { root._g?.hud(); if (mode === 'History') root._hv.status(hist.stale(days), hist.retryButton(days)); }); // the warning moves below Jump to
    for (const [name, label] of LENSES) { const b = el('button', '', label); b.dataset.lens = name; b.onclick = () => { root._lens = null; g.setLens(name); }; lenses.append(b); } // a pick ends any pending restore
    // The sessions picture's own grouping, in the lenses' place while it is drawn.
    const groups = el('div', 'fg-lenses fg-groups', '<span>Group by</span>');
    for (const [name, label] of hist.GROUPS) { const b = el('button', '', label); b.dataset.group = name; b.onclick = () => { group = keep('tmuxrc-graph-group', name); renderGraphView(root, root._panes, ctx); }; groups.append(b); }
    modes.append(topSel); // what the top row shows, beside the range: the chips' row scrolls and would clip its menu
    const at = e => e.getBoundingClientRect(), inset = () => { // what the HUD covers, for Fit
      const b = at(box), ph = phone();
      return { top: Math.max(at(modes).bottom, at(lenses).bottom, at(groups).bottom, at(call).bottom) - b.top + 6, bottom: b.bottom - at(ph ? stats : legend).top + 6, left: ph ? 0 : at(stats).right - b.left + 6, right: 52, tools: at(tools).bottom - b.top + 6 };
    };
    // A History session drawn as a pane opens nothing: it has no pane.
    // Every explicit open (a tap, a node, a shortcut) names who opened the card: Close hands focus back to a shortcut.
    const onTap = () => { root._opener = root._via || null; root._via = null; };
    const g = root._g = fleetGraph(box, false, { ...ctx, inset, onTap, open: id => !String(id).startsWith('hist:') && ctx.open(id), onChange: () => { try { localStorage.setItem('tmuxrc-graph-lens', g.lens()); } catch {} root._hud(); } });
    // Full screen heads the column, in and out, so the way back is where the way in was. A phone
    // has none (style.css): the view sits under the page's bar, Back and the filter there, as every view's.
    const hv = root._hv = hist.view(stage, inset), shown = () => root.classList.contains('sess') ? hv : g; // the picture the tools drive
    for (const [name, label, fn] of [['fullscreen', 'Full screen', () => full(!root.classList.contains('full'))], ['plus', 'Zoom in', () => shown().zoom(1.35)], ['minus', 'Zoom out', () => shown().zoom(1 / 1.35)],
      ['locate', 'Fit to view', () => shown().fit()]]) {
      const b = el('button', '', ctx.icon(name, 18)); b.title = b.ariaLabel = label; b.onclick = fn; tools.append(b);
    }
    // Full screen is the view itself pinned over the page (style.css), not the Fullscreen API,
    // which an iPhone grants only to video. The page under it goes inert, so Tab stays in the
    // graph; the view leaving the screen ends it, at once on any navigation (app.js route()), so
    // the focus the app moves lands on a page that is live again.
    const zoomBtn = tools.firstChild, full = root._full = on => {
      if (on === root.classList.contains('full')) return;
      if (on) { root._inert = []; for (let a = root; a.parentElement && a !== document.body; a = a.parentElement) root._inert.push(...[...a.parentElement.children].filter(s => s !== a && !s.inert)); }
      root.classList.toggle('full', on); root._inert.forEach(s => { s.inert = on; });
      g.fit(); // the user's switch frames the whole graph
      zoomBtn.innerHTML = ctx.icon(on ? 'minimize' : 'fullscreen', 18);
      zoomBtn.title = zoomBtn.ariaLabel = on ? 'Exit full screen' : 'Full screen';
    };
    // Escape closes the radial's open card first, then full screen; an open menu's Esc (the filter's) closes just it.
    document.addEventListener('keydown', e => {
      if (e.key !== 'Escape' || e.defaultPrevented || document.querySelector('dialog:modal') || e.target.closest?.('dialog')) return; // a drawer, a sheet or docked Chat takes its own Escape
      if (!root.isConnected) return;
      const x = !root.classList.contains('sess') && box.querySelector(':scope > .fg-pop .fg-x');
      if (x) { e.preventDefault(); x.click(); } else if (root.classList.contains('sess') && hv.close()) e.preventDefault(); else full(false);
    });
    addEventListener('resize', () => { if (phone()) full(false); }); // a phone has no full screen, nor its toggle (style.css)
    new IntersectionObserver(([e]) => { if (!e.isIntersecting) full(false); }).observe(root);
    // A shortcut opens its card with the keyboard there, and Close hands it back to the shortcut.
    call.lastChild.onclick = e => {
      const b = e.target.closest('button');
      if (!b) return;
      if (shown() === hv) return hv.select(b.dataset.id);
      root._via = b; // the open this causes is the shortcut's (onTap)
      g.focus(b.dataset.id);
      const card = box.querySelector(':scope > .fg-pop');
      (card?.querySelector('[data-open]') || card?.querySelector('.fg-x'))?.focus();
    };
    // An open Top menu takes Escape first, wherever the focus is in the view: captured, before the
    // map's own Escape (closing a session) or full screen's.
    root.addEventListener('keydown', e => {
      const menu = e.key === 'Escape' && [...root.querySelectorAll('.fg-top[open]')].find(m => m.getClientRects().length); // a hidden one is no menu
      if (!menu) return;
      e.preventDefault(); e.stopPropagation();
      const inside = menu.contains(document.activeElement);
      menu.open = false;
      if (inside) menu.firstChild.focus(); // back to the menu's own button, never a hidden tick
    }, true);
    box.addEventListener('click', e => { // before the card's own Close runs
      if (!e.target.closest('.fg-pop .fg-x') || !root._opener) return;
      const b = root._opener; root._opener = null;
      setTimeout(() => b.focus());
    }, true);
    hud.append(modes, lenses, groups, call, stats, legend);
    box.append(stage, hud, tools);
    box.addEventListener('click', e => { if (e.target.closest('.fg-retry')) { hist.retry(days); root._said = null; renderGraphView(root, root._panes, ctx); } }); // a picture still shown keeps its place
    // The counts and the jump-to callouts, as [class, value, label] and [class, title, id, name, value];
    // the callouts' buttons are kept and their words updated in place, so a poll mid-tap or under focus loses neither.
    const counts = rows => { stats.innerHTML = rows.map(([cls, v, l]) => `<div class="${cls}"><b>${v}</b><span>${l}</span></div>`).join(''); };
    const callouts = items => {
      const slots = call.lastChild;
      while (slots.children.length < items.length) slots.append(el('button', '', '<span></span><b></b><em></em>'));
      [...slots.children].forEach((b, i) => {
        const it = items[i]; b.hidden = !it;
        if (!it) return;
        const [cls, t, id, name, v] = it; b.className = cls; b.dataset.id = id;
        [t, name, v].forEach((x, j) => { if (b.children[j].textContent !== x) b.children[j].textContent = x; });
      });
      call.hidden = !items.length;
    };
    // +, - and Fit stay greyed, saying why, while the sessions picture has nothing drawn.
    const zooms = () => tools.querySelectorAll('[aria-label^="Zoom"], [aria-label="Fit to view"]').forEach(b => {
      const off = shown() === hv && !hv.drawn(); b.setAttribute('aria-disabled', String(off)); b.dataset.why = off ? 'No sessions drawn in this range' : ''; });
    // The HUD: Live's counts and callouts from its panes, History's from its sessions.
    root._hud = () => {
      lensChips();
      // History's warning sits with the controls, whatever is drawn under them.
      const warn = mode === 'History' && (root._src.radial || root._src.why) ? hist.stale(days) : ''; // the sessions stage says its own
      if (modes._said !== warn) { modes._said = warn; modes.querySelector('.fg-hist-stale')?.remove(); if (warn) modes.append(Object.assign(el('span', 'fg-hist-stale', esc(warn) + hist.retryButton(days)))); }
      if (mode === 'Live') { paint(); if (!root._src.radial) legend.innerHTML = liveKey(); return; }
      const data = root._src.data;
      if (!data?.sessions.length) { counts([]); callouts([]); legend.innerHTML = ''; return; } // Live's are gone, never left tappable
      const h = hist.hud(data, days, top);
      counts(h.stats); callouts(h.calls);
      legend.innerHTML = root._src.radial ? `<p>${g.lens() === 'session' ? 'A ring is a repository, its sessions round it.' : LEGEND[g.lens()]}</p><div class="fg-key"><span class="fg-wrap">Only the sessions you typed into, faded by age: draw as Sessions for your agents'</span></div>` : h.legend;
    };
    // The sessions picture, drawn when what it shows changed, not on every poll, so a zoomed-in
    // view keeps its place; a warning alone only moves its line.
    root._sessions = () => {
      const { data } = root._src, said = mode === 'History' ? hist.summary(data, days) : '', key = mode === 'Live' ? JSON.stringify(data.sessions) : data;
      hv.status(mode === 'History' ? hist.stale(days) : '', mode === 'History' ? hist.retryButton(days) : '');
      if (root._drawn === key && root._top === top && root._group === group && root._why === root._src.why && (data?.sessions.length || root._said === said)) return;
      Object.assign(root, { _drawn: key, _said: said, _top: top, _group: group, _why: root._src.why });
      if (root._src.why) return void hv.draw({ areas: [], sessions: [], links: [] }, esc(root._src.why));
      if (!data?.sessions.length) return void hv.draw({ areas: [], sessions: [], links: [] }, mode === 'Live' ? 'No panes in this range.' : `${esc(said)}.${hist.retryButton(days)}`);
      hv.draw(data, '', top);
      hv.status(mode === 'History' ? hist.stale(days) : '', mode === 'History' ? hist.retryButton(days) : '');
    };
    root.append(box);
    const paint = () => {
      const lens = g.lens(), list = root._panes, c = [0, 0, 0, 0, 0, 0], subs = list.reduce((t, p) => t + subCount(p), 0); // all of them, where the canvas draws MAX_SUBS
      list.forEach(p => c[paneState(p)]++);
      const toks = list.reduce((t, p) => t + tokens(p.working?.tokens) + subsList(p).reduce((u, a) => u + tokens(a.tokens), 0), 0);
      const oldest = list.reduce((a, p) => !a || ageOf(p) > ageOf(a) ? p : a, null), need = list.filter(p => paneState(p) === 0).sort((a, b) => ageOf(b) - ageOf(a))[0];
      // Most expensive among the panes drawn (the long idle left out), so its jump lands.
      const dear = root._shown.reduce((a, p) => costOf(p) > (a ? costOf(a) : 0) ? p : a, null), spend = list.reduce((t, p) => t + costOf(p), 0);
      counts([['', new Set(list.map(p => p.session)).size, 'Sessions'], ['go', `${c[1] + c[4] + c[5]}<small>/${list.length}</small>`, 'Running'], [c[0] ? 'need' : '', c[0], 'Needs you'],
        ['opt', subs, 'Sub-agents'], ['', toks >= 1000 ? `${(toks / 1000).toFixed(toks >= 1e4 ? 0 : 1)}k` : toks, 'Tokens in flight'], ['', `$${spend.toFixed(spend >= 100 ? 0 : 2)}`, 'Cost'], ['opt', oldest ? since(oldest) || '–' : '–', 'Oldest pane']]);
      legend.innerHTML = `<p>${LEGEND[lens]} Size and arc: context used.</p><div class="fg-key">${[1, 0, 6, 2, 4, 5].map(i => `<span><i style="background:${i === 2 ? 'var(--muted)' : `var(--chart-s${i})`}"></i>${STATES[i]}</span>`).join('')}${
        ctx.several() ? '<span><i class="fg-acct-key"></i>account</span>' : ''}${lens === 'worktree' ? '<span><i class="fg-warn-key"></i>two agents, one checkout</span>' : ''}</div>`;
      callouts([need && ['need', 'Longest waiting', need, since(need) || 'now'], dear && ['', 'Most expensive', dear, dear.cost]].filter(Boolean)
        .map(([cls, t, p, v]) => [cls, t, p.pane_id, `${p.session} / ${cut(paneName(p), 22)}`, v]));
    };
    // The radial's lens chips, marked in either mode.
    const lensChips = () => { for (const b of lenses.querySelectorAll('button')) { b.hidden = b.dataset.lens === 'account' && !ctx.several(); b.setAttribute('aria-pressed', String(b.dataset.lens === g.lens())); } };
    root._groups = () => { groups.hidden = style() === 'Radial'; groups.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.group === group))); }; // the sessions picture's, gone with its style
    root._zooms = zooms;
    let saved = 'session';
    try { saved = localStorage.getItem('tmuxrc-graph-lens') || saved; } catch {}
    root._lens = saved;
  }
  root._panes = panes;
  const src = root._src = source(panes, ctx, root._redraw ||= () => renderGraphView(root, root._panes, ctx));
  root._shown = mode === 'Live' ? src.shown : [];
  root._ctl.sync(); root._topSel.sync(); root._groups();
  root.classList.toggle('sess', !src.radial); root.classList.toggle('hist', mode === 'History');
  root._topSel.hidden = style() === 'Radial'; // the radial has no top row: its menu goes with the style picked,
  if (root._topSel.hidden) root._topSel.open = false; // drawn or not
  const g = root._g, want = root._lens;
  // The remembered lens once it can show: Account waits for the accounts, and is gone with one.
  if (want && LENSES.some(l => l[0] === want) && (want !== 'account' || ctx.several())) { root._lens = null; if (g.lens() !== want) g.setLens(want); }
  if (g.lens() === 'account' && !ctx.several()) g.setLens('session');
  if (src.radial) { root._drawn = null; g.update(src.shown); } else root._sessions();
  root._hud(); root._zooms();
  if (!src.radial && src.data?.sessions.length && root._fitted !== root._drawn) { root._fitted = root._drawn; root._hv.fit(); } // again, now the HUD it fits around is filled
  return root;
}

// The Dashboard's card: Live's panes or History's sessions, as the radial at card size or as the
// sessions picture, live, every tap but its controls opening the view.
export function renderGraphCard(card, panes, ctx) {
  const box = card._box ||= card.appendChild(el('div', 'fg-mini')), sum = card.querySelector('.atlas-panel-heading > .muted');
  const redraw = card._redraw ||= () => renderGraphCard(card, card._panes, ctx);
  card._panes = panes;
  if (!card._ctl) {
    card.querySelector('.fleet-gap').before(...(card._ctl = modeControls(redraw)).nodes);
    card._warn = box.insertAdjacentElement('beforebegin', el('p', 'fg-hist-stale')); // History's warning, over either picture
    card._hist = card.appendChild(el('div', 'fg-hist'));
    card._hist.append(card._pic = el('div'));
    card._warn.onclick = e => { if (e.target.closest('.fg-retry')) { e.stopPropagation(); hist.retry(days); redraw(); } };
    card._hist.onclick = e => { // Try again and the top row's menu are taps that stay in the card
      if (e.target.closest('.fg-retry')) { e.stopPropagation(); hist.retry(days); redraw(); }
    };
    new ResizeObserver(() => { if (style() === 'Sessions') redraw(); }).observe(card); // a narrower or wider card refits its top row
    card._menu = topMenu(redraw); // laid over the picture's top row
  }
  card._ctl.sync();
  const src = source(panes, ctx, redraw), { shown, data } = src;
  box.hidden = !src.radial; card._hist.hidden = src.radial;
  if (mode === 'Live') {
    const running = panes.filter(p => busy(paneState(p))).length;
    sum.textContent = `${new Set(shown.map(p => p.session)).size} sessions · ${shown.length < panes.length ? `${shown.length} of ` : ''}${panes.length} panes · ${running} running`;
  } else sum.textContent = hist.summary(data, days);
  // History's warning and its Try again apart from the picture, so neither redraws the other.
  const warn = mode === 'Live' ? '' : !data?.sessions.length ? esc(hist.summary(data, days)) + hist.retryButton(days) : hist.stale(days) && esc(hist.stale(days)) + hist.retryButton(days);
  if (card._warn.said !== warn) { card._warn.className = hist.retryButton(days) ? 'fg-hist-stale' : 'muted'; card._warn.innerHTML = card._warn.said = warn; } // unchanged, Try again stays mounted
  if (src.radial) return (card._g ||= fleetGraph(box, true, ctx)).update(shown);
  const width = card.clientWidth - 32, key = mode === 'Live' ? JSON.stringify(data?.sessions) : data; // drawn at the width it shows at, never while hidden
  if ((card._drawn !== key || card._top !== top || card._width !== width || card._group !== group || card._why !== src.why) && width > 0) {
    Object.assign(card, { _drawn: key, _top: top, _width: width, _group: group, _why: src.why });
    if (src.why) card._pic.innerHTML = `<p class="muted">${esc(src.why)}</p>`;
    else if (data?.sessions.length) { card._menu.sync(); hist.card(card._pic, data, days, width, top, mode === 'Live' ? LIVE_KEY : undefined, group, card._menu); } else card._pic.replaceChildren();
  }
}
