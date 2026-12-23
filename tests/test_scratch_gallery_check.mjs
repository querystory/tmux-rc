// The open gallery's check for changes (openbus/scratch.html), run on a fake clock.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../openbus/scratch.html", import.meta.url), "utf8");
const source = html.slice(html.indexOf("let asking ="), html.indexOf("setInterval(check, 5000);"));

test("one check at a time, given up on after a minute, whose late answer still reloads, once", () => {
  const asks = []; let now = 1e6, reloads = 0;
  class Image { constructor() { asks.push(this); } }
  const check = new Function("Image", "Date", "document", "location", "box", "root", "archived", `${source}; return check;`)(
    Image, { now: () => now }, { visibilityState: "visible" }, { reload: () => reloads++ }, { value: "" }, { classList: { contains: () => false } }, false);
  check(); now += 5000; check();
  assert.equal(asks.length, 1); // unanswered: no second
  now += 60000; check();
  assert.equal(asks.length, 2); // given up on
  asks[1].onerror(); check();
  assert.equal(asks.length, 3); // answered, nothing changed: the next may ask
  now += 60000; check();
  assert.equal(asks.length, 4); // that one given up on too
  asks[0].onload(); asks[3].onload();
  assert.equal(reloads, 1); // however late, and only once: a second would cancel the first
  now += 60000; check();
  assert.equal(asks.length, 4); // reloading: no ask, whose answer would cancel that reload
});
