// Multimodal paste: image fetching, Send blocking, and Playwright browser end-to-end
// coverage (real /api/parse-paste, real PNG decoding, SVG emoji alt fallback, trackers,
// and sidebar-to-pane handoff).
import assert from "node:assert/strict";
import { test } from "node:test";
import { fetchPastedImage, parsePasteHtml, sendBlock, tooManyFiles } from "../web/m/composer.js";

// Valid 8x8 solid-blue PNG (no external fixture file needed).
const REAL_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGPUqDjBgA0wYRUdtBIAHOcBeDC+JtEAAAAASUVORK5CYII=";
const REAL_PNG_BYTES = Buffer.from(REAL_PNG_B64, "base64");
const TINY_GIF_B64 = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
// Node has no <img>: this one "loads" every image at 8x8, as measureImage reads it.
globalThis.Image = class { naturalWidth = 8; naturalHeight = 8; set src(url) { if (url) queueMicrotask(() => this.onload()); } };

test("fetchPastedImage routes data/same-origin/remote and enforces size/timeout", async () => {
  // Cross-origin strips #fragment and proxies through /api/fetch-image.
  let called;
  const res = await fetchPastedImage("https://cdn.example.org/chart.png#frag", {
    origin: "https://app.example.org",
    fetchImpl: async (url, init) => {
      called = { url, body: JSON.parse(init.body) };
      return new Response(REAL_PNG_BYTES, {
        status: 200,
        headers: { "content-type": "image/png", "x-image-width": "8", "x-image-height": "8" },
      });
    },
  });
  assert.deepEqual(called, { url: "/api/fetch-image", body: { url: "https://cdn.example.org/chart.png" } });
  assert.equal(res.file.name, "chart.png");

  // Same-origin URLs fetch directly with same-origin credentials.
  let sameCreds;
  const same = await fetchPastedImage("https://app.example.org/chart.png", {
    origin: "https://app.example.org",
    fetchImpl: async (_url, init) => {
      sameCreds = init.credentials;
      return new Response(REAL_PNG_BYTES, { status: 200, headers: { "content-type": "image/png" } });
    },
  });
  assert.equal(sameCreds, "same-origin");
  assert.equal(same.file.size, REAL_PNG_BYTES.length);

  // data: URLs, base64 or percent-encoded, decode in the browser, within the size cap.
  const inline = await fetchPastedImage(`data:image/png;base64,${REAL_PNG_B64}`);
  assert.equal(inline.file.size, REAL_PNG_BYTES.length);
  const pct = await fetchPastedImage(`data:image/png,${[...REAL_PNG_BYTES].map((b) => `%${b.toString(16).padStart(2, "0")}`).join("")}`);
  assert.deepEqual(Buffer.from(await pct.file.arrayBuffer()), REAL_PNG_BYTES);
  await assert.rejects(fetchPastedImage(`data:image/png;base64,${REAL_PNG_B64}`, { maxBytes: 64 }), (err) => err.status === 413);
  // A direct image has no size header, so it is measured: a pixel is skipped, a huge one refused.
  const sized = (w, h) => fetchPastedImage(`data:image/png;base64,${REAL_PNG_B64}`, { measure: async () => ({ w, h }) });
  assert.deepEqual(await sized(1, 1), { skip: true });
  await assert.rejects(sized(7000, 7000), (err) => err.status === 413);

  // Oversize streamed response without Content-Length cancels early; large JSON error cancels at 4 KB.
  let chunksRead = 0;
  const makeStream = (n, size) => new ReadableStream({
    pull(ctl) { if (chunksRead >= n) ctl.close(); else { chunksRead++; ctl.enqueue(new Uint8Array(size)); } },
  }, { highWaterMark: 0 });
  await assert.rejects(
    fetchPastedImage("https://app.example.org/big.png", {
      origin: "https://app.example.org", maxBytes: 100,
      fetchImpl: async () => new Response(makeStream(10, 40), { status: 200, headers: { "content-type": "image/png" } }),
    }),
    (err) => err.status === 413,
  );
  assert.equal(chunksRead, 3);

  chunksRead = 0;
  await assert.rejects(
    fetchPastedImage("https://cdn.example.org/err.png", {
      fetchImpl: async () => new Response(makeStream(20, 2048), { status: 502, headers: { "content-type": "application/json" } }),
    }),
    (err) => err.status === 502 && err.message === "HTTP 502",
  );
  assert.equal(chunksRead, 3);

  // Non-OK JSON detail propagates status and message; hung fetch times out.
  await assert.rejects(
    fetchPastedImage("https://cdn.example.org/fail.png", {
      fetchImpl: async () => new Response(JSON.stringify({ detail: "not public" }), {
        status: 403, headers: { "content-type": "application/json" },
      }),
    }),
    (err) => err.status === 403 && err.message === "not public",
  );
  await assert.rejects(
    fetchPastedImage("https://cdn.example.org/slow.png", {
      timeout: 20,
      fetchImpl: (_url, { signal }) => new Promise((_res, rej) => {
        signal.addEventListener("abort", () => rej(new Error("aborted")), { once: true });
      }),
    }),
    /aborted/,
  );
});

