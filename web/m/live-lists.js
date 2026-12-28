// Lists that change on their own (a poll, not a tap). What moved slides from where it was, what
// is new slides in, and a tap never lands on an action that moved under it: docs/design/live-lists.md.
const SLIDE_MS = 260;
// A finger already on its way when a list changes was aimed at the list as it had been.
const HOLD_MS = 450;
// A list just opened shifts a few times as it fills in, and its first tap is not to be lost: there,
// only one too soon to have seen the shift, where another action had been.
const LOAD_MS = 3000, REACT_MS = 250;
const ACTION = "a, button, summary, input, [role=link]", LINE = "article"; // a pull request's line, between its actions, takes a long press
const still = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
// A pane keeps its place whether it is drawn as a row or a card.
const keyOf = (node) => node._p?.pane_id ?? node._pr?.url ?? node._key ?? (node.dataset.key || node.id || node.getAttribute("href") || node);
// The same action, though a repaint drew it as a new element: two panes', or two pull requests',
// answers may read alike, and so may one question's and the next one's (_asks: what it answers).
const labelOf = (el) => el.dataset.key || el.getAttribute("href") || el.ariaLabel || el.textContent;
const same = (a, b) => a.asks === b.asks && (a.el === b.el || !a.el.isConnected && a.item === b.item && a.pr === b.pr && labelOf(a.el) === labelOf(b.el));
const identify = (el, node) => ({ el, asks: el._asks, item: keyOf(node), pr: el.closest("article")?._pr?.url });
const onScreen = ({ y, h }) => y < innerHeight && y + h > 0;
const near = ({ y, h }) => y < 2 * innerHeight && y + h > -innerHeight; // or within a screen of it, to slide in from there
const scrolled = (box) => box ? box.scrollTop + scrolled(box.parentElement) : 0;
// How far an action's own strips (Live screens' swipe) have been scrolled sideways, up to its list's box:
// a swipe moves the action, not the list. A press is judged where it was aimed: past the sideways scroll
// the reader made since a change, not one the change made (a strip that shrank and scrolled back).
const swiped = (el, box) => !el || el === box ? 0 : el.scrollLeft + swiped(el.parentElement, box);

