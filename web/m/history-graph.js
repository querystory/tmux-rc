// The Fleet graph's sessions picture (docs/design/fleet-graph.md): you and your agents sit in
// boxes on top, every session is a circle packed with its group's, and lines join who started
// what. History's sessions come from /api/history-graph; the layout is made here, at the size
// of the screen.
import { esc } from './pane-model.js';

export const DAYS = { '1d': 1, '3d': 3, '7d': 7, All: 3650 };
const GREEN = '#1f5c3a', SLATE = '#46536a';
const radius = s => 1.6 + 1.05 * Math.log2(1 + s.size / 2e4); // the transcript's bytes, on a log scale
const ago = t => { const d = Math.max(0, Date.now() / 1000 - t) / 86400; return d < 1 / 24 ? `${Math.max(1, Math.round(d * 1440))}m ago` : d < 1 ? `${Math.round(d * 24)}h ago` : `${Math.round(d)}d ago`; };
const mb = n => n.size >= 1e6 ? `${(n.size / 1e6).toFixed(1)} MB` : `${Math.round(n.size / 1e3)} kB`;
// The largest f(x) of a list, without spreading it into one call: an archive of 100,000 would overflow the stack.
const most = (xs, f) => xs.reduce((m, x) => Math.max(m, f(x)), -Infinity);
// A session's cost, from its pane's status line while it is open in one; none on record says so, never $0.
const usd = n => n.cost == null ? 'no cost data' : `$${n.cost.toFixed(n.cost >= 100 ? 0 : 2)}`;
const named = n => n.title || (n.runs > 1 ? `${n.runs} headless runs` : n.steered ? 'Untitled session' : 'Agent session');
const runs = ns => ns.reduce((a, n) => a + n.runs, 0); // a folded loop of headless runs counts each run
export const clock = t => new Date(t).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
// A day that reaches back further, to your 30th latest session, says from when.
const from = data => data.since ? `since ${clock(data.since * 1e3)}` : '';
const span = (data, days) => from(data) || (days === 'All' ? 'in all saved history' : `in the last ${DAYS[days]} day${days === '1d' ? '' : 's'}`);

// One request per range, kept ten minutes: the index moves slowly, and a poll redraws the card
// every few seconds. `redraw` runs when it lands; one that failed is tried again a minute later.
// The last answer is saved too, so a reload or relaunch draws it at once while it refreshes.
const got = {}, saved = days => `tmuxrc-history-${days}`;
const restore = days => { try { const { when, text, pending } = JSON.parse(localStorage.getItem(saved(days))); return { at: when - (pending ? 54e4 : 0), when, text, pending, data: check(text) }; } catch { return { at: 0 }; } };
export function load(days, redraw) {
  const g = got[days] ||= { ...restore(days), waiting: new Set() };
  if (!g.busy && Date.now() - g.at > 6e5) { g.busy = true; fetchRange(days, g); }
  if (g.busy) g.waiting.add(redraw); // each screen (one function apiece) that asked meanwhile hears when it lands
  return g.data;
}
const fetchRange = (days, g) => fetch(`/api/history-graph?days=${DAYS[days]}`, { signal: AbortSignal.timeout(6e4) }).then(r => r.ok ? (g.next = r.headers.has('X-Refreshing'), r.text()) : null)
  .then(text => text === g.text || Object.assign(g, { data: check(text), text })) // an unchanged answer keeps its object: nothing redraws
  .catch(() => false) // offline, an error, or a page that is not History's (a login, say)
  .then(ok => {
    if (ok) try { g.pending = g.next; localStorage.setItem(saved(days), JSON.stringify({ when: g.when = Date.now(), text: g.text, pending: g.pending })); } catch { /* full: this page's copy still serves */ }
    Object.assign(g, { busy: false, failed: !ok, at: Date.now() - (ok && !g.pending ? 0 : 54e4) }); // a read mid-reconcile is asked again in a minute
    const calls = [...g.waiting];
    g.waiting.clear(); calls.forEach(f => f());
  });
// What the renderer reads, checked before it replaces a good answer.
function check(text) {
  const data = JSON.parse(text), n = data?.sessions?.length;
  const index = i => Number.isInteger(i) && i >= 0 && i < n;
  if (![data?.sessions, data?.links].every(Array.isArray) || !data.links.every(l => l.length === 2 && l.every(index)) || !(data.since === undefined || Number.isFinite(data.since))
    || !data.sessions.every(s => [s.size, s.runs, s.last].every(Number.isFinite) && s.size >= 0 && s.runs >= 1 && typeof s.title === 'string' && typeof s.repo === 'string'
      && ['tool', 'account', 'account_dir', 'branch'].every(f => s[f] === undefined || typeof s[f] === 'string') && (s.cost === undefined || Number.isFinite(s.cost) && s.cost >= 0) && (s.parent === -1 || index(s.parent)))) throw new Error('not History');
  return data;
}
// Try a failed range again now, rather than in a minute: the button beside every failure says.
export const retry = days => { if (got[days]) got[days].at = 0; };
export const retryButton = days => got[days]?.failed ? ' <button class="fg-retry" type="button">Try again</button>' : '';
// What the card's line and the view say of the range: its counts, or why there are none, and
// whether what it shows is older than a refresh, from a failed one or a saved copy.
export const stale = days => { const g = got[days]; return g?.data && (g.failed || g.pending || Date.now() - g.when > 6e5) ? `${g.failed ? 'Could not refresh' : 'Refreshing'}: showing earlier results from ${clock(g.when)}` : ''; };
export const summary = (data, days) => (!data ? (got[days]?.failed ? 'Could not read your sessions; trying again in a minute' : 'Reading your sessions…')
  : !data.sessions.length ? `No agent sessions ${span(data, days)}`
  : `${runs(data.sessions)} sessions ${span(data, days)} · you typed into ${data.sessions.filter(s => s.steered).length}`) + (stale(days) ? ` (${stale(days).toLowerCase()})` : '');
