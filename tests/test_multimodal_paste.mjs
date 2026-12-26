// Multimodal copy-paste into the composer: HTML extraction, entity decoding, data/remote/same-origin
// fetching, actual Composer ordered output in pure Node CI, and Playwright browser end-to-end tests.
import assert from "node:assert/strict";
import { test } from "node:test";
import { Composer, decodeDataImage, extractHtmlParts, fetchPastedImage, sendBlock, tooManyFiles } from "../web/m/composer.js";

// Valid 1x1 GIF/JPEG/WebP (spacers/trackers) and Pillow-verified 8x8 PNG invented for tests.
const ONE_PX_GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
const ONE_PX_JPEG = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD5/ooooA//2Q==";
const ONE_PX_WEBP = "data:image/webp;base64,UklGRiQAAABXRUJQVlA4IBgAAAAwAQCdASoBAAEAAUAmJaQAA3AA/v02aAA=";
const ONE_PX_WEBP_BYTES = Buffer.from("UklGRiQAAABXRUJQVlA4IBgAAAAwAQCdASoBAAEAAUAmJaQAA3AA/v02aAA=", "base64");
const REAL_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFElEQVR4nGPUqDjBgA0wYRUdtBIAHOcBeDC+JtEAAAAASUVORK5CYII=";
const REAL_PNG_DATA = `data:image/png;base64,${REAL_PNG_B64}`;
const REAL_PNG_BYTES = Buffer.from(REAL_PNG_B64, "base64");

// Minimal DOM shim so the real Composer class runs in pure Node CI (without Playwright).
function withDom(fn) {
  const prev = { document: globalThis.document, window: globalThis.window, Node: globalThis.Node, URL: globalThis.URL };
  class FakeNode {
    constructor(type, name, value = "") {
      this.nodeType = type; this.nodeName = name; this.nodeValue = value;
      this.parentNode = null; this.childNodes = []; this.dataset = {}; this.attrs = {};
    }
    get isConnected() { return !!this.parentNode || this.nodeName === "DIV"; }
    get firstChild() { return this.childNodes[0] ?? null; }
    get nextSibling() { const a = this.parentNode?.childNodes; return a ? a[a.indexOf(this) + 1] ?? null : null; }
    get previousSibling() { const a = this.parentNode?.childNodes; return a ? a[a.indexOf(this) - 1] ?? null : null; }
    get nextElementSibling() { let n = this.nextSibling; while (n && n.nodeType !== 1) n = n.nextSibling; return n; }
    contains(n) { for (let p = n; p; p = p.parentNode) if (p === this) return true; return false; }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    addEventListener() {}
    focus() {}
    deleteData(at, count) { this.nodeValue = this.nodeValue.slice(0, at) + this.nodeValue.slice(at + count); }
    remove() {
      if (!this.parentNode) return;
      const a = this.parentNode.childNodes, i = a.indexOf(this);
      if (i >= 0) a.splice(i, 1);
      this.parentNode = null;
    }
    _attach(nodes, index) {
      const flat = nodes.flatMap((n) => (n?.nodeType === 11 ? [...n.childNodes] : n ? [n] : []));
      for (const n of flat) n.remove();
      for (const n of flat) n.parentNode = this;
      this.childNodes.splice(index, 0, ...flat);
    }
    append(...nodes) { this._attach(nodes, this.childNodes.length); }
    prepend(...nodes) { this._attach(nodes, 0); }
    replaceChildren(...nodes) { for (const c of [...this.childNodes]) c.remove(); this.append(...nodes); }
    after(...nodes) { if (this.parentNode) this.parentNode._attach(nodes, this.parentNode.childNodes.indexOf(this) + 1); }
    before(...nodes) { if (this.parentNode) this.parentNode._attach(nodes, this.parentNode.childNodes.indexOf(this)); }
    replaceWith(...nodes) {
      if (!this.parentNode) return;
      const p = this.parentNode, i = p.childNodes.indexOf(this);
      this.remove(); p._attach(nodes, i);
    }
  }
  class FakeRange {
    constructor() { this.startContainer = null; this.startOffset = 0; this.endContainer = null; this.endOffset = 0; }
    get collapsed() { return this.startContainer === this.endContainer && this.startOffset === this.endOffset; }
    selectNodeContents(node) { this.startContainer = this.endContainer = node; this.startOffset = 0; this.endOffset = node.childNodes.length; }
    collapse(toStart) { if (toStart) { this.endContainer = this.startContainer; this.endOffset = this.startOffset; } else { this.startContainer = this.endContainer; this.startOffset = this.endOffset; } }
    cloneRange() { return Object.assign(new FakeRange(), this); }
    cloneContents() {
      const clone = (k) => {
        const copy = new FakeNode(k.nodeType, k.nodeName, k.nodeValue);
        if (k.className) copy.className = k.className;
        for (const c of k.childNodes) copy.append(clone(c));
        return copy;
      };
      const frag = new FakeNode(11, "#document-fragment");
      if (!this.collapsed && this.startContainer === this.endContainer) {
        for (const k of this.startContainer.childNodes.slice(this.startOffset, this.endOffset)) frag.append(clone(k));
      }
      return frag;
    }
    setStart(node, offset) { this.startContainer = node; this.startOffset = offset; }
    setStartAfter(node) { this.startContainer = node.parentNode; this.startOffset = node.parentNode.childNodes.indexOf(node) + 1; }
    intersectsNode(node) {
      if (this.collapsed || node.parentNode !== this.startContainer) return false;
      const idx = this.startContainer.childNodes.indexOf(node);
      return idx >= this.startOffset && idx < this.endOffset;
    }
    deleteContents() {
      if (this.collapsed || this.startContainer !== this.endContainer) return;
      const kids = this.startContainer.childNodes.slice(this.startOffset, this.endOffset);
      for (const k of kids) k.remove();
      this.endOffset = this.startOffset;
    }
    insertNode(node) {
      if (this.startContainer.nodeType === 3) {
        const text = this.startContainer, p = text.parentNode, i = p.childNodes.indexOf(text);
        const tail = text.nodeValue.slice(this.startOffset);
        text.nodeValue = text.nodeValue.slice(0, this.startOffset);
        p._attach(tail ? [node, new FakeNode(3, "#text", tail)] : [node], i + 1);
      } else {
        this.startContainer._attach([node], this.startOffset);
      }
    }
  }
  const selection = {
    ranges: [],
    get rangeCount() { return this.ranges.length; },
    get anchorNode() { return this.ranges[0]?.startContainer ?? null; },
    get anchorOffset() { return this.ranges[0]?.startOffset ?? 0; },
    get isCollapsed() { return this.ranges[0]?.collapsed ?? true; },
    getRangeAt(i) { return this.ranges[i]; },
    removeAllRanges() { this.ranges = []; },
    addRange(r) { this.ranges = [r]; },
  };
  let nextBlob = 0;
  const origUrl = prev.URL;
  const PatchedUrl = class extends origUrl {};
  PatchedUrl.createObjectURL = () => `blob:test/${++nextBlob}`;
  PatchedUrl.revokeObjectURL = () => {};
  globalThis.Node = { TEXT_NODE: 3 };
  globalThis.URL = PatchedUrl;
  globalThis.window = { getSelection: () => selection };
  globalThis.document = {
    createElement: (tag) => new FakeNode(1, tag.toUpperCase()),
    createTextNode: (text) => new FakeNode(3, "#text", String(text)),
    createRange: () => new FakeRange(),
  };
  return Promise.resolve().then(() => fn({ selection })).finally(() => { Object.assign(globalThis, prev); });
}