test("inline image bytes stay in the page while the daemon parses around them", async () => {
  const big = `data:image/png;base64,${"A".repeat(6_000_000)}`;
  let posted;
  const parts = await parsePasteHtml(`<p>Hi</p><img alt="a" src="${big}"><img src=data:image/gif;base64,R0 alt=b>`, {
    fetchImpl: async (_url, init) => {
      posted = JSON.parse(init.body).html;
      const srcs = [...posted.matchAll(/src="?([^"\s>]+)/g)].map((m) => m[1]);
      return Response.json({ parts: [{ text: "Hi" }, ...srcs.map((src) => ({ src, alt: "" }))] });
    },
  });
  assert.ok(posted.length < 200 && posted.includes(" alt=b>"));
  assert.deepEqual(parts.map((part) => part.src), [undefined, big, "data:image/gif;base64,R0"]);
});

test("Send waits for loading images and refuses too many attachments", () => {
  assert.match(sendBlock({ sending: false, loading: true, empty: false }), /Loading pasted image/);
  assert.match(sendBlock({ sending: true, loading: true, empty: false }), /Still sending/);
  const over = tooManyFiles([{ file: {} }, { file: {} }, { file: {} }], 2);
  assert.match(over, /Too many attachments \(3; max 2\)\. Remove 1 to send\./);
  assert.equal(sendBlock({ sending: false, empty: false, tooMany: over }), over);
});

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("pasting text + images in Chromium decodes real images and survives sidebar-to-pane handoff", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open({ width: 1100, height: 750 }, "light", "#pane=%1");
    await page.waitForSelector("#reply");

    let releaseRemote;
    const remoteGate = new Promise((resolve) => { releaseRemote = resolve; });
    const fetchedUrls = [];
    await page.route("**/api/fetch-image", async (route) => {
      const { url } = route.request().postDataJSON();
      fetchedUrls.push(url);
      if (url.includes("weather.png") || url.includes("handoff.png")) {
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
          body: Buffer.from(TINY_GIF_B64, "base64"),
        });
      }
      return route.fulfill({
        status: 415,
        contentType: "application/json",
        body: JSON.stringify({ detail: "URL is not a raster image (text/html)" }),
      });
    });

    const dispatchPaste = (selector, payload) => page.evaluate(({ sel, html, plain }) => {
      const el = document.querySelector(sel);
      el.focus();
      const dt = new DataTransfer();
      if (html) dt.setData("text/html", html);
      if (plain) dt.setData("text/plain", plain);
      el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }));
    }, { sel: selector, ...payload });

    // 1. HTML with text + remote image + inline data: image + 1x1 data: tracker + SVG emoji + private image
    await dispatchPaste("#reply", {
      html: `<p>First paragraph about rain.</p>
             <p>Second paragraph with <strong>bold</strong> words.</p>
             <img src="https://cdn.example.org/weather.png#orig" alt="Rainfall chart" width="400" height="200">
             <img src="data:image/png;base64,${REAL_PNG_B64}" alt="Inline">
             <img src="data:image/gif;base64,${TINY_GIF_B64}" alt="tiny-data">
             <img src="https://cdn.example.org/open.png" width="1" height="1" alt="ignored">
             <img src="https://cdn.example.org/tracker.gif" alt="also ignored">
             <img src="https://private.example.org/secret.png" alt="Private caption">
             <p>Hot <img src="https://cdn.example.org/emoji.svg" alt="[sun]"> closing note.</p>`,
      plain: "fallback plain text",
    });

    await page.locator("#reply .attach-chip.loading", { hasText: "Loading image" }).first().waitFor();
    assert.match(await page.getAttribute("#send", "data-why"), /Loading pasted image/);
    assert.equal(await page.getAttribute("#send", "aria-disabled"), "true");

    releaseRemote();
    await page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
    await page.waitForSelector("#reply img.attach-chip");

    const state = await page.evaluate(async () => {
      const reply = document.getElementById("reply");
      for (const img of reply.querySelectorAll("img.attach-chip")) await img.decode();
      const ordered = [];
      for (const node of reply.childNodes) {
        if (node.nodeType === 3) {
          const t = node.nodeValue.replace(/\u200B/g, "");
          if (t) ordered.push({ text: t });
        } else if (node.matches?.("img.attach-chip")) {
          ordered.push({ img: node.alt, w: node.naturalWidth, h: node.naturalHeight });
        }
      }
      return {
        ordered,
        notice: document.getElementById("notice")?.textContent || "",
        sendDisabled: document.getElementById("send").getAttribute("aria-disabled"),
      };
    });
    assert.deepEqual(state.ordered, [
      { text: "First paragraph about rain.\n\nSecond paragraph with bold words.\n\n" },
      { img: "weather.png", w: 8, h: 8 },
      { img: "pasted.png", w: 8, h: 8 },
      { text: "Private caption" },
      { text: "\n\nHot [sun] closing note." },
    ]);
    assert.match(state.notice, /Could not load 1 pasted image/);
    assert.equal(state.sendDisabled, "false");
    assert.ok(!fetchedUrls.some((u) => u.includes("open.png") || u.includes("emoji.svg")));

    // 2. Open a pane from sidebar Reply while an image is loading (tests renderList handoff).
    const replyBtn = page.locator(".sb-card .sb-replies button", { hasText: "Reply" }).first();
    await replyBtn.waitFor({ state: "visible" });
    let releaseHandoff;
    const handoffGate = new Promise((resolve) => { releaseHandoff = resolve; });
    await page.unroute("**/api/fetch-image");
    await page.route("**/api/fetch-image", async (route) => {
      await handoffGate;
      return route.fulfill({
        status: 200,
        contentType: "image/png",
        headers: { "x-image-width": "8", "x-image-height": "8" },
        body: REAL_PNG_BYTES,
      });
    });
    await replyBtn.click();
    await page.waitForSelector("#side-reply");
    await dispatchPaste("#side-reply", {
      html: '<p>From sidebar</p><img src="https://cdn.example.org/handoff.png">',
    });
    await page.locator("#side-reply .attach-chip.loading", { hasText: "Loading image" }).first().waitFor();
    await page.locator(".sb-card:has(#side-reply) > a").click();
    await page.locator("#reply .attach-chip.loading", { hasText: "Loading image" }).first().waitFor();
    releaseHandoff();
    await page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
    await page.waitForSelector("#reply img.attach-chip");
    const handed = await page.evaluate(() => ({
      text: document.getElementById("reply").innerText.replace(/\u200B/g, ""),
      chips: [...document.querySelectorAll("#reply img.attach-chip")].map((i) => i.alt),
    }));
    assert.match(handed.text, /From sidebar/);
    assert.deepEqual(handed.chips, ["handoff.png"]);

    // 3. Trackers found out only once loaded give their slots to later images, up to the limit
    // of 16 files (one is already attached).
    await page.unroute("**/api/fetch-image");
    await page.route("**/api/fetch-image", (route) => {
      const tiny = route.request().postDataJSON().url.includes("tracker");
      return route.fulfill({
        status: 200, contentType: "image/png", body: REAL_PNG_BYTES,
        headers: { "x-image-width": tiny ? "1" : "8", "x-image-height": tiny ? "1" : "8" },
      });
    });
    const imgs = (name, n) => Array.from({ length: n }, (_, i) => `<img src="https://cdn.example.org/${name}${i}.png">`).join("");
    const chips = () => page.locator("#reply img.attach-chip").evaluateAll((all) => all.map((i) => i.alt));
    const settled = () => page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
    await dispatchPaste("#reply", { html: `${imgs("tracker", 20)}${imgs("chart", 17)}` });
    await settled();
    assert.deepEqual(await chips(), [...Array.from({ length: 15 }, (_, i) => `chart${i}.png`), "handoff.png"]);
    assert.match(await page.textContent("#notice"), /At most 16 files/);

    // 4. A paste the server could not parse keeps its plain text and says so.
    await page.route("**/api/parse-paste", (route) => route.fulfill({ status: 503, contentType: "application/json", body: "{}" }));
    await dispatchPaste("#reply", { html: `<p>Kept</p>${imgs("lost", 1)}`, plain: "Kept words" });
    await settled();
    assert.match(await page.textContent("#reply"), /Kept words/);
    assert.match(await page.textContent("#notice"), /Some of that paste could not be read/);

    // 5. At the limit, files whose text is only in HTML replace a selection of every chip,
    // the text ahead of them.
    await page.unroute("**/api/parse-paste");
    await page.evaluate((b64) => {
      const reply = document.getElementById("reply"), dt = new DataTransfer();
      reply.focus();
      getSelection().selectAllChildren(reply);
      dt.items.add(new File([Uint8Array.from(atob(b64), (c) => c.charCodeAt(0))], "shot.png", { type: "image/png" }));
      dt.setData("text/html", '<p>Figure 2</p><img src="cid:shot">');
      reply.dispatchEvent(new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }));
    }, REAL_PNG_B64);
    await settled();
    assert.equal(await page.evaluate(() => document.getElementById("reply").innerText.replace(/\u200B/g, "").trim()), "Figure 2");
    assert.deepEqual(await chips(), ["shot.png"]);
  } finally { await api.close(); }
});