const KEY = 'Circle: a session, sized by its transcript; a pale one can be several headless runs on one branch. Solid: you typed into it; pale: an agent started it. Grey line: same branch, PR or parent.';

// Circles along a spiral, each at the first spot touching none placed before, as a word cloud
// places words: no physics, and the same input draws the same. Placed circles sit in a grid of cells as wide as two of the biggest, so a spot is
// checked against its neighbours only: thousands of sessions lay out in a blink.
function pack(ms) {
  const C = 2 * most(ms, n => n.r) + 1.5, grid = new Map(), cell = (x, y) => `${Math.floor(x / C)},${Math.floor(y / C)}`;
  const clear = n => { for (let i = -1; i <= 1; i++) for (let j = -1; j <= 1; j++) for (const o of grid.get(cell(n.x + i * C, n.y + j * C)) || []) if (Math.hypot(n.x - o.x, n.y - o.y) < n.r + o.r + 1.5) return false; return true; };
  let t = 0;
  for (const n of ms) {
    if (ms.length < 400) t = Math.max(0, t - 2 * Math.PI); // a turn back fills gaps; a big area only spirals on, or it takes seconds
    for (;;) {
      n.x = 0.7 * t * Math.cos(t); n.y = 0.7 * t * Math.sin(t);
      if (clear(n)) break;
      t += Math.max(1, n.r / 2) / Math.max(0.7 * t, 2);
    }
    const k = cell(n.x, n.y);
    grid.set(k, [...grid.get(k) || [], n]);
  }
}

// The row of boxes on top: who started each session (You / Your agents), its account, or its
// tool. A box is as wide as its share, none narrower than a name needs; past as many as fit,
// the smallest fold into Other. Each is [fill, line, name, sessions, x, width, line opacity].
export const TOPS = [['who', 'Who started'], ['account', 'Account'], ['tool', 'Tool']];
const TOOL_NAMES = { claude: 'Claude', codex: 'Codex', antigravity: 'Antigravity', freehand: 'Freehand', omp: 'omp', opencode: 'opencode' };
const FILLS = [GREEN, SLATE, '#6b4f2a', '#4a3d6b', '#2f5f66', '#5e3b3b'];
const fit = (t, w) => t.length * 7.2 <= w ? t : `${t.slice(0, Math.max(3, Math.floor(w / 7.2) - 1))}…`; // 13px bold, about 7px a letter
// `top` is one or more of who, account and tool: ticked together they break the row down
// further ("You · Codex"), a box per combination, each value a line of its name.
const ACCOUNT_SHORT = a => a.replace(/@.*/, '').split('-').slice(1).join('-') || a.replace(/@.*/, ''); // "claude-personal" reads "personal"; a dir named after an address, never the address
function topRow(nodes, W, top) {
  const dims = [].concat(top), who = dims.length === 1 && dims[0] === 'who';
  const part = (n, d) => d === 'tool' ? n.tool || 'Other' : d === 'account' ? n.account_dir || n.account || 'Other' : n.steered ? 'You' : 'Agents'; // an account by its dir
  const key = n => dims.map(d => part(n, d)).join('\u0001');
  const raw = new Map(), by = new Map();
  for (const n of nodes) {
    const k = key(n);
    if (!by.has(k)) { by.set(k, []); raw.set(k, dims.map(d => d === 'account' ? (n.account || 'Other').replace(/@.*/, '') : d === 'who' && who ? (n.steered ? 'You' : 'Your agents') : part(n, d))); }
    by.get(k).push(n);
  }
  // Ranked and sized by sessions, a folded loop's runs each counted, as the box's number says.
  let groups = [...by].sort((a, b) => who ? (a[0] === 'You' ? -1 : 1) : runs(b[1]) - runs(a[1]));
  // As many boxes as hold a name at the width (four and Other on a phone), never more than six to read.
  const MIN = who ? 110 : 65, most = Math.max(2, Math.min(6, Math.floor((W + 6) / (MIN + 10)))), room = n => W - 4 - 10 * (n - 1); // the gaps counted
  if (groups.length > most) {
    const rest = groups.slice(most - 1).flatMap(g => g[1]);
    groups = [...groups.slice(0, most - 1), ['Other', rest]];
    raw.set('Other', ['Other']);
  }
  // A tool by its name, an account by its config dir past the tool, in full where two would read alike.
  const lines = groups.map(([k]) => raw.get(k).map((v, j) => dims[j] === 'tool' && Object.hasOwn(TOOL_NAMES, v) ? TOOL_NAMES[v] : dims[j] === 'account' && v !== 'Other' ? ACCOUNT_SHORT(v) : v));
  const shown = lines.map(l => l.join());
  groups.forEach(([k], i) => { if (shown.some((t, j) => j !== i && t === shown[i])) lines[i] = raw.get(k); });
  // Each box at least MIN wide, the rest of the row shared by the others in proportion.
  const R = room(groups.length), share = groups.map(g => runs(g[1]) / (runs(nodes) || 1)), small = share.map(f => f * R < MIN);
  const left = R - MIN * small.filter(Boolean).length, big = share.reduce((a, f, i) => a + (small[i] ? 0 : f), 0) || 1;
  const asked = share.map((f, i) => small[i] ? MIN : Math.max(MIN, left * f / big)), over = Math.min(1, R / asked.reduce((a, w) => a + w, 0));
  const widths = asked.map(w => w * over), space = i => widths[i] - 10 - (i === groups.length - 1 ? 14 : 0);
  // A line cut where another box's line starts the same way shows from where they first
  // differ instead ("company-northamerica…" and "company-southamerican…" read "…northa…" and
  // "…southa…"); boxes alike even so are numbered.
  let fitted = lines.map((l, i) => l.map(v => fit(v, space(i))));
  const from = (i, j) => Math.max(0, ...lines.map((l, k) => { if (k === i || l[j] == null || l[j] === lines[i][j]) return 0; /* the same name is no distinction */ let p = 0; while (p < l[j].length && l[j][p] === lines[i][j][p]) p++; return p; }));
  fitted = fitted.map((f, i) => f.map((v, j) => { const p = v.endsWith('…') ? from(i, j) : 0; return p >= v.length - 1 && p < lines[i][j].length ? `…${fit(lines[i][j].slice(p), space(i) - 8)}` : v; })); // a name that is all prefix keeps its cut
  fitted = fitted.map((f, i) => fitted.some((g, j) => j !== i && g.join() === f.join()) ? [...f.slice(0, -1), `${fit(f.at(-1), space(i) - 16)} ${i + 1}`] : f);
  let x = 2;
  return groups.map(([id, ms], i) => {
    const w = widths[i], you = ms.every(n => n.steered) && dims.includes('who'), fill = who ? (you ? GREEN : SLATE) : FILLS[(i + 1) % FILLS.length];
    const box = [fill, who && you ? '#2e8b57' : fill, fitted[i], ms, x, w, you ? 0.45 : 0.14];
    x += w + 10;
    return box;
  });
}

