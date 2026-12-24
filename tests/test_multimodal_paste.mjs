// Multimodal copy-paste into the composer: HTML extraction, data/remote/same-origin fetching,
// ordered segments, tracker skipping, draft transfer/restore, and browser end-to-end tests.
import assert from "node:assert/strict";
import { test } from "node:test";
import { decodeDataImage, extractHtmlParts, fetchPastedImage, sendBlock } from "../web/m/composer.js";

// Valid 1x1 GIF (spacer/tracker) and Pillow-verified 8x8 PNG invented for tests.
const ONE_PX_GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
const REAL_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGPUqDjBgA0wYRUdtBIAHOcBeDC+JtEAAAAASUVORK5CYII=";
const REAL_PNG_DATA = `data:image/png;base64,${REAL_PNG_B64}`;
const REAL_PNG_BYTES = Buffer.from(REAL_PNG_B64, "base64");

test("extractHtmlParts preserves text/image order, decodes entities, and skips trackers/hidden/SVG", () => {
  const html = `
    <!--StartFragment-->
    <style>.hidden { color: red; }</style>
    <p>First &amp; foremost: <strong>rain</strong> &mdash; 10&deg;C.</p>
    <div style="display:none"><img src="https://cdn.example.org/hidden.png"><p>secret</p></div>
    <table><tr><td>
      <p>Chart below:</p>
      <a href="https://example.org"><img src="https://cdn.example.org/rain.png" alt="Rain chart" width="400"></a>
      <img src="https://cdn.example.org/open.gif" width="1" height="1" alt="tracker">
      <img src="https://cdn.example.org/spacer.gif" style="height: 1px !important">
      <img src="data:image/svg+xml,<svg/>" alt="*">
    </td></tr></table>
    <p>Look at <img src="${REAL_PNG_DATA}" alt="dot"> inline &amp; after.</p>
    <!--EndFragment-->
  `;
  const parts = extractHtmlParts(html, { origin: "http://127.0.0.1:18030" });
  assert.deepEqual(parts, [
    { text: "First & foremost: rain \u2014 10\u00B0C.\n\nChart below:\n\n" },
    { src: "https://cdn.example.org/rain.png", alt: "Rain chart" },
    { text: " *\n\nLook at " },
    { src: REAL_PNG_DATA, alt: "dot" },
    { text: " inline & after." },
  ]);

  // Plain HTML without usable raster images returns null so text/plain stays verbatim.
  assert.equal(extractHtmlParts("<p>Just <b>text</b></p>"), null);
  assert.equal(extractHtmlParts('<p>Text<img src="https://t.example.org/p.gif" width="1" height="1"></p>'), null);
});

test("decodeDataImage decodes base64 and non-UTF-8 percent-encoded raster bytes, skips 1x1, rejects SVG", () => {
  const real = decodeDataImage(REAL_PNG_DATA);
  assert.ok(real?.file);
  assert.equal(real.file.type, "image/png");
  assert.equal(real.file.size, REAL_PNG_BYTES.length);

  // Percent-encoded binary PNG (contains 0x89, 0xFF, etc. — invalid UTF-8!).
  const pct = [...REAL_PNG_BYTES].map((b) => `%${b.toString(16).padStart(2, "0")}`).join("");
  const binary = decodeDataImage(`data:image/png,${pct}`);
  assert.ok(binary?.file);
  assert.equal(binary.file.size, REAL_PNG_BYTES.length);

  assert.deepEqual(decodeDataImage(ONE_PX_GIF), { skip: true });
  assert.equal(decodeDataImage("data:image/svg+xml,<svg/>"), null);
  assert.equal(decodeDataImage("data:image/png;base64,!!!not-base64!!!"), null);
});

test("fetchPastedImage routes remote vs same-origin, enforces streaming byte cap, and times out", async () => {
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

  // Oversized same-origin stream stops reading as soon as cumulative bytes cross maxBytes.
  let chunksRead = 0;
  const stream = new ReadableStream({
    pull(controller) {
      if (chunksRead >= 10) return controller.close();
      chunksRead++;
      controller.enqueue(new Uint8Array(40));
    },
  });
  await assert.rejects(
    fetchPastedImage("http://127.0.0.1:18030/scratch/demo/huge.png", {
      origin: "http://127.0.0.1:18030",
      maxBytes: 100,
      fetchImpl: async () => ({
        ok: true, status: 200, headers: new Headers({ "content-type": "image/png" }), body: stream,
      }),
    }),
    (err) => err.status === 413,
  );
  assert.ok(chunksRead <= 4);

  // Deadline aborts hung same-origin requests.
  await assert.rejects(
    fetchPastedImage("http://127.0.0.1:18030/scratch/demo/slow.png", {
      origin: "http://127.0.0.1:18030",
      timeout: 30,
      fetchImpl: (_url, { signal }) => new Promise((_res, rej) => {
        signal.addEventListener("abort", () => rej(new Error("aborted")));
      }),
    }),
  );
});

