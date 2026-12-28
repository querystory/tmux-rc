// The app's browser code under Node. Importing this resolves a web/ module's served paths
// ("/m/pane-model.js") to its files, so one that imports by them loads as it is.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";

const web = new URL("../../web/", import.meta.url).href;
registerHooks({ resolve: (path, context, next) =>
  next(path.startsWith("/") && context.parentURL?.startsWith(web) ? web + path.slice(1) : path, context) });

export const read = (file) => readFileSync(new URL(file, web), "utf8");

// The part of `source` from `start` up to the `end` after it, or through that `end`.
export function cut(source, start, end, { through = false } = {}) {
  const from = source.indexOf(start), to = source.indexOf(end, from);
  assert.ok(from >= 0 && to >= 0, `no ${JSON.stringify(from < 0 ? start : end)} in the source`);
  return source.slice(from, through ? to + end.length : to);
}
