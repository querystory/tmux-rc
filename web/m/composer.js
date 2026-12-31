import MarkdownIt from "./vendor/markdown-it.mjs";

// Ordered text/file model: what is sent is the draft in the order it was typed.
// A U+200B spacer follows every file to hold the caret after it (see insert()). Every
// U+200B is dropped from what is sent: it is invisible, so a draft that kept the user's own
// could not show it, and the spacer survives typing, copy and paste where no marker could.
const ZW = /\u200B/g;
const spacer = () => document.createTextNode("\u200B");
export const MAX_FILES = 16; // matches server.py request.form(max_files=16)
const MAX_FILE_BYTES = 50 * 2 ** 20;
const MAX_PIXELS = 40_000_000; // matches fetch_image.py
const PASTE_CONCURRENCY = 4;
const PASTE_CANDIDATES = 64; // images one paste may try, some of them trackers to skip
const FETCH_TIMEOUT_MS = 15000;
const PASTE_DEADLINE_MS = 60000; // a paste's images, one after another when slots are short
const MIME_EXT = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif" };
const normMime = (raw) => { const m = (raw || "").split(";")[0].trim().toLowerCase(); return m === "image/jpg" ? "image/jpeg" : m; };
const httpErr = (msg, status) => Object.assign(new Error(msg), status ? { status } : null);
// Shared concurrency gates across pastes: bounds daemon fetches and serializes image measuring.
function semaphore(limit) {
  let active = 0; const wait = [];
  const release = () => {
    active--;
    while (wait.length) {
      const next = wait.shift();
      next.signal?.removeEventListener("abort", next.onAbort);
      if (!next.signal?.aborted) { active++; next.resolve(); return; }
    }
  };
  return async (fn, signal) => {
    if (signal?.aborted) throw httpErr("aborted");
    if (active < limit) active++;
    else {
      await new Promise((resolve, reject) => {
        const entry = { resolve, signal, onAbort: () => {
          const i = wait.indexOf(entry);
          if (i >= 0) { wait.splice(i, 1); reject(httpErr("aborted")); }
        } };
        signal?.addEventListener("abort", entry.onAbort, { once: true });
        wait.push(entry);
      });
    }
    try {
      if (signal?.aborted) throw httpErr("aborted");
      return await fn();
    } finally { release(); }
  };
}
const downloadGate = semaphore(PASTE_CONCURRENCY);
const decodeGate = semaphore(1);

