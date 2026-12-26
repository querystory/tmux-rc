// Send to another agent: Full transcript alone takes a next step, every final step offers to
// close this window, and both reach the server. Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const OPTIONS = {
  source_label: "Claude", agent_token: "claude:1:1", session_id: "s-1", source_account: "~/.claude",
  evidence_kind: "transcript", size: 84_000, native_targets: ["codex"], daemon_vendor: "Google Gemini",
  targets: [{ key: "codex", label: "Codex", vendor: "OpenAI", binary: "codex", available: true, profiled: true }],
};

test("Full transcript takes a next step and can close this window once it starts", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const sent = [];
    const page = await api.open(demo.PHONE, "light", "#pane=%259", undefined, async (p) => {
      await p.route("**/handoff/options*", (r) => r.fulfill({ json: OPTIONS }));
      await p.route("**/api/panes/*/move", (r) => { sent.push(r.request().postDataJSON()); return r.fulfill({ json: { ok: true, pane_id: "%9", closed: true } }); });
    });
    await page.click("#pane-menu-button");
    assert.equal((await page.textContent("#move-agent")).trim(), "Send to another agent…");
    await page.click("#move-agent");
    await page.waitForFunction(() => document.getElementById("move-title").textContent === "Send to another agent"); // once its options load
    await page.click('#move-choices button:has-text("Codex")');
    assert.equal(await page.textContent("#move-title"), "Send to Codex");
    assert.equal(await page.$("#hf-ask"), null, "AI Handoff's brief is the message: no box");
    assert.equal(await page.$("[data-close]"), null, "the close option waits for the last step");
    await page.click('[data-mode="native"]');
    assert.equal(await page.inputValue("#hf-ask"), "");
    assert.equal(await page.isChecked("[data-close]"), false);
    await page.fill("#hf-ask", "Rewrite the landing copy");
    await page.check("[data-close]");
    await page.click('[data-mode="handoff"]'); await page.click('[data-mode="native"]'); // kept across modes
    assert.equal(await page.inputValue("#hf-ask"), "Rewrite the landing copy");
    if (process.env.TMUXRC_SHOT) await page.screenshot({ path: process.env.TMUXRC_SHOT });
    await page.click("[data-go]");
    await page.waitForFunction(() => document.getElementById("move-title").textContent === "Sent to Codex");
    assert.deepEqual([sent[0].ask, sent[0].close], ["Rewrite the landing copy", true]);
    assert.match(await page.textContent("#move-what"), /This window is closed\./);
  } finally { await api.close(); }
});
