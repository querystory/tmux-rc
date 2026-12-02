import assert from "node:assert/strict";
import { test } from "node:test";
import { SLICE, draftForm } from "../web/m/composer.js";

test("a file over one slice goes ahead in slices; the form carries its last", async () => {
  const big = new File([new Uint8Array(2 * SLICE + 5).fill(7)], "bundle.zip", { type: "application/zip" });
  const small = new File(["hi"], "a.txt", { type: "text/plain" });
  const posts = [];
  const form = await draftForm([{ text: "see" }, { file: big }, { file: small }], async (id, slice) => posts.push([id, slice.size]));
  const [upload] = form.getAll("upload");
  assert.match(upload, /^[0-9a-f]{32}$/);
  assert.deepEqual(posts, [[upload, SLICE], [upload, SLICE]]);
  assert.deepEqual([...form.keys()], ["text", "upload", "file", "file"]);
  const [last, whole] = form.getAll("file");
  assert.deepEqual([last.name, last.type, last.size], ["bundle.zip", "application/zip", 5]);
  assert.equal(whole, small);
});