// Each repository a packed blob, blobs in rows `W` wide. Circles shrink together until their
// area fits `room`, so a repository of hundreds cannot push every other one off the screen.
export function layout(data, W, room, gap = 18, rowGap = 30, top = 'who') {
  const nodes = data.sessions.map(s => ({ ...s, kids: 0, r: radius(s) }));
  nodes.forEach(n => { n.parent = nodes[n.parent]; if (n.parent) n.parent.kids++; });
  const k = Math.min(1, Math.sqrt(room / nodes.reduce((a, n) => a + Math.PI * n.r * n.r, 0)));
  nodes.forEach(n => { n.r = Math.max(0.9, n.r * k); });
  const colour = Object.fromEntries(data.areas), blobs = data.areas.map(([key]) => {
    const ms = nodes.filter(n => n.area === key).sort((a, b) => b.kids - a.kids || b.size - a.size);
    pack(ms);
    const x0 = -most(ms, n => n.r - n.x), x1 = most(ms, n => n.x + n.r), y0 = -most(ms, n => n.r - n.y), y1 = most(ms, n => n.y + n.r);
    return { key, ms, x0, x1, y0, w: Math.max(x1 - x0, key.length * 7.2), h: y1 - y0 };
  });
  const rows = [[]], labels = [];
  blobs.forEach(b => { const row = rows.at(-1); if (row.length && row.reduce((s, o) => s + o.w + gap, 0) + b.w > W - 4) rows.push([]); rows.at(-1).push(b); });
  const BOX = 26 + 14 * [].concat(top).length; // a line per dimension, then the count
  let y = BOX + 46;
  rows.forEach(row => {
    let x = (W - row.reduce((s, b) => s + b.w, 0) - gap * (row.length - 1)) / 2;
    row.forEach(b => {
      const dx = x - b.x0 + (b.w - (b.x1 - b.x0)) / 2;
      b.ms.forEach(n => { n.x += dx; n.y += y + 16 - b.y0; });
      labels.push({ x: x + b.w / 2, y: y + 6, text: b.key, colour: colour[b.key] });
      x += b.w + gap;
    });
    y += Math.max(0, ...row.map(b => b.h)) + rowGap;
  });
  const you = nodes.filter(n => n.steered), boxes = topRow(nodes, W, top);
  let seed = 7;
  const rnd = () => { seed = (seed * 1664525 + 1013904223) >>> 0; return seed / 2 ** 32; };
  const lines = boxes.flatMap(([, stroke, , ms, bx, bw, op]) => ms.map(n => {
    const x = bx + 8 + rnd() * (bw - 16), cy = n.y - n.r, mid = (cy - BOX) * 0.55;
    return `<path d="M${x},${BOX} C${x},${BOX + mid} ${n.x},${cy - mid * .6} ${n.x},${cy}" fill="none" stroke="${stroke}" stroke-width=".8" stroke-opacity="${op}" vector-effect="non-scaling-stroke"/>`;
  })).concat(data.links.map(([a, b]) => `<path d="M${nodes[a].x},${nodes[a].y} L${nodes[b].x},${nodes[b].y}" stroke="#6b6b6b" stroke-width=".9" stroke-opacity=".45" vector-effect="non-scaling-stroke"/>`));
  const svg = lines.join('') + boxes.map(([fill, , name, ms, bx, bw], i) => { // the last box keeps room for the menu's chevron
    const cx = bx + (bw - (i === boxes.length - 1 ? 14 : 0)) / 2;
    return `<rect x="${bx}" y="0" width="${bw}" height="${BOX}" rx="6" fill="${fill}"/>`
      + name.map((line, j) => `<text x="${cx}" y="${17 + 14 * j}" text-anchor="middle" fill="#fff" font-size="${j ? 12 : 13}" font-weight="${j ? 600 : 700}">${esc(line)}</text>`).join('')
      + `<text x="${cx}" y="${18 + 14 * name.length}" text-anchor="middle" fill="#e6efe9" font-size="11">${runs(ms)}${bw > 96 ? ' sessions' : ''}</text>`;
  }).join('')
    + nodes.map((n, i) => `<circle data-i="${i}" cx="${n.x.toFixed(1)}" cy="${n.y.toFixed(1)}" r="${n.r.toFixed(1)}" style="fill:${n.fill || colour[n.area]}" fill-opacity="${n.steered ? 1 : .42}" stroke="${n.r > 2 ? '#fff' : 'none'}" stroke-width=".6" vector-effect="non-scaling-stroke"/>`).join('');
  const X0 = Math.min(0, -most(nodes, n => n.r - n.x)), X1 = Math.max(W, most(nodes, n => n.x + n.r)); // a blob of tiny circles can outgrow W
  return { nodes, labels, colour, svg, X0, W: X1 - X0, H: y - 14, BOX, you: you.length, boxes: boxes.map(([, , , , bx, bw]) => [bx, bw]) };
}