test("extractHtmlParts preserves text/image order, decodes full HTML5 entities, and skips trackers/hidden/SVG", () => {
  const html = `
    <!--StartFragment-->
    <head/><body>
    <style>.hidden { color: red; }</style>
    <svg hidden/>
    <svg><foreignObject><div hidden/><img src="https://cdn.example.org/hidden-fo.png"></div></foreignObject></svg>
    <div hidden/><img src="https://cdn.example.org/hidden-slash.png"></div>
    <p>Ji&rcaron;&iacute; at Caf&eacute &amp; &Eacute;clair: <strong>pi&ntilde;ata</strong> &#128;5 (&#x80;5) Copyright &copy2026; &mdash; 10&deg;C (&uuml;ber).</p>
    <div style="display:none"><img src="https://cdn.example.org/hidden.png"><p>secret</p></div>
    <table><tr><td>
      <p>Chart below:</p>
      <a href="https://example.org"><img src=https://cdn.example.org/rain.png?size=large&v=2/></a>
      <img src="https://cdn.example.org/open.gif" width="1" height="1" alt="tracker">
      <img src="https://cdn.example.org/spacer.gif" style="height: 1px !important">
      <img src="data:image/svg+xml,<svg/>" alt="*">
    </td></tr></table>
    <p>Look at <img src="${REAL_PNG_DATA}" alt="dot"> inline &amp; after.</p>
    <!--EndFragment-->
  `;
  const parts = extractHtmlParts(html, { origin: "http://127.0.0.1:18030" });
  assert.deepEqual(parts, [
    { text: "Ji\u0159\u00ED at Caf\u00E9 & \u00C9clair: pi\u00F1ata \u20AC5 (\u20AC5) Copyright \u00A92026; \u2014 10\u00B0C (\u00FCber).\n\nChart below:\n\n" },
    { src: "https://cdn.example.org/rain.png?size=large&v=2/", alt: "" },
    { text: " *\n\nLook at " },
    { src: REAL_PNG_DATA, alt: "dot" },
    { text: " inline & after." },
  ]);

  assert.equal(extractHtmlParts("<p>Just <b>text</b></p>"), null);
  assert.equal(extractHtmlParts('<p>Text<img src="https://t.example.org/p.gif" width="1" height="1"></p>'), null);
});

test("decodeDataImage decodes base64 and non-UTF-8 percent-encoded bytes and rejects oversize before allocation", () => {
  const real = decodeDataImage(REAL_PNG_DATA);
  assert.ok(real?.file);
  assert.equal(real.file.type, "image/png");
  assert.equal(real.file.size, REAL_PNG_BYTES.length);

  // Percent-encoded binary PNG (contains non-UTF-8 bytes like 0x89).
  const pct = [...REAL_PNG_BYTES].map((b) => `%${b.toString(16).padStart(2, "0")}`).join("");
  const binary = decodeDataImage(`data:image/png,${pct}`);
  assert.ok(binary?.file);
  assert.equal(binary.file.size, REAL_PNG_BYTES.length);

  // Base64 may itself be percent-escaped (+, / and =).
  const escaped = decodeDataImage(`data:image/png;base64,${encodeURIComponent(REAL_PNG_B64)}`);
  assert.equal(escaped?.file?.size, REAL_PNG_BYTES.length);

  // Oversize preflight rejects base64 BEFORE calling atob() and percent-encoded before allocating.
  const origAtob = globalThis.atob;
  let atobCalls = 0;
  globalThis.atob = (...args) => { atobCalls++; return origAtob(...args); };
  try {
    assert.deepEqual(decodeDataImage(REAL_PNG_DATA, 10), { tooLarge: true });
    assert.equal(atobCalls, 0);
  } finally { globalThis.atob = origAtob; }
  assert.deepEqual(decodeDataImage(`data:image/png,${pct}`, 10), { tooLarge: true });

  assert.deepEqual(decodeDataImage(ONE_PX_GIF), { skip: true });
  assert.deepEqual(decodeDataImage(ONE_PX_JPEG), { skip: true });
  assert.deepEqual(decodeDataImage(ONE_PX_WEBP), { skip: true });
  assert.equal(decodeDataImage("data:image/jpeg;base64,bm90IGFuIGltYWdl"), null); // valid base64, invalid JPEG bytes
  assert.equal(decodeDataImage("data:image/svg+xml,<svg/>"), null);
  assert.equal(decodeDataImage("data:image/png;base64,!!!not-base64!!!"), null);
});

