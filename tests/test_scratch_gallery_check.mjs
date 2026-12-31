// The open gallery's check for changes (openbus/scratch.html), run on a fake clock.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../openbus/scratch.html", import.meta.url), "utf8");
const source = html.slice(html.indexOf("let asking ="), html.indexOf("setInterval(check, 5000);"));
const start = html.indexOf('addEventListener("message"'); // the app's messages
const listen = html.slice(start, html.indexOf("\n// ", start));

// The gallery's check and reload, with its asks, reloads and clock to drive and read.
const gallery = (spread = 0) => { // spread: a pinch under way
  const g = { asks: [], now: 1e6, reloads: 0 };
  class Image { constructor() { g.asks.push(this); } }
  const location = { reload: () => g.reloads++ }, parent = {};
  [g.check, g.reload, g.later] = new Function("Image", "Date", "document", "location", "root", "archived", "spread", "framed", "q", `let later = false; ${source}; return [check, reload, () => later];`)(
    Image, { now: () => g.now }, { visibilityState: "visible" }, location, { classList: { contains: () => false } }, false, spread, true, "");
  new Function("addEventListener", "parent", "reload", "location", "spread", `let busy, later; ${listen}`)((_, f) => { g.message = f; }, parent, g.reload, location, spread);
  g.appReload = () => g.message({ source: parent, data: { reload: true } });
  return g;
};

test("a change found mid-pinch, or the app's reload asked then, waits for the pinch to end", () => {
  const g = gallery(140);
  g.check(); g.asks[0].onload();
  assert.deepEqual([g.reloads, g.later()], [0, true]); // queued: the pinch's end reloads
  g.appReload();
  assert.equal(g.reloads, 0);
});

test("the queued reload runs once, though the two fingers lift apart", () => {
  const ends = html.slice(html.indexOf('for (const type of ["touchend"'), html.indexOf('addEventListener("message"'));
  const heard = {}, at = { reloads: 0 };
  new Function("document", "reload", "move", `let spread = 140, later = true; ${ends}`)(
    { addEventListener: (type, f) => { heard[type] = f; }, removeEventListener: () => {} }, () => at.reloads++, null);
  heard.touchend({ touches: [{}] }); heard.touchend({ touches: [] });
  assert.equal(at.reloads, 1);
});

test("one check at a time, given up on after a minute, whose late answer still reloads, once", () => {
  const g = gallery(), { asks } = g;
  g.check(); g.now += 5000; g.check();
  assert.equal(asks.length, 1); // unanswered: no second
  g.now += 60000; g.check();
  assert.equal(asks.length, 2); // given up on
  asks[1].onerror(); g.check();
  assert.equal(asks.length, 3); // answered, nothing changed: the next may ask
  g.now += 60000; g.check();
  assert.equal(asks.length, 4); // that one given up on too
  asks[0].onload();
  assert.equal(g.reloads, 1); // however late
  asks[3].onload(); g.appReload();
  assert.equal(g.reloads, 1); // only once, the app's ask too: a second would cancel the first
  g.now += 60000; g.check();
  assert.equal(asks.length, 4); // reloading: no ask, whose answer would cancel that reload
});

test("the app's reload first: no check after it, and a late answer reloads nothing more", () => {
  const g = gallery();
  g.check(); g.appReload(); g.asks[0].onload(); g.check();
  assert.equal(g.reloads, 1);
  assert.equal(g.asks.length, 1);
});
