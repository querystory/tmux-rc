// The open gallery's check for changes (openbus/scratch.html), run on a fake clock.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../openbus/scratch.html", import.meta.url), "utf8");
const source = html.slice(html.indexOf("let asking ="), html.indexOf("setInterval(check, 5000);"));

test("one check at a time, given up on after a minute, whose late answer still reloads", () => {
  const asks = []; let now = 1e6, reloads = 0;
  class Image { constructor() { asks.push(this); } }
  const check = new Function("Image", "Date", "document", "location", "root", "archived", "framed", "q", `${source}; return check;`)(
    Image, { now: () => now }, { visibilityState: "visible" }, { reload: () => reloads++ }, { classList: { contains: () => false } }, false, true, "");
  check(); now += 5000; check();
  assert.equal(asks.length, 1); // unanswered: no second
  now += 60000; check();
  assert.equal(asks.length, 2); // given up on
  asks[0].onload();
  assert.equal(reloads, 1);
  now += 5000; check();
  assert.equal(asks.length, 2); // the late answer left its replacement waiting
  asks[1].onerror(); check();
  assert.equal(asks.length, 3); // answered, nothing changed: the next may ask
});
