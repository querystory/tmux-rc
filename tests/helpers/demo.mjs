// The demo server and its browser, started once per environment for a whole test file. A start
// costs seconds (a Python server seeding its fleet, then a Chromium), and the tests share nothing
// through it: each page has a context of its own, which its test's close() shuts. A test that
// changes the server's own state (scratch's Archive, Compare these) starts its own startDemo().
// Outside tests/*.mjs, so node --test does not run it as a test file.
import { after } from "node:test";

export const demo = await import("../../scripts/demo_browser.mjs").catch(() => null);
export const skip = !demo && "no Playwright";
const started = new Map();
after(() => Promise.all([...started.values()].map(async (api) => (await api).quit())));

export function shared(env = {}) {
  const key = JSON.stringify(env);
  if (!started.has(key)) started.set(key, demo.startDemo(undefined, env).then((api) => {
    const pages = [];
    return { ...api, quit: api.close,
      open: async (...args) => { const page = await api.open(...args); pages.push(page); return page; },
      close: () => Promise.all(pages.splice(0).map((page) => page.context().close())) };
  }));
  return started.get(key);
}