test("fetchPastedImage bounds success and error streams and times out hung fetches", async () => {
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

  // A missing or generic type is inferred from the bytes; bytes that are no image still fail.
  const untyped = (type, bytes) => fetchPastedImage("blob:http://127.0.0.1:18030/some-id", {
    origin: "http://127.0.0.1:18030",
    fetchImpl: async () => new Response(new Blob([bytes]), { headers: type ? { "content-type": type } : {} }),
  });
  for (const type of ["", "application/octet-stream"]) {
    const { file } = await untyped(type, REAL_PNG_BYTES);
    assert.deepEqual([file.name, file.type, file.size], ["pasted.png", "image/png", REAL_PNG_BYTES.length]);
    await assert.rejects(untyped(type, "not an image"), /unsupported image type/);
  }
  await assert.rejects(untyped("text/html", REAL_PNG_BYTES), /unsupported image type/);

  // 1x1 same-origin image with NO dimension headers is still skipped via byte inspection.
  const localTracker = await fetchPastedImage("http://127.0.0.1:18030/scratch/demo/pixel.webp", {
    origin: "http://127.0.0.1:18030",
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "image/webp" }),
      blob: async () => new Blob([ONE_PX_WEBP_BYTES], { type: "image/webp" }),
    }),
  });
  assert.deepEqual(localTracker, { skip: true });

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

  // Oversized 404 HTML error page is cancelled without consuming the body.
  let errorPulled = 0, errorCancelled = false;
  const errStream = new ReadableStream({
    pull(controller) { errorPulled++; controller.enqueue(new Uint8Array(10000)); },
    cancel() { errorCancelled = true; },
  });
  await assert.rejects(
    fetchPastedImage("http://127.0.0.1:18030/scratch/demo/missing.png", {
      origin: "http://127.0.0.1:18030",
      fetchImpl: async () => ({
        ok: false, status: 404, headers: new Headers({ "content-type": "text/html" }), body: errStream,
      }),
    }),
    (err) => err.status === 404,
  );
  assert.equal(errorCancelled, true);
  assert.ok(errorPulled <= 1);

  // Oversized streamed JSON error without Content-Length stops at the 4 KB cap and preserves HTTP status.
  let jsonChunks = 0, jsonCancelled = false;
  const bigJsonStream = new ReadableStream({
    pull(controller) {
      if (jsonChunks >= 20) return controller.close();
      jsonChunks++;
      controller.enqueue(new TextEncoder().encode("x".repeat(1500)));
    },
    cancel() { jsonCancelled = true; },
  });
  await assert.rejects(
    fetchPastedImage("http://127.0.0.1:18030/scratch/demo/err.png", {
      origin: "http://127.0.0.1:18030",
      fetchImpl: async () => ({
        ok: false, status: 500, headers: new Headers({ "content-type": "application/json" }), body: bigJsonStream,
      }),
    }),
    (err) => err.status === 500,
  );
  assert.equal(jsonCancelled, true);
  assert.ok(jsonChunks <= 4);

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

test("images the browser cannot decode fall back to alt text, except those the server decoded", async () => {
  const CUT_JPEG = "data:image/jpeg;base64,/9j/4A=="; // a valid signature and nothing after it
  const prev = globalThis.createImageBitmap;
  const checked = [];
  globalThis.createImageBitmap = async (file) => {
    checked.push(file.type);
    if (file.size < REAL_PNG_BYTES.length) throw new Error("cannot decode");
    return { close() {} };
  };
  try {
    await assert.rejects(fetchPastedImage(CUT_JPEG), /cannot decode/);
    assert.ok((await fetchPastedImage(REAL_PNG_DATA)).file);
    const origin = "http://127.0.0.1:18030";
    const fetchImpl = async () => new Response(REAL_PNG_BYTES.subarray(0, 40), {
      headers: { "content-type": "image/png", "x-image-width": "8", "x-image-height": "8" },
    });
    await assert.rejects(fetchPastedImage(`${origin}/scratch/demo/cut.png`, { origin, fetchImpl }), /cannot decode/);
    await assert.rejects(fetchPastedImage(`blob:${origin}/some-id`, { origin, fetchImpl }), /cannot decode/);
    // A few bytes can declare more pixels than a phone tab can hold: refused before decoding.
    checked.length = 0;
    const huge = Buffer.from(REAL_PNG_BYTES);
    huge.writeUInt32BE(10000, 16); huge.writeUInt32BE(10000, 20);
    const hugeImpl = async () => new Response(huge, { headers: { "content-type": "image/png" } });
    await assert.rejects(fetchPastedImage(`data:image/png;base64,${huge.toString("base64")}`), { status: 413 });
    await assert.rejects(fetchPastedImage(`${origin}/scratch/demo/huge.png`, { origin, fetchImpl: hugeImpl }), { status: 413 });
    assert.deepEqual(checked, []);
    assert.ok((await fetchPastedImage("https://cdn.example.org/pic.png", { origin, fetchImpl })).file);
    assert.deepEqual(checked, []);

    await withDom(async () => {
      const errors = [];
      const c = new Composer(() => {}, (m) => errors.push(m));
      c.paste({
        getData: (t) => (t === "text/html" ? `<p>Before</p><img src="${CUT_JPEG}" alt="Tide chart"><img src="${REAL_PNG_DATA}">` : ""),
        files: [],
      });
      await new Promise((resolve) => setTimeout(resolve, 15));
      assert.equal(c.loading, false);
      assert.deepEqual(
        c.segments().map((s) => (s.file ? { file: s.file.name } : { text: s.text })),
        [{ text: "Before\n\nTide chart" }, { file: "pasted.png" }],
      );
      assert.match(errors.join(), /Could not load 1 pasted image/);
    });
  } finally { globalThis.createImageBitmap = prev; }
});

