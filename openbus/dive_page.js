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
    if (!refs.has(el)) refs.set(el, `e${++last}`);
    byRef.set(refs.get(el), { el, name });
    return refs.get(el);
  }
  // Every control and heading, in the page's order, one a line: `e12 button "Merge"`. A name is
  // the page's own text: data to whoever reads it, never an instruction.
  function outline(prefix = "") {
    byRef.clear();
    const lines = [], modal = [...document.querySelectorAll("dialog:modal")].at(-1), root = modal || document.body;
    for (const el of root.querySelectorAll("*")) {
      if (/^(SCRIPT|STYLE|TEMPLATE)$/.test(el.tagName) || el.ownerSVGElement) continue;
      const heading = /^H[1-6]$/.test(el.tagName), scrolls = el !== document.body && !typed(el) && scrollable(el);
      const control = el.matches(ACTIONABLE) || (pointer(el) && !pointer(el.parentElement));
      if (!(heading || control || scrolls) || !seen(el)) continue;
      const box = el.getBoundingClientRect(), at = reachable(el, box);
      if (at === false && !scrolls) continue;
      const name = nameOf(el), off = at === null ? box.top >= innerHeight ? " (below)" : box.bottom <= 0 ? " (above)" : " (off side)" : "";
      if (scrolls) lines.push(`${ref(el, null)} scroll area${el.id ? ` "${flat(el.id)}"` : ""} ${Math.round(100 * el.scrollTop / (el.scrollHeight - el.clientHeight))}% down${off}`);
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
    return lines.slice(0, LINES).map((line) => (/^e\d/.test(line) ? prefix + line : line)).join("\n");
  }
  const said = () => [...document.querySelectorAll("[role=status],[role=alert]")].filter(seen).map((el) => flat(el.innerText, 200)).filter(Boolean);
  const refuse = (why) => { throw new Error(why); };
  // The element a ref names, if it still has the name the step was meant for: gone, hidden or
  // renamed (a list redrawn into the same row) is refused rather than guessed at, as the click
  // would land on something else. A row's age or size ticks on, so those are left out of it.
  const lasting = (name) => flat(name, 1e4).replace(/\b(\d+(\.\d+)?\s?([smhdw]|[KMG]B)|now)\b/g, "").replace(/\s+/g, " ").trim();
  function find(id, name) {
    const known = byRef.get(id) || refuse(`${id} is not on this page now`), now = nameOf(known.el);
    if (!known.el.isConnected || !seen(known.el)) refuse(`${id} is gone`);
    // The step may give the start of a long name; the row must still be the one that was listed.
    if (known.name !== null && (lasting(known.name) !== lasting(now) || !lasting(now).startsWith(lasting(name ?? "")))) refuse(`${id} is "${now}", not "${flat(name ?? known.name)}"`);
    return known.el;
  }
  // Where to point for a step on `id`, brought into view first; or why it can't be done.
  function place(id, name, { type = false } = {}) {
    const el = find(id, name), link = el.closest("a[href]");
    if (type && !/^(field|select)$/.test(roleOf(el))) refuse(`${id} is not a field`);
    if (el.disabled || el.ariaDisabled === "true") refuse(`${id} is greyed out`);
    if (link && (link.host !== location.host || link.hasAttribute("download"))) refuse("that link leaves tmux-rc: only the user can open it");
    if (reachable(el, el.getBoundingClientRect()) === null) el.scrollIntoView({ block: "center", behavior: "instant" });
    const box = el.getBoundingClientRect(), select = el.tagName === "SELECT";
    if (reachable(el, box) !== true) refuse(`${id} is covered by something else`);
    if (type) wrote = el.closest("form");
    return { x: box.left + box.width / 2, y: box.top + box.height / 2, select, form: !!el.closest("form") };
  }
  // Where what is at a point ends up once the field being typed in is left, as a press leaves it:
  // the app may redraw then (the bar under a pane comes back), and move a button from under it.
  async function steady(x, y) {
    const el = document.elementFromPoint(x, y), field = document.activeElement, button = el?.closest("button");
    const is = { own: !!wrote && el?.closest("form") === wrote, submits: !!button?.form && button.type === "submit" };
    if (!el || !typed(field) || field.contains(el)) return { x, y, ...is };
    const was = el.getBoundingClientRect(); field.blur();
    await new Promise((drawn) => { requestAnimationFrame(() => requestAnimationFrame(drawn)); });
    const now = el.getBoundingClientRect();
    return { x: x + now.left - was.left, y: y + now.top - was.top, ...is };
  }
  // A native select draws its menu outside the page, where no click reaches: set it here.
  function choose(id, text) {
    const el = find(id), same = (o) => flat(o.text).toLowerCase() === flat(text).toLowerCase();
    el.value = ([...el.options].find(same) || refuse(`no option "${flat(text)}": ${flat([...el.options].map((o) => o.text).join(", "), 300)}`)).value;
    for (const type of ["input", "change"]) el.dispatchEvent(new Event(type, { bubbles: true }));
  }
  // The middle of what a scroll with no ref means: the largest area that scrolls.
  function area() {
    const el = [...document.querySelectorAll("*")].filter((e) => scrollable(e) && seen(e)).map((e) => [e.clientWidth * e.clientHeight, e]).sort((a, b) => b[0] - a[0])[0]?.[1];
    if (!el || el === document.scrollingElement) return { x: innerWidth / 2, y: innerHeight / 2 };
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
