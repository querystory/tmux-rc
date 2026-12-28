import assert from "node:assert/strict";
import { test } from "node:test";
import { sendBlock } from "../web/m/composer.js";
import { demoTest, demo } from "./helpers/demo.mjs";

test("a draft that can go has no reason", () => {
  assert.equal(sendBlock({ empty: false }), "");
});

test("each block names its reason, an in-flight send first", () => {
  assert.match(sendBlock({ sending: new Set(["%1"]), pane: "%1", available: false, empty: true }), /sending/);
  assert.match(sendBlock({ available: false, online: false, empty: false }), /Reconnecting/);
  assert.match(sendBlock({ available: false, empty: false }), /not available/);
  assert.match(sendBlock({ empty: true }), /Nothing to send/);
  assert.match(sendBlock({ secret: true, empty: true }), /password/);
});

test("a send in flight blocks only its own pane", () => {
  const sending = new Set(["%1"]);
  assert.match(sendBlock({ sending, pane: "%1", empty: false }), /sending/);
  assert.equal(sendBlock({ sending, pane: "%2", empty: false }), "");
});

// The wide layout's case: a sidebar card's Reply goes while the open pane's message is still out.
demoTest("a sidebar Reply goes while another pane is still sending", { timeout: 60000 }, async (api) => {
  const { panes } = await (await fetch(`${api.base}/api/state`)).json();
  const asking = panes.find((p) => p.question?.options?.length && p.activity === "waiting" && !p.secret);
  const own = panes.find((p) => p !== asking && p.activity === "running" && !p.secret && !p.question);
  const reached = new Map(), held = Promise.withResolvers(); // pane id -> its compose reached the route
  for (const p of [own, asking]) reached.set(encodeURIComponent(p.pane_id), Promise.withResolvers());
  const page = await api.open(demo.WIDE, "light", `#pane=${encodeURIComponent(own.pane_id)}`, undefined, (page) =>
    page.route("**/compose", async (route) => {
      const pane = route.request().url().split("/").at(-2);
      reached.get(pane)?.resolve();
      if (pane === encodeURIComponent(own.pane_id)) await held.promise;
      await route.fulfill({ json: { ok: true } }).catch(() => {});
    }));
  try {
    await page.fill("#reply", "Sort the seed packets");
    await page.click("#send");
    await reached.get(encodeURIComponent(own.pane_id)).promise;
    const first = Date.now();
    const card = page.locator(`#side-list .sb-card:has(a[href*="${encodeURIComponent(asking.pane_id)}"])`);
    await card.getByRole("button", { name: "Reply" }).click();
    await page.fill("#side-reply", "Water the basil");
    await card.locator("button[type=submit]").click();
    await reached.get(encodeURIComponent(asking.pane_id)).promise;
    assert.ok(Date.now() - first < 30000, "the Reply waited for the first send to time out"); // the app's is 45s
  } finally { held.resolve(); }
});
