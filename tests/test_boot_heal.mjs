import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

// The inline <head> script of web/m/index.html: the theme pick and the boot watchdog.
const html = readFileSync(new URL("../web/m/index.html", import.meta.url), "utf8");
const source = html.split("<script>")[1].split("</script>")[0];

class Script {}
class Link {}

// Boots the watchdog with `last` as the previous start's failure, fails to load `failed`,
// then answers each /api/version probe from `probes` (true: up, false: down, "stall": no
// answer until its deadline, which passes before the next probe); app.js boots
// before the probes when `appBoots`. Returns the probe delays and whether the page reloaded.
async function boot(probes, { last = null, failed = new Script(), appBoots = false, storage = true } = {}) {
  const timers = [], deadlines = [], listeners = {}, store = new Map(last ? [["tmuxrc-boot-failure", last]] : []);
  let reloads = 0;
  const classes = new Set();
  const el = { content: "", classList: { toggle() {}, add: (c) => classes.add(c) },
    matches: () => classes.has("booted") && !classes.has("unstyled") }; // the one selector asked
  const context = {
    HTMLScriptElement: Script, HTMLLinkElement: Link,
    document: { documentElement: el, querySelector: () => el, hidden: false, addEventListener() {} },
    localStorage: { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => { if (!storage) throw new Error("blocked"); store.set(k, v); }, removeItem: (k) => store.delete(k) },
    matchMedia: () => ({ matches: false }),
    navigator: { onLine: true },
    location: { reload: () => reloads++ },
    addEventListener: (type, fn) => { listeners[type] = fn; },
    // A 5s timer is a probe's deadline; it passes after the probe's answer (or lack of one).
    setTimeout: (fn, ms) => (ms === 5000 ? deadlines : timers).push(ms === 5000 ? fn : { fn, ms }),
    AbortController,
    fetch: async (url, { signal }) => {
      const up = probes.shift();
      if (up === "stall") await new Promise((_, reject) => signal.addEventListener("abort", reject));
      if (!up) throw new TypeError("Load failed");
      return { ok: true };
    },
  };
  vm.runInNewContext(source, context);
  timers.shift(); // the 10s not-booted timer
  listeners.error({ target: Object.assign(failed, { src: "/v/1/m/app.js", href: "/m/style.css" }) });
  if (appBoots) classes.add("booted");
  const delays = [];
  while (timers.length) {
    const { fn, ms } = timers.shift();
    delays.push(ms);
    fn();
    await new Promise((r) => setImmediate(r));
    deadlines.splice(0).forEach((abort) => abort());
    await new Promise((r) => setImmediate(r));
  }
  return { delays, reloads };
}

const FAILED = "failed to load /v/1/m/app.js";
for (const [name, ...cases] of [
  ["a boot that failed mid-restart reloads once the daemon answers", [[false, false, true], {}, [2000, 4000, 8000], 1]],
  ["a daemon down past the backoff leaves the Reload button", [[false, false, false, false, true], {}, [2000, 4000, 8000, 16000], 0]],
  ["a second failure with the daemon up is a real error: no loop", [[true], { last: FAILED }, [2000], 0]],
  ["a second failure that saw the daemon down still heals", [[false, true], { last: FAILED }, [2000, 4000], 1]],
  ["a page that booted late is left alone", [[true], { appBoots: true }, [2000], 0]],
  ["a page that booted without its stylesheet still heals", [[true], { failed: Object.assign(new Link(), { rel: "stylesheet" }), appBoots: true }, [2000], 1]],
  ["a failure that can't be recorded reloads only after seeing the daemon down",
    [[true], { storage: false }, [2000], 0], [[false, true], { storage: false }, [2000, 4000], 1]],
  ["a probe stalled in the tunnel gives way to the next", [["stall", true], {}, [2000, 4000], 1]],
]) test(name, async () => {
  for (const [probes, how, delays, reloads] of cases) assert.deepEqual(await boot(probes, how), { delays, reloads });
});
