// Multimodal copy-paste into the composer: text + images from HTML (remote, data:, same-origin),
// clipboard files paired with text, tracking-pixel skipping, failed-image fallback, and cancel.
import assert from "node:assert/strict";
import { test } from "node:test";
import { decodeDataImage, fetchPastedImage, sendBlock } from "../web/m/composer.js";

// Tiny valid 1x1 GIF (spacer/tracker) and 8x8 PNG (real image) invented for tests.
const ONE_PX_GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
const REAL_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAADklEQVR4nGP4z8CAFWAAABcAAf9r95dGAAAAAElFTkSuQmCC";
const REAL_PNG_DATA = `data:image/png;base64,${REAL_PNG_B64}`;
const REAL_PNG_BYTES = Buffer.from(REAL_PNG_B64, "base64");

test("decodeDataImage decodes raster data URLs, skips 1x1 spacers, and rejects SVG", () => {
  const real = decodeDataImage(REAL_PNG_DATA);
  assert.ok(real?.file);
  assert.equal(real.file.type, "image/png");
  assert.equal(real.file.size, REAL_PNG_BYTES.length);
  assert.deepEqual(decodeDataImage(ONE_PX_GIF), { skip: true });
  assert.equal(decodeDataImage("data:image/svg+xml,<svg/>"), null);
  assert.equal(decodeDataImage("data:image/png;base64,!!!not-base64!!!"), null);
});

test("fetchPastedImage routes remote URLs through /api/fetch-image and same-origin directly", async () => {
  const calls = [];
  const fakeFetch = async (url, init) => {
    calls.push({ url, init });
    return {
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "image/png", "x-image-width": "8", "x-image-height": "8" }),
      blob: async () => new Blob([REAL_PNG_BYTES], { type: "image/png" }),
    };
  };

  const remote = await fetchPastedImage("https://cdn.example.org/pic.png#orig", {
    fetchImpl: fakeFetch, origin: "http://127.0.0.1:18030",
  });
  assert.equal(remote.file.name, "pic.png");
  assert.equal(calls[0].url, "/api/fetch-image");
  assert.deepEqual(JSON.parse(calls[0].init.body), { url: "https://cdn.example.org/pic.png" });

  const local = await fetchPastedImage("http://127.0.0.1:18030/scratch/demo/chart.png", {
    fetchImpl: fakeFetch, origin: "http://127.0.0.1:18030",
  });
  assert.equal(local.file.name, "chart.png");
  assert.equal(calls[1].url, "http://127.0.0.1:18030/scratch/demo/chart.png");
  assert.equal(calls[1].init.credentials, "same-origin");

  // 1x1 remote tracking pixel reported via headers is skipped silently.
  const tracker = await fetchPastedImage("https://track.example.org/open.gif", {
    origin: "http://127.0.0.1:18030",
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "image/gif", "x-image-width": "1", "x-image-height": "1" }),
      blob: async () => new Blob([]),
    }),
  });
  assert.deepEqual(tracker, { skip: true });
});

