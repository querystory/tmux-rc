// A signed-out pane in the desktop sidebar is a card with its tool's own command, and a tap
// sends just that, as the phone list does. Needs the Makefile's Playwright (make screenshots
// installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a signed-out pane's /login is a button in the desktop sidebar", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.WIDE, "light", "", undefined, (page) => page.route("**/api/state*", async (r) => {
      if (r.request().url().includes("v=")) return; // hold the long poll: one state
      const resp = await r.fetch(), json = await resp.json();
      json.panes = json.panes.map((p) => p.activity === "quota_blocked"
        ? { ...p, block: "signed_out", resets: null, offers: ["/login"] } : p);
      await r.fulfill({ response: resp, json });
    }));
    const login = page.locator(".sb-card", { hasText: "alert tuning" }).locator(".sb-replies button", { hasText: "/login" });
    const [sent] = await Promise.all([page.waitForRequest((r) => r.method() === "POST"), login.click()]);
    assert.match(sent.postData() || "", /"\/login"/);
  } finally { await api.close(); }
});
