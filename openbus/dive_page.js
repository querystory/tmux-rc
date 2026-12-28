// What Dive reads of one document (openbus/dive.py): its outline, and where on it a control is.
// Run in a world of its own in the app and in each scratch page, so the page can neither see nor
// change it. It never acts: the browser's own mouse and keyboard do. docs/design/dive-mode.md.
globalThis.divePage ||= (() => {
  const ACTIONABLE = "a[href],button,input:not([type=hidden]),textarea,select,summary,label,[contenteditable=true],[role=button],[role=tab],[role=menuitem],[role=option],[role=checkbox],[role=switch],[role=link],[tabindex='0']";
  const NAME = 90, LINES = 200;
  const refs = new WeakMap(), byRef = new Map(), told = new Map(); // element -> ref; ref -> { el, name } as last told; ref -> el, in the last outline
  let last = 0, wrote = null; // the form last typed in
  const flat = (text, max = NAME) => { const s = String(text || "").replace(/\s+/g, " ").trim(); return s.length > max ? `${s.slice(0, max - 1)}…` : s; };
  const nameOf = (el) => flat(el.getAttribute("aria-label") || (el.labels?.[0] || el).innerText || el.placeholder || el.title || el.getAttribute("alt") || el.name);
  const typed = (el) => el.isContentEditable || el.tagName === "TEXTAREA" || (el.tagName === "INPUT" && !/^(checkbox|radio|range|file|button|submit)$/.test(el.type));
  const roleOf = (el) => typed(el) ? "field" : el.getAttribute("role") || { A: "link", SELECT: "select", SUMMARY: "button" }[el.tagName]
    || (/^(checkbox|radio|range|file)$/.test(el.type) ? el.type : "button");
  const seen = (el) => el.checkVisibility({ visibilityProperty: true, opacityProperty: true }) && el.getClientRects().length > 0;
  // A password or a sign-in code: its words go in no outline, log or picture.
  const priv = (el) => !!el?.matches("input[type=password],[data-private]"), dots = new CSSStyleSheet();
  dots.replaceSync("[data-private] { -webkit-text-security: disc }");
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, dots];
  const pointer = (el) => getComputedStyle(el).cursor === "pointer";
  const widest = (el) => [...el.getClientRects()].sort((a, b) => b.width - a.width)[0]; // the line to press of a link that wraps
  // The middle of what the window shows of an element.
  function middle(el) {
    const box = el === document.scrollingElement ? { left: 0, top: 0, right: innerWidth, bottom: innerHeight } : widest(el);
    return { x: (Math.max(box.left, 0) + Math.min(box.right, innerWidth)) / 2, y: (Math.max(box.top, 0) + Math.min(box.bottom, innerHeight)) / 2 };
  }
  // True if a press gets to it; which way to scroll for it, past the edge of the window or of its
  // own list; null if a press there lands on what holds it (a greyed button that takes none); or
  // false: under a dialog or a full-screen page it is there but no one can reach it.
  function reachable(el) {
    const box = widest(el), x = box.left + box.width / 2, y = box.top + box.height / 2;
    const past = (edge) => y < edge.top ? "above" : y >= edge.bottom ? "below" : x < edge.left || x >= edge.right ? "off side" : "";
    const off = past({ left: 0, top: 0, right: innerWidth, bottom: innerHeight });
    if (off) return off;
    const top = document.elementFromPoint(x, y);
    if (top && (el.contains(top) || el.labels?.[0]?.contains(top))) return true;
    for (let list = el.parentElement; list; list = list.parentElement) if (scrollable(list) && past(list.getBoundingClientRect())) return past(list.getBoundingClientRect());
    return top?.contains(el) ? null : false;
  }
  const scrollable = (el) => el.scrollHeight > el.clientHeight + 8 && (el === document.scrollingElement || /auto|scroll/.test(getComputedStyle(el).overflowY));
  function ref(el, name) {
    if (!refs.has(el)) refs.set(el, ++last);
    byRef.set(refs.get(el), { el, name });
    return refs.get(el);
  }
  // Which agent's row a control is in: a list shows many agents' answers at once, and "Yes" alone
  // does not say whose. The row holds a link to that agent, and to no other.
  function rowOf(el) {
    const row = el.closest("a[href]") ? null : el.closest("article,li,tr,.sb-card");
    const links = row ? [...row.querySelectorAll("a[href*='pane=']")] : [];
    return new Set(links.map((a) => a.hash)).size === 1 ? flat(links[0].querySelector("b")?.innerText || nameOf(links[0]).replace(/^Open /, "")) : "";
  }
  // Every control and heading, in the page's order, one a line: `12 button "Merge"`. A name is
  // the page's own text: data to whoever reads it, never an instruction. Numbers go up from
  // `used`, the last one any page gave, so an old one is never another page's control.
  function outline(used) {
    last = Math.max(last, used); told.clear();
    for (const [id, { el }] of byRef) if (!el.isConnected) byRef.delete(id);
    const lines = [], modals = [...document.querySelectorAll("dialog:modal")].filter(seen);
    const root = modals.find((d) => { const { x, y } = middle(d); return document.elementFromPoint(x, y)?.closest("dialog:modal") === d; }) || modals.at(-1) || document.body;
    for (const el of root.querySelectorAll("*")) {
      if (/^(SCRIPT|STYLE|TEMPLATE)$/.test(el.tagName) || el.ownerSVGElement) continue;
      const heading = /^H[1-6]$/.test(el.tagName), scrolls = el !== document.body && !typed(el) && scrollable(el);
      const control = el.matches(ACTIONABLE) || (pointer(el) && !pointer(el.parentElement));
      if (!(heading || control || scrolls) || !seen(el)) continue;
      const at = reachable(el);
      if (at === false && !scrolls) continue;
      const name = nameOf(el), off = at && at !== true ? ` (${at})` : "";
      if (scrolls) lines.push(`${ref(el, null)} scroll area${holds(el)} ${Math.round(100 * el.scrollTop / (el.scrollHeight - el.clientHeight))}% down${off}`);
      else if (control && (name || roleOf(el) === "field")) {
        const on = ["pressed", "selected", "checked", "expanded"].filter((s) => el.getAttribute(`aria-${s}`) === "true").concat(el.checked ? "checked" : [], el.disabled || el.ariaDisabled === "true" ? "disabled" : [], document.activeElement === el ? "focused" : []);
        const value = roleOf(el) === "field" && !priv(el) && flat(el.value ?? el.innerText, 60);
        const row = rowOf(el);
        lines.push(`${ref(el, name)} ${roleOf(el)} "${name}"${row && ` in the row of "${row}"`}${value ? ` = "${value}"` : ""}${on.length ? ` [${on.join(", ")}]` : ""}${off}`);
      } else if (heading && name) lines.push(`# ${name}${off}`);
    }
    for (const words of said()) lines.push(`the app says "${words}"`);
    // What is in view first when there is too much: the rest can be scrolled to.
    if (lines.length > LINES) for (let i = lines.length - 1; i >= 0 && lines.length > LINES; i--) if (/\((below|above|off side)\)$/.test(lines[i])) lines.splice(i, 1);
    if (scrollable(document.scrollingElement)) lines.unshift(`page ${Math.round(100 * scrollY / (document.scrollingElement.scrollHeight - innerHeight))}% down`);
    for (const n of lines.slice(0, LINES).map(parseFloat)) if (byRef.get(n)?.name != null) told.set(n, byRef.get(n).el);
    return { text: lines.slice(0, LINES).join("\n"), used: last, loaded: performance.timeOrigin / 1000 };
  }
  // What an area is known by: the first and last things in it.
  function holds(el) {
    const names = [...el.querySelectorAll(`${ACTIONABLE},h1,h2,h3`)].filter(seen).map(nameOf).filter(Boolean).map((name) => `"${flat(name, 40)}"`);
    return names.length ? ` from ${names[0]} to ${names.at(-1)}` : ` "${flat(el.innerText, 40)}"`;
  }
  const said = () => [...document.querySelectorAll("[role=status],[role=alert]")].filter(seen).map((el) => flat(el.innerText, 200)).filter(Boolean);
  const refuse = (why) => { throw new Error(why); };
  // A row's age or size ticks on, so those are no part of what it is called.
  const lasting = (name) => flat(name, 1e4).replace(/\b(\d+(\.\d+)?\s?([smhdw]|[KMG]B)|now)\b/g, "").replace(/\s+/g, " ").trim();
  // What a step on `id`, called `name`, can mean here: the control with that number, if it is
  // still called what it was told as and what the step gives, or else those told last that have
  // the step's name, or begin with it. dive.py picks (_meant).
  function meant(id, name) {
    const known = byRef.get(id), now = known && known.el.isConnected && seen(known.el) ? nameOf(known.el) : null;
    const begins = (called) => lasting(called).startsWith(lasting(name ?? ""));
    if (now !== null && (known.name === null || (lasting(known.name) === lasting(now) && begins(now)))) return { sure: true, now: known.name && now };
    const like = lasting(name ?? "") ? [...told].filter(([, el]) => el.isConnected && seen(el) && begins(nameOf(el))) : [];
    const same = like.filter(([, el]) => lasting(nameOf(el)) === lasting(name));
    const named = (list) => list.map(([n, el]) => [n, nameOf(el)]);
    return { now, same: named(same), like: named(like) };
  }
  // That control once more as it is acted on: a list can redraw in between.
  function find(id, called) {
    const el = byRef.get(id)?.el;
    return el?.isConnected && seen(el) && (called == null || lasting(nameOf(el)) === lasting(called)) ? el : refuse(`${id} has just changed`);
  }
  // A point as the browser counts it: a page in a frame has the app's zoom as its own scale.
  const shown = ({ x, y }) => ({ x: x * devicePixelRatio, y: y * devicePixelRatio });
  // Where to point for a step on `id`, brought into view first; or why it can't be done.
  function place(id, called, { type = false, said = false } = {}) {
    const el = find(id, called), link = el.closest("a[href]");
    type ||= said && roleOf(el) === "field";
    if (type && !/^(field|select)$/.test(roleOf(el))) refuse(`${id} is not a field: words for an agent go in the message box on its page`);
    if (el.disabled || el.ariaDisabled === "true") refuse(`${id} is greyed out`);
    if (link && (link.host !== location.host || link.hasAttribute("download"))) refuse("that link leaves tmux-rc: only the user can open it");
    if (reachable(el) !== true) el.scrollIntoView({ block: "center", behavior: "instant" });
    if (reachable(el) !== true) refuse(`${id} is covered by what is open over it: close that first`);
    if (type) wrote = el.closest("form");
    const box = widest(el); // whose middle is what was found reachable
    return { ...shown({ x: box.left + box.width / 2, y: box.top + box.height / 2 }), select: el.tagName === "SELECT", type, secret: priv(el) };
  }
  // Where what is at a point ends up once the field being typed in is left, as a press leaves it:
  // the app may redraw then (the bar under a pane comes back), and move a button from under it.
  async function steady(x, y) {
    const el = document.elementFromPoint(x, y), field = document.activeElement, own = !!wrote && el?.closest("form") === wrote;
    const control = el?.closest(ACTIONABLE), on = control ? nameOf(control) : "";
    if (!el || !typed(field) || field.contains(el)) return { x, y, own, on };
    const was = el.getBoundingClientRect(); field.blur();
    await new Promise((drawn) => { requestAnimationFrame(() => requestAnimationFrame(drawn)); });
    const now = el.getBoundingClientRect();
    return { x: x + now.left - was.left, y: y + now.top - was.top, own, on };
  }
  // A native select draws its menu outside the page, where no click reaches: set it here.
  function choose(id, called, text) {
    const el = find(id, called), same = (o) => flat(o.text).toLowerCase() === flat(text).toLowerCase();
    el.value = ([...el.options].find(same) || refuse(`no option "${flat(text)}": ${flat([...el.options].map((o) => o.text).join(", "), 300)}`)).value;
    for (const type of ["input", "change"]) el.dispatchEvent(new Event(type, { bubbles: true }));
  }
  // Where to scroll: the area `id` is or is in, or the only one in reach.
  function area(id, called) {
    const open = (el) => { const { x, y } = middle(el), top = document.elementFromPoint(x, y); return !!top && el.contains(top) && (top.closest("dialog:modal") || el).contains(el); };
    const all = [...document.querySelectorAll("*")].filter((e) => scrollable(e) && seen(e)), at = id && find(id, called), free = all.filter(open);
    const el = at ? all.findLast((e) => e.contains(at)) : free.length < 2 ? free[0] : refuse("more than one area scrolls: give the number of the one you mean");
    if (!el) refuse("nothing scrolls there: all of it is on screen");
    if (!open(el)) refuse("that area is covered by what is open over it: close that first");
    return shown(middle(el));
  }
  // Drawn and quiet: no change for a beat, or a second at most (an app that never stops moving).
  const settled = () => new Promise((resolve) => {
    let quiet; const done = () => { clearTimeout(quiet); clearTimeout(most); watch.disconnect(); resolve(); };
    const most = setTimeout(done, 1000), again = () => { clearTimeout(quiet); quiet = setTimeout(done, 120); };
    const watch = new MutationObserver(again); watch.observe(document, { subtree: true, childList: true, attributes: true }); again();
  });
  return { outline, meant, inReport: (x, y) => document.elementFromPoint(x, y)?.tagName === "IFRAME", place, steady, choose, area, settled };
})();