test("sendBlock waits while a pasted image is still loading", () => {
  assert.match(sendBlock({ sending: false, loading: true, empty: false }), /Loading pasted image/);
  assert.match(sendBlock({ sending: true, loading: true, empty: false }), /Still sending/);
});

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("pasting text + images into the composer preserves order, skips trackers, and handles failures", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open({ width: 900, height: 700 }, "light", "#pane=%1");
    await page.waitForSelector("#reply");

    let releaseRemote;
    const remoteGate = new Promise((resolve) => { releaseRemote = resolve; });
    const fetchedUrls = [];
    await page.route("**/api/fetch-image", async (route) => {
      const { url } = route.request().postDataJSON();
      fetchedUrls.push(url);
      if (url.includes("weather.png")) {
        await remoteGate;
        return route.fulfill({
          status: 200,
          contentType: "image/png",
          headers: { "x-image-width": "8", "x-image-height": "8" },
          body: REAL_PNG_BYTES,
        });
      }
      if (url.includes("tracker.gif")) {
        return route.fulfill({
          status: 200,
          contentType: "image/gif",
          headers: { "x-image-width": "1", "x-image-height": "1" },
          body: Buffer.from("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", "base64"),
        });
      }
      return route.fulfill({
        status: 415,
        contentType: "application/json",
        body: JSON.stringify({ detail: "URL is not a raster image (text/html)" }),
      });
    });

    const dispatchPaste = (payload) => page.evaluate(({ html, plain, fileBytes, fileName, fileType }) => {
      const reply = document.getElementById("reply");
      reply.focus();
      const dt = new DataTransfer();
      if (html) dt.setData("text/html", html);
      if (plain) dt.setData("text/plain", plain);
      if (fileBytes) dt.items.add(new File([new Uint8Array(fileBytes)], fileName, { type: fileType }));
      reply.dispatchEvent(new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }));
    }, payload);

    // 1. HTML with text + remote image + tracker + private image + more text
    await dispatchPaste({
      html: `<p>First paragraph about rain.</p>
             <p>Second paragraph with <strong>bold</strong> words.</p>
             <img src="https://cdn.example.org/weather.png#orig" alt="Rainfall chart" width="400" height="200">
             <img src="https://cdn.example.org/open.png" width="1" height="1" alt="ignored">
             <img src="https://cdn.example.org/tracker.gif" alt="also ignored">
             <img src="https://private.example.org/secret.png" alt="Private caption">
             <p>Closing note.</p>`,
      plain: "fallback plain text",
    });

    // Placeholder is visible immediately and Send is blocked while loading.
    await page.waitForSelector("#reply .attach-chip.loading");
    assert.match(await page.getAttribute("#send", "data-why"), /Loading pasted image/);
    assert.equal(await page.getAttribute("#send", "aria-disabled"), "true");

    // Release remote fetch; placeholder becomes real <img> chip, private image falls back to alt text.
    releaseRemote();
    await page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
    await page.waitForSelector("#reply img.attach-chip");

    const state = await page.evaluate(() => {
      const reply = document.getElementById("reply");
      const chips = [...reply.querySelectorAll("img.attach-chip")].map((img) => img.alt);
      const text = reply.innerText.replace(/\u200B/g, "");
      const notice = document.getElementById("notice")?.textContent || "";
      return { chips, text, notice, sendDisabled: document.getElementById("send").getAttribute("aria-disabled") };
    });
    assert.deepEqual(state.chips, ["weather.png"]);
    assert.match(state.text, /First paragraph about rain\.\n\nSecond paragraph with bold words\./);
    assert.match(state.text, /Private caption/);
    assert.match(state.text, /Closing note\./);
    assert.doesNotMatch(state.text, /Rainfall chart/); // alt text not duplicated when image loaded
    assert.doesNotMatch(state.text, /ignored/);
    assert.match(state.notice, /Could not load 1 pasted image/);
    assert.equal(state.sendDisabled, "false");
    assert.ok(!fetchedUrls.some((u) => u.includes("open.png"))); // 1x1 HTML attr skipped before fetch

    // 2. "Copy image" shape (files + single <img> HTML with no text): uses local file, no fetch!
    const beforeCount = fetchedUrls.length;
    await page.evaluate(() => { document.getElementById("reply").replaceChildren(); document.getElementById("reply").dispatchEvent(new Event("input")); });
    await dispatchPaste({
      html: '<img src="https://cdn.example.org/should-not-fetch.png">',
      fileBytes: [...REAL_PNG_BYTES],
      fileName: "local.png",
      fileType: "image/png",
    });
    await page.waitForSelector("#reply img.attach-chip");
    assert.equal(fetchedUrls.length, beforeCount);

    // 3. Clipboard files + plain text (no HTML): pastes BOTH text and image!
    await page.evaluate(() => { document.getElementById("reply").replaceChildren(); document.getElementById("reply").dispatchEvent(new Event("input")); });
    await dispatchPaste({
      plain: "Look at this screenshot: ",
      fileBytes: [...REAL_PNG_BYTES],
      fileName: "snap.png",
      fileType: "image/png",
    });
    const both = await page.evaluate(() => ({
      text: document.getElementById("reply").innerText.replace(/\u200B/g, ""),
      chips: document.querySelectorAll("#reply img.attach-chip").length,
    }));
    assert.equal(both.text, "Look at this screenshot: ");
    assert.equal(both.chips, 1);

    // 4. Inline data:image/png + text: attaches synchronously, no /api/fetch-image call!
    await page.evaluate(() => { document.getElementById("reply").replaceChildren(); document.getElementById("reply").dispatchEvent(new Event("input")); });
    await dispatchPaste({
      html: `<p>Inline chart:</p><img src="${REAL_PNG_DATA}"><p>Done.</p>`,
    });
    const inline = await page.evaluate(() => ({
      text: document.getElementById("reply").innerText.replace(/\u200B/g, ""),
      chips: document.querySelectorAll("#reply img.attach-chip").length,
    }));
    assert.match(inline.text, /Inline chart:/);
    assert.match(inline.text, /Done\./);
    assert.equal(inline.chips, 1);
    assert.equal(fetchedUrls.length, beforeCount);

    // 5. Clicking a loading chip cancels its fetch and unblocks Send.
    let neverResolve;
    await page.unroute("**/api/fetch-image");
    await page.route("**/api/fetch-image", () => new Promise((r) => { neverResolve = r; }));
    await page.evaluate(() => { document.getElementById("reply").replaceChildren(); document.getElementById("reply").dispatchEvent(new Event("input")); });
    await dispatchPaste({ html: '<p>Keep this text</p><img src="https://slow.example.org/big.png">' });
    await page.waitForSelector("#reply .attach-chip.loading");
    await page.click("#reply .attach-chip.loading");
    await page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
    assert.equal(await page.getAttribute("#send", "aria-disabled"), "false");
    if (neverResolve) neverResolve();
  } finally { await api.close(); }
});
