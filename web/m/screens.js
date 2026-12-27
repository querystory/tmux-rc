// Live screens (docs/design/screens-wall.md): the screens of the panes doing something, small.
// At the desk a card heads the dashboard, Needs-you tiles large, then the working ones, the idle
// only counted; on a phone a strip atop the Sessions list, the next screen peeking. A tile opens
// its pane. Hidden under two panes, and when nothing is working or waiting.
// The screens come from POST /api/screens every few seconds while the wall is on screen: just
// the rows a tile shows, just the panes whose screen moved since the last read, and on a phone
// just the screen in view and its neighbours.
import { newestFirst, paneName } from './pane-model.js';

export const REFRESH_MS = 4000;
const groupOf = cls => cls === 'waiting' ? 'need' : ['idle', 'snoozed', 'unknown'].includes(cls) ? 'idle' : 'busy';

// The tiles, Needs you then working, each newest first; the idle are only counted. `badge` is app.js's badgeOf.
export function wallOf(panes, badge) {
  const of = key => panes.filter(p => groupOf(badge(p).cls) === key).sort(newestFirst);
  const need = of('need'), busy = of('busy');
  return { need, busy, tiles: [...need, ...busy], idle: panes.length - need.length - busy.length };
}

// The panes a read asks for: every tile at the desk; on a phone the one in view and its neighbours.
export const wanted = (ids, at, phone) => phone ? ids.slice(Math.max(0, at - 1), at + 2) : ids;

// ctx: { post, reconcile, badge, link, logos }. Returns render(root, panes, phone), called on every
// repaint; while the wall is off screen (another page, a hidden tab) its refresh reads nothing.
export function setupScreens(ctx) {
  const screens = new Map();
  let wall = null, rows = 0, timer = null, phone = false, settle = null;
  const paint = () => {
    for (const tile of wall.querySelectorAll('.sw-tile')) {
      const s = screens.get(tile._key), pre = tile.querySelector('pre');
      pre.classList.toggle('sw-none', !s); // not read yet, or another machine's pane: its headline
      const text = s ? s.text : tile._p.headline || '';
      if (pre.textContent !== text) pre.textContent = text;
    }
  };
  const read = async () => {
    const tiles = [...wall.querySelectorAll('.sw-tile')];
    if (!tiles.length || document.hidden || !wall.getClientRects().length) return;
    const line = parseFloat(getComputedStyle(tiles[0].querySelector('pre')).lineHeight);
    const fit = Math.ceil(Math.max(...tiles.map(t => t.querySelector('.sw-screen').clientHeight)) / line);
    if (fit !== rows) { rows = fit; screens.clear(); } // taller tiles need every screen again
    const at = Math.round(wall.lastChild.scrollLeft / (tiles[0].offsetWidth || 1));
    const ids = wanted(tiles.map(t => t._key), at, phone);
    const have = Object.fromEntries(ids.filter(id => screens.has(id)).map(id => [id, screens.get(id).id]));
    const got = await ctx.post('/api/screens', { rows, panes: ids, have });
    for (const [id, s] of Object.entries(got)) screens.set(id, s);
    paint();
  };
  const tick = async () => {
    if (!wall.isConnected) { timer = null; return; }
    await read().catch(() => {}); // a missed read waits for the next
    timer = setTimeout(tick, REFRESH_MS);
  };
  // A swipe reads the screens it lands on at once, not on the next tick.
  const swiped = () => { clearTimeout(settle); settle = setTimeout(() => read().catch(() => {}), 150); };
  const tile = () => {
    const a = document.createElement('a');
    a.className = 'sw-tile';
    a.innerHTML = '<span class="sw-head"><span class="pane-icon"><img alt=""></span><b></b><span class="sw-sess"></span><span class="badge"></span></span><span class="sw-screen"><pre></pre></span>';
    return a;
  };
  const fill = (a, p) => {
    const { cls, label } = ctx.badge(p);
    a._p = p;
    a.classList.toggle('need', cls === 'waiting');
    ctx.link(a, p.pane_id);
    const img = a.querySelector('img'), src = ctx.logos[p.tool] || '/tmux-logomark.svg';
    if (img.getAttribute('src') !== src) img.src = src;
    a.querySelector('b').textContent = paneName(p);
    a.querySelector('.sw-sess').textContent = p.session || '';
    Object.assign(a.querySelector('.badge'), { className: `badge ${cls}`, textContent: label });
  };
  return (root, panes, onPhone) => {
    const w = wallOf(panes, ctx.badge);
    root.hidden = panes.length < 2 || !w.tiles.length;
    if (!root.firstChild) {
      root.innerHTML = '<div class="sw-title"><h3>Live screens</h3><span></span></div><div class="sw-grid"></div>';
      root.lastChild.addEventListener('scroll', swiped, { passive: true });
    }
    wall = root; phone = onPhone;
    const counts = [w.need.length && `<b>${w.need.length} need you</b>`, w.busy.length && `${w.busy.length} working`, w.idle && `${w.idle} idle`];
    root.querySelector('.sw-title span').innerHTML = counts.filter(Boolean).join(' · ');
    ctx.reconcile(root.lastChild, w.tiles, p => p.pane_id, tile, fill);
    for (const id of screens.keys()) if (!w.tiles.some(p => p.pane_id === id)) screens.delete(id); // gone, or gone idle
    paint();
    if (!timer) { timer = -1; tick(); } // one loop, however many repaints land during its first read
    return root;
  };
}