// A repository name's width in the chart's 12px bold, measured where a canvas is, else a wide
// letter's worth each (CJK and other wide scripts at 13px), plus its 3px outline.
const ruler = globalThis.document?.createElement('canvas').getContext('2d');
const textWidth = t => 6 + (ruler ? (ruler.font = '700 12px system-ui, sans-serif', ruler.measureText(t).width) : [...t].reduce((w, c) => w + (c.codePointAt(0) > 0x2e80 ? 13 : 10), 0));
const label = (x, y, text, fill, more = '') => `<text x="${x}" y="${y}" style="fill:${fill};stroke:var(--surface)" font-size="12" font-weight="700" stroke-width="3" paint-order="stroke" ${more}>${esc(text)}</text>`;

// The card's picture: the sessions at card width, the biggest typed session of the three
// busiest repositories outlined and numbered, their titles in a key below.
export function picture(data, width, top = 'who', note = KEY, by = 'repo') {
  const W = Math.round(Math.min(Math.max(width, 300), 720)), L = layout(data, W, W * W * 0.14, 18, 30, top);
  const biggest = data.areas.slice(0, 3).map(([a]) => L.nodes.filter(n => n.steered && n.title && n.area === a).sort((x, y) => y.size - x.size)[0]).filter(Boolean);
  // Each number at the nearest spot that covers no circle and no repository's name, with a
  // leader back to its circle: nothing hides a neighbour. One with no such spot is not named.
  const heads = L.labels.map(g => { const w = textWidth(g.text) / 2 + 10; return [g.x - w, g.y - 20, g.x + w, g.y + 11]; });
  const free = (x, y) => !heads.some(([a, b, c, d]) => x > a && x < c && y > b && y < d) && x - 8 >= L.X0 && x + 8 <= L.X0 + L.W && y - 8 >= 0 && y + 8 <= L.H && L.nodes.every(o => Math.hypot(o.x - x, o.y - y) > o.r + 7);
  const spot = n => { for (let d = n.r + 9; d < 120; d += 4) for (let a = 0; a < 12; a++) { const x = n.x + d * Math.cos(a * Math.PI / 6 - Math.PI / 2), y = n.y + d * Math.sin(a * Math.PI / 6 - Math.PI / 2); if (free(x, y)) return [x, y]; } return null; };
  const named = [];
  for (const n of biggest) { const at = spot(n); if (at) { named.push(Object.assign(n, { at })); heads.push([at[0] - 16, at[1] - 16, at[0] + 16, at[1] + 16]); } } // a placed badge is kept clear too
  const rings = named.map((n, i) => {
    const [x, y] = n.at, d = Math.hypot(x - n.x, y - n.y);
    return `<circle cx="${n.x}" cy="${n.y}" r="${n.r}" fill="none" stroke="#111" stroke-width="1.6"/><path d="M${n.x + (x - n.x) * n.r / d},${n.y + (y - n.y) * n.r / d} L${x},${y}" stroke="#111" stroke-width="1"/>`
      + `<circle cx="${x}" cy="${y}" r="7" fill="#fff" stroke="#111" stroke-width="1.2"/><text x="${x}" y="${y + 3.5}" text-anchor="middle" font-size="10" font-weight="700" fill="#111">${i + 1}</text>`;
  }).join('');
  const last = L.boxes.at(-1), chevron = `<path d="M${last[0] + last[1] - 16},18 l4,4 l4,-4" stroke="#fff" stroke-width="1.8" fill="none"/>`;
  return { L, svg: `<svg viewBox="${L.X0} 0 ${L.W} ${L.H}" role="img" aria-label="Your sessions by ${({ repo: 'repository', worktree: 'worktree', tool: 'tool' })[by] || 'repository'}">${L.svg}${chevron}${rings}${L.labels.map(g => label(g.x, g.y, g.text, g.colour, 'text-anchor="middle"')).join('')}</svg>`,
    rest: (named.length ? `<p class="fg-hist-key">${named.map((n, i) => `<span><i style="background:${L.colour[n.area]}">${i + 1}</i>${esc(n.title)}</span>`).join('')}</p>` : '') + `<p class="muted">${note}</p>` };
}
// The card's picture, under the top-row menu `menu` (graph.js, its ticks), which stays mounted
// as the picture is redrawn and is laid over the row, so the row is the menu.
export function card(box, data, days, width, top = 'who', note = KEY, by = 'repo', menu = null) {
  if (!data.sessions.length) { box.innerHTML = `<p class="muted">${summary(data, days)}.</p>`; return; }
  if (!box.querySelector('.fg-hist-pic')) box.innerHTML = '<div class="fg-hist-pic"><div></div></div><div></div>';
  const pic = box.querySelector('.fg-hist-pic'), { L, svg, rest } = picture(data, width, top, note, by);
  if (menu && menu.parentElement !== pic) pic.prepend(menu);
  if (menu) menu.style.height = `${100 * L.BOX / L.H}%`;
  pic.lastElementChild.innerHTML = svg;
  box.lastElementChild.innerHTML = rest;
}

