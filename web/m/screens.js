// Live screens (docs/design/screens-wall.md): the screens of the panes doing something, small.
// At the desk a card heads the dashboard, Needs-you tiles first and taller, the idle only counted;
// on a phone a strip atop the Sessions list, the next screen peeking. A tile opens its pane.
// Hidden under two panes, and when nothing is working or waiting. The screens come from
// POST /api/screens every few seconds while the wall is in view: just the rows a tile shows, just
// the screens that moved since the last read, and on a phone just the one in view and its neighbours.
import { markEnding, newestFirst, paneName } from './pane-model.js';

const REFRESH_MS = 4000;
const groupOf = cls => cls === 'waiting' ? 'need' : cls === 'running' || cls === 'compacting' ? 'busy' : 'idle'; // a quota block waits, as idle

// The tiles, Needs you then working, each newest first; the idle are only counted. `badge` is app.js's badgeOf.
export function wallOf(panes, badge) {
  const of = key => panes.filter(p => groupOf(badge(p).cls) === key).sort(newestFirst);
  const need = of('need'), busy = of('busy');
  return { need, busy, tiles: [...need, ...busy], idle: panes.length - need.length - busy.length };
}

// ctx: { post, reconcile, badge, link, logos }. Returns render(root, panes, phone), called on every
// repaint; while the wall is off screen (scrolled away, another page, a hidden tab) it reads nothing.
export function setupScreens(ctx) {
  const screens = new Map();
  let wall = null, rows = 0, phone = false, seen = false, settle = null, reading = false, again = false;
  const paint = () => {
    for (const tile of wall.querySelectorAll('.sw-tile')) {
      const s = screens.get(tile._key), pre = tile.querySelector('pre'), css = getComputedStyle(pre);
      pre.classList.toggle('sw-none', !s); // not read yet, or another machine's pane: its headline
      // The rows this tile holds, from the bottom, blank ones on top dropped: the screen starts at the top.
      const fits = Math.max(1, Math.floor((pre.parentNode.clientHeight - 2 * parseFloat(css.paddingTop)) / parseFloat(css.lineHeight)));
      const text = s ? s.text.split('\n').slice(-fits).join('\n').replace(/^\s*\n/, '') : tile._p.headline || '';
      if (pre.textContent !== text) pre.textContent = text;
    }
  };
  const get = async () => {
    const tiles = [...wall.querySelectorAll('.sw-tile')];
    if (!tiles.length || document.hidden || !seen) return;
    const line = parseFloat(getComputedStyle(tiles[0].querySelector('pre')).lineHeight);
    const fit = Math.ceil(Math.max(...tiles.map(t => t.querySelector('.sw-screen').clientHeight)) / line);
    if (fit !== rows) { rows = fit; screens.clear(); } // taller tiles need every screen again
    // A phone's tile in view: the first whose measured middle is past the strip's edge (one before it only peeks).
    const edge = wall.lastChild.getBoundingClientRect().left, middle = (r) => r.left + r.width / 2;
    const at = Math.max(0, tiles.findIndex(t => middle(t.getBoundingClientRect()) > edge));
    const ids = tiles.map(t => t._key).slice(phone ? Math.max(0, at - 1) : 0, phone ? at + 2 : undefined);
    const have = Object.fromEntries(ids.filter(id => screens.has(id)).map(id => [id, screens.get(id).id]));
    const got = await ctx.post('/api/screens', { rows, panes: ids, have });
    for (const [id, s] of Object.entries(got)) screens.set(id, s);
    paint();
  };
  // One read at a time, so an older reply never lands over a newer one; asks meanwhile (a tick, a
  // swipe) make one more read after it, however many. A failed read waits for the next.
  const read = () => {
    if (reading) { again = true; return; }
    reading = true;
    get().catch(() => {}).finally(() => { reading = false; if (again) { again = false; read(); } });
  };
  const tick = () => { read(); setTimeout(tick, REFRESH_MS); };
  // A swipe reads the screens it lands on at once, not on the next tick.
  const swiped = () => { clearTimeout(settle); settle = setTimeout(read, 150); };
  const tile = () => {
    const a = document.createElement('a');
    a.className = 'sw-tile';
    a.innerHTML = '<span class="sw-head"><span class="pane-icon"><img alt=""></span><b></b><span class="sw-sess"></span><span class="badge"></span></span><span class="sw-screen"><pre></pre></span>';
    return a;
  };
  const fill = (a, p) => {
    const { cls, label } = ctx.badge(p);
    a._p = p;
    markEnding(a, p); // a pane being closed takes no tap here either
    a.classList.toggle('need', cls === 'waiting');
    ctx.link(a, p.pane_id);
    const img = a.querySelector('img'), src = ctx.logos[p.tool] || '/tmux-logomark.svg';
    if (img.getAttribute('src') !== src) img.src = src;
    a.querySelector('b').textContent = paneName(p);
    a.querySelector('.sw-sess').textContent = p.session || '';
    a.ariaLabel = [paneName(p), p.session, label].filter(Boolean).join(', '); // not the whole screen
    Object.assign(a.querySelector('.badge'), { className: `badge ${cls}`, textContent: label });
  };
  return (root, panes, onPhone) => {
    const w = wallOf(panes, ctx.badge);
    root.hidden = panes.length < 2 || !w.tiles.length;
    wall = root; phone = onPhone;
    if (!root.firstChild) {
      root.innerHTML = '<div class="sw-title"><h3>Live screens</h3><span></span></div><div class="sw-grid"></div>';
      root.lastChild.addEventListener('scroll', swiped, { passive: true });
      new IntersectionObserver(([e]) => { seen = e.isIntersecting; if (seen) read(); }).observe(root);
      tick();
    }
    const counts = [w.need.length && `<b>${w.need.length} need you</b>`, w.busy.length && `${w.busy.length} working`, w.idle && `${w.idle} idle`];
    root.querySelector('.sw-title span').innerHTML = counts.filter(Boolean).join(' · ');
    ctx.reconcile(root.lastChild, w.tiles, p => p.pane_id, tile, fill);
    for (const id of screens.keys()) if (!w.tiles.some(p => p.pane_id === id)) screens.delete(id); // gone, or gone idle
    paint();
    return root;
  };
}
