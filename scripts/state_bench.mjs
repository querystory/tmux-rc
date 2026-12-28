// What /api/state costs a phone: a throttled one (4x CPU, slow 4G) opens /m, and for `seconds`
// records each state answer's bytes and the main thread's time per answer, after its time to
// first list. Read-only, so it runs against the live daemon too: its polls go as a hidden tab's
// (bg=1, not a viewer) and nothing but GETs leaves the page.
//   node scripts/state_bench.mjs [<url> | <tree>] [seconds]
// Without a URL it serves the demo fleet from <tree> (default: here), changing every 4.5s as live.
import { launch, newPage, startDemo, PHONE } from "./demo_browser.mjs";

const [target = process.cwd(), seconds = "60"] = process.argv.slice(2);
setTimeout(() => { console.error("state_bench: timed out"); process.exit(1); }, (Number(seconds) + 180) * 1000).unref();
const demo = /^https?:/.test(target) ? null : await startDemo(target, { TMUXRC_DEMO_TICK: "4.5" });
const browser = demo ? null : await launch();
const answers = [];
async function prepare(page) {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
  await cdp.send("Network.emulateNetworkConditions", { offline: false, latency: 150, downloadThroughput: 1.6e6 / 8, uploadThroughput: 750e3 / 8 });
  await page.route("**/*", (route) => route.request().method() === "GET" ? route.fallback() : route.fulfill({ json: { ok: true } }));
  await page.route("**/api/state*", (route) => { const url = new URL(route.request().url()); url.searchParams.set("bg", "1"); return route.fallback({ url: url.href }); });
  page.on("requestfinished", async (r) => {
    if (r.url().includes("/api/state")) answers.push({ gz: (await r.sizes()).responseBodySize, json: (await (await r.response()).body()).length });
  });
  page.cdp = cdp;
}
try {
  const page = demo ? await demo.open(PHONE, "light", "", undefined, prepare) : await newPage(browser, PHONE, "light");
  if (!demo) { await prepare(page); await page.goto(`${target}/m/`, { timeout: 60000 }); }
  const firstList = await (await page.waitForFunction(() => document.querySelector("#pane-list > *") && performance.now(), null, { polling: "raf", timeout: 60000 })).jsonValue();
  await page.cdp.send("Performance.enable");
  const busy = async () => (await page.cdp.send("Performance.getMetrics")).metrics.find((m) => m.name === "TaskDuration").value;
  const [from, skip] = [await busy(), answers.length];
  await page.waitForTimeout(Number(seconds) * 1000);
  const took = await busy() - from, got = answers.slice(skip), n = got.length || 1, sum = (k) => got.reduce((a, x) => a + x[k], 0);
  console.log(JSON.stringify({ target, seconds: Number(seconds), first_list_ms: Math.round(firstList), answers: got.length,
    gz_per_answer: Math.round(sum("gz") / n), json_per_answer: Math.round(sum("json") / n),
    gz_per_minute: Math.round(sum("gz") * 60 / seconds), main_ms_per_answer: Math.round(took * 1000 / n) }));
} finally {
  await (demo ? demo.close() : browser.close());
}
