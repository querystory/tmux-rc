import MarkdownIt from "./vendor/markdown-it.mjs";

// Ordered text/file model: what is sent is the draft in the order it was typed.
// A U+200B spacer follows every file to hold the caret after it (see insert()). Every
// U+200B is dropped from what is sent: it is invisible, so a draft that kept the user's own
// could not show it, and the spacer survives typing, copy and paste where no marker could.
const ZW = /\u200B/g;
const spacer = () => document.createTextNode("\u200B");
export const MAX_FILES = 16; // matches server.py request.form(max_files=16)
const MAX_PASTE_CANDIDATES = 24;
const MAX_FILE_BYTES = 50 * 2 ** 20;
const PASTE_CONCURRENCY = 4;
const DECODE_CONCURRENCY = 2; // a decode holds every pixel, so fewer than downloads
const MAX_PIXELS = 40_000_000; // as fetch_image.py
const FETCH_TIMEOUT_MS = 15000;
const GENERIC_MIMES = new Set(["", "application/octet-stream", "binary/octet-stream"]); // as fetch_image.py
const RAW_SKIP_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "TITLE"]);
const SKIP_TAGS = new Set([...RAW_SKIP_TAGS, "HEAD", "META", "LINK"]);
const VOID_TAGS = new Set(["AREA", "BASE", "BR", "COL", "EMBED", "HR", "IMG", "INPUT", "LINK", "META", "PARAM", "SOURCE", "TRACK", "WBR"]);
const SVG_HTML_POINTS = new Set(["FOREIGNOBJECT", "DESC", "TITLE"]);
const PARA_TAGS = new Set(["P", "H1", "H2", "H3", "H4", "H5", "H6", "BLOCKQUOTE", "PRE", "HR"]);
const LINE_TAGS = new Set(["DIV", "LI", "TR", "TABLE", "SECTION", "ARTICLE", "HEADER", "FOOTER", "FIGURE", "FIGCAPTION", "DT", "DD", "UL", "OL"]);
const MIME_EXT = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif" };
// WHATWG HTML5 §13.2.5.80 Windows-1252 C1 numeric reference table (0x80–0x9F).
const WIN1252 = "\u20AC\u0081\u201A\u0192\u201E\u2026\u2020\u2021\u02C6\u2030\u0160\u2039\u0152\u008D\u017D\u008F\u0090\u2018\u2019\u201C\u201D\u2022\u2013\u2014\u02DC\u2122\u0161\u203A\u0153\u009D\u017E\u0178";
// Official WHATWG legacy named references allowed without a trailing semicolon.
const LEGACY_NO_SEMI = new Set("amp AMP lt LT gt GT quot QUOT copy COPY reg REG nbsp iexcl cent pound curren yen brvbar sect uml ordf laquo not shy macr deg plusmn sup2 sup3 acute micro para middot cedil sup1 ordm raquo frac14 frac12 frac34 iquest Agrave Aacute Acirc Atilde Auml Aring AElig Ccedil Egrave Eacute Ecirc Euml Igrave Iacute Icirc Iuml ETH Ntilde Ograve Oacute Ocirc Otilde Ouml times Oslash Ugrave Uacute Ucirc Uuml Yacute THORN szlig agrave aacute acirc atilde auml aring aelig ccedil egrave eacute ecirc euml igrave iacute icirc iuml eth ntilde ograve oacute ocirc otilde ouml divide oslash ugrave uacute ucirc uuml yacute thorn yuml".split(" "));
let _htmlUnescape = null;
function decodeEntities(text, inAttr = false) {
  if (!_htmlUnescape && typeof MarkdownIt === "function") _htmlUnescape = new MarkdownIt().utils.unescapeAll;
  return text.replace(/&(#x[0-9a-f]+|#\d+|[a-z][a-z0-9]*)(;?)/gi, (full, body, semi, offset) => {
    if (body[0] === "#") {
      const code = body[1]?.toLowerCase() === "x" ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
      if (!Number.isFinite(code)) return full;
      if (code >= 0x80 && code <= 0x9f) return WIN1252[code - 0x80];
      if (code === 0 || code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)) return "\uFFFD";
      return String.fromCodePoint(code).replace(/\u00A0/g, " ");
    }
    if (!_htmlUnescape) return full;
    if (semi) {
      const decoded = _htmlUnescape(full);
      if (decoded !== full) return decoded.replace(/\u00A0/g, " ");
    }
    // WHATWG §13.2.5.73 legacy semicolon-less prefix match (e.g. &copy2026; -> ©2026; in text;
    // in attributes, refused when followed by ASCII alphanumeric or '=').
    for (let len = Math.min(body.length, 6); len >= 2; len--) {
      const prefix = body.slice(0, len);
      if (!LEGACY_NO_SEMI.has(prefix)) continue;
      const tail = body.slice(len) + semi;
      const next = tail[0] || text[offset + full.length] || "";
      if (inAttr && (next === "=" || /[a-z0-9]/i.test(next))) return full;
      return _htmlUnescape(`&${prefix};`).replace(/\u00A0/g, " ") + tail;
    }
    return full;
  });
}
function parseAttrs(raw) {
  const attrs = Object.create(null);
  let i = 0, selfClose = false;
  while (i < raw.length) {
    while (i < raw.length && /\s/.test(raw[i])) i++;
    if (i >= raw.length) break;
    if (raw[i] === "/") { if (!raw.slice(i + 1).trim()) selfClose = true; i++; continue; }
    const nameStart = i;
    while (i < raw.length && !/[\s=/>"'`]/.test(raw[i])) i++;
    if (i === nameStart) { i++; continue; }
    const name = raw.slice(nameStart, i).toLowerCase();
    while (i < raw.length && /\s/.test(raw[i])) i++;
    let val = "";
    if (raw[i] === "=") {
      i++;
      while (i < raw.length && /\s/.test(raw[i])) i++;
      const q = raw[i];
      if (q === '"' || q === "'") {
        i++;
        const start = i;
        while (i < raw.length && raw[i] !== q) i++;
        val = raw.slice(start, i);
        if (i < raw.length) i++;
      } else {
        const start = i;
        while (i < raw.length && !/[\s"'<>`]/.test(raw[i])) i++;
        val = raw.slice(start, i);
      }
    }
    attrs[name] = decodeEntities(val, true);
  }
  return { attrs, selfClose };
}
function parsePx(value) {
  if (value == null) return null;
  const match = String(value).trim().match(/^(\d+(?:\.\d+)?)(?:px)?(?:\s*!important)?$/i);
  return match ? Number(match[1]) : null;
}
function isHiddenAttrs(attrs) {
  if ("hidden" in attrs) return true;
  return /(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b/i.test(attrs.style || "");
}
function isTinyImgAttrs(attrs) {
  const style = attrs.style || "";
  const stylePx = (prop) => parsePx(style.match(new RegExp(`(?:^|;)\\s*${prop}\\s*:\\s*([^;]+)`, "i"))?.[1]);
  const w = parsePx(attrs.width) ?? stylePx("width");
  const h = parsePx(attrs.height) ?? stylePx("height");
  return (w !== null && w <= 2) || (h !== null && h <= 2);
}
function usableImageSrc(src, origin) {
  if (/^https?:\/\//i.test(src)) return true;
  if (/^data:image\/(png|jpeg|jpg|webp|gif)(?:[;,]|$)/i.test(src)) return true;
  return !!(origin && src.startsWith(`blob:${origin}/`));
}
// Pure-JS HTML scanner (no DOM/innerHTML sink): extracts ordered { text } and { src, alt }
// parts when clipboard HTML carries at least one usable raster <img>. Returns null otherwise
// so plain-text pastes stay verbatim.
export function extractHtmlParts(html, { origin = globalThis.location?.origin || "", includeTextOnly = false } = {}) {
  if (!html || (!includeTextOnly && !/<img\b/i.test(html))) return null;
  const parts = [];
  let text = "", started = false, lineStart = true, pending = 0;
  const stack = []; // { tag, hidden, pre, childForeign, cellCount }
  const hidden = () => stack.some((f) => f.hidden);
  const inPre = () => stack.some((f) => f.pre);
  const inForeign = () => !!stack[stack.length - 1]?.childForeign;
  const flushBreaks = () => {
    if (!started || !pending) return;
    text = text.replace(/[ \t]+$/, "") + "\n".repeat(pending);
    pending = 0; lineStart = true;
  };
  const flushText = () => {
    if (text && (text.trim() || text.includes("\n"))) parts.push({ text });
    text = "";
  };
  const emitInline = (chunk) => {
    if (hidden()) return;
    const clean = chunk.replace(ZW, "").replace(/\r\n?/g, "\n");
    if (!clean) return;
    if (inPre()) { flushBreaks(); text += clean; started = true; lineStart = clean.endsWith("\n"); return; }
    let collapsed = clean.replace(/[\t\n ]+/g, " ");
    if (collapsed === " " && (lineStart || pending > 0 || text.endsWith(" "))) return;
    flushBreaks();
    if (lineStart || text.endsWith(" ")) collapsed = collapsed.replace(/^ /, "");
    if (collapsed) { text += collapsed; started = true; lineStart = false; }
  };
  const findTagEnd = (start) => {
    let quote = "";
    for (let i = start; i < html.length; i++) {
      const ch = html[i];
      if (quote) { if (ch === quote) quote = ""; }
      else if (ch === '"' || ch === "'") quote = ch;
      else if (ch === ">") return i;
    }
    return -1;
  };
  let pos = 0;
  while (pos < html.length) {
    const lt = html.indexOf("<", pos);
    if (lt < 0) { emitInline(decodeEntities(html.slice(pos))); break; }
    if (lt > pos) emitInline(decodeEntities(html.slice(pos, lt)));
    if (html.startsWith("<!--", lt)) {
      const end = html.indexOf("-->", lt + 4);
      pos = end < 0 ? html.length : end + 3;
      continue;
    }
    const end = findTagEnd(lt + 1);
    if (end < 0) { emitInline(decodeEntities(html.slice(lt))); break; }
    const inner = html.slice(lt + 1, end);
    pos = end + 1;
    if (!inner || inner[0] === "!" || inner[0] === "?") continue;
    const close = inner[0] === "/";
    const nameMatch = inner.slice(close ? 1 : 0).match(/^([a-zA-Z][a-zA-Z0-9:-]*)/);
    if (!nameMatch) continue;
    const tag = nameMatch[1].toUpperCase();
    if (close) {
      if (!hidden()) {
        if (PARA_TAGS.has(tag) && started) pending = Math.max(pending, 2);
        else if (LINE_TAGS.has(tag) && started) pending = Math.max(pending, 1);
      }
      for (let i = stack.length - 1; i >= 0; i--) {
        if (stack[i].tag === tag) { stack.length = i; break; }
      }
      continue;
    }
    if (tag === "BODY") {
      // HTML5 implicitly closes an open <head> (e.g. from <head/><body>) when <body> starts.
      for (let i = stack.length - 1; i >= 0; i--) if (stack[i].tag === "HEAD") { stack.length = i; break; }
    }
    const { attrs, selfClose: attrSelfClose } = parseAttrs(inner.slice(nameMatch[0].length));
    const isForeign = tag === "SVG" || tag === "MATH" || inForeign();
    // HTML5 honors '/>' only on void elements and foreign (SVG/MathML) elements, never ordinary HTML.
    const selfClose = VOID_TAGS.has(tag) || (attrSelfClose && isForeign);
    if (RAW_SKIP_TAGS.has(tag) && !selfClose) {
      const closeRe = new RegExp(`</${tag}\\s*>`, "i");
      const tail = html.slice(pos).search(closeRe);
      if (tail < 0) break;
      pos += tail + html.slice(pos + tail).indexOf(">") + 1;
      continue;
    }
    const hide = SKIP_TAGS.has(tag) || isHiddenAttrs(attrs);
    if (tag === "BR") { if (!hidden() && !hide && started) pending = Math.min(pending + 1, 2); continue; }
    if (tag === "IMG") {
      if (hidden() || hide || isTinyImgAttrs(attrs)) continue;
      const src = (attrs.src || "").trim();
      const alt = (attrs.alt || "").trim();
      if (usableImageSrc(src, origin)) {
        flushBreaks(); flushText();
        parts.push({ src, alt }); started = true; lineStart = false;
      } else if (alt) emitInline(alt);
      continue;
    }
    if (!hidden() && !hide) {
      if (PARA_TAGS.has(tag) && started) pending = Math.max(pending, 2);
      else if (LINE_TAGS.has(tag) && started) pending = Math.max(pending, 1);
      if (tag === "TD" || tag === "TH") {
        let row = null;
        for (let i = stack.length - 1; i >= 0; i--) if (stack[i].tag === "TR") { row = stack[i]; break; }
        if (row) {
          if (row.cellCount > 0 && started && !pending) text += "\t";
          row.cellCount++;
        }
      }
    }
    if (!selfClose) {
      const childForeign = isForeign && !SVG_HTML_POINTS.has(tag);
      stack.push({ tag, hidden: hide, pre: tag === "PRE", childForeign, cellCount: 0 });
    }
  }
  text = text.replace(/[ \t]+$/, "");
  flushText();
  return (includeTextOnly ? parts.length > 0 : parts.some((p) => p.src)) ? parts : null;
}
function rasterDimensions(bytes, mime) {
  if (mime === "image/gif" && bytes.length >= 10) {
    return [bytes[6] | (bytes[7] << 8), bytes[8] | (bytes[9] << 8)];
  }
  if (mime === "image/png" && bytes.length >= 24) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    return [view.getUint32(16), view.getUint32(20)];
  }
  if (mime === "image/webp" && bytes.length >= 30) {
    const tag = String.fromCharCode(bytes[12], bytes[13], bytes[14], bytes[15]);
    if (tag === "VP8 ") return [(bytes[26] | (bytes[27] << 8)) & 0x3fff, (bytes[28] | (bytes[29] << 8)) & 0x3fff];
    if (tag === "VP8L") {
      const bits = bytes[21] | (bytes[22] << 8) | (bytes[23] << 16) | (bytes[24] << 24);
      return [(bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1];
    }
    if (tag === "VP8X") {
      return [(bytes[24] | (bytes[25] << 8) | (bytes[26] << 16)) + 1, (bytes[27] | (bytes[28] << 8) | (bytes[29] << 16)) + 1];
    }
  }
  if (mime === "image/jpeg" && bytes.length >= 4) {
    let i = 2;
    while (i + 3 < bytes.length) {
      while (i < bytes.length && bytes[i] !== 0xff) i++;
      while (i < bytes.length && bytes[i] === 0xff) i++;
      if (i >= bytes.length) break;
      const marker = bytes[i++];
      if (marker === 0xd9 || marker === 0xda) break; // EOI / SOS
      if ((marker >= 0xd0 && marker <= 0xd8) || marker === 0x01) continue;
      if (i + 1 >= bytes.length) break;
      const len = (bytes[i] << 8) | bytes[i + 1];
      if (len < 2 || i + len > bytes.length) break;
      const isSof = marker >= 0xc0 && marker <= 0xcf && marker !== 0xc4 && marker !== 0xc8 && marker !== 0xcc;
      if (isSof && len >= 7) return [(bytes[i + 5] << 8) | bytes[i + 6], (bytes[i + 3] << 8) | bytes[i + 4]];
      i += len;
    }
  }
  return null;
}
function tinyRasterBytes(bytes, mime) {
  const dims = rasterDimensions(bytes, mime);
  return !!(dims && (dims[0] <= 2 || dims[1] <= 2));
}
function percentDecodeBytes(str, maxBytes) {
  let len = 0;
  for (let i = 0; i < str.length; i++) {
    if (str[i] === "%") {
      if (!/^[0-9a-f]{2}$/i.test(str.slice(i + 1, i + 3))) return null;
      i += 2;
    } else if (str.charCodeAt(i) > 0xff) {
      return null;
    }
    if (++len > maxBytes) return "tooLarge";
  }
  const out = new Uint8Array(len);
  for (let i = 0, w = 0; i < str.length; i++) {
    if (str[i] === "%") { out[w++] = parseInt(str.slice(i + 1, i + 3), 16); i += 2; }
    else out[w++] = str.charCodeAt(i);
  }
  return out;
}
function base64DecodedLength(str) {
  let chars = 0, pad = 0;
  for (let i = 0; i < str.length; i++) {
    const c = str.charCodeAt(i);
    if (c === 32 || c === 9 || c === 10 || c === 13) continue;
    if (c === 61) pad++;
    chars++;
  }
  return Math.floor((chars * 3) / 4) - pad;
}
function validRasterHeader(bytes, mime) {
  if (mime === "image/png") return bytes.length >= 24 && bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47 && bytes[4] === 0x0d && bytes[5] === 0x0a && bytes[6] === 0x1a && bytes[7] === 0x0a;
  if (mime === "image/jpeg") return bytes.length >= 4 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff;
  if (mime === "image/gif") return bytes.length >= 10 && bytes[0] === 0x47 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[3] === 0x38 && (bytes[4] === 0x37 || bytes[4] === 0x39) && bytes[5] === 0x61;
  if (mime === "image/webp") return bytes.length >= 12 && bytes[0] === 0x52 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[3] === 0x46 && bytes[8] === 0x57 && bytes[9] === 0x45 && bytes[10] === 0x42 && bytes[11] === 0x50;
  return false;
}
export function decodeDataImage(src, maxBytes = MAX_FILE_BYTES) {
  const comma = src.indexOf(",");
  if (!/^data:/i.test(src) || comma < 0) return null;
  const meta = src.slice(5, comma).split(";").map((s) => s.trim().toLowerCase());
  const rawMime = meta[0] === "image/jpg" ? "image/jpeg" : meta[0];
  if (!MIME_EXT[rawMime]) return null;
  const base64 = meta.slice(1).includes("base64");
  let payload = src.slice(comma + 1);
  let bytes;
  try {
    if (base64) {
      payload = payload.replace(/%([0-9a-f]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
      if (base64DecodedLength(payload) > maxBytes) return { tooLarge: true };
      const bin = atob(payload.replace(/\s+/g, ""));
      if (bin.length > maxBytes) return { tooLarge: true };
      bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    } else {
      bytes = percentDecodeBytes(payload, maxBytes);
      if (bytes === "tooLarge") return { tooLarge: true };
    }
  } catch { return null; }
  if (!bytes?.length || !validRasterHeader(bytes, rawMime)) return null;
  if (tinyRasterBytes(bytes, rawMime)) return { skip: true };
  return { file: new File([bytes], `pasted.${MIME_EXT[rawMime]}`, { type: rawMime }) };
}
function imageName(src, mime) {
  try {
    const seg = decodeURIComponent(new URL(src).pathname.split("/").pop() || "");
    if (/^[\w.-]{1,80}$/.test(seg) && /\.[a-z0-9]{2,5}$/i.test(seg)) return seg;
  } catch {}
  return `pasted.${MIME_EXT[mime] || "png"}`;
}
async function readBoundedBlob(response, mime, maxBytes) {
  const len = Number(response.headers?.get?.("content-length") || 0);
  if (len > maxBytes) {
    await response.body?.cancel?.().catch(() => {});
    const err = new Error("image too large"); err.status = 413; throw err;
  }
  if (!response.body?.getReader) {
    const blob = await response.blob();
    if (blob.size > maxBytes) { const err = new Error("image too large"); err.status = 413; throw err; }
    return blob;
  }
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel().catch(() => {});
        const err = new Error("image too large"); err.status = 413; throw err;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock?.();
  }
  return new Blob(chunks, { type: mime });
}
async function readErrorDetail(response) {
  const ct = (response.headers?.get?.("content-type") || "").toLowerCase();
  if (!ct.includes("application/json")) {
    await response.body?.cancel?.().catch(() => {});
    return null;
  }
  try {
    const blob = await readBoundedBlob(response, "application/json", 4096);
    const body = JSON.parse(await blob.text());
    return typeof body?.detail === "string" ? body.detail : null;
  } catch {
    return null;
  }
}
// A header can be fine on a file that is cut off or corrupt, which would attach as a broken
// image. The server has already decoded what /api/fetch-image returns; the browser checks the rest.
// The byte limit says nothing about decoded size, so the pixels are capped before decoding.
async function checkDecodes(file) {
  const dims = rasterDimensions(new Uint8Array(await file.arrayBuffer()), file.type);
  if (!dims) throw new Error("cannot decode image");
  if (dims[0] * dims[1] > MAX_PIXELS) { const err = new Error("image dimensions too large"); err.status = 413; throw err; }
  if (globalThis.createImageBitmap) (await createImageBitmap(file)).close(); // absent in Node
}
// Every paste in every composer shares these: a per-paste bound would let repeated pastes
// stack up work, and a per-composer one would reset when a draft moves. Decodes have their
// own, so an embedded image does not wait behind downloads. One cannot be cancelled, so it
// keeps its slot until it ends.
function limiter(max) {
  let active = 0;
  const waiters = [];
  return async (signal, run) => {
    signal?.throwIfAborted();
    if (active < max) active++;
    else await new Promise((resolve, reject) => {
      const onAbort = () => { waiters.splice(waiters.indexOf(grant), 1); reject(signal.reason); };
      const grant = () => { signal?.removeEventListener("abort", onAbort); resolve(); };
      waiters.push(grant);
      signal?.addEventListener("abort", onAbort, { once: true });
    });
    try { return await run(); }
    finally {
      const grant = waiters.shift(); // hands the slot straight over
      if (grant) grant(); else active--;
    }
  };
}
const withFetchSlot = limiter(PASTE_CONCURRENCY), withDecodeSlot = limiter(DECODE_CONCURRENCY);
export async function fetchPastedImage(src, { signal, fetchImpl = fetch, origin = globalThis.location?.origin || "", maxBytes = MAX_FILE_BYTES, timeout = FETCH_TIMEOUT_MS } = {}) {
  if (/^data:/i.test(src)) return withDecodeSlot(signal, async () => {
    const decoded = decodeDataImage(src, maxBytes);
    if (decoded?.tooLarge) { const err = new Error("image too large"); err.status = 413; throw err; }
    if (!decoded) throw new Error("invalid data image");
    if (decoded.file) await checkDecodes(decoded.file);
    return decoded;
  });
  let sameOrigin = false;
  try {
    sameOrigin = !!(origin && (src.startsWith(`blob:${origin}/`) || new URL(src).origin === origin));
  } catch {}
  const ctl = new AbortController();
  const onAbort = () => ctl.abort(signal?.reason);
  if (signal?.aborted) ctl.abort(signal.reason);
  else signal?.addEventListener("abort", onAbort, { once: true });
  const timer = setTimeout(() => ctl.abort(new Error("timed out")), timeout);
  try {
    const response = sameOrigin
      ? await fetchImpl(src, { credentials: "same-origin", signal: ctl.signal })
      : await fetchImpl("/api/fetch-image", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url: src.split("#", 1)[0] }),
          signal: ctl.signal,
        });
    if (!response.ok) {
      const detail = await readErrorDetail(response);
      const error = new Error(detail || `HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    const w = Number(response.headers?.get?.("x-image-width") || 0);
    const h = Number(response.headers?.get?.("x-image-height") || 0);
    if ((w > 0 && w <= 2) || (h > 0 && h <= 2)) {
      await response.body?.cancel?.().catch(() => {});
      return { skip: true };
    }
    const headerMime = (response.headers?.get?.("content-type") || "").split(";")[0].trim().toLowerCase();
    const generic = GENERIC_MIMES.has(headerMime);
    if (!generic && !MIME_EXT[headerMime]) {
      await response.body?.cancel?.().catch(() => {});
      throw new Error("unsupported image type");
    }
    const blob = await readBoundedBlob(response, headerMime, maxBytes);
    let mime = headerMime;
    if (generic || !w || !h) {
      const bytes = new Uint8Array(await blob.arrayBuffer());
      if (generic) mime = Object.keys(MIME_EXT).find((type) => validRasterHeader(bytes, type));
      if (!validRasterHeader(bytes, mime)) throw new Error("unsupported image type");
      if (tinyRasterBytes(bytes, mime)) return { skip: true };
    }
    const file = new File([blob], imageName(src, mime), { type: mime });
    clearTimeout(timer); // it bounds the download, not a wait for other decodes
    if (sameOrigin) await withDecodeSlot(signal, () => checkDecodes(file));
    return { file };
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}
function clipboardImages(data) {
  const direct = [...(data?.files || [])].filter((file) => file?.type?.startsWith("image/"));
  if (direct.length) return direct;
  return [...(data?.items || [])]
    .filter((item) => item.kind === "file" && item.type?.startsWith("image/"))
    .map((item) => item.getAsFile?.())
    .filter(Boolean);
}
const limitMessage = (max, images) => `At most ${max} ${images ? "images" : "files"}; the rest were not attached.`;
export class Composer {
  // The Live chat (/live-chat.js) reuses this editor under its own id and label.
  constructor(changed, error, { id = "reply", label = "Message this pane", max = MAX_FILES, images = false, fetchImage = fetchPastedImage } = {}) {
    this.changed = changed;
    this.error = error;
    this.max = max; // files one draft may hold (16 for panes, matching server.py; 4 for chat)
    this.images = images; // only images (the chat sends them to the model inline); a pane takes any file
    this.fetchImage = fetchImage;
    this.files = new Map();
    this.pending = new Map(); // loading placeholder chip -> { ctl, owner, placeholder, src, alt }
    this.anchors = new Map(); // inert rollback anchor element -> batch { owner }
    this.editor = document.createElement("div");
    this.editor.id = id;
    this.editor.contentEditable = "true";
    this.editor.setAttribute("role", "textbox");
    this.editor.setAttribute("aria-multiline", "true");
    this.editor.setAttribute("aria-label", label);
    this.editor.dataset.placeholder = `${label}...`;
    this.editor.oninput = () => this.edited();
    this.editor.onpaste = (event) => {
      event.preventDefault();
      if (this.editor.contentEditable !== "true") return;
      this.paste(event.clipboardData);
    };
    this.editor.ondrop = this.editor.ondragover = (event) => event.preventDefault();
    // Backspace or Delete next to an image removes it and its spacer in one press: iOS spends
    // a press on the invisible spacer and does not delete a non-editable image at all.
    this.editor.addEventListener("beforeinput", (event) => {
      const chip = this.adjacentChip(event.inputType);
      if (!chip) return;
      event.preventDefault();
      const caret = document.createRange(); caret.setStartBefore(chip); // where the image was
      this.drop(chip);
      window.getSelection()?.removeAllRanges(); window.getSelection()?.addRange(caret);
    });
  }
  // The image a collapsed caret would delete with `type`, with only spacers in between.
  adjacentChip(type) {
    const back = type === "deleteContentBackward";
    const selection = window.getSelection();
    if (!back && type !== "deleteContentForward") return null;
    if (!selection?.isCollapsed || !this.editor.contains(selection.anchorNode)) return null;
    const { anchorNode: node, anchorOffset: offset } = selection;
    let near = node.childNodes[back ? offset - 1 : offset];
    if (node.nodeType === Node.TEXT_NODE) {
      if ((back ? node.nodeValue.slice(0, offset) : node.nodeValue.slice(offset)).replace(ZW, "")) return null;
      near = back ? node.previousSibling : node.nextSibling;
    }
    const blank = (n) => n?.nodeType === Node.TEXT_NODE && !n.nodeValue.replace(ZW, "");
    while (blank(near)) near = back ? near.previousSibling : near.nextSibling;
    return this.files.has(near) || this.pending.has(near) ? near : null;
  }
  get loading() { return this.pending.size > 0; }
  // Remove an image (or loading placeholder) and the spacer after it.
  drop(chip) {
    const job = this.pending.get(chip);
    if (job) { job.ctl.abort(); this.pending.delete(chip); }
    const after = chip.nextSibling;
    if (after?.nodeType === Node.TEXT_NODE && after.nodeValue.startsWith("\u200B")) after.deleteData(0, 1);
    chip.remove(); this.edited();
  }
  edited() {
    for (const [chip] of this.files) {
      if (!this.editor.contains(chip)) { URL.revokeObjectURL(chip.src); this.files.delete(chip); }
      // WebKit has no caret position after a non-editable chip that ends its block (iOS drew
      // the caret outside the box), so give it a filler <br> to sit before.
      else if (this.block(chip.parentNode) && !chip.nextElementSibling && !chip.nextSibling?.nodeValue) {
        chip.parentNode.append(document.createElement("br"));
      }
    }
    for (const [chip, job] of this.pending) {
      if (!this.editor.contains(chip)) { job.ctl.abort(); this.pending.delete(chip); }
      else if (this.block(chip.parentNode) && !chip.nextElementSibling && !chip.nextSibling?.nodeValue) {
        chip.parentNode.append(document.createElement("br"));
      }
    }
    for (const [a] of this.anchors) if (!this.editor.contains(a)) this.anchors.delete(a);
    if (!this.segments().length && !this.pending.size && !this.anchors.size) this.editor.replaceChildren();
    this.changed();
  }
  saveCaret() {
    const selection = window.getSelection();
    this.caret = selection?.rangeCount && this.editor.contains(selection.anchorNode)
      ? selection.getRangeAt(0).cloneRange() : null;
  }
  insert(node) {
    this.editor.focus({ preventScroll: true });
    const selection = window.getSelection();
    let range = this.caret;
    if (!range || !this.editor.contains(range.startContainer)) {
      range = selection?.rangeCount && this.editor.contains(selection.anchorNode) ? selection.getRangeAt(0) : null;
    }
    if (!range) { range = document.createRange(); range.selectNodeContents(this.editor); range.collapse(false); }
    this.caret = null;
    range.deleteContents(); range.insertNode(node);
    // iOS moves a caret at the boundary after a non-editable chip to before it, so the caret
    // goes inside a zero-width text node that follows the chip.
    const holder = this.files.has(node) || this.pending.has(node) ? spacer() : null;
    holder && node.after(holder);
    this.edited(); // before the caret is placed, so a chip's filler <br> is already there
    if (!node.isConnected) return; // an empty paste into an empty box, which edited() cleared
    if (holder) range.setStart(holder, 1); else range.setStartAfter(node);
    range.collapse(true);
    selection?.removeAllRanges(); selection?.addRange(range);
  }
  activeRange() {
    const selection = typeof window !== "undefined" ? window.getSelection?.() : null;
    if (this.caret && this.editor?.contains?.(this.caret.startContainer)) return this.caret;
    if (selection?.rangeCount && this.editor?.contains?.(selection.anchorNode)) return selection.getRangeAt(0);
    return null;
  }
  selectedFileCount() {
    const range = this.activeRange?.();
    if (!range || range.collapsed || typeof range.intersectsNode !== "function") return 0;
    let count = 0;
    for (const [chip] of this.files) if (range.intersectsNode(chip)) count++;
    return count;
  }
  // A multi-select or multi-paste: attach in order what fits under `max`, and say so
  // for the rest, rather than dropping them silently.
  attachMany(files) {
    for (const file of files) {
      const surviving = this.files.size - (this.selectedFileCount?.() || 0);
      if (surviving >= this.max) { this.error(limitMessage(this.max, this.images)); return; }
      this.attach(file);
    }
  }
  validFile(file) {
    if (!file || this.editor.contentEditable !== "true") return false;
    if (this.images && !/^image\/(png|jpeg|webp|gif)$/.test(file.type)) { this.error("Choose a PNG, JPEG, WebP, or GIF."); return false; }
    if (file.size > MAX_FILE_BYTES) { this.error(`${file.name || "That file"} is over 50 MB; not attached.`); return false; }
    return true;
  }
  attach(file) {
    const surviving = this.files.size - (this.selectedFileCount?.() || 0);
    if (surviving >= this.max) { this.error(limitMessage(this.max, this.images)); return false; }
    if (!this.validFile(file)) return false;
    this.insert(this.chip(file));
    return true;
  }
  bindPendingChip(chip, job) {
    job.owner = this;
    if (job.batch) job.batch.owner = this;
    const remove = () => {
      if (this.editor.contentEditable !== "true") return;
      this.editor.focus({ preventScroll: true }); this.drop(chip);
    };
    chip.onclick = remove;
    chip.onkeydown = (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); event.stopPropagation(); remove(); }
    };
    this.pending.set(chip, job);
  }
  loadingChip(src, alt) {
    const chip = document.createElement("span");
    chip.className = "attach-chip file loading"; chip.contentEditable = "false"; chip.draggable = false;
    chip.textContent = "Loading image…"; chip.tabIndex = 0; chip.setAttribute("role", "button");
    chip.setAttribute("aria-label", "Cancel loading image"); chip.title = "Cancel loading image";
    const job = { ctl: new AbortController(), owner: this, placeholder: chip, src, alt };
    this.bindPendingChip(chip, job);
    return job;
  }
  paste(data) {
    if (!data) return;
    const files = clipboardImages(data);
    const html = data.getData?.("text/html") || "";
    const plain = data.getData?.("text/plain") || "";
    // Always preserve real clipboard files when supplied; extract captions from text/plain
    // or HTML (including cid:-only email HTML) without guessing inline placement by count.
    if (files.length) {
      let caption = plain;
      if (!caption.trim() && html) {
        const extracted = extractHtmlParts(html, { includeTextOnly: true });
        caption = extracted ? extracted.filter((p) => p.text).map((p) => p.text).join("") : "";
      }
      if (caption.trim() && !(files.length === 1 && caption.trim() === files[0].name)) {
        this.insert(document.createTextNode(caption));
      }
      this.attachMany(files);
      return;
    }
    const parts = html ? extractHtmlParts(html) : null;
    if (parts) { this.pasteHtmlParts(parts); return; }
    this.insert(document.createTextNode(plain));
  }
  // Whether the draft has content before `range`, so that its leading breaks are real ones.
  contentBefore(range) {
    let cur = range.startContainer, offset = range.startOffset;
    const hasContent = (node, limit) => {
      for (let i = 0; i < limit; i++) {
        const n = node.childNodes[i];
        if (this.files.has(n) || n.nodeName === "BR" || (n.nodeType === Node.TEXT_NODE && n.nodeValue.replace(ZW, "")) || (n.nodeType === 1 && !this.pending.has(n) && n.className !== "paste-anchor")) return true;
      }
      return false;
    };
    if (cur.nodeType === Node.TEXT_NODE) {
      if (cur.nodeValue.slice(0, offset).replace(ZW, "")) return true;
      if (!cur.parentNode) return false;
      offset = [...cur.parentNode.childNodes].indexOf(cur);
      cur = cur.parentNode;
    }
    while (cur && cur !== this.editor) {
      if (hasContent(cur, offset)) return true;
      if (!cur.parentNode) return false;
      offset = [...cur.parentNode.childNodes].indexOf(cur);
      cur = cur.parentNode;
    }
    return cur === this.editor && hasContent(this.editor, offset);
  }
  // The line <div>s a selection across lines starts and ends inside. Deleting it cuts them
  // short but leaves both, so putting its text back has to join them up again (rejoin).
  cutBlocks(range) {
    const common = range.commonAncestorContainer;
    const cut = (node) => {
      while (node && node !== common && node.parentNode !== common) node = node.parentNode;
      return node !== common && node?.nodeName === "DIV" ? node : null;
    };
    return { start: cut(range.startContainer), end: cut(range.endContainer) };
  }
  // Undo the cut around `restored`, the deleted text put back before `anchor`: what is left of
  // the end line continues it, and all of it continues the start line.
  rejoin({ start, end }, restored, anchor) {
    const selection = window.getSelection();
    const caret = selection?.rangeCount && this.editor.contains(selection.anchorNode)
      ? [selection.anchorNode, selection.anchorOffset, selection.focusNode, selection.focusOffset] : null;
    let stop = anchor.nextSibling;
    if (end && end.parentNode === anchor.parentNode) {
      if (end.lastChild?.nodeName === "BR") end.lastChild.remove(); // filler, a real break once unwrapped
      stop = end.nextSibling;
      end.replaceWith(...end.childNodes);
    }
    if (start && start.nextSibling === restored[0]) {
      while (start.nextSibling && start.nextSibling !== stop) start.append(start.nextSibling);
    }
    // Moving a node takes the caret out of it.
    if (caret?.[0].nodeType === Node.TEXT_NODE && this.editor.contains(caret[0]) && this.editor.contains(caret[2])) selection.setBaseAndExtent(...caret);
  }
  snapshotRange(range, { start, end }) {
    if (!range || range.collapsed || typeof range.cloneContents !== "function") return null;
    const selectedFiles = [];
    const collect = (node) => {
      for (const child of node.childNodes) {
        if (this.files.has(child)) {
          if (range.intersectsNode?.(child)) selectedFiles.push(this.files.get(child));
        } else if (!this.pending.has(child)) collect(child);
      }
    };
    collect(this.editor);
    const frag = range.cloneContents();
    let idx = 0;
    const fileOf = (node) => (node.className?.includes("attach-chip") && !node.className?.includes("loading")
      ? selectedFiles[idx++] ?? null : null);
    // A <br> the end line goes on after is a break, not that line's filler.
    if (end && range.comparePoint(end, end.childNodes.length) > 0) frag.lastChild.append(spacer());
    const segments = this.segmentsOf(frag, fileOf, this.contentBefore(range), !!start);
    return segments.length ? segments : null;
  }
  pasteHtmlParts(parts) {
    // If an image-only HTML paste (including layout-only whitespace like \n\n between images)
    // replaces a non-collapsed selection, keep its segments (including File objects) and an
    // inert anchor element so the selection rolls back if every pasted image fails/skips.
    const hasText = parts.some((p) => p.text?.trim());
    const active = !hasText ? this.activeRange() : null;
    const batch = { owner: this };
    const cut = active && this.cutBlocks(active);
    let saved = active && this.snapshotRange(active, cut);
    let anchor = null;
    const tentativeNodes = [];
    const placeAnchorBefore = (node) => {
      if (!saved || anchor) return;
      anchor = document.createElement("span");
      anchor.className = "paste-anchor"; anchor.contentEditable = "false"; anchor.hidden = true;
      node.before(anchor);
      this.anchors.set(anchor, batch);
    };
    const queue = [];
    let candidates = 0, capped = false, failed = 0, tooLarge = 0, attachedAny = false;
    for (const part of parts) {
      if (part.text) {
        const node = document.createTextNode(part.text);
        if (saved) tentativeNodes.push(node);
        this.insert(node);
        placeAnchorBefore(node);
        continue;
      }
      const surviving = this.files.size - this.selectedFileCount();
      if (surviving >= this.max || candidates >= MAX_PASTE_CANDIDATES) { capped = true; continue; }
      const job = this.loadingChip(part.src, part.alt);
      job.batch = batch;
      this.insert(job.placeholder);
      placeAnchorBefore(job.placeholder);
      queue.push(job);
      candidates++;
    }
    if (capped) {
      this.error(this.files.size >= this.max
        ? limitMessage(this.max, this.images)
        : `At most ${MAX_PASTE_CANDIDATES} pasted images at once; the rest were not attached.`);
    }
    const rollbackOrClean = (owner) => {
      if (!anchor) return;
      const alive = owner.editor.contains(anchor);
      owner.anchors.delete(anchor);
      this.anchors.delete(anchor);
      if (!attachedAny && saved && alive) {
        // Only remove tentative whitespace nodes that the user hasn't typed into since pasting.
        for (const n of tentativeNodes) if (owner.editor.contains(n) && !n.nodeValue.trim()) n.remove();
        const restored = owner.adopt(saved).flatMap((s) => s.chip ? [s.chip, spacer()] : [document.createTextNode(s.text)]);
        anchor.before(...restored);
        owner.rejoin(cut, restored, anchor);
        anchor.remove();
        anchor = null; saved = null;
        owner.edited();
        return;
      }
      if (alive) anchor.remove();
      anchor = null; saved = null;
      owner.edited();
    };
    if (!queue.length) {
      rollbackOrClean(batch.owner);
      if (tooLarge) this.reportTooLarge(tooLarge);
      if (failed) this.reportPasteFailed(failed);
      return;
    }
    let next = 0, commitAt = 0, inFlight = 0, limitHit = false, reported = false;
    const dropFrom = (start) => {
      for (let i = start; i < queue.length; i++) {
        const item = queue[i], owner = item.owner;
        item.result = null;
        if (owner.pending.has(item.placeholder)) owner.drop(item.placeholder);
      }
    };
    const finishIfDone = () => {
      // A removed chip's download or decode may still be running, but has nothing left to place.
      if (reported || queue.some((job) => job.owner.pending.has(job.placeholder))) return;
      reported = true;
      const owner = batch.owner;
      rollbackOrClean(owner);
      if (limitHit && !capped) owner.error(limitMessage(owner.max, owner.images));
      if (tooLarge) owner.reportTooLarge(tooLarge);
      if (failed) owner.reportPasteFailed(failed);
    };
    // Commit settled jobs strictly in paste order and bound how far downloads/decodes run
    // ahead of commitAt to the remaining attachment slots (at most PASTE_CONCURRENCY).
    const commitInOrder = () => {
      while (commitAt < queue.length && queue[commitAt].settled) {
        const job = queue[commitAt++];
        const owner = job.owner;
        const result = job.result;
        job.result = null;
        if (!owner.pending.has(job.placeholder) || !owner.editor.contains(job.placeholder)) continue;
        if (job.aborted) { owner.pending.delete(job.placeholder); continue; }
        owner.pending.delete(job.placeholder);
        if (job.error) {
          if (job.alt) attachedAny = true;
          owner.failPlaceholder(job);
          if (job.error?.status === 413) tooLarge++; else failed++;
          continue;
        }
        if (result?.skip) { owner.drop(job.placeholder); continue; }
        const file = result?.file;
        if (!file) {
          if (job.alt) attachedAny = true;
          owner.failPlaceholder(job);
          failed++;
          continue;
        }
        if (owner.files.size >= owner.max) {
          limitHit = true;
          owner.drop(job.placeholder);
          dropFrom(commitAt);
          commitAt = queue.length;
          break;
        }
        if (!owner.validFile(file)) { owner.drop(job.placeholder); continue; }
        attachedAny = true;
        job.placeholder.replaceWith(owner.chip(file));
        owner.edited();
        if (owner.files.size >= owner.max && queue.slice(commitAt).some((q) => q.owner.pending.has(q.placeholder))) {
          limitHit = true;
          dropFrom(commitAt);
          commitAt = queue.length;
          break;
        }
      }
    };
    const pump = () => {
      commitInOrder();
      while (next < queue.length && commitAt < queue.length) {
        const job = queue[next];
        if (job.settled) { next++; continue; }
        const owner = job.owner;
        if (!owner.pending.has(job.placeholder) || !owner.editor.contains(job.placeholder)) {
          job.settled = true; next++; commitInOrder(); continue;
        }
        const slots = Math.max(0, owner.max - owner.files.size);
        if (slots === 0) {
          limitHit = true;
          dropFrom(commitAt);
          commitAt = queue.length;
          break;
        }
        const windowSize = Math.min(PASTE_CONCURRENCY, slots);
        if (inFlight >= windowSize || next - commitAt >= windowSize) break;
        next++;
        inFlight++;
        const load = () => owner.fetchImage(job.src, { signal: job.ctl.signal });
        // An embedded image downloads nothing: it waits only for a decode slot (fetchPastedImage).
        (/^data:/i.test(job.src) ? load() : withFetchSlot(job.ctl.signal, load)).then(
          (res) => { job.result = res; },
          (err) => { if (job.ctl.signal.aborted) job.aborted = true; else job.error = err; },
        ).finally(() => {
          inFlight--;
          job.settled = true;
          pump();
        });
      }
      finishIfDone();
    };
    // Once the last chip is removed Send is open, so the replaced selection must be back by then.
    // A microtask later, as the removal itself is still under way.
    for (const job of queue) job.ctl.signal.addEventListener("abort", () => queueMicrotask(finishIfDone), { once: true });
    pump();
  }
  reportTooLarge(count) {
    this.error(count === 1 ? "A pasted image was too large; not attached." : `${count} pasted images were too large; not attached.`);
  }
  failPlaceholder({ placeholder, alt }) {
    if (alt) placeholder.before(document.createTextNode(alt));
    this.drop(placeholder);
  }
  reportPasteFailed(count) {
    this.error(count === 1
      ? "Could not load 1 pasted image (copy it directly if it needs sign-in)."
      : `Could not load ${count} pasted images (copy them directly if they need sign-in).`);
  }
  // A chip owned by this composer: an image's thumbnail, or a file's name. Its remove
  // handlers update this draft.
  chip(file) {
    const image = file.type.startsWith("image/"), name = file.name || (image ? "Image" : "File");
    const chip = document.createElement(image ? "img" : "span");
    chip.className = image ? "attach-chip" : "attach-chip file"; chip.contentEditable = "false"; chip.draggable = false;
    if (image) { chip.src = URL.createObjectURL(file); chip.alt = name; } else chip.textContent = name;
    chip.tabIndex = 0; chip.setAttribute("role", "button");
    chip.setAttribute("aria-label", `Remove ${name}`); chip.title = `Remove ${name}`;
    const remove = () => {
      if (this.editor.contentEditable !== "true") return;
      this.editor.focus({ preventScroll: true }); this.drop(chip);
    };
    chip.onclick = remove;
    chip.onkeydown = (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); event.stopPropagation(); remove(); }
    };
    this.files.set(chip, file);
    return chip;
  }
  // Take another composer's draft (including any in-flight loading chips) onto the end of
  // this one, in order, without disturbing this composer's own loading chips.
  append(other) {
    const transfer = (node) => {
      for (const child of [...node.childNodes]) {
        if (other.files.has(child)) {
          const file = other.files.get(child);
          URL.revokeObjectURL(child.src);
          other.files.delete(child);
          child.replaceWith(this.chip(file));
        } else if (other.pending.has(child)) {
          const job = other.pending.get(child);
          other.pending.delete(child);
          this.bindPendingChip(child, job);
        } else {
          transfer(child);
        }
      }
    };
    transfer(other.editor);
    for (const [a, batch] of other.anchors) {
      other.anchors.delete(a);
      batch.owner = this;
      this.anchors.set(a, batch);
    }
    this.editor.append(...other.editor.childNodes);
    other.editor.replaceChildren();
    this.edited();
  }
  // Put restored segments ahead of whatever was typed or is still loading since Send.
  prepend(segments) {
    if (!segments.length) return;
    const hasCurrent = this.segments().length || this.pending.size;
    const nodes = this.adopt(segments).flatMap((s) => s.chip ? [s.chip, spacer()] : [document.createTextNode(s.text)]);
    let first = this.editor.firstChild;
    while (first?.nodeType === Node.TEXT_NODE && !first.nodeValue.replace(ZW, "")) first = first.nextSibling;
    if (hasCurrent && first?.nodeName !== "DIV") nodes.push(document.createTextNode("\n"));
    this.editor.prepend(...nodes);
    this.edited();
  }
  // Segments taken from elsewhere (another draft, or this one's own unsent ones after it
  // was cleared) with fresh chips of this composer's own, ready for replace().
  adopt(segments) { return segments.map((s) => s.file ? { chip: this.chip(s.file) } : s); }
  // The containers whose last <br> is filler: it draws no line.
  block(node) { return node === this.editor || node.nodeName === "DIV"; }
  segments() { return this.segmentsOf(this.editor, (node) => this.files.get(node)); }
  segmentsOf(root, fileOf, initialStarted = false, skipFirstDiv = false) {
    const segments = [];
    let text = "", started = initialStarted, pending = 0;
    const flush = () => { if (text) { segments.push({ text }); text = ""; } };
    const content = () => { text += "\n".repeat(pending); pending = 0; started = true; };
    const walk = (node) => {
      [...node.childNodes].forEach((child, index, children) => {
        const value = child.nodeType === Node.TEXT_NODE && child.nodeValue.replace(ZW, "");
        const file = !value && fileOf(child);
        if (value) { content(); text += value; }
        else if (file) { content(); flush(); segments.push({ file, chip: child }); }
        else if (this.pending.has(child) || child.className?.includes("loading") || child.className === "paste-anchor") return;
        else if (child.nodeName === "BR") {
          const filler = this.block(node) && index === children.length - 1;
          if (started && !filler) pending++;
        } else {
          const partialWrapper = skipFirstDiv && node === root && index === 0;
          if (child.nodeName === "DIV" && started && !partialWrapper) pending++;
          walk(child);
        }
      });
    };
    walk(root); text += "\n".repeat(pending); flush();
    return segments;
  }
  replace(segments) {
    this.editor.replaceChildren(...segments.flatMap((s) => s.chip ? [s.chip, spacer()] : [document.createTextNode(s.text)]));
    this.edited();
  }
}

// Enter sends, Shift+Enter is a newline, and mid-composition Enter (IME) commits the
// candidate word. Delegated from the form, so it only acts on the editor it names: a
// keyboard user pressing Enter on the attach button gets the file picker, not a send.
export function enterSubmits(form, isEditor) {
  form.addEventListener("keydown", (event) => {
    if (!isEditor(event.target) || event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    form.requestSubmit();
  });
}

// The attach button and its hidden file input. `target` names the composer a picked file
// belongs to, or null; it is asked again when the file arrives, and a pick that no longer
// has the same target (the user switched panes, a send started) is dropped. The caret is
// saved on pointerdown, before the picker blurs the editor, so the chip lands where it was.
export function bindAttach(button, input, target) {
  let picking = null;
  button.onpointerdown = () => target()?.saveCaret();
  button.onclick = () => { picking = target(); input.click(); };
  input.onchange = () => { if (picking && picking === target()) picking.attachMany([...input.files]); input.value = ""; };
}

// A page's selected text as the one line a message quotes it by, "" for none: the page is
// anyone's words on their way to a terminal, so no control character goes, and the invisible
// ones that hide or reorder text (soft hyphen, zero-width space, bidi controls) are dropped.
// A long one is cut first, and every cut is on whole characters as seen (an emoji sequence).
const graphemes = (text) => Array.from(new Intl.Segmenter().segment(text), (g) => g.segment);
export function quoteOf(selected, max = 280) {
  const raw = String(selected), bounded = raw.length > 4 * max, head = bounded ? graphemes(raw.slice(0, 4 * max)).slice(0, -1).join("") : raw;
  const kept = head.replace(/[\u00ad\u061c\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]/gu, "");
  const line = graphemes(kept.replace(/[\s\p{Cc}]+/gu, " ").trim()), cut = line.length > max || bounded;
  return line.length ? `"${cut ? `${line.slice(0, max).join("").trimEnd()}…` : line.join("")}" ` : "";
}

export function tooManyFiles(segments, max = MAX_FILES) {
  const count = segments.filter((s) => s.file).length;
  if (count <= max) return "";
  const extra = count - max;
  return `Too many attachments (${count}; max ${max}). Remove ${extra} to send.`;
}

// Why a Send can't go now, or "" when it can: one answer for both the greyed look and what
// a tap on it says. A greyed Send with no reason left the user relaunching the app to learn
// it was waiting on a send that would never finish.
export function sendBlock({ sending, loading = false, available = true, online = true, secret = false, empty, tooMany = "" }) {
  if (sending) return "Still sending the last message…";
  if (loading) return "Loading pasted image…";
  if (!available) return online ? "This pane is not available right now." : "Reconnecting to tmux-rc…";
  if (tooMany) return tooMany;
  return empty ? (secret ? "Type the password first." : "Nothing to send yet.") : "";
}
// Grey `button` for `why` ("" clears it). Not `disabled`, which swallows the tap that should
// explain it: app.js answers a tap on a greyed button with its reason.
export function block(button, why) {
  button.setAttribute("aria-disabled", String(!!why));
  button.dataset.why = why;
}
// The draft as a compose form. The tunnel in front of the daemon carries about 7 MB a
// request, so each file goes ahead in slices through `post(id, slice)`, and the form
// carries only its name and type, after the `upload` id the daemon finds its bytes under.
export const SLICE = 4 * 2 ** 20;
// 32 random hex digits. getRandomValues, unlike randomUUID, needs no secure context (the
// daemon's plain-HTTP LAN address).
export const randomHex = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
export async function draftForm(segments, post) {
  const form = new FormData();
  for (const { file, text } of segments) {
    if (!file) { form.append("text", text); continue; }
    const id = randomHex();
    let at = 0;
    do await post(id, file.slice(at, at += SLICE)); while (at < file.size); // an empty file is one empty slice
    form.append("upload", id);
    form.append("file", new File([], file.name, { type: file.type }));
  }
  return form;
}