// `lists()` gives [a list's items, what it is a list of]: another pane's overview is another list, not
// this one changed (and a falsy one is not shown yet). They come from their boxes' children, as a
// selector would search the whole page on every paint. Returns live(paint): `paint`, its changes shown as above.
export function liveLists(lists) {
  let slides = new WeakMap(), opened = []; // item -> its slide; when each list was, and what of
  let painting = false, pressed = null, shifts = []; // shifts: the lists as they were before each recent one

  // Where an item is laid out, apart from how far a slide still has it from there (dx, dy).
  function measure(node) {
    const r = node.getBoundingClientRect(), at = slides.has(node) ? new DOMMatrix(getComputedStyle(node).transform) : { e: 0, f: 0 };
    return { node, dx: at.e, dy: at.f, x: r.x - at.e, y: r.y - at.f, h: r.height };
  }
  // What is on screen, with its actions, or near it; of a long list's other rows only which way they are, as
  // measuring hundreds on every paint would cost a phone its scrolling.
  const read = () => lists().map(([nodes, of]) => {
    const items = new Map(), away = new Map(), actions = new Map(), scrolls = new Map(), strips = new Map();
    for (let start = 0, end; start < nodes.length; start = end) {
      const parent = nodes[start].parentElement;
      for (end = start; nodes[end]?.parentElement === parent;) end++;
      scrolls.set(parent, scrolled(parent));
      let from = start;
      const long = end - start > 30;
      if (long && !nodes[start].offsetParent) continue; // the other layout's
      if (long) for (let to = end; from < to;) { const mid = (from + to) >> 1; if (nodes[mid].getBoundingClientRect().bottom > -innerHeight) to = mid; else from = mid + 1; }
      for (let n = start; n < end; n++) {
        const node = nodes[n], item = n >= from && measure(node);
        if (item && !item.h) continue;
        if (item && near(item)) items.set(keyOf(node), item); else away.set(keyOf(node), { node, below: item ? item.y > 0 : false });
        if (item && long && item.y >= 2 * innerHeight) { for (n++; n < end; n++) away.set(keyOf(nodes[n]), { node: nodes[n], below: true }); }
      }
    }
    for (const item of items.values()) if (onScreen(item)) for (const el of [item.node, ...item.node.querySelectorAll(`${ACTION}, ${LINE}`)]) {
      const box = el.matches(`${ACTION}, ${LINE}`) && el.checkVisibility?.() !== false && el.getBoundingClientRect(); // not a closed menu's
      const sx = swiped(el.parentElement, item.node.parentElement);
      strips.set(el.parentElement, sx);
      if (box.height) actions.set(el, { ...identify(el, item.node), box, x: box.x - item.dx + sx, y: box.y - item.dy });
    }
    return { of, items, away, actions, scrolls, strips };
  });
  const apart = (a, b) => Math.abs(a.x - b.x) > 1 || Math.abs(a.y - b.y) > 1;

  function slide(node, x, y, isNew, above, filled = false) {
    slides.get(node)?.cancel();
    if (still()) { // no motion: an outline that fades says which ones
      if (isNew && !filled || above) node.animate({ outline: ["2px solid var(--accent)", "2px solid transparent"], outlineOffset: ["-2px", "-2px"] }, 1200);
      return;
    }
    const run = node.animate([{ transform: `translate(${x}px, ${y}px)`, ...(isNew && { opacity: 0 }) }, { transform: "none" }], { duration: SLIDE_MS, easing: "cubic-bezier(.2, 0, 0, 1)", ...(isNew && !filled && { delay: SLIDE_MS / 2, fill: "backwards" }) }); // new: once its room has opened
    slides.set(node, run);
    node.classList.toggle("sliding-over", above);
    run.onfinish = run.oncancel = () => { if (slides.get(node) === run) { slides.delete(node); node.classList.remove("sliding-over"); } };
  }

  function show(before, after) {
    const now = performance.now();
    shifts = shifts.filter((s) => now - s.at < HOLD_MS);
    after.forEach(({ of, items, away, actions, scrolls, strips }, i) => {
      const was = before[i];
      if (!of || was.of !== of || !was.items.size && !was.away.size) { opened[i] = now; return; } // just opened: nothing has moved
      // `scrolls` as they are after: the browser may have held the reader's place through the change.
      if ([...was.actions].some(([el, had]) => !actions.has(el) || had.asks !== actions.get(el).asks || apart(actions.get(el), had))) shifts.push({ ...was, list: i, scrolls, strips, at: now, loading: now - opened[i] < LOAD_MS });
      const filled = ![...items.keys()].some((key) => was.items.has(key) || was.away.has(key)); // nothing was there before: no room to wait for, nothing to tell apart
      const moves = [], move = (from, to) => { if ((onScreen(from) || onScreen(to)) && (apart(from, to) || from.node !== to.node && (from.dx || from.dy))) moves.push({ from, to, far: Math.abs(from.y - to.y) }); };
      for (const [key, to] of items) {
        const from = was.items.get(key), far = was.away.get(key);
        if (from) move(from, to);
        else if (far) move({ ...to, node: far.node, dx: 0, dy: 0, y: far.below ? innerHeight : -to.h }, to); // from its edge of the screen
        else if (onScreen(to)) slide(to.node, -24, 0, true, false, filled);
      }
      for (const [key, from] of was.items) if (away.has(key)) move(from, measure(away.get(key).node));
      for (const m of moves) {
        const { from, to } = m;
        // Of two that change places, the one going further passes over the other.
        const above = moves.some((o) => (from.y - o.from.y) * (to.y - o.to.y) < 0 && m.far > o.far);
        slide(to.node, from.x + from.dx - to.x, from.y + from.dy - to.y, false, above);
      }
    });
  }

  // Whether a press on `el` at (x, y) was aimed at the list as it had been: at another action that was
  // there, or before `el` came there.
  function misses({ el, node, list }, x, y) {
    const now = performance.now(), lately = shifts.filter((s) => now - s.at < (s.loading ? REACT_MS : HOLD_MS) && s.list === list);
    if (!lately.length) return false;
    const it = identify(el, node), scroll = scrolled(node.parentElement), sx = swiped(el.parentElement, node.parentElement);
    return lately.some((s) => {
      const at = y + scroll - (s.scrolls.get(node.parentElement) ?? scroll); // scrolled since: where it was then
      const had = [...s.actions.values()].filter((a) => el.matches(LINE) || !a.el.matches(LINE)); // a line lies under its own actions
      const aim = x + sx - (s.strips.get(el.parentElement) ?? sx); // swiped since: where it was then
      const there = had.filter(({ box: b }) => aim >= b.left && aim < b.right && at >= b.top && at < b.bottom);
      return !there.some((a) => same(a, it)) && (there.length > 0 || !s.loading && had.some((a) => same(a, it))); // one may lie over another
    });
  }

  // An action does only what was pressed, and only if the press was aimed at it: not one that came
  // under the finger, before it touched or before it lifted. A key's click (detail 0) has no aim.
  const action = (e) => e.target.closest?.(ACTION) ?? e.target.closest?.(LINE), listed = (el) => el && lists().map(([nodes], list) => ({ el, list, node: nodes.find((n) => n.contains(el)) })).find((it) => it.node);
  addEventListener("pointerdown", (e) => { const it = listed(action(e)); pressed = { on: it && identify(it.el, it.node), missed: !!it && misses(it, e.clientX, e.clientY) }; if (pressed.missed) e.stopImmediatePropagation(); }, true); // nor does it start a long press
  addEventListener("mousedown", (e) => { if (pressed?.missed) e.preventDefault(); }, true); // nor focuses a field
  addEventListener("pointercancel", () => { pressed = null; }, true);
  for (const type of ["click", "auxclick"]) addEventListener(type, (e) => {
    const press = pressed, it = listed(action(e));
    pressed = null;
    if (!e.detail || !press || !it) return;
    if (!press.missed && press.on && same(press.on, identify(it.el, it.node))) { shifts = []; return; } // taken: the list is as the reader sees it, and what the tap moves is theirs
    e.preventDefault(); e.stopImmediatePropagation();
  }, true);

  const live = (paint) => (...args) => {
    if (painting || document.hidden) return paint(...args);
    painting = true;
    try {
      const before = read(), done = paint(...args);
      show(before, read());
      return done;
    } finally { painting = false; }
  };
  live.forget = (list) => { if (painting) return; const other = (i) => list != null && i !== list; shifts = shifts.filter((s) => other(s.list)); opened = lists().map((_, i) => other(i) ? opened[i] : performance.now()); }; // the reader went elsewhere, or asked for another `list`: nothing there has moved
  return live;
}