// The full view's picture: pan with one finger, pinch with two, wheel to zoom, tap a circle for
// its card. Titles are placed in screen space at a fixed size, biggest sessions first, each at
// the first spot beside its circle that covers no circle, box or other title; one that fits
// nowhere waits for a closer zoom. `inset()` is what the view's HUD covers.
export function view(stage, inset) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const g = document.createElementNS(svg.namespaceURI, 'g'), top = document.createElementNS(svg.namespaceURI, 'g');
  const pop = Object.assign(document.createElement('div'), { className: 'fg-pop sheet', hidden: true });
  const note = Object.assign(document.createElement('p'), { className: 'fg-note muted' }); // why there is no picture
  svg.append(g, top); stage.append(svg, pop, note);
  const measure = document.createElement('canvas').getContext('2d');
  let L = null, t = { x: 0, y: 0, k: 1 }, home = t, sel = null;
  const free = () => { const b = stage.getBoundingClientRect(), i = inset(); return { x: i.left + 10, y: i.top, w: b.width - i.left - i.right - 10, h: b.height - i.top - i.bottom, W: b.width, tools: i.tools }; };
  const fit = () => { const f = free(), k = Math.min(f.w / L.W, f.h / L.H); home = { k, x: f.x + (f.w - L.W * k) / 2 - L.X0 * k, y: f.y + (f.h - L.H * k) / 2 }; t = { ...home }; apply(); };
  function apply() {
    g.setAttribute('transform', `translate(${t.x},${t.y}) scale(${t.k})`);
    const f = free(), placed = [], out = [], S = n => ({ x: t.x + n.x * t.k, y: t.y + n.y * t.k, r: n.r * t.k });
    const circles = L.nodes.map(S), boxes = L.boxes.map(([bx, bw]) => ({ x0: t.x + bx * t.k, y0: t.y, x1: t.x + (bx + bw) * t.k, y1: t.y + L.BOX * t.k }));
    const over = (r, p) => r.x0 < p.x1 && r.x1 > p.x0 && r.y0 < p.y1 && r.y1 > p.y0;
    const inView = r => r.x0 >= 2 && r.x1 <= (r.y0 < f.tools ? f.x + f.w : f.W - 4) && r.y0 >= f.y - 6 && r.y1 <= f.y + f.h + 6; // clear of the tools column
    const hit = r => placed.some(p => over(r, p)) || boxes.some(p => over(r, p)) || circles.some(c => over(r, { x0: c.x - c.r, x1: c.x + c.r, y0: c.y - c.r, y1: c.y + c.r }));
    const width = (s, w) => { measure.font = `${w} 12px ${getComputedStyle(stage).fontFamily}`; return measure.measureText(s).width; };
    L.labels.forEach(gl => { // a repository's name lifts clear of circles, or waits
      const w = width(gl.text, 700), x = t.x + gl.x * t.k, y = t.y + gl.y * t.k;
      for (let lift = 0; lift <= 30; lift += 3) {
        const r = { x0: x - w / 2 - 2, y0: y - lift - 12, x1: x + w / 2 + 2, y1: y - lift + 3 };
        if (!hit(r)) { if (inView(r)) { placed.push(r); out.push(label(x, y - lift, gl.text, gl.colour, 'text-anchor="middle"')); } break; }
      }
    });
    const order = L.nodes.map((n, i) => [n, i]).filter(([n]) => n.steered && n.title).sort(([a], [b]) => b.size * (1 + b.kids) - a.size * (1 + a.kids));
    for (const [n, i] of order.slice(0, Math.round(10 * t.k / home.k))) {
      const c = circles[i], w = width(n.title, 600), h = 15;
      if (c.r < 2.5 && t.k < home.k * 1.6) continue; // a dot too small to point at
      search: for (let d = 0; d <= 90; d += 8) for (let a = 0; a < 16; a++) { // beside it, else outward with a leader
        const ux = Math.cos(a * Math.PI / 8), uy = Math.sin(a * Math.PI / 8), ax = c.x + ux * (c.r + 3 + d), ay = c.y + uy * (c.r + 3 + d);
        const x = ux > 0.3 ? ax : ux < -0.3 ? ax - w : ax - w / 2, y = uy > 0.3 ? ay : uy < -0.3 ? ay - h : ay - h / 2, r = { x0: x - 2, y0: y, x1: x + w + 2, y1: y + h };
        if (!inView(r) || hit(r)) continue;
        placed.push(r);
        if (d) out.unshift(`<path d="M${c.x + ux * c.r},${c.y + uy * c.r} L${ax},${ay}" style="stroke:var(--muted)" stroke-width="1" stroke-opacity=".7"/>`);
        out.push(label(x, y + 11.5, n.title, 'var(--fg)', 'font-weight="600"'));
        break search;
      }
    }
    if (sel != null) { const c = circles[sel]; out.push(`<circle cx="${c.x}" cy="${c.y}" r="${Math.max(c.r, 4) + 3}" fill="none" style="stroke:var(--fg)" stroke-width="2"/>`); }
    top.innerHTML = out.join('');
  }
  function select(i, centre) {
    sel = L?.nodes[i] ? i : null; pop.hidden = sel == null;
    if (sel == null) return L && apply();
    const n = L.nodes[i];
    if (centre) { const f = free(); t.k = Math.max(t.k, home.k * 2); t.x = f.x + f.w / 2 - n.x * t.k; t.y = f.y + f.h / 2 - n.y * t.k; }
    apply();
    const by = n.steered ? 'You started it' : n.parent ? `Started by an agent from “${esc(n.parent.title || 'an untitled session')}”` : 'Started by an agent';
    say.textContent = n.about ? [n.title || 'Sub-agent', n.area, n.tool, n.about].join(', ') : [named(n), n.area, n.branch, n.tool, mb(n), ago(n.last), usd(n), n.steered ? 'you started it' : n.parent ? `an agent from ${n.parent.title || 'an untitled session'} started it` : 'an agent started it',
      n.kids && `it started ${n.kids} agent session${n.kids > 1 ? 's' : ''}`].filter(Boolean).join(', ');
    if (n.about) return void (pop.innerHTML = `<b>${esc(n.title || 'Sub-agent')}</b><p class="muted">${esc(n.area)}${n.branch ? ` · ${esc(n.branch)}` : ''} · ${esc(n.tool)}</p><p class="muted">${esc(n.about)}</p>`); // a live pane
    pop.innerHTML = `<b>${esc(named(n))}</b><p class="muted">${esc(n.area)}${n.branch ? ` · ${esc(n.branch)}` : ''}${n.tool ? ` · ${esc(n.tool)}` : ''}</p>
      <p class="muted">${mb(n)} transcript · ${ago(n.last)} · ${usd(n)}</p><p class="muted">${by}${n.kids ? ` · started ${n.kids} agent session${n.kids > 1 ? 's' : ''}` : ''}</p>`;
  }
  const zoom = (f, mx, my) => { if (!L?.nodes.length) return; const r = stage.getBoundingClientRect(); mx ??= r.width / 2; my ??= r.height / 2; const k = Math.min(home.k * 40, Math.max(home.k / 2, t.k * f)); t = { k, x: mx - (mx - t.x) * k / t.k, y: my - (my - t.y) * k / t.k }; apply(); };
  const pts = new Map();
  let start = null, moved = false, on = null; // on: what the pointer went down on, as capture retargets the up
  const begin = () => { start = { t: { ...t }, pts: new Map([...pts].map(([k, v]) => [k, { ...v }])) }; };
  stage.addEventListener('pointerdown', e => { // Try again takes its own click
    if (e.target.closest('button')) return;
    if (!pts.size) on = e.target; else moved = true; // a second finger makes it a pinch, never a tap
    stage.setPointerCapture(e.pointerId); pts.set(e.pointerId, { x: e.clientX, y: e.clientY }); if (pts.size === 1) moved = false; begin(); });
  stage.addEventListener('pointermove', e => {
    if (!pts.has(e.pointerId)) return;
    pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const [a, b] = [...pts.values()], [a0, b0] = [...start.pts.values()];
    if (!b || !b0) { moved ||= Math.hypot(a.x - a0.x, a.y - a0.y) > 4; t = { ...start.t, x: start.t.x + a.x - a0.x, y: start.t.y + a.y - a0.y }; apply(); return; }
    moved = true; t = { ...start.t };
    const r = stage.getBoundingClientRect();
    zoom(Math.hypot(a.x - b.x, a.y - b.y) / Math.hypot(a0.x - b0.x, a0.y - b0.y), (a0.x + b0.x) / 2 - r.left, (a0.y + b0.y) / 2 - r.top);
  });
  const up = e => { if (!pts.delete(e.pointerId)) return; if (!moved && !pts.size) select(on?.dataset?.i == null ? null : +on.dataset.i); begin(); };
  stage.addEventListener('pointerup', up);
  stage.addEventListener('pointercancel', e => { pts.delete(e.pointerId); moved = true; begin(); }); // a cancelled touch selects nothing
  stage.addEventListener('wheel', e => { e.preventDefault(); const r = stage.getBoundingClientRect(); zoom(e.deltaY < 0 ? 1.15 : 1 / 1.15, e.clientX - r.left, e.clientY - r.top); }, { passive: false });
  // The keyboard's way through every session: arrows step through them biggest first, Escape closes.
  Object.assign(stage, { tabIndex: 0, role: 'application', ariaRoleDescription: 'session map', ariaLabel: 'Your sessions: arrow keys step through them, biggest first' });
  const say = Object.assign(document.createElement('p'), { role: 'status', ariaLive: 'polite' }); // a reader hears each session the arrows reach
  say.style.cssText = 'position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)';
  stage.append(say);
  stage.addEventListener('keydown', e => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (e.key === 'Escape' && sel != null) { e.preventDefault(); select(null); }
    if (!step || !L?.nodes.length) return;
    e.preventDefault();
    const order = L.order ||= L.nodes.map((_, i) => i).sort((a, b) => L.nodes[b].size - L.nodes[a].size), at = order.indexOf(sel);
    select(order[(at + step + order.length) % order.length], true);
  });
  new ResizeObserver(() => { if (L && stage.offsetWidth) { fit(); if (note.said && L.nodes.length) note.style.top = `${free().y}px`; } }).observe(stage); // the warning follows the HUD
  return {
    zoom, fit: () => L?.nodes.length && fit(), select: id => select(L?.nodes.findIndex(n => n.id === id), true), // by session id
    drawn: () => !!L?.nodes.length,
    close: () => !pop.hidden && (select(null), true), // Escape's: whether a card was open
    status(text, more = '') { // unchanged, Try again stays mounted; it follows the HUD's edge down
      const html = text && esc(text) + more;
      if (!L?.nodes.length) return;
      if (note.said !== html) note.innerHTML = note.said = html;
      note.style.top = `${free().y}px`;
    }, // a failed refresh, atop a picture still shown
    draw(data, why = '', top = 'who') { // laid out wider than the screen and fitted, so a pinch opens room for titles
      const f = free();
      note.innerHTML = note.said = why; note.style.top = ''; svg.style.display = why ? 'none' : ''; pts.clear(); on = null; // a gesture begun on the old picture ends with it
      L = layout(data, Math.max(f.w, 340) * 1.25, (Math.max(f.w, 340) * 1.25) ** 2 * 0.3, 60, 70, top);
      g.innerHTML = L.svg; sel = null; pop.hidden = true;
      fit();
      return L;
    },
  };
}

