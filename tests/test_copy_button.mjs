// A card's copy button puts the exact text on the clipboard: blank rows, a long line and a
// list's indents as written, one button per text. Needs the Makefile's Playwright (make
// screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

const COPYABLES = [
  { label: "Title", text: "Your kettle is flat. Tune it. #shorts" },
  { label: "Description", text: "Teach a kettle to whistle in tune.\n\nPlans, CC0: https://example.com/kettle\n\n- reed\n  - cut from an old can, so nothing here needs a workshop or a trip to the shop\n- bracket <printed> & \"flat\"" },
  { label: "Tags", text: "kettle, reeds" },
  { label: "First comment", text: "Plans are in the description." },
];

test("each copy button copies its own text, exactly", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    for (const size of [demo.PHONE, demo.WIDE]) {
      const page = await api.open(size, "light", "#pane=%251", undefined, async (page) => {
        await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
        await page.route((url) => url.pathname === "/api/state" && !url.search.includes("v="), async (route) => { // not the long poll after it
          const response = await route.fetch().catch(() => null); // the page closed meanwhile
          if (!response) return;
          const state = await response.json();
          for (const pane of state.panes || []) if (pane.pane_id === "%1") pane.copyables = COPYABLES;
          await route.fulfill({ response, json: state }).catch(() => {});
        });
      });
      await page.waitForFunction((n) => document.querySelectorAll("#copyables .copyable").length === n, COPYABLES.length);
      const rows = await page.$$eval("#copyables .copyable", (nodes) => nodes.map((n) => ({ label: n.querySelector("strong").textContent, text: n.querySelector("pre").textContent })));
      assert.deepEqual(rows, COPYABLES);
      for (const [i, { text }] of COPYABLES.entries()) {
        await page.evaluate((i) => document.querySelectorAll("#copyables .copyable button")[i].click(), i);
        await page.waitForFunction(async (text) => await navigator.clipboard.readText() === text, text);
      }
    }
  } finally { await api.close(); }
});