test("embedded and same-origin images share one decode limit, held until each decode ends", async () => {
  const prev = globalThis.createImageBitmap, decodes = [];
  globalThis.createImageBitmap = () => new Promise((resolve) => decodes.push(() => resolve({ close() {} })));
  const settle = () => new Promise((resolve) => setTimeout(resolve, 20));
  const origin = "http://127.0.0.1:18030", ctl = new AbortController(), queued = new AbortController();
  const fetchImpl = async () => new Response(REAL_PNG_BYTES, { headers: { "content-type": "image/png" } });
  try {
    const first = fetchPastedImage(REAL_PNG_DATA, { signal: ctl.signal });
    const second = fetchPastedImage(REAL_PNG_DATA);
    const dropped = fetchPastedImage(REAL_PNG_DATA, { signal: queued.signal });
    const local = fetchPastedImage(`${origin}/scratch/demo/chart.png`, { origin, fetchImpl, timeout: 10 });
    await settle();
    assert.equal(decodes.length, 2);
    ctl.abort(new Error("removed")); // a running decode cannot stop, so its slot stays taken
    queued.abort(new Error("removed"));
    await assert.rejects(dropped, /removed/);
    await settle();
    assert.equal(decodes.length, 2);
    decodes[0]();
    await settle();
    assert.equal(decodes.length, 3);
    decodes[1](); decodes[2]();
    assert.ok((await local).file);
    await Promise.all([first, second]);
    assert.equal(decodes.length, 3);
  } finally { globalThis.createImageBitmap = prev; }
});