// The view's counts, key and jump-to callouts, in the shapes graph.js's Live ones take; a
// callout names its session by id, which both pictures know it by.
export function hud(data, days, top = 'who') {
  const S = data.sessions, kids = S.map(() => 0);
  S.forEach(s => { if (s.parent >= 0) kids[s.parent]++; });
  const you = S.filter(s => s.steered), titled = S.map((s, i) => [s, i]).filter(([s]) => s.steered); // untitled ones too: the biggest may have no title
  const big = f => titled.reduce((a, x) => !a || f(x) > f(a) ? x : a, null), ages = S.map(s => Date.now() / 1000 - s.last);
  return {
    stats: [['', runs(S), `Sessions ${from(data)}`.trim()], ['go', you.length, 'You typed into'], ['', runs(S) - you.length, 'Agents started'],
      // What the range cost, of the sessions with a cost on record (those still open in a pane).
      ...(() => { const known = S.filter(s => s.cost != null), sum = known.reduce((a, s) => a + s.cost, 0);
        return [['', known.length ? usd({ cost: sum }) : '–', known.length ? known.length < S.length ? `Cost · ${known.length} known` : 'Cost' : 'Cost: no data']]; })(),
      ['opt', new Set(S.map(s => s.repo || s.area)).size, 'Repos'], ['opt', days === 'All' ? `${Math.ceil(Math.max(0, most(ages, a => a)) / 86400)}d` : days, 'Days']],
    legend: `<p>${KEY}</p><div class="fg-key">${[['border:1.5px solid var(--muted)', 'Size: transcript'], ['background:#4e79a7', 'You typed'],
      ['background:#4e79a7;opacity:.42', 'Agent started, or several runs'], // a line's colour is its box's: who started it, or its account or tool
      ...[...[].concat(top).join() === 'who' ? [['#2e8b57', 'You started'], [SLATE, 'Agent started']] : [['var(--muted)', `To its box: ${esc([].concat(top).join(' · '))}`]], ['#9a9a9a', 'Same branch / PR']]
        .map(([c, t]) => [`width:16px;height:0;border-radius:0;border-top:2px solid ${c}`, t])].map(([css, t]) => `<span><i style="${css}"></i>${t}</span>`).join('')}</div>`,
    calls: [['Most expensive', big(([s]) => s.cost ?? -1), ([s]) => usd(s)], ['Biggest session', big(([s]) => s.size), ([s]) => mb(s)], ['Most agents started', big(([, i]) => kids[i]), ([, i]) => String(kids[i])]]
      .filter(([title, x]) => x && (title !== 'Most agents started' || kids[x[1]]) && (title !== 'Most expensive' || x[0].cost != null)).map(([title, x, v]) => ['', title, x[0].id, `${x[0].area} / ${x[0].title || 'Untitled session'}`, v(x)]),
  };
}

