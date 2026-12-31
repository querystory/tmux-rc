// What /api/state costs a phone: a throttled one (4x CPU, slow 4G) opens /m and reports its time
// to first list; then, from once the page has loaded, for `seconds` it records each state answer's
// bytes and the page's main-thread time. Read-only,
// so it runs against the live daemon too: its polls go as a hidden tab's (bg=1, not a viewer) and
// nothing but GET and HEAD leaves the page.
//   node scripts/state_bench.mjs [<url> | <tree>] [seconds]
// Without a URL it serves the demo fleet from <tree> (default: here), changing every 4.5s as live.
import { launch, newPage, startDemo, PHONE } from "./demo_browser.mjs";

const [target = process.cwd(), arg = "60"] = process.argv.slice(2), seconds = Number(arg), TICK = 4.5;
if (!(seconds > 0 && seconds <= 3600)) throw new Error(`seconds: ${arg} is not between 0 and 3600`);
setTimeout(() => { console.error("state_bench: timed out"); process.exit(1); }, (seconds + 180) * 1000).unref();
const demo = /^https?:/.test(target) ? null : await startDemo(target, { TMUXRC_DEMO_TICK: String(TICK) });
const browser = demo ? null : await launch();
const answers = [];
async function prepare(page) {
  const cdp = page.cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
  await cdp.send("Network.emulateNetworkConditions", { offline: false, latency: 150, downloadThroughput: 1.6e6 / 8, uploadThroughput: 750e3 / 8 });
  await page.route("**/*", (route) => ["GET", "HEAD"].includes(route.request().method()) ? route.fallback() : route.fulfill({ json: { ok: true } }));
  await page.route("**/api/state*", (route) => { const url = new URL(route.request().url()); url.searchParams.set("bg", "1"); return route.fallback({ url: url.href }); });
  // A state answer as the phone takes it, timed when it has all arrived; null for one it would refuse.
  page.on("requestfinished", (r) => new URL(r.url()).pathname === "/api/state" && answers.push({ at: Date.now(), sample: (async () => {
    const response = await r.response(), body = response?.ok() && await response.body(), panes = body && JSON.parse(body).panes;
    return Array.isArray(panes) && panes.every((p) => p?.pane_id) ? { gz: (await r.sizes()).responseBodySize, json: body.length } : null;
  })().catch(() => null) }));
  // The first list's first row (a fleet with no panes never draws one, and is no benchmark).
  await page.addInitScript(() => {
    const look = () => { if (document.querySelector("#pane-list > *")) window.firstList = performance.now(); else requestAnimationFrame(look); };
    requestAnimationFrame(look);
  });
}
// The demo must answer a held poll every TICK, or a tree without the tick is measured idle.
const held = async (v) => (await (await fetch(`${demo.base}/api/state${v ? `?v=${v}` : ""}`)).json()).version;
if (demo) {
  const v0 = await held(), v1 = await held(v0), t = Date.now(), v2 = await held(v1);
  if (!(v1 > v0 && v2 > v1 && Math.abs((Date.now() - t) / 1000 - TICK) < 1)) throw new Error(`${target}'s demo fleet does not change every ${TICK}s (TMUXRC_DEMO_TICK)`);
}
try {
  const page = demo ? await demo.open(PHONE, "light", "", undefined, prepare) : await newPage(browser, PHONE, "light");
  if (!demo) { await prepare(page); await page.goto(new URL("/m/", target).href, { timeout: 60000 }); }
  const firstList = await (await page.waitForFunction(() => window.firstList, null, { timeout: 60000 })).jsonValue();
  await page.cdp.send("Performance.enable");
  const busy = async () => (await page.cdp.send("Performance.getMetrics")).metrics.find((m) => m.name === "TaskDuration").value;
  const [from, start] = [await busy(), Date.now()];
  await page.waitForTimeout(seconds * 1000);
  const took = await busy() - from, end = Date.now(), inside = answers.filter((a) => a.at >= start && a.at <= end);
  const got = (await Promise.all(inside.map((a) => a.sample))).filter(Boolean);
  const sum = (k) => got.reduce((a, x) => a + x[k], 0), each = (k) => got.length ? Math.round(sum(k) / got.length) : null;
  console.log(JSON.stringify({ target, seconds, first_list_ms: Math.round(firstList), answers: got.length,
    gz_per_answer: each("gz"), json_per_answer: each("json"), gz_per_minute: Math.round(sum("gz") * 60 / seconds),
    main_ms_per_minute: Math.round(took * 1000 * 60 / seconds) }));
} finally {
  await (demo ? demo.close() : browser.close());
}
