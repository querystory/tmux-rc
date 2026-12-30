// Activity by pane keeps the keyboard's place. Across a refetch, the row last read stays the rows'
// tab stop after the slider moves the time and the day's history is redrawn; leaving the view
// lands on the "By pane" button that opened it. Needs the Makefile's
// Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { demoTest } from "./helpers/demo.mjs";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a refetch keeps the row last read as the tab stop", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open({ width: 1440, height: 900 }, "light", "#view=panes");
    await page.waitForSelector("#dash-page .af-row");
    const focused = () => page.evaluate(() => document.activeElement.dataset.row ?? document.activeElement.className);
    await page.locator("#dash-page .af-row").first().focus();
    await page.keyboard.press("ArrowDown");
    assert.equal(await focused(), "1");
    await page.keyboard.press("Shift+Tab");
    assert.equal(await focused(), "af-range");
    await page.keyboard.press("ArrowRight"); // a new time, which closes the row's tip
    const [spoken, shown] = await page.evaluate(() => [document.querySelector(".af-range").getAttribute("aria-valuetext"), document.querySelector(".af-now time").textContent]);
    assert.match(spoken, /^\d\d:\d\d/); assert.equal(spoken, shown); // the clock time, not the minute's number
    // A minute on, the next render refetches the day and redraws the view.
    const now = await page.evaluate(() => Date.now()), slider = await page.$("#dash-page .af-range");
    await page.clock.setSystemTime(now + 61000);
    const refetched = page.waitForResponse((r) => r.url().includes("/api/history/panes") && r.ok());
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await refetched;
    await page.waitForFunction((old) => !old.isConnected, slider); // the view was redrawn
    assert.equal(await focused(), "af-range");
    await page.keyboard.press("Tab");
    assert.equal(await focused(), "1");
  } finally { await api.close(); }
});

test("a row focused by a click becomes the one tab stop", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open({ width: 1440, height: 900 }, "light", "#view=panes");
    await page.waitForSelector("#dash-page .af-row");
    const stops = () => page.evaluate(() => [...document.querySelectorAll("#dash-page .af-row")].flatMap((n) => n.tabIndex ? [] : [n.dataset.row]));
    await page.locator("#dash-page .af-row").nth(1).click();
    assert.deepEqual(await stops(), ["1"]);
    await page.keyboard.press("ArrowDown");
    assert.deepEqual(await stops(), ["2"]);
    await page.keyboard.press("Shift+Tab");
    assert.equal(await page.evaluate(() => document.activeElement.className), "af-range");
  } finally { await api.close(); }
});

demoTest("a focused row the rebuild drops hands focus and the tab stop to the first row, or the slider", async (api) => {
  const page = await api.open({ width: 1440, height: 900 }, "light", "#view=panes");
  await page.waitForSelector("#dash-page .af-row");
  const tool = await page.evaluate(() => {
    const [first, ...rest] = document.querySelectorAll("#dash-page .af-row"), toolOf = (n) => n.dataset.key.split(":").at(-1);
    rest.find((n) => toolOf(n) !== toolOf(first)).focus();
    return toolOf(first);
  });
  await page.evaluate((t) => { location.hash = `view=panes&agent=${t}`; }, tool);
  await page.waitForFunction(() => document.activeElement.dataset.row === "0");
  assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll("#dash-page .af-row")].flatMap((n) => n.tabIndex ? [] : [n.dataset.row])), ["0"]);
  await page.evaluate(() => { location.hash = "view=panes&agent=none-such"; }); // no row left: the slider takes it
  await page.waitForFunction(() => document.activeElement.className === "af-range");
});

test("leaving the view focuses By pane, though the card had folded to its strip", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=dashboard");
    await page.waitForSelector("#activity-card.compact");
    await page.evaluate(() => { location.hash = "view=panes"; });
    await page.waitForSelector("#dash-page .af-row");
    await page.evaluate(() => history.back());
    await page.waitForFunction(() => !document.querySelector("#dash-page .af-row"));
    await page.waitForTimeout(500); // the fold's observer has had its say
    assert.equal(await page.evaluate(() => document.activeElement.dataset.key), "details:Activity");
    assert.equal(await page.locator("#activity-card.compact").count(), 0);
  } finally { await api.close(); }
});

demoTest("a resize past the phone breakpoint alone (not the workspace's) redraws the time axis for it", async (api) => {
  const page = await api.open({ width: 768, height: 900 }, "light", "#view=panes");
  await page.waitForSelector("#dash-page .af-row");
  const first = () => page.locator("#dash-page .af-axis span").first().textContent();
  assert.equal(await first(), "00:00");
  await page.setViewportSize({ width: 650, height: 900 });
  await page.waitForFunction(() => document.querySelector("#dash-page .af-axis span").textContent === "00");
  await page.setViewportSize({ width: 768, height: 900 });
  await page.waitForFunction(() => document.querySelector("#dash-page .af-axis span").textContent === "00:00");
});

demoTest("a tap on a chart control's caption or padding stays on the dashboard; one on the card's title opens By pane", async (api) => {
  const page = await api.open({ width: 1440, height: 900 }, "light", "#view=dashboard");
  await page.waitForSelector("#activity-card");
  if (await page.locator("#activity-card.compact").count()) await page.locator("#activity-card").click({ position: { x: 5, y: 5 } });
  await page.waitForSelector("#activity-card:not(.compact)");
  const hash = () => page.evaluate(() => location.hash);
  await page.locator("#activity-card .fleet-line-key", { hasText: "Avg" }).click();
  await page.locator("#activity-card .fleet-goal").click();
  await page.locator("#activity-card .fleet-goal.editing > span").click();
  await page.locator('#activity-card .fleet-seg[aria-label="History range"]').click({ position: { x: 1, y: 12 } }); // its left padding, beside the first button
  const legend = page.locator("#activity-card .atlas-state-legend"); // and between two of its toggles
  await legend.click({ position: await legend.evaluate((l) => { const [a, b] = l.children, box = l.getBoundingClientRect(); return { x: (a.getBoundingClientRect().right + b.getBoundingClientRect().left) / 2 - box.left, y: a.getBoundingClientRect().top + 4 - box.top }; }) });
  assert.doesNotMatch(await hash(), /view=panes/);
  await page.locator("#activity-card h3").click();
  await page.waitForFunction(() => location.hash.includes("view=panes"));
});