test("sendBlock waits while a pasted image is still loading", () => {
  assert.match(sendBlock({ sending: false, loading: true, empty: false }), /Loading pasted image/);
  assert.match(sendBlock({ sending: true, loading: true, empty: false }), /Still sending/);
});

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("pasting text + images into the composer preserves exact order, decodes real images, and survives cancel/transfer", { skip: !demo && "no Playwright" }, async () => {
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
      if (url.includes("weather.png") || url.includes("chart")) {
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

    await page.waitForSelector("#reply .attach-chip.loading");
    assert.match(await page.getAttribute("#send", "data-why"), /Loading pasted image/);
    assert.equal(await page.getAttribute("#send", "aria-disabled"), "true");

    releaseRemote();
    await page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
    await page.waitForSelector("#reply img.attach-chip");

    // Verify exact ordered segments AND real browser image decode (naturalWidth/Height == 8).
    const state = await page.evaluate(async () => {
      const reply = document.getElementById("reply");
      const img = reply.querySelector("img.attach-chip");
      await img.decode();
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
      { text: "Private caption" },
      { text: "\n\nClosing note." },
    ]);
    assert.match(state.notice, /Could not load 1 pasted image/);
    assert.equal(state.sendDisabled, "false");
    assert.ok(!fetchedUrls.some((u) => u.includes("open.png")));

    // 2. Files + disagreeing HTML (1 real clipboard file + 2 HTML imgs): keeps local file + text, no fetch!
    const beforeCount = fetchedUrls.length;
    await page.evaluate(() => { document.getElementById("reply").replaceChildren(); document.getElementById("reply").dispatchEvent(new Event("input")); });
    await dispatchPaste({
      html: '<p>Caption</p><img src="https://private.example.org/a.png"><img src="https://private.example.org/b.png">',
      plain: "Caption",
      fileBytes: [...REAL_PNG_BYTES],
      fileName: "local.png",
      fileType: "image/png",
    });
    await page.waitForSelector("#reply img.attach-chip");
    const kept = await page.evaluate(() => ({
      text: document.getElementById("reply").innerText.replace(/\u200B/g, ""),
      chips: [...document.querySelectorAll("#reply img.attach-chip")].map((i) => i.alt),
    }));
    assert.equal(kept.text, "Caption");
    assert.deepEqual(kept.chips, ["local.png"]);
    assert.equal(fetchedUrls.length, beforeCount);

    // 3. Inline data:image/png + text: attaches synchronously, no /api/fetch-image call!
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

    // 4. Composer.append() transfers in-flight loading chips to the destination composer, and
    //    Composer.prepend() restores failed segments without dropping in-flight loading chips.
    const transferred = await page.evaluate(async (pngBytes) => {
      const { Composer } = await import("/m/composer.js");
      let finish;
      const fetcher = () => new Promise((resolve) => {
        finish = () => resolve({ file: new File([new Uint8Array(pngBytes)], "moved.png", { type: "image/png" }) });
      });
      const side = new Composer(() => {}, () => {}, { id: "t-side", fetchImage: fetcher });
      const main = new Composer(() => {}, () => {}, { id: "t-main", fetchImage: fetcher });
      side.paste({ getData: (t) => (t === "text/html" ? '<p>Side</p><img src="https://cdn.example.org/moved.png">' : ""), files: [] });
      main.append(side);
      const loadingAfterMove = main.loading && !side.loading;
      main.prepend([{ text: "Earlier failed send" }]);
      const loadingAfterPrepend = main.loading;
      finish();
      await new Promise((r) => setTimeout(r, 20));
      return {
        loadingAfterMove,
        loadingAfterPrepend,
        doneLoading: !main.loading,
        segments: main.segments().map((s) => (s.file ? { file: s.file.name } : { text: s.text })),
      };
    }, [...REAL_PNG_BYTES]);
    assert.equal(transferred.loadingAfterMove, true);
    assert.equal(transferred.loadingAfterPrepend, true);
    assert.equal(transferred.doneLoading, true);
    assert.deepEqual(transferred.segments, [
      { text: "Earlier failed send\nSide\n\n" },
      { file: "moved.png" },
    ]);

    // 5. Skipped trackers do not crowd out real images under `max` (e.g. Live Chat max=4).
    const chatLimit = await page.evaluate(async (pngBytes) => {
      const { Composer } = await import("/m/composer.js");
      const errors = [];
      const fetcher = async (src) => (src.includes("tracker")
        ? { skip: true }
        : { file: new File([new Uint8Array(pngBytes)], `${src.split("/").pop()}`, { type: "image/png" }) });
      const c = new Composer(() => {}, (m) => errors.push(m), { id: "t-chat", max: 2, images: true, fetchImage: fetcher });
      c.paste({
        getData: (t) => (t === "text/html"
          ? '<img src="https://cdn.example.org/tracker.gif"><img src="https://cdn.example.org/a.png"><img src="https://cdn.example.org/b.png"><img src="https://cdn.example.org/c.png">'
          : ""),
        files: [],
      });
      await new Promise((r) => setTimeout(r, 30));
      return {
        files: c.segments().filter((s) => s.file).map((s) => s.file.name),
        errors,
      };
    }, [...REAL_PNG_BYTES]);
    assert.deepEqual(chatLimit.files, ["a.png", "b.png"]);
    assert.equal(chatLimit.errors.length, 1);
    assert.match(chatLimit.errors[0], /At most 2 images/);

    // 6. Clicking a loading chip cancels its fetch and unblocks Send.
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
