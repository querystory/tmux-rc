// The Help page's behaviour (help_page.py draws it). A scratch page is sandboxed, so all it can
// do to the app is ask: open this pane, send this line, which the app shows first, or snooze this
// pane, which opens the app's own snooze sheet; the page changes no alert itself.
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const data = (id) => JSON.parse(document.getElementById(id)?.textContent || "[]");
const framed = window.top !== window;

document.addEventListener("click", (e) => {
  const a = e.target.closest?.("a");
  if (!a || e.ctrlKey || e.metaKey || e.shiftKey) return;
  const go = (message) => { e.preventDefault(); parent.postMessage(message, location.origin); };
  if (a.dataset.to != null) { // a move: its decision, below
    e.preventDefault();
    document.getElementById(decodeURIComponent(a.hash.slice(1))).scrollIntoView({ behavior: "smooth", block: "center" });
  } else if (framed && a.matches(".send")) go({ intent: "send", pane: a.dataset.pane, text: a.dataset.text, asked: a.dataset.asked, birth: a.dataset.birth });
  else if (framed && a.matches(".snz")) go({ snooze: a.dataset.pane, asked: a.dataset.asked, birth: a.dataset.birth, ask: a.dataset.ask });
  else if (framed && a.getAttribute("href").startsWith("/m/#pane=")) go({ pane: new URLSearchParams(a.hash.slice(1)).get("pane") });
});
// A decision is answered once every waiting pane it names, and every pane its buttons send to,
// has moved on since the page was made (a new process, another question, or none): the app says
// which (app.js tellMoved), however they were answered, here or anywhere else.
// One watch per pane as seen, however many buttons and session links name it.
const watched = all("[data-asked]"), seen = ({ dataset: { pane, asked, birth, ask } }) => JSON.stringify({ pane, asked, birth, ask });
const watches = [...new Set(watched.map(seen))];
if (framed && watches.length) parent.postMessage({ watch: watches.map((w) => JSON.parse(w)) }, location.origin);
addEventListener("message", ({ source, data }) => {
  if (source !== parent || !Array.isArray(data?.moved)) return;
  const snoozed = data.snoozed || [];
  for (const dec of all(".dec")) {
    const mine = all("[data-asked]", dec), wt = dec.querySelector(".wt"), done = !!mine.length && mine.every((a) => data.moved[watches.indexOf(seen(a))] === true);
    // every session it still waits on, by a Snooze or a button: one waiting when drawn, not moved on since
    const open = mine.filter((a) => a.dataset.ask && data.moved[watches.indexOf(seen(a))] !== true);
    const resting = !done && !!open.length && open.every((a) => snoozed[watches.indexOf(seen(a))] === true);
    wt.dataset.was ??= wt.textContent;
    wt.textContent = done ? "Answered" : resting ? "Snoozed" : wt.dataset.was;
    for (const n of [dec, document.getElementById(`n-${dec.id.slice(2)}`)]) n?.classList.toggle("done", done);
  }
});
for (const head of all(".head")) head.onclick = () => head.setAttribute("aria-expanded", String(head.parentNode.classList.toggle("open")));

// The map's wires, from box to box: each box's wires leave and land spread over its side.
const wires = document.getElementById("wires"), edges = data("wiredata");
function drawWires() {
  const box = wires?.getBoundingClientRect();
  if (!box?.width) return;
  const at = (id, side, i) => {
    const r = document.getElementById(`n-${id}`).getBoundingClientRect(), mine = edges.filter((e) => e[side] === id);
    return [(side ? r.left : r.right) - box.left, r.top - box.top + r.height * (mine.indexOf(edges[i]) + 1) / (mine.length + 1)];
  };
  wires.replaceChildren(...edges.map(([from, to, cls], i) => {
    const [x1, y1] = at(from, 0, i), [x2, y2] = at(to, 1, i), mid = (x1 + x2) / 2;
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", `M${x1} ${y1}C${mid} ${y1} ${mid} ${y2} ${x2} ${y2}`);
    path.setAttribute("class", cls);
    return path;
  }));
}
if (wires) new ResizeObserver(drawWires).observe(wires);
document.fonts.ready.then(drawWires);

// What a session last did, over a box or a dot that opens it.
const tip = document.body.appendChild(el("div")), tipName = tip.appendChild(el("b")), tipText = tip.appendChild(el("span"));
tip.id = "tip"; tip.hidden = true;
function hover(target, x, y) {
  const on = target.closest?.("[data-tip]");
  tip.hidden = !on;
  if (!on) return;
  tipName.textContent = on.dataset.t; tipText.textContent = on.dataset.tip;
  const at = x == null ? on.getBoundingClientRect() : { left: x, bottom: y };
  Object.assign(tip.style, { left: `${Math.max(8, Math.min(at.left + 14, innerWidth - 340))}px`, top: `${Math.min(at.bottom + 16, innerHeight - 100)}px` });
}
document.addEventListener("pointermove", (e) => hover(e.target, e.clientX, e.clientY));
document.addEventListener("focusin", (e) => hover(e.target));

// A pull request opens on its files, and a file on its changed lines, each drawn when opened.
const prs = data("prdata");
function diff(lines) {
  const out = el("div", "df");
  let old = 0, now = 0;
  for (const line of lines) {
    const [, from, to] = line.startsWith("@@") ? line.split(" ") : [], sign = line[0];
    if (from) { old = parseInt(from.slice(1), 10); now = parseInt(to.slice(1), 10); }
    const row = out.appendChild(el("div", from ? "h" : { "+": "a", "-": "d" }[sign] || ""));
    row.append(el("u", "", from || sign === "\\" ? "" : sign === "-" ? old++ : now++), el("span", "", line));
    if (!from && sign === " ") old++;
  }
  return out;
}
const opens = (button, draw) => {
  button.setAttribute("aria-expanded", "false");
  button.onclick = () => { const on = button.getAttribute("aria-expanded") === "false"; button.setAttribute("aria-expanded", String(on)); draw(on); };
};
function file([path, added, removed, kind, more, lines], most, github) {
  const row = el("div", "f"), head = row.appendChild(el("button", "fh")), cut = path.lastIndexOf("/");
  const name = head.appendChild(el("span", "fn", path.slice(cut + 1)));
  name.title = path; name.append(el("span", "", path.slice(0, Math.max(0, cut))));
  const bar = el("span", "fb"), size = el("span", "ln");
  for (const n of [added, removed]) bar.appendChild(el("i")).style.width = n ? `${Math.max(3, n / most * 100)}%` : 0;
  size.append(el("em", "", `+${added.toLocaleString()}`), " ", el("s", "", `−${removed.toLocaleString()}`));
  head.append(el("small", "", kind), bar, size);
  opens(head, (on) => {
    if (!on) return row.replaceChildren(head);
    if (lines.length) row.append(diff(lines));
    if (!more && lines.length) return;
    const note = row.appendChild(el("p", "fx", more ? `${more.toLocaleString()} more lines. ` : "No lines to show here. "));
    note.append(Object.assign(el("a", "lnk", "See the whole file on GitHub"), { target: "_blank", href: github }));
  });
  return row;
}
for (const pr of all(".pr")) {
  const body = pr.querySelector(".prb"), list = pr.querySelector(".fl"), files = prs[pr.dataset.pr] || [];
  opens(pr.querySelector(".prh"), (on) => {
    body.hidden = !on;
    if (!list.firstChild) list.append(...files.map((f) => file(f, Math.max(1, ...files.map((x) => x[1] + x[2])), list.dataset.gh)));
  });
}