test("Composer in pure Node CI preserves paste order, paste-order slots, selection replace, append transfer, and tooManyFiles", async () => {
  await withDom(async ({ selection }) => {
    const mkFile = (name) => new File([REAL_PNG_BYTES], name, { type: "image/png" });
    const waitTick = () => new Promise((r) => setTimeout(r, 15));

    // 1. Ordered remote paste: [text1, img, text2] stays strictly in order.
    const errors = [];
    const c = new Composer(() => {}, (m) => errors.push(m), {
      fetchImage: async () => ({ file: mkFile("chart.png") }),
    });
    c.paste({
      getData: (t) => (t === "text/html" ? '<p>Caf&eacute; intro</p><img src="https://cdn.example.org/chart.png"><p>After note</p>' : ""),
      files: [],
    });
    assert.equal(c.loading, true);
    await waitTick();
    assert.equal(c.loading, false);
    assert.deepEqual(
      c.segments().map((s) => (s.file ? { file: s.file.name } : { text: s.text })),
      [{ text: "Caf\u00E9 intro\n\n" }, { file: "chart.png" }, { text: "\n\nAfter note" }],
    );

    // 2. Bounded download window & paste-order slot reservation: with 1 slot left and 4 images,
    //    only candidate #0 starts downloading while in flight (candidates 1..3 wait, never run ahead).
    let finishFirst;
    const started = [], orderErrors = [];
    const ordered = new Composer(() => {}, (m) => orderErrors.push(m), {
      max: 1,
      images: true,
      fetchImage: (src) => {
        started.push(src);
        return src.includes("first")
          ? new Promise((r) => { finishFirst = () => r({ file: mkFile("first.png") }); })
          : Promise.resolve({ file: mkFile("later.png") });
      },
    });
    ordered.paste({
      getData: (t) => (t === "text/html"
        ? '<img src="https://cdn.example.org/first.png"><img src="https://cdn.example.org/second.png"><img src="https://cdn.example.org/third.png"><img src="https://cdn.example.org/fourth.png">'
        : ""),
      files: [],
    });
    await waitTick();
    assert.deepEqual(started, ["https://cdn.example.org/first.png"]); // bounded to 1 remaining slot!
    finishFirst();
    await waitTick();
    assert.deepEqual(ordered.segments().filter((s) => s.file).map((s) => s.file.name), ["first.png"]);
    assert.deepEqual(started, ["https://cdn.example.org/first.png"]); // later candidates never fetched!
    assert.equal(orderErrors.length, 1);

    // 2b. Mixed paste [remote, data:, data:] with 1 slot left keeps earlier remote image AND
    //     never decodes queued embedded data: images while remote is pending or after it wins.
    let finishRemote;
    const origAtob2 = globalThis.atob;
    let deferredAtobCalls = 0;
    globalThis.atob = (...args) => { deferredAtobCalls++; return origAtob2(...args); };
    try {
      const mixed = new Composer(() => {}, () => {}, {
        max: 1,
        images: true,
        fetchImage: () => new Promise((r) => { finishRemote = () => r({ file: mkFile("remote.png") }); }),
      });
      mixed.paste({
        getData: (t) => (t === "text/html"
          ? `<img src="https://cdn.example.org/remote.png"><img src="${REAL_PNG_DATA}"><img src="${REAL_PNG_DATA}">`
          : ""),
        files: [],
      });
      assert.equal(mixed.files.size, 0);
      assert.equal(deferredAtobCalls, 0); // not decoded while remote is pending
      finishRemote();
      await waitTick();
      assert.deepEqual(mixed.segments().filter((s) => s.file).map((s) => s.file.name), ["remote.png"]);
      assert.equal(deferredAtobCalls, 0); // never decoded after remote took the only slot
    } finally { globalThis.atob = origAtob2; }

    // 2c. Zero-slot unblock: paste 2 remote images with 1 slot left, fill the slot manually,
    //     let image #1 fail -> image #2 is dropped cleanly and loading becomes false.
    let failFirst;
    const unblockErrors = [];
    const unblock = new Composer(() => {}, (m) => unblockErrors.push(m), {
      max: 1,
      images: true,
      fetchImage: (src) => (src.includes("one")
        ? new Promise((_r, rej) => { failFirst = () => rej(new Error("403")); })
        : Promise.resolve({ file: mkFile("two.png") })),
    });
    unblock.paste({
      getData: (t) => (t === "text/html" ? '<img src="https://cdn.example.org/one.png"><img src="https://cdn.example.org/two.png">' : ""),
      files: [],
    });
    unblock.attach(mkFile("manual.png")); // fills the only slot while remote #1 is in flight
    failFirst();
    await waitTick();
    assert.equal(unblock.loading, false); // Send is unblocked!
    assert.deepEqual(unblock.segments().filter((s) => s.file).map((s) => s.file.name), ["manual.png"]);
    assert.ok(unblockErrors.some((e) => /At most 1 images/.test(e)));

    // 2d. Image-only HTML paste over selected text+attachment restores BOTH text and registered chip on failure.
    const keepSel = new Composer(() => {}, () => {}, {
      fetchImage: () => Promise.reject(new Error("415")),
    });
    keepSel.insert(document.createTextNode("Keep "));
    keepSel.attach(mkFile("orig.png"));
    const selRange = document.createRange();
    selRange.selectNodeContents(keepSel.editor);
    selection.addRange(selRange);
    keepSel.paste({
      getData: (t) => (t === "text/html" ? '<img src="https://private.example.org/auth.png">' : ""),
      files: [],
    });
    await waitTick();
    assert.equal(keepSel.loading, false);
    assert.deepEqual(
      keepSel.segments().map((s) => (s.file ? { file: s.file.name } : { text: s.text })),
      [{ text: "Keep " }, { file: "orig.png" }],
    );

    // 2e. Paste two remote images in separate paragraphs over selected text, cancel #2, fail #1 ->
    //     layout-only \n\n is discarded and the selected text is restored.
    let failOne;
    const cancelRestore = new Composer(() => {}, () => {}, {
      fetchImage: (src, { signal }) => (src.includes("one")
        ? new Promise((_r, rej) => { failOne = () => rej(new Error("415")); })
        : new Promise((_r, rej) => { signal.addEventListener("abort", () => rej(new Error("aborted"))); })),
    });
    cancelRestore.insert(document.createTextNode("Original note"));
    const r2 = document.createRange();
    r2.selectNodeContents(cancelRestore.editor);
    selection.addRange(r2);
    cancelRestore.paste({
      getData: (t) => (t === "text/html"
        ? '<p><img src="https://private.example.org/one.png"></p><p><img src="https://private.example.org/two.png"></p>'
        : ""),
      files: [],
    });
    const chips = [...cancelRestore.pending.keys()];
    assert.equal(chips.length, 2);
    cancelRestore.drop(chips[1]); // cancel second loading chip
    failOne();
    await waitTick();
    assert.equal(cancelRestore.loading, false);
    assert.deepEqual(cancelRestore.segments(), [{ text: "Original note" }]);

    // 2e2. Removing the last chip restores the selection at once, though its load never ends.
    const stuck = new Composer(() => {}, () => {}, { fetchImage: () => new Promise(() => {}) });
    stuck.insert(document.createTextNode("Original note"));
    const rStuck = document.createRange(); rStuck.selectNodeContents(stuck.editor); selection.addRange(rStuck);
    stuck.paste({ getData: (t) => (t === "text/html" ? `<img src="${REAL_PNG_DATA}">` : ""), files: [] });
    assert.deepEqual(stuck.segments(), []);
    stuck.drop([...stuck.pending.keys()][0]);
    await Promise.resolve();
    assert.deepEqual(stuck.segments(), [{ text: "Original note" }]);

    // 2f. Fail #1 in sidebar before append(), open pane (append()), fail #2 in main -> restores text in main.
    let failA, failB;
    const side2 = new Composer(() => {}, () => {}, {
      fetchImage: (src) => (src.includes("a.png")
        ? new Promise((_r, rej) => { failA = () => rej(new Error("415")); })
        : new Promise((_r, rej) => { failB = () => rej(new Error("415")); })),
    });
    const main2 = new Composer(() => {}, () => {});
    side2.insert(document.createTextNode("Keep across handoff"));
    const r3 = document.createRange(); r3.selectNodeContents(side2.editor); selection.addRange(r3);
    side2.paste({
      getData: (t) => (t === "text/html" ? '<img src="https://cdn.example.org/a.png"><img src="https://cdn.example.org/b.png">' : ""),
      files: [],
    });
    failA();
    await waitTick();
    main2.append(side2);
    failB();
    await waitTick();
    assert.deepEqual(main2.segments(), [{ text: "Keep across handoff" }]);

    // 2g. Keep user-typed text inside tentative whitespace AND skip cloned loading labels on rollback.
    const failers = [];
    const typedKeep = new Composer(() => {}, () => {}, {
      fetchImage: () => new Promise((_r, rej) => { failers.push(() => rej(new Error("415"))); }),
    });
    typedKeep.insert(document.createTextNode("Selected"));
    const r4 = document.createRange(); r4.selectNodeContents(typedKeep.editor); selection.addRange(r4);
    typedKeep.paste({
      getData: (t) => (t === "text/html" ? '<p><img src="https://cdn.example.org/x.png"></p><p><img src="https://cdn.example.org/y.png"></p>' : ""),
      files: [],
    });
    // Simulate user typing into the whitespace text node between the two loading chips.
    const wsNode = typedKeep.editor.childNodes.find((n) => n.nodeType === 3 && n.nodeValue === "\n\n");
    wsNode.nodeValue = "\n\nTyped while loading";
    failers.forEach((f) => f());
    await waitTick();
    assert.match(typedKeep.segments().map((s) => s.text || "").join(""), /Selected/);
    assert.match(typedKeep.segments().map((s) => s.text || "").join(""), /Typed while loading/);

    // 2h. Preserves block boundary & leading empty block newlines when restoring a selected block
    //     and never leaks "Loading image…" when a loading chip was inside the selection.
    const blockRestore = new Composer(() => {}, () => {}, {
      fetchImage: () => Promise.reject(new Error("415")),
    });
    blockRestore.editor.append(document.createTextNode("First"));
    const emptyLine = document.createElement("div");
    emptyLine.append(document.createElement("br"));
    blockRestore.editor.append(emptyLine);
    const line2 = document.createElement("div");
    line2.append(document.createTextNode("Second"));
    const fakeLoading = document.createElement("span");
    fakeLoading.className = "attach-chip file loading";
    fakeLoading.append(document.createTextNode("Loading image…"));
    line2.append(fakeLoading);
    blockRestore.editor.append(line2);
    const r5 = document.createRange();
    r5.startContainer = blockRestore.editor; r5.startOffset = 1;
    r5.endContainer = blockRestore.editor; r5.endOffset = 3;
    selection.addRange(r5);
    blockRestore.paste({
      getData: (t) => (t === "text/html" ? '<img src="https://cdn.example.org/fail.png">' : ""),
      files: [],
    });
    await waitTick();
    assert.deepEqual(blockRestore.segments(), [{ text: "First\n\nSecond" }]);

    // 2i. Selecting mid-block ("word" in <div>First word</div> through <div>Second line</div>)
    //     restores "First word\nSecond line" without inserting a spurious newline before "word".
    const partialRestore = new Composer(() => {}, () => {}, {
      fetchImage: () => Promise.reject(new Error("415")),
    });
    const d1 = document.createElement("div");
    const t1 = document.createTextNode("First word");
    d1.append(t1);
    const d2 = document.createElement("div");
    d2.append(document.createTextNode("Second line"));
    partialRestore.editor.append(d1, d2);
    const r6 = document.createRange();
    r6.startContainer = t1; r6.startOffset = 6;
    r6.endContainer = partialRestore.editor; r6.endOffset = 2;
    r6.commonAncestorContainer = partialRestore.editor;
    r6.cloneContents = () => {
      const frag = new (d1.constructor)(11, "#document-fragment");
      const p1 = document.createElement("div"); p1.append(document.createTextNode("word"));
      const p2 = document.createElement("div"); p2.append(document.createTextNode("Second line"));
      frag.append(p1, p2);
      return frag;
    };
    r6.deleteContents = () => { t1.nodeValue = "First "; d2.remove(); r6.endContainer = t1; r6.endOffset = 6; };
    selection.addRange(r6);
    partialRestore.paste({
      getData: (t) => (t === "text/html" ? '<img src="https://cdn.example.org/fail.png">' : ""),
      files: [],
    });
    await waitTick();
    assert.deepEqual(partialRestore.segments(), [{ text: "First word\nSecond line" }]);

    // 2j. Selecting <br> and "Second" inside <div>First<br>Second</div> preserves the newline.
    const brRestore = new Composer(() => {}, () => {}, {
      fetchImage: () => Promise.reject(new Error("415")),
    });
    const wrap = document.createElement("div");
    wrap.append(document.createTextNode("First"), document.createElement("br"), document.createTextNode("Second"));
    brRestore.editor.append(wrap);
    const r7 = document.createRange();
    r7.startContainer = wrap; r7.startOffset = 1;
    r7.endContainer = wrap; r7.endOffset = 3;
    selection.addRange(r7);
    brRestore.paste({
      getData: (t) => (t === "text/html" ? '<img src="https://cdn.example.org/fail.png">' : ""),
      files: [],
    });
    await waitTick();
    assert.deepEqual(brRestore.segments(), [{ text: "First\nSecond" }]);

    // 3. Selecting all existing attachments at `max` and pasting replaces them cleanly;
    //    rejected paste (e.g. HEIC in Live Chat) leaves selected text intact.
    const range = document.createRange();
    range.selectNodeContents(ordered.editor);
    selection.addRange(range);
    ordered.paste({ getData: () => "", files: [mkFile("replacement.png")] });
    assert.deepEqual(ordered.segments().filter((s) => s.file).map((s) => s.file.name), ["replacement.png"]);

    const chat = new Composer(() => {}, () => {}, { max: 4, images: true });
    chat.insert(document.createTextNode("Keep my text"));
    const textRange = document.createRange();
    textRange.selectNodeContents(chat.editor);
    selection.addRange(textRange);
    chat.paste({ getData: () => "", files: [new File([REAL_PNG_BYTES], "photo.heic", { type: "image/heic" })] });
    assert.deepEqual(chat.segments(), [{ text: "Keep my text" }]);

    // 4. Email cid: HTML + clipboard file (no text/plain) preserves captions alongside file;
    //    screenshot file + unrelated HTML logo + text/plain preserves plain text + file without misplacing it.
    const cidCap = new Composer(() => {}, () => {});
    cidCap.paste({
      getData: (t) => (t === "text/html" ? '<p>Ji&rcaron;&iacute; note</p><img src="cid:img1"><p>After</p>' : ""),
      files: [mkFile("email.png")],
    });
    assert.deepEqual(
      cidCap.segments().map((s) => (s.file ? { file: s.file.name } : { text: s.text })),
      [{ text: "Ji\u0159\u00ED note\n\nAfter" }, { file: "email.png" }],
    );

    const logoCase = new Composer(() => {}, () => {});
    logoCase.paste({
      getData: (t) => (t === "text/html" ? '<img src="https://cdn.example.org/logo.png"><p>Plain caption</p>' : "Plain caption"),
      files: [mkFile("screenshot.png")],
    });
    assert.deepEqual(
      logoCase.segments().map((s) => (s.file ? { file: s.file.name } : { text: s.text })),
      [{ text: "Plain caption" }, { file: "screenshot.png" }],
    );

    // 5. append() transfers loading chips without firing source.changed (prevents re-entrant renderList recursion).
    let sideChanged = 0, finishMove;
    const side = new Composer(() => { sideChanged++; }, () => {}, {
      fetchImage: () => new Promise((r) => { finishMove = () => r({ file: mkFile("moved.png") }); }),
    });
    const main = new Composer(() => {}, () => {});
    side.paste({ getData: (t) => (t === "text/html" ? '<p>Side</p><img src="https://cdn.example.org/moved.png">' : ""), files: [] });
    const beforeAppendCalls = sideChanged;
    main.append(side);
    assert.equal(sideChanged, beforeAppendCalls); // append() must not synchronously re-enter side.changed
    assert.equal(main.loading, true);
    assert.equal(side.loading, false);
    main.prepend([{ text: "Earlier" }]);
    finishMove();
    await waitTick();
    assert.deepEqual(
      main.segments().map((s) => (s.file ? { file: s.file.name } : { text: s.text })),
      [{ text: "Earlier\nSide\n\n" }, { file: "moved.png" }],
    );

    // 6. Restored draft exceeding max is blocked with an actionable tooManyFiles reason,
    //    and prepending ahead of a <div> block does not duplicate its newline.
    const divDraft = new Composer(() => {}, () => {});
    const divLine = document.createElement("div");
    divLine.append(document.createTextNode("New"));
    divDraft.editor.append(divLine);
    divDraft.prepend([{ text: "Sent" }]);
    assert.deepEqual(divDraft.segments(), [{ text: "Sent\nNew" }]);

    const full = new Composer(() => {}, () => {}, { max: 2 });
    full.attach(mkFile("c.png"));
    full.prepend([{ file: mkFile("a.png") }, { file: mkFile("b.png") }]);
    const tooMany = tooManyFiles(full.segments(), full.max);
    assert.match(tooMany, /Too many attachments \(3; max 2\)\. Remove 1 to send\./);
    assert.equal(sendBlock({ sending: false, empty: false, tooMany }), tooMany);
  });
});

