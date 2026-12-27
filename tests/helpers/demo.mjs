// The demo server and its browser, started once per environment for a whole test file. A start
// costs seconds (a Python server seeding its fleet, then a Chromium), and the tests share nothing
// through it: each page has a context of its own, which the close() of the shared() that opened
// it shuts. A test that changes the server's own state (scratch's Archive, Compare these) starts
// its own startDemo(). Outside tests/*.mjs, so node --test does not run it as a test file.
import { after, test } from "node:test";

export const demo = await import("../../scripts/demo_browser.mjs").catch(() => null);
export const skip = !demo && "no Playwright";
const started = new Map();
after(() => Promise.all([...started.values()].map(async (api) => (await api).close())));

export async function shared(env = {}) {
  const key = JSON.stringify(env);
  if (!started.has(key)) started.set(key, demo.startDemo(undefined, env).catch((e) => { started.delete(key); throw e; }));
  const api = await started.get(key), pages = [];
  return { ...api, // a page is noted before it loads, so one that fails to is closed too
    open: (viewport, scheme, hash, socket, prepare) => api.open(viewport, scheme, hash, socket,
      (page) => { pages.push(page); return prepare?.(page); }),
    close: () => Promise.all(pages.splice(0).map(async (opened) => { // its routes first: one still
      const context = opened.context(); // answering would throw into the test
      for (const page of context.pages()) await page.unrouteAll({ behavior: "ignoreErrors" }).catch(() => {});
      await context.close();
    })) };
}

// A test of `run(api)`, on the shared server; `fresh`: on a server of its own. `timeout`: node's, in ms.
export function demoTest(name, options, run = options) {
  const { env, fresh, timeout } = options;
  test(name, { skip, timeout }, async () => {
    const api = await (fresh ? demo.startDemo(undefined, env) : shared(env));
    try { await run(api); } finally { await api.close(); }
  });
}

// `url`'s JSON as the demo answers it, changed by `change`: in place, or by what it returns.
export const edit = (page, url, change) => page.route(url, async (route) => {
  const response = await route.fetch(), data = await response.json();
  await route.fulfill({ response, json: await change(data) ?? data });
});
