// What Dive reads of one document (openbus/dive.py): its outline, and where on it a control is.
// Run in a world of its own in the app and in each scratch page, so the page can neither see nor
// change it. It never acts: the browser's own mouse and keyboard do. docs/design/dive-mode.md.
globalThis.divePage ||= (() => {
  const ACTIONABLE = "a[href],button,input:not([type=hidden]),textarea,select,summary,label,[contenteditable=true],[role=button],[role=tab],[role=menuitem],[role=option],[role=checkbox],[role=switch],[role=link],[tabindex='0']";
  const NAME = 90, LINES = 200;
  const refs = new WeakMap(), byRef = new Map(); // element -> ref; ref -> { el, name } as last told
  let last = 0, wrote = null; // the form last typed in
  const flat = (text, max = NAME) => { const s = String(text || "").replace(/\s+/g, " ").trim(); return s.length > max ? `${s.slice(0, max - 1)}…` : s; };
  const nameOf = (el) => flat(el.getAttribute("aria-label") || (el.labels?.[0] || el).innerText || el.placeholder || el.title || el.getAttribute("alt") || el.name);
  const typed = (el) => el.isContentEditable || el.tagName === "TEXTAREA" || (el.tagName === "INPUT" && !/^(checkbox|radio|range|file|button|submit)$/.test(el.type));
  const roleOf = (el) => typed(el) ? "field" : el.getAttribute("role") || { A: "link", SELECT: "select", SUMMARY: "button" }[el.tagName]
    || (/^(checkbox|radio|range|file)$/.test(el.type) ? el.type : "button");
  const seen = (el) => el.checkVisibility({ visibilityProperty: true, opacityProperty: true }) && el.getClientRects().length > 0;
  const pointer = (el) => getComputedStyle(el).cursor === "pointer";
  // Under a dialog or a full-screen page, a control is there but no one can reach it.
  function reachable(el, box) {
    const x = box.left + box.width / 2, y = box.top + box.height / 2;
    if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return null; // off screen: can be scrolled to
    const top = document.elementFromPoint(x, y);
    return !!top && (el.contains(top) || top.contains(el) || el.labels?.[0]?.contains(top) || false);
  }
  const scrollable = (el) => el.scrollHeight > el.clientHeight + 8 && (el === document.scrollingElement || /auto|scroll/.test(getComputedStyle(el).overflowY));
  function ref(el, name) {
    if (!refs.has(el)) refs.set(el, ++last);
    byRef.set(refs.get(el), { el, name });
    return refs.get(el);
  }
  // Every control and heading, in the page's order, one a line: `12 button "Merge"`. A name is
  // the page's own text: data to whoever reads it, never an instruction. Numbers go up from
  // `used`, the last one any page gave, so an old one is never another page's control.
  function outline(used) {
    last = Math.max(last, used);
    for (const [id, { el }] of byRef) if (!el.isConnected) byRef.delete(id);
    const lines = [], modal = [...document.querySelectorAll("dialog:modal")].at(-1), root = modal || document.body;
    for (const el of root.querySelectorAll("*")) {
      if (/^(SCRIPT|STYLE|TEMPLATE)$/.test(el.tagName) || el.ownerSVGElement) continue;
      const heading = /^H[1-6]$/.test(el.tagName), scrolls = el !== document.body && !typed(el) && scrollable(el);
      const control = el.matches(ACTIONABLE) || (pointer(el) && !pointer(el.parentElement));
      if (!(heading || control || scrolls) || !seen(el)) continue;
      const box = el.getBoundingClientRect(), at = reachable(el, box);
      if (at === false && !scrolls) continue;
      const name = nameOf(el), off = at === null ? box.top + box.height / 2 >= innerHeight ? " (below)" : box.top + box.height / 2 < 0 ? " (above)" : " (off side)" : "";
      if (scrolls) lines.push(`${ref(el, null)} scroll area${holds(el)} ${Math.round(100 * el.scrollTop / (el.scrollHeight - el.clientHeight))}% down${off}`);
      else if (control && (name || roleOf(el) === "field")) {
        const on = ["pressed", "selected", "checked", "expanded"].filter((s) => el.getAttribute(`aria-${s}`) === "true").concat(el.checked ? "checked" : [], el.disabled || el.ariaDisabled === "true" ? "disabled" : [], document.activeElement === el ? "focused" : []);
        const value = roleOf(el) === "field" && el.type !== "password" && flat(el.value ?? el.innerText, 60);
        lines.push(`${ref(el, name)} ${roleOf(el)} "${name}"${value ? ` = "${value}"` : ""}${on.length ? ` [${on.join(", ")}]` : ""}${off}`);
      } else if (heading && name) lines.push(`# ${name}${off}`);
    }
    for (const words of said()) lines.push(`the app says "${words}"`);
    // What is in view first when there is too much: the rest can be scrolled to.
    if (lines.length > LINES) for (let i = lines.length - 1; i >= 0 && lines.length > LINES; i--) if (/\((below|above|off side)\)$/.test(lines[i])) lines.splice(i, 1);
    if (scrollable(document.scrollingElement)) lines.unshift(`page ${Math.round(100 * scrollY / (document.scrollingElement.scrollHeight - innerHeight))}% down`);
    return { text: lines.slice(0, LINES).join("\n"), refs: [...byRef.keys()], used: last };
  }
  // What an area is known by: the first and last things in it.
  function holds(el) {
    const names = [...el.querySelectorAll(`${ACTIONABLE},h1,h2,h3`)].filter(seen).map(nameOf).filter(Boolean).map((name) => `"${flat(name, 40)}"`);
    return names.length ? ` from ${names[0]} to ${names.at(-1)}` : ` "${flat(el.innerText, 40)}"`;
  }
  const said = () => [...document.querySelectorAll("[role=status],[role=alert]")].filter(seen).map((el) => flat(el.innerText, 200)).filter(Boolean);
  const refuse = (why) => { throw new Error(why); };
  // The element a step means: the one with its number, if it still has the name it was told by
  // and the step gives, else the only one here of the name the step gives. A backend rereads its
  // own old steps, so late in a call it sends numbers of rows since redrawn. A row that now holds
  // something else is refused rather than guessed at. Its age or size ticks on, so those are left
  // out of it.
  const lasting = (name) => flat(name, 1e4).replace(/\b(\d+(\.\d+)?\s?([smhdw]|[KMG]B)|now)\b/g, "").replace(/\s+/g, " ").trim();
  function find(id, name) {
    // The step may give the start of a long name.
    const begins = (now) => lasting(now).startsWith(lasting(name ?? "")), known = byRef.get(id);
    const now = known && known.el.isConnected && seen(known.el) ? nameOf(known.el) : null;
    if (now !== null && (known.name === null || (lasting(known.name) === lasting(now) && begins(now)))) return known.el;
    const like = lasting(name ?? "") ? [...byRef.values()].filter(({ el, name: told }) => told !== null && el.isConnected && seen(el) && begins(nameOf(el))) : [];
    const same = like.filter(({ el }) => lasting(nameOf(el)) === lasting(name)), named = same.length ? same : like;
    if (named.length === 1) return named[0].el;
    return refuse(named.length ? `${named.length} controls here are called "${flat(name)}": give the number of one` : now ? `${id} is "${now}", not "${flat(name ?? known.name)}"` : `there is no control ${id || ""} ${name ? `"${flat(name)}" ` : ""}on this page now`.replace(/ +/g, " "));
  }
  // Where to point for a step on `id`, brought into view first; or why it can't be done.
  function place(id, name, { type = false } = {}) {
    const el = find(id, name), link = el.closest("a[href]");
    if (type && !/^(field|select)$/.test(roleOf(el))) refuse(`${id} is not a field`);
    if (el.disabled || el.ariaDisabled === "true") refuse(`${id} is greyed out`);
    if (link && (link.host !== location.host || link.hasAttribute("download"))) refuse("that link leaves tmux-rc: only the user can open it");
    if (reachable(el, el.getBoundingClientRect()) === null) el.scrollIntoView({ block: "center", behavior: "instant" });
    const box = el.getBoundingClientRect(), select = el.tagName === "SELECT";
    if (reachable(el, box) !== true) refuse(`${id} is covered by what is open over it: close that first`);
    if (type) wrote = el.closest("form");
    return { x: box.left + box.width / 2, y: box.top + box.height / 2, select };
  }
  // Where what is at a point ends up once the field being typed in is left, as a press leaves it:
  // the app may redraw then (the bar under a pane comes back), and move a button from under it.
  async function steady(x, y) {
    const el = document.elementFromPoint(x, y), field = document.activeElement, own = !!wrote && el?.closest("form") === wrote;
    if (!el || !typed(field) || field.contains(el)) return { x, y, own };
    const was = el.getBoundingClientRect(); field.blur();
    await new Promise((drawn) => { requestAnimationFrame(() => requestAnimationFrame(drawn)); });
    const now = el.getBoundingClientRect();
    return { x: x + now.left - was.left, y: y + now.top - was.top, own };
  }
  // A native select draws its menu outside the page, where no click reaches: set it here.
  function choose(id, name, text) {
    const el = find(id, name), same = (o) => flat(o.text).toLowerCase() === flat(text).toLowerCase();
    el.value = ([...el.options].find(same) || refuse(`no option "${flat(text)}": ${flat([...el.options].map((o) => o.text).join(", "), 300)}`)).value;
    for (const type of ["input", "change"]) el.dispatchEvent(new Event(type, { bubbles: true }));
  }
  // Where to scroll: the area `id` is or is in, or the only one there is.
  function area(id, name) {
    const all = [...document.querySelectorAll("*")].filter((e) => scrollable(e) && seen(e)), at = id && find(id, name);
    const el = at ? all.findLast((e) => e.contains(at)) : all.length < 2 ? all[0] : refuse("more than one area scrolls: give the number of the one you mean");
    if (!el) refuse("nothing scrolls there: all of it is on screen");
    if (el === document.scrollingElement) return { x: innerWidth / 2, y: innerHeight / 2 };
    const box = el.getBoundingClientRect(); return { x: box.left + box.width / 2, y: box.top + box.height / 2 };
  }
  // Drawn and quiet: no change for a beat, or a second at most (an app that never stops moving).
  const settled = () => new Promise((resolve) => {
    let quiet; const done = () => { clearTimeout(quiet); clearTimeout(most); watch.disconnect(); resolve(); };
    const most = setTimeout(done, 1000), again = () => { clearTimeout(quiet); quiet = setTimeout(done, 120); };
    const watch = new MutationObserver(again); watch.observe(document, { subtree: true, childList: true, attributes: true }); again();
  });
  return { outline, place, steady, choose, area, settled };
})();
