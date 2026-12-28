// The open gallery's check for changes (openbus/scratch.html), run on a fake clock.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../openbus/scratch.html", import.meta.url), "utf8");
const source = html.slice(html.indexOf("let asking ="), html.indexOf("setInterval(check, 5000);"));

function gallery(spread = 0) { // spread: a pinch under way
  const asks = [], at = { now: 1e6, reloads: 0 };
  class Image { constructor() { asks.push(this); } }
  const [check, later] = new Function("Image", "Date", "document", "location", "box", "root", "archived", "spread", `let later = false; ${source}; return [check, () => later];`)(
    Image, { now: () => at.now }, { visibilityState: "visible" }, { reload: () => at.reloads++ }, { value: "" }, { classList: { contains: () => false } }, false, spread);
  return { asks, at, check, later };
}

test("a change found mid-pinch waits for the pinch to end", () => {
  const { asks, at, check, later } = gallery(140);
  check(); asks[0].onload();
  assert.deepEqual([at.reloads, later()], [0, true]); // queued: the pinch's end reloads
});

test("the queued reload runs once, though the two fingers lift apart", () => {
  const ends = html.slice(html.indexOf('for (const type of ["touchend"'), html.indexOf("back.onclick"));
  const heard = {}, at = { reloads: 0 };
  new Function("document", "location", "move", `let spread = 140, later = true; ${ends}`)(
    { addEventListener: (type, f) => { heard[type] = f; }, removeEventListener: () => {} }, { reload: () => at.reloads++ }, null);
  heard.touchend({ touches: [{}] }); heard.touchend({ touches: [] });
  assert.equal(at.reloads, 1);
});

test("one check at a time, given up on after a minute, whose late answer still reloads", () => {
  const { asks, at, check } = gallery();
  check(); at.now += 5000; check();
  assert.equal(asks.length, 1); // unanswered: no second
  at.now += 60000; check();
  assert.equal(asks.length, 2); // given up on
  asks[0].onload();
  assert.equal(at.reloads, 1);
  at.now += 5000; check();
  assert.equal(asks.length, 2); // the late answer left its replacement waiting
  asks[1].onerror(); check();
  assert.equal(asks.length, 3); // answered, nothing changed: the next may ask
});