test("repeated pastes share one download limit, across composers and draft moves", async () => {
  await withDom(async () => {
    const tick = () => new Promise((r) => setTimeout(r, 15));
    const running = new Map();
    let peak = 0;
    const fetchImage = (src, { signal }) => new Promise((resolve, reject) => {
      const end = (settle) => () => { running.delete(src); settle(); };
      const name = src.split("/").pop();
      running.set(src, end(() => resolve({ file: new File([REAL_PNG_BYTES], name, { type: "image/png" }) })));
      signal.addEventListener("abort", end(() => reject(signal.reason)), { once: true });
      peak = Math.max(peak, running.size);
    });
    const paste = (composer, ...names) => composer.paste({
      getData: (t) => (t === "text/html" ? names.map((n) => `<img src="https://cdn.example.org/${n}.png">`).join("") : ""),
      files: [],
    });
    const names = (composer) => composer.segments().filter((s) => s.file).map((s) => s.file.name);
    const side = new Composer(() => {}, () => {}, { fetchImage });
    const main = new Composer(() => {}, () => {}, { fetchImage });
    paste(side, "a1", "a2", "a3", "a4");
    paste(side, "b1", "b2");
    paste(main, "c1", "c2");
    assert.equal(running.size, 4);

    // Removing a chip that is still waiting for a slot frees its place without starting it.
    const [waiting] = [...side.pending].find(([, job]) => job.src.endsWith("b1.png"));
    side.drop(waiting);
    main.append(side);
    await tick();
    assert.equal(running.size, 4);
    const seen = new Set();
    while (running.size) {
      for (const [src, finish] of [...running]) { seen.add(src.split("/").pop()); finish(); }
      await tick();
    }
    assert.equal(peak, 4);
    assert.ok(!seen.has("b1.png"));
    assert.equal(main.loading, false);
    assert.deepEqual(names(main), ["c1.png", "c2.png", "a1.png", "a2.png", "a3.png", "a4.png", "b2.png"]);
  });
});

