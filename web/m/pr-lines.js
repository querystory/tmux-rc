// A pull request's row in a pane's overview, where the lines it changes are known: it opens in
// place on its files, and each file on its changed lines (docs/design/pr-lines.md).
import { esc } from "/m/pane-model.js";

const count = (files, i) => files.reduce((sum, file) => sum + file[i], 0);
const lines = (added, removed) => `<b class="pr-add">+${added}</b> <b class="pr-del">−${removed}</b>`;
const note = (words) => `<p class="muted">${words}</p>`;
const FAILED = note("Its changes couldn't be read. Close it and open it again.");
// A file's changed lines as git prints them.
const diff = ({ lines, more }) => !lines.length ? note(more ? `${more} lines changed, too many to show here` : "No lines to show: a binary file, an empty one, or one only moved.")
  : `<div class="pr-diff">${lines.map((l) => `<span class="${{ "+": "pr-add", "-": "pr-del", "@": "muted" }[l[0]] || ""}">${esc(l) || " "}</span>`).join("")}</div>${more ? note(`${more} more lines, not shown here`) : ""}`;

export function setupPrLines({ request, html, licon, repaint, url }) {
  // What is open, and each file's lines, kept apart from the rows: a redraw can make a row anew.
  const open = new Set(), diffs = new Map();
  const chevron = licon("chevronDown", 16);
  const keep = (d) => d.dataset.k && open[d.open ? "add" : "delete"](d.dataset.k);
  function build(row) {
    const node = document.createElement("details");
    node.className = "pr-line"; row.insertAdjacentHTML("beforeend", chevron);
    node.append(row, document.createElement("div"));
    return node;
  }
  function paint(node, { href, text, detail }, { at, files }) {
    const [row, body] = node.children, [, repo, number] = href.match(/github\.com\/(.+)\/pull\/(\d+)$/);
    for (const d of [node, ...body.querySelectorAll("details")]) keep(d); // a tap whose toggle event is still to come
    node.dataset.k = href;
    html(row.querySelector("span"), detail ? `<i>#${number}</i> ${esc(text)}` : esc(text));
    html(row.querySelector("small"), lines(count(files, 1), count(files, 2)));
    html(body, `${note(`${files.length} file${files.length === 1 ? "" : "s"} · <a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(`${repo}#${number}`)} on GitHub</a>`)}${files.map(([path, added, removed, old]) =>
      `<details data-k="${esc(`${href} ${path}`)}" data-at="${esc(`${href} ${at} ${path}`)}" data-q="${esc(new URLSearchParams({ repo, number, at, path }))}"><summary><span>${old ? `${esc(old)} → ` : ""}${esc(path)}</span><small>${lines(added, removed)}</small>${chevron}</summary><div></div></details>`).join("")}`);
    for (const d of [node, ...body.querySelectorAll("details")]) {
      d.open = open.has(d.dataset.k);
      if (d.dataset.at) html(d.lastChild, diffs.get(d.dataset.at) || "");
    }
  }
  document.addEventListener("toggle", async ({ target: d }) => {
    if (!d.matches?.(".pr-line, .pr-line details")) return;
    const { k, at, q } = d.dataset;
    keep(d);
    if (!d.open && diffs.get(at) === FAILED) diffs.delete(at);
    if (!d.open || !at || diffs.has(at)) return;
    diffs.set(at, note("Reading its changes…")); repaint();
    const got = await request(url(q)).then(diff, () => FAILED);
    if (got === FAILED && !open.has(k)) diffs.delete(at); else diffs.set(at, got); // shut meanwhile: opening it asks again
    repaint();
  }, true); // it doesn't bubble
  return { build, paint };
}