// The app's filters, as Live's panes take them: the accounts picked (by config dir) and the
// agents picked. A session's parent and links are renumbered to the ones kept, and each keeps
// the id the pictures and callouts know it by.
const scopes = new WeakMap(); // one scoping per answer and filter, so a poll redraws nothing
export function scoped(data, { dirs = [], tools = [] } = {}) {
  const k = JSON.stringify([dirs, tools]), memo = scopes.get(data);
  if (memo?.k === k) return memo.v;
  const v = scope(data, dirs, tools);
  scopes.set(data, { k, v });
  return v;
}
function scope(data, dirs, tools) {
  const keep = data.sessions.map((s, i) => ({ ...s, id: `hist:${s.id ?? i}` }))
    .map((s, i) => [s, i]).filter(([s]) => (!dirs.length || dirs.includes(s.account_dir)) && (!tools.length || tools.includes(s.tool)));
  const at = new Map(keep.map(([, i], j) => [i, j])), sessions = keep.map(([s]) => ({ ...s, parent: at.get(s.parent) ?? -1 }));
  return { ...data, sessions, links: data.links.filter(l => l.every(i => at.has(i))).map(l => l.map(i => at.get(i))) };
}

// Group the sessions by repository, worktree (repository and branch) or tool: the nine with
// most work get a colour each, the rest share Other's grey.
export const GROUPS = [['repo', 'Repo'], ['worktree', 'Worktree'], ['tool', 'Tool']];
const COLOURS = ['#4e79a7', '#f28e2b', '#59a14f', '#e15759', '#76b7b2', '#edc948', '#b07aa1', '#ff9da7', '#9c755f'];
const groupings = new WeakMap(); // one per answer and grouping, so a poll redraws nothing
export function regroup(data, by) {
  const memo = groupings.get(data)?.[by];
  if (memo) return memo;
  const v = group(data, by);
  groupings.set(data, { ...groupings.get(data), [by]: v });
  return v;
}
function group(data, by) {
  // A repository named Other shares Other's bucket, kept last and once.
  const repo = s => s.repo || s.area || 'no folder', key = s => by === 'repo' ? repo(s) : by === 'tool' ? (Object.hasOwn(TOOL_NAMES, s.tool) ? TOOL_NAMES[s.tool] : s.tool || 'other') : s.branch ? `${repo(s)} @ ${s.branch}` : repo(s);
  const work = new Map();
  data.sessions.forEach(s => work.set(key(s), (work.get(key(s)) || 0) + s.size + 1));
  const ranked = [...work].sort((a, b) => b[1] - a[1]).map(([k]) => k).filter(k => k !== 'Other'), kept = new Set(ranked.slice(0, COLOURS.length));
  const other = ranked.length > COLOURS.length || work.has('Other');
  return { ...data, areas: [...ranked.slice(0, COLOURS.length).map((k, i) => [k, COLOURS[i]]), ...other ? [['Other', '#bab0ac']] : []],
    sessions: data.sessions.map(s => ({ ...s, area: kept.has(key(s)) ? key(s) : 'Other' })) };
}

// History's sessions as panes, for the radial: each session you typed into is an idle pane of
// its tool, in its repository and branch, aged by when it last ran. Agents' sessions, nine in
// ten of a week, stay in the sessions picture: a radial of a thousand reads as a smudge.
export const asPanes = data => data.sessions.filter(s => s.steered).map(s => ({ pane_id: s.id, tool: s.tool, session: s.repo, activity: 'idle', state_since: s.last, account: s.account, account_dir: s.account_dir, cost: usd(s), // its card's Cost row
  title: named(s), cwd: '', model: '',
  // Its own repository, and a ring per branch: the radial keys worktrees by path.
  worktree: { key: s.repo, repo: s.repo, path: `${s.repo}@${s.branch}`, branch: s.branch || undefined } }));