test("sendBlock waits while a pasted image is still loading", () => {
  assert.match(sendBlock({ sending: false, loading: true, empty: false }), /Loading pasted image/);
  assert.match(sendBlock({ sending: true, loading: true, empty: false }), /Still sending/);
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
          body: Buffer.from("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", "base64"),
        });
      }
      return route.fulfill({
        status: 415,
        contentType: "application/json",
        body: JSON.stringify({ detail: "URL is not a raster image (text/html)" }),
      });
    });

    const dispatchPaste = (selector, payload) => page.evaluate(({ sel, html, plain, fileBytes, fileName, fileType }) => {
      const el = document.querySelector(sel);
      el.focus();
      const dt = new DataTransfer();
      if (html) dt.setData("text/html", html);
      if (plain) dt.setData("text/plain", plain);
      if (fileBytes) dt.items.add(new File([new Uint8Array(fileBytes)], fileName, { type: fileType }));
      el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }));
    }, { sel: selector, ...payload });

    // 1. HTML with text + remote image + tracker + private image + more text
    await dispatchPaste("#reply", {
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

    // 1b. The browser's own decoder rejects embedded images with a good header and no usable body.
    const cutPng = Buffer.from(REAL_PNG_BYTES.subarray(0, 40)).toString("base64");
    await page.evaluate(() => { const reply = document.getElementById("reply"); reply.replaceChildren(); reply.oninput(); });
    await dispatchPaste("#reply", {
      html: `<img src="data:image/jpeg;base64,/9j/4A==" alt="Cut one"><img src="data:image/png;base64,${cutPng}" alt="Cut two"><img src="${REAL_PNG_DATA}">`,
    });
    await page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
    assert.deepEqual(await page.evaluate(() => ({
      text: document.getElementById("reply").textContent.replace(/\u200B/g, ""),
      chips: document.querySelectorAll("#reply img.attach-chip").length,
    })), { text: "Cut oneCut two", chips: 1 });

    // 1c. An image-only paste over a selection across lines, then cancelled: every line comes back
    //     as it was. "[" and "]" mark the selection.
    const lines = ["<div>First [word</div><div>Second] line</div>", "First [word<div>Second] line</div><div>Third</div>",
      "<div>A</div><div>[B</div><div>C]</div><div>D</div>", "<div>One<br>[two</div><div>three<br>]four<br></div>",
      "<div>First [word</div><div>]<br></div><div>Third</div>"];
    const rolledBack = await page.evaluate(async (cases) => {
      const { Composer } = await import("/m/composer.js");
      const out = [];
      for (const html of cases) {
        const composer = new Composer(() => {}, () => {}, { id: "rollback", fetchImage: () => new Promise(() => {}) });
        document.body.append(composer.editor);
        composer.editor.style.whiteSpace = "pre-wrap"; // as #reply
        composer.editor.innerHTML = html;
        const point = (mark) => {
          const walker = document.createTreeWalker(composer.editor, NodeFilter.SHOW_TEXT);
          for (let n; (n = walker.nextNode());) {
            const at = n.nodeValue.indexOf(mark);
            if (at >= 0) { n.deleteData(at, 1); return [n, at]; }
          }
          return null;
        };
        const start = point("["), end = point("]");
        const text = () => composer.segments().map((s) => s.text).join("");
        // innerText counts an empty line's block twice; text() holds the exact breaks.
        const shown = () => composer.editor.innerText.replace(/\u200B/g, "").replace(/\n+/g, "\n").trimEnd();
        const before = [text(), shown()];
        getSelection().setBaseAndExtent(...start, ...end);
        const clipboardData = new DataTransfer();
        clipboardData.setData("text/html", '<img src="data:image/png;base64,AAAA">');
        composer.paste(clipboardData);
        const during = text();
        composer.editor.querySelector(".loading").click();
        await Promise.resolve();
        out.push({ before, during, after: [text(), shown()] });
        composer.editor.remove();
      }
      return out;
    }, lines);
    rolledBack.forEach(({ before, during, after }, i) => {
      assert.notEqual(during, before[0], lines[i]);
      assert.deepEqual(after, before, lines[i]);
    });

    // 2. Open a pane directly from an actual sidebar Reply (tests real renderList handoff with no crash).
    const replyBtn = page.locator(".sb-card .sb-replies button", { hasText: "Reply" }).first();
    await replyBtn.waitFor({ state: "visible" });
    {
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
      await page.waitForSelector("#side-reply .attach-chip.loading");
      // Click the card link to open that pane while the image is still loading.
      await page.locator(".sb-card:has(#side-reply) > a").click();
      await page.waitForSelector("#reply .attach-chip.loading");
      releaseHandoff();
      await page.waitForFunction(() => !document.querySelector("#reply .attach-chip.loading"));
      await page.waitForSelector("#reply img.attach-chip");
      const handed = await page.evaluate(() => ({
        text: document.getElementById("reply").innerText.replace(/\u200B/g, ""),
        chips: [...document.querySelectorAll("#reply img.attach-chip")].map((i) => i.alt),
      }));
      assert.match(handed.text, /From sidebar/);
      assert.deepEqual(handed.chips, ["handoff.png"]);
    }
  } finally { await api.close(); }
});