function imageName(src, mime) {
  try {
    const seg = decodeURIComponent(new URL(src).pathname.split("/").pop() || "");
    if (/^[\w.-]{1,80}$/.test(seg) && /\.[a-z0-9]{2,5}$/i.test(seg)) return seg;
  } catch {}
  return `pasted.${MIME_EXT[mime] || "png"}`;
}
function withTimeout(signal, ms) {
  const ctl = new AbortController(), onAbort = () => ctl.abort(signal?.reason);
  if (signal?.aborted) ctl.abort(signal.reason); else signal?.addEventListener("abort", onAbort, { once: true });
  const timer = setTimeout(() => ctl.abort(new Error("timed out")), ms);
  return { signal: ctl.signal, done: () => { clearTimeout(timer); signal?.removeEventListener("abort", onAbort); } };
}
const LEGACY_NO_SEMI = new Set("amp AMP lt LT gt GT quot QUOT copy COPY reg REG nbsp iexcl cent pound curren yen brvbar sect uml ordf laquo not shy macr deg plusmn sup2 sup3 acute micro para middot cedil sup1 ordm raquo frac14 frac12 frac34 iquest Agrave Aacute Acirc Atilde Auml Aring AElig Ccedil Egrave Eacute Ecirc Euml Igrave Iacute Icirc Iuml ETH Ntilde Ograve Oacute Ocirc Otilde Ouml times Oslash Ugrave Uacute Ucirc Uuml Yacute THORN szlig agrave aacute acirc atilde auml aring aelig ccedil egrave eacute ecirc euml igrave iacute icirc iuml eth ntilde ograve oacute ocirc otilde ouml divide oslash ugrave uacute ucirc uuml yacute thorn yuml".split(" "));
let _unescape = null;
function decodeAttrRefs(s) {
  if (!s.includes("&")) return s;
  if (!_unescape && typeof MarkdownIt === "function") _unescape = new MarkdownIt().utils.unescapeAll;
  return s.replace(/&(#x[0-9a-f]+|#\d+|[a-z][a-z0-9]*)(;?)/gi, (full, body, semi, offset) => {
    if (body[0] === "#") {
      const code = body[1]?.toLowerCase() === "x" ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
      return code > 0 && code <= 0x10ffff && (code < 0xd800 || code > 0xdfff) ? String.fromCodePoint(code) : "\uFFFD";
    }
    if (!_unescape) return full;
    if (semi) return _unescape(full);
    return s[offset + full.length] !== "=" && LEGACY_NO_SEMI.has(body) ? _unescape(`&${body};`) : full;
  });
}
function compactImgTag(tag, stash) {
  let i = 4, out = tag.slice(0, 4);
  while (i < tag.length) {
    const ws = i;
    while (i < tag.length && /[\s/]/.test(tag[i])) i++;
    if (i >= tag.length || tag[i] === ">") { out += tag.slice(ws); break; }
    const ns = i;
    while (i < tag.length && !/[\s=/>"'`]/.test(tag[i])) i++;
    if (i === ns) { out += tag.slice(ws, ++i); continue; }
    const name = tag.slice(ns, i).toLowerCase();
    while (i < tag.length && /\s/.test(tag[i])) i++;
    if (tag[i] !== "=") { out += tag.slice(ws, i); continue; }
    i++;
    while (i < tag.length && /\s/.test(tag[i])) i++;
    const q = tag[i] === '"' || tag[i] === "'" ? tag[i++] : "";
    const vs = i;
    while (i < tag.length && (q ? tag[i] !== q : !/[\s>]/.test(tag[i]))) i++;
    const raw = tag.slice(vs, i);
    const decoded = name === "src" && raw.length > 1024 ? decodeAttrRefs(raw).trim() : "";
    if (decoded && /^data:image\/(?:png|jpeg|jpg|webp|gif)[;,]/i.test(decoded)) {
      out += tag.slice(ws, vs) + stash(decoded) + (q && tag[i] === q ? tag[i++] : "");
    } else {
      if (q && tag[i] === q) i++;
      out += tag.slice(ws, i);
    }
  }
  return out;
}
function compactDataUrls(html) {
  // Linear scan on the original string (avoids regex stack limits and case-folding offset shifts).
  const dataUrls = [], out = [], imgTag = /<img(?=[\s/>])/gi;
  const stash = (url) => { const t = `data:image/png;base64,__DATA_${dataUrls.length}__`; dataUrls.push(url); return t; };
  let pos = 0;
  while (pos < html.length) {
    imgTag.lastIndex = pos;
    const match = imgTag.exec(html);
    if (!match) { out.push(html.slice(pos)); break; }
    const start = match.index;
    out.push(html.slice(pos, start));
    let i = start + 4, quote = "";
    while (i < html.length) {
      const ch = html[i++];
      if (quote) { if (ch === quote) quote = ""; }
      else if (ch === '"' || ch === "'") quote = ch;
      else if (ch === ">") break;
    }
    out.push(compactImgTag(html.slice(start, i), stash));
    pos = i;
  }
  return { compact: out.join(""), dataUrls };
}
export async function parsePasteHtml(html, { includeTextOnly = false, signal, fetchImpl = fetch, timeout = FETCH_TIMEOUT_MS } = {}) {
  const { compact, dataUrls } = compactDataUrls(html);
  const req = withTimeout(signal, timeout);
  try {
    const res = await fetchImpl("/api/parse-paste", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ html: compact, include_text_only: includeTextOnly }), signal: req.signal,
    });
    if (!res.ok) { await res.body?.cancel?.().catch(() => {}); throw httpErr(`HTTP ${res.status}`, res.status); }
    const body = await res.json();
    if (!Array.isArray(body?.parts) || !body.parts.length) return null;
    for (const p of body.parts) {
      const m = p.src?.match(/^data:image\/png;base64,__DATA_(\d+)__$/);
      if (m && dataUrls[Number(m[1])]) p.src = dataUrls[Number(m[1])];
    }
    return body.parts;
  } finally { req.done(); }
}
// An <img> knows its size from the header; its pixels are decoded only once it is drawn.
// It stops when cancelled or past its deadline, and lets go of the image either way.
async function measureImage(blob, signal, timeout = FETCH_TIMEOUT_MS) {
  if (typeof Image !== "function") return null;
  return decodeGate(async () => {
    const img = new Image(), url = URL.createObjectURL(blob);
    let timer, onAbort;
    try {
      await new Promise((resolve, reject) => {
        img.onload = resolve; img.onerror = () => reject(httpErr("invalid image"));
        signal?.addEventListener("abort", onAbort = () => reject(httpErr("aborted")), { once: true });
        timer = setTimeout(() => reject(httpErr("timed out")), timeout);
        img.src = url;
      });
      return { w: img.naturalWidth, h: img.naturalHeight };
    } finally { // stop a load still running before the slot passes on
      clearTimeout(timer); signal?.removeEventListener("abort", onAbort);
      img.onload = img.onerror = null; img.removeAttribute?.("src"); URL.revokeObjectURL(url);
    }
  }, signal);
}
// Whether to skip an image as a tracking pixel; one too big to draw safely is refused.
function isTracker(dims) {
  if (dims && dims.w * dims.h > MAX_PIXELS) throw httpErr("image too large", 413);
  return !!dims && (dims.w <= 2 || dims.h <= 2);
}
async function readBoundedBlob(res, maxBytes, type = "") {
  if (Number(res.headers?.get?.("content-length") || 0) > maxBytes) {
    await res.body?.cancel?.().catch(() => {}); throw httpErr("image too large", 413);
  }
  if (!res.body?.getReader) {
    const blob = await res.blob();
    if (blob.size > maxBytes) throw httpErr("image too large", 413);
    return blob;
  }
  const reader = res.body.getReader(), chunks = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) { await reader.cancel().catch(() => {}); throw httpErr("image too large", 413); }
      chunks.push(value);
    }
  } finally { reader.releaseLock?.(); }
  return new Blob(chunks, { type });
}
function decodeDataBlob(src, maxBytes) {
  const comma = src.indexOf(",");
  if (comma < 0) throw httpErr("invalid data image");
  const meta = src.slice(5, comma).split(";").map((s) => s.trim().toLowerCase());
  const mime = normMime(meta[0]);
  if (!MIME_EXT[mime]) throw httpErr("unsupported image type");
  const payload = src.slice(comma + 1), isB64 = meta.slice(1).includes("base64");
  const unescape = (s) => s.replace(/%([0-9a-f]{2})/gi, (_, h) => String.fromCharCode(parseInt(h, 16)));
  if (isB64) {
    let chars = 0, pad = 0;
    for (let i = 0; i < payload.length; i++) {
      let c = payload.charCodeAt(i);
      if (c === 37 && /^[0-9a-f]{2}$/i.test(payload.slice(i + 1, i + 3))) { c = parseInt(payload.slice(i + 1, i + 3), 16); i += 2; }
      if (c === 32 || (c >= 9 && c <= 13)) continue;
      if (c === 61) pad++;
      if (++chars && Math.floor((chars * 3) / 4) - pad > maxBytes) throw httpErr("image too large", 413);
    }
    const raw = atob((payload.includes("%") ? unescape(payload) : payload).replace(/\s+/g, ""));
    if (!raw.length || raw.length > maxBytes) throw httpErr(raw.length ? "image too large" : "invalid data image", raw.length ? 413 : 0);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    return { blob: new Blob([bytes], { type: mime }), mime };
  }
  let count = 0;
  for (let i = 0; i < payload.length; ) {
    if (payload.charCodeAt(i) === 37 && /^[0-9a-f]{2}$/i.test(payload.slice(i + 1, i + 3))) {
      count++; i += 3;
    } else {
      const cp = payload.codePointAt(i);
      count += cp < 0x80 ? 1 : cp < 0x800 ? 2 : cp < 0x10000 ? 3 : 4;
      i += cp > 0xffff ? 2 : 1;
    }
    if (count > maxBytes) throw httpErr("image too large", 413);
  }
  if (!count) throw httpErr("invalid data image");
  const bytes = new Uint8Array(count), enc = new TextEncoder();
  for (let i = 0, w = 0; i < payload.length; ) {
    if (payload.charCodeAt(i) === 37 && /^[0-9a-f]{2}$/i.test(payload.slice(i + 1, i + 3))) {
      bytes[w++] = parseInt(payload.slice(i + 1, i + 3), 16); i += 3;
    } else {
      const cp = payload.codePointAt(i), step = cp > 0xffff ? 2 : 1;
      if (cp < 0x80) bytes[w++] = cp;
      else w += enc.encodeInto(payload.slice(i, i + step), bytes.subarray(w)).written;
      i += step;
    }
  }
  return { blob: new Blob([bytes], { type: mime }), mime };
}
export async function fetchPastedImage(src, { signal, fetchImpl = fetch, origin = globalThis.location?.origin || "", maxBytes = MAX_FILE_BYTES, timeout = FETCH_TIMEOUT_MS, measure = measureImage } = {}) {
  if (/^data:/i.test(src)) {
    const { blob, mime } = decodeDataBlob(src, maxBytes);
    if (isTracker(await measure(blob, signal, timeout))) return { skip: true };
    return { file: new File([blob], imageName(src, mime), { type: mime }) };
  }
  let direct = false;
  try { direct = !!(origin && (src.startsWith(`blob:${origin}/`) || new URL(src).origin === origin)); } catch {}
  const req = withTimeout(signal, timeout);
  try {
    const res = direct
      ? await fetchImpl(src, { credentials: "same-origin", signal: req.signal })
      : await fetchImpl("/api/fetch-image", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url: src.split("#", 1)[0] }), signal: req.signal,
        });
    if (!res.ok) {
      let detail = null;
      if ((res.headers?.get?.("content-type") || "").toLowerCase().includes("application/json")) {
        try { detail = JSON.parse(await (await readBoundedBlob(res, 4096, "application/json")).text())?.detail || null; } catch {}
      } else { await res.body?.cancel?.().catch(() => {}); }
      throw httpErr(typeof detail === "string" ? detail : `HTTP ${res.status}`, res.status);
    }
    const w = Number(res.headers?.get?.("x-image-width") || 0), h = Number(res.headers?.get?.("x-image-height") || 0);
    if ((w > 0 && w <= 2) || (h > 0 && h <= 2)) { await res.body?.cancel?.().catch(() => {}); return { skip: true }; }
    const headerMime = normMime(res.headers?.get?.("content-type"));
    if (headerMime && !MIME_EXT[headerMime]) { await res.body?.cancel?.().catch(() => {}); throw httpErr("unsupported image type"); }
    const blob = await readBoundedBlob(res, maxBytes, headerMime);
    const mime = headerMime || normMime(blob.type);
    if (!MIME_EXT[mime]) throw httpErr("unsupported image type");
    if ((!w || !h) && isTracker(await measure(blob, req.signal))) return { skip: true };
    return { file: new File([blob], imageName(src, mime), { type: mime }) };
  } finally { req.done(); }
}
function clipboardImages(data) {
  const direct = [...(data?.files || [])].filter((file) => file?.type?.startsWith("image/"));
  if (direct.length) return direct;
  return [...(data?.items || [])]
    .filter((item) => item.kind === "file" && item.type?.startsWith("image/"))
    .map((item) => item.getAsFile?.()).filter(Boolean);
}
// The composer a loading job now belongs to, taking the job off its list; null once its chip is gone.
function settle({ owner, placeholder }) {
  if (!owner.pending.has(placeholder) || !owner.editor.contains(placeholder)) return null;
  owner.pending.delete(placeholder);
  return owner;
}
const limitMessage = (max, images) => `At most ${max} ${images ? "images" : "files"}; the rest were not attached.`;
export class Composer {
  // The Live chat (/live-chat.js) reuses this editor under its own id and label.
  constructor(changed, error, { id = "reply", label = "Message this pane", max = MAX_FILES, images = false } = {}) {
    this.changed = changed;
    this.error = error;
    this.max = max; // files one draft may hold (16 for panes, matching server.py; 4 for chat)
    this.images = images; // only images (the chat sends them to the model inline); a pane takes any file
    this.files = new Map();
    this.pending = new Map(); // loading placeholder chip -> { ctl, owner, placeholder, src, alt, reservesSlot }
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
    const pad = (chip) => {
      // WebKit has no caret position after a non-editable chip that ends its block (iOS drew
      // the caret outside the box), so give it a filler <br> to sit before.
      if (this.block(chip.parentNode) && !chip.nextElementSibling && !chip.nextSibling?.nodeValue) {
        chip.parentNode.append(document.createElement("br"));
      }
    };
    for (const [chip] of this.files) {
      if (!this.editor.contains(chip)) { URL.revokeObjectURL(chip.src); this.files.delete(chip); } else pad(chip);
    }
    for (const [chip, job] of this.pending) {
      if (!this.editor.contains(chip)) { job.ctl.abort(); this.pending.delete(chip); } else pad(chip);
    }
    if (!this.segments().length && !this.pending.size) this.editor.replaceChildren();
    this.changed();
  }
  saveCaret() {
    const selection = window.getSelection();
    this.caret = selection?.rangeCount && this.editor.contains(selection.anchorNode)
      ? selection.getRangeAt(0).cloneRange() : null;
  }
  // Where an insert goes: the saved caret, else the editor's own selection, else null.
  target() {
    if (this.caret && this.editor.contains(this.caret.startContainer)) return this.caret;
    const selection = globalThis.getSelection?.(); // none where a test drives attach() without a page
    return selection?.rangeCount && this.editor.contains(selection.anchorNode) ? selection.getRangeAt(0) : null;
  }
  insert(node) {
    this.editor.focus({ preventScroll: true });
    const selection = window.getSelection();
    let range = this.target();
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
  // Files held, counting images loading into a slot they reserved, but not those in `except`.
  taken(except = null) {
    const kept = (chip) => !except || except.collapsed || !except.intersectsNode(chip);
    let n = 0;
    for (const [chip] of this.files) if (kept(chip)) n++;
    for (const [chip, job] of this.pending) if (job.reservesSlot && kept(chip)) n++;
    return n;
  }
  // Whether one more file is refused: chips in the selection it will replace do not count.
  full() { return this.taken(this.target()) >= this.max; }
  // A multi-select or multi-paste: attach in order what fits under `max`, and say so
  // for the rest, rather than dropping them silently.
  attachMany(files) {
    for (const file of files) if (!this.attach(file) && this.full()) return;
  }
  validFile(file) {
    if (!file || this.editor.contentEditable !== "true") return false;
    if (this.images && !/^image\/(png|jpeg|webp|gif)$/.test(file.type)) { this.error("Choose a PNG, JPEG, WebP, or GIF."); return false; }
    if (file.size > MAX_FILE_BYTES) { this.error(`${file.name || "That file"} is over 50 MB; not attached.`); return false; }
    return true;
  }
  attach(file) {
    if (this.full()) { this.error(limitMessage(this.max, this.images)); return false; }
    if (!this.validFile(file)) return false;
    this.insert(this.chip(file));
    return true;
  }
  bindRemove(chip) {
    const remove = () => { if (this.editor.contentEditable === "true") { this.editor.focus({ preventScroll: true }); this.drop(chip); } };
    chip.onclick = remove;
    chip.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); e.stopPropagation(); remove(); } };
  }
  loadingChip(label = "Loading image…", extra = {}) {
    const chip = document.createElement("span");
    chip.className = "attach-chip file loading"; chip.contentEditable = "false"; chip.draggable = false;
    chip.textContent = label; chip.tabIndex = 0; chip.setAttribute("role", "button");
    chip.setAttribute("aria-label", `Cancel ${label.toLowerCase()}`); chip.title = `Cancel ${label.toLowerCase()}`;
    const job = { ctl: new AbortController(), owner: this, placeholder: chip, ...extra };
    this.bindRemove(chip); this.pending.set(chip, job);
    return job;
  }
  parseWithPlaceholder(html, opts, onParts, fallback) {
    const job = this.loadingChip("Pasting…", { started: Date.now() });
    this.insert(job.placeholder);
    parsePasteHtml(html, { ...opts, signal: job.ctl.signal }).then(
      (parts) => {
        const owner = settle(job);
        if (owner && parts?.length) onParts(owner, job.placeholder, parts, job.started);
        else if (owner) fallback(owner, job.placeholder);
      },
      (err) => {
        const owner = settle(job);
        if (!owner) return;
        fallback(owner, job.placeholder);
        owner.error(`Some of that paste could not be read${err?.status === 413 ? " (too large)" : ""}. Paste again, or copy its images one at a time.`);
      },
    );
  }
  paste(data) {
    if (!data) return;
    const files = clipboardImages(data), html = data.getData?.("text/html") || "", plain = data.getData?.("text/plain") || "";
    if (files.length) {
      if (plain.trim()) {
        if (!(files.length === 1 && plain.trim() === files[0].name)) this.insert(document.createTextNode(plain));
      } else if (html) {
        this.parseWithPlaceholder(html, { includeTextOnly: true }, (owner, anchor, parts) => {
          const cap = parts.filter((p) => p.text).map((p) => p.text).join("");
          if (cap.trim() && !(files.length === 1 && cap.trim() === files[0].name)) anchor.before(document.createTextNode(cap));
          owner.drop(anchor);
        }, (owner, anchor) => owner.drop(anchor));
      }
      this.attachMany(files);
      return;
    }
    if (html && /<img\b/i.test(html)) {
      // With no plain text to fall back on, the HTML's own text is kept even if no image is usable.
      this.parseWithPlaceholder(html, { includeTextOnly: !plain }, (owner, anchor, parts, started) => owner.pasteHtmlParts(parts, anchor, started), (owner, anchor) => {
        if (plain) anchor.before(document.createTextNode(plain));
        owner.drop(anchor);
      });
      return;
    }
    this.insert(document.createTextNode(plain));
  }
  // Insert ordered text and loading chips. The first images that fit reserve the free slots,
  // so paste order holds; the rest wait for a slot that a tracker or a failed image gives up.
  pasteHtmlParts(parts, anchor, started = Date.now()) {
    const waiting = [], nodes = [];
    let capped = false;
    for (const part of parts) {
      if (part.text) { nodes.push(document.createTextNode(part.text)); continue; }
      if (waiting.length >= PASTE_CANDIDATES) { capped = true; continue; }
      const job = this.loadingChip("Loading image…", { src: part.src, alt: part.alt });
      nodes.push(job.placeholder, spacer()); waiting.push(job);
    }
    const sel = window.getSelection?.(), after = anchor.nextSibling;
    const atAnchor = !!(sel?.isCollapsed && document.activeElement === this.editor
      && ((after?.nodeType === Node.TEXT_NODE && after.nodeValue === "\u200B" && sel.anchorNode === after && sel.anchorOffset <= 1)
        || (sel.anchorNode === anchor.parentNode && anchor.parentNode.childNodes[sel.anchorOffset - 1] === anchor)));
    for (const node of nodes) anchor.before(node); // one at a time: a huge paste would overflow a spread
    this.drop(anchor);
    if (nodes.length && atAnchor) {
      const last = nodes[nodes.length - 1], range = document.createRange();
      if (last.nodeType === Node.TEXT_NODE && last.nodeValue === "\u200B") range.setStart(last, 1); else range.setStartAfter(last);
      range.collapse(true); sel.removeAllRanges(); sel.addRange(range);
    }
    if (!waiting.length) return;
    const lastJob = waiting[waiting.length - 1]; // its owner is this composer, or the one the draft moved to
    let failed = 0, tooLarge = 0, late = 0;
    // An image left out leaves its alt text; one the user cancelled (its chip removed) leaves nothing.
    const leave = (owner, job) => { if (job.alt) job.placeholder.before(document.createTextNode(job.alt)); owner.drop(job.placeholder); };
    // No paste keeps Send waiting past its minute from the paste: what is still loading or queued then is left out.
    const jobs = [...waiting], timer = setTimeout(() => {
      for (const job of jobs) { const owner = settle(job); if (owner) { late++; job.ctl.abort(); leave(owner, job); } }
    }, started + PASTE_DEADLINE_MS - Date.now());
    const loadOne = (job) => downloadGate(async () => {
      let res, err;
      try { res = await fetchPastedImage(job.src, { signal: job.ctl.signal }); } catch (e) { err = e; }
      const owner = !job.ctl.signal.aborted && settle(job);
      if (!owner) return;
      if (res?.file && owner.validFile(res.file)) { job.placeholder.replaceWith(owner.chip(res.file)); owner.edited(); return; }
      if (res) return owner.drop(job.placeholder); // a tracker, or a file validFile() refused
      if (err?.status === 413) tooLarge++; else failed++;
      leave(owner, job);
    }, job.ctl.signal).catch(() => {});
    const fill = () => {
      const started = [];
      while (waiting.length) {
        const job = waiting[0], { owner } = job;
        if (owner.pending.has(job.placeholder)) {
          if (owner.taken() >= owner.max) break;
          job.reservesSlot = true; started.push(loadOne(job).then(fill));
        }
        waiting.shift();
      }
      return Promise.all(started);
    };
    // One notice for the whole paste: each kind of image left out, and why.
    fill().then(() => {
      clearTimeout(timer);
      const { owner } = lastJob;
      let over = 0;
      for (const job of waiting) if (job.owner.pending.has(job.placeholder)) { over++; leave(job.owner, job); }
      const count = (n, one, many) => n === 1 ? one : many.replace("#", n);
      const why = [
        over && limitMessage(owner.max, owner.images),
        capped && `Only the first ${PASTE_CANDIDATES} images of a paste are tried; paste a smaller selection for the rest.`,
        late && count(late, "A pasted image took too long; not attached.", "# pasted images took too long; not attached."),
        tooLarge && count(tooLarge, "A pasted image was too large; not attached.", "# pasted images were too large; not attached."),
        failed && count(failed, "Could not load 1 pasted image (copy it directly if it needs sign-in).", "Could not load # pasted images (copy them directly if they need sign-in)."),
      ].filter(Boolean).join(" ");
      if (why) owner.error(why);
    });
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
    this.bindRemove(chip);
    this.files.set(chip, file);
    return chip;
  }
  // Take another composer's draft (including any in-flight loading chips) onto the end of
  // this one, in order, without disturbing this composer's own loading chips.
  append(other) {
    const transfer = (node) => {
      for (const child of [...node.childNodes]) {
        if (other.files.has(child)) {
          const file = other.files.get(child); URL.revokeObjectURL(child.src); other.files.delete(child);
          child.replaceWith(this.chip(file));
        } else if (other.pending.has(child)) {
          const job = other.pending.get(child); other.pending.delete(child);
          job.owner = this; this.bindRemove(child); this.pending.set(child, job);
        } else transfer(child);
      }
    };
    transfer(other.editor);
    for (const node of [...other.editor.childNodes]) this.editor.append(node); // a spread of a huge draft would overflow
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
  segments() {
    const segments = [];
    let text = "", started = false, pending = 0;
    const flush = () => { if (text) { segments.push({ text }); text = ""; } };
    const content = () => { text += "\n".repeat(pending); pending = 0; started = true; };
    const walk = (node) => {
      [...node.childNodes].forEach((child, index, children) => {
        const value = child.nodeType === Node.TEXT_NODE && child.nodeValue.replace(ZW, "");
        const file = !value && this.files.get(child);
        if (value) { content(); text += value; }
        else if (file) { content(); flush(); segments.push({ file, chip: child }); }
        else if (this.pending.has(child)) return;
        else if (child.nodeName === "BR") {
          const filler = this.block(node) && index === children.length - 1;
          if (started && !filler) pending++;
        } else {
          if (child.nodeName === "DIV" && started) pending++;
          walk(child);
        }
      });
    };
    walk(this.editor); text += "\n".repeat(pending); flush();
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
  return `Too many attachments (${count}; max ${max}). Remove ${count - max} to send.`;
}

// Why a Send can't go now, or "" when it can: one answer for both the greyed look and what
// a tap on it says. A greyed Send with no reason left the user relaunching the app to learn
// it was waiting on a send that would never finish.
export function sendBlock({ sending, pane, loading = false, available = true, online = true, secret = false, empty, tooMany = "" }) {
  if (sending?.has(pane)) return "Still sending the last message…";
  if (loading) return "Loading pasted image…";
  if (!available) return online ? "This pane is not available right now." : "Reconnecting to tmux-rc…";
  if (tooMany) return tooMany;
  return empty ? (secret ? "Type the password first." : "Nothing to send yet.") : "";
}
// Grey `button` for `why` ("" clears it). Not `disabled`, which swallows the tap that should
// explain it: app.js answers a tap on a greyed button with its reason. A Send given `busy`
// spins instead while its message is in flight (style.css), and says "Sending" to a screen reader.
export function block(button, why, busy) {
  button.setAttribute("aria-disabled", String(!!why));
  button.dataset.why = why;
  if (busy === undefined) return;
  button.dataset.label ??= button.getAttribute("aria-label");
  button.setAttribute("aria-busy", String(busy));
  button.setAttribute("aria-label", busy ? "Sending" : button.dataset.label);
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
