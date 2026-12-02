import assert from "node:assert/strict";
import { test } from "node:test";
import { SLICE, draftForm } from "../web/m/composer.js";

test("each file goes ahead in slices; the form carries its name and type", async () => {
  const big = new File([new Uint8Array(2 * SLICE + 5).fill(7)], "bundle.zip", { type: "application/zip" });
  const empty = new File([], "a.txt", { type: "text/plain" });
  const posts = [];
  const form = await draftForm([{ text: "see" }, { file: big }, { file: empty }], async (id, slice) => posts.push([id, slice.size]));
  const [one, two] = form.getAll("upload");
  assert.match(one, /^[0-9a-f]{32}$/);
  assert.notEqual(one, two);
  assert.deepEqual(posts, [[one, SLICE], [one, SLICE], [one, 5], [two, 0]]);
  assert.deepEqual([...form.keys()], ["text", "upload", "file", "upload", "file"]);
  assert.deepEqual(form.getAll("file").map((f) => [f.name, f.type, f.size]), [["bundle.zip", "application/zip", 0], ["a.txt", "text/plain", 0]]);
});
