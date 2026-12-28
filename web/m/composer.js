// Ordered text/file model: what is sent is the draft in the order it was typed.
// A U+200B spacer follows every file to hold the caret after it (see insert()). Every
// U+200B is dropped from what is sent: it is invisible, so a draft that kept the user's own
// could not show it, and the spacer survives typing, copy and paste where no marker could.
const ZW = /​/g;
const spacer = () => document.createTextNode("​");
const MAX_FILES = 16; // matches server.py request.form(max_files=16)
const MAX_FILE_BYTES = 50 * 2 ** 20;
const MAX_PIXELS = 40_000_000; // matches fetch_image.py
const PASTE_CANDIDATES = 64; // images one paste may try, some of them trackers to skip
const FETCH_TIMEOUT_MS = 15000;
const MIME_EXT = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif" };
const normMime = (raw) => { const m = (raw || "").split(";")[0].trim().toLowerCase(); return m === "image/jpg" ? "image/jpeg" : m; };
const httpErr = (msg, status) => Object.assign(new Error(msg), status ? { status } : null);
const discard = (res) => res.body?.cancel().catch(() => {});
// At most four pasted images download at once, across pastes: the daemon refuses past eight.
// A freed slot passes straight to the next waiter; a job cancelled while waiting exits on its turn.
const downloadGate = (() => {
  let active = 0; const wait = [];
  return async (fn, signal) => {
    if (active < 4) active++; else await new Promise((resolve) => wait.push(resolve));
    try {
      if (signal?.aborted) throw httpErr("aborted");
      return await fn();
    } finally { const next = wait.shift(); if (next) next(); else active--; }
  };
})();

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
// The daemon reads clipboard HTML into ordered text and image parts (openbus/fetch_image.py),
// so the page never parses it into a DOM. Inline image bytes stay here: each data: URL in an
// attribute goes as a short stand-in, swapped back in the parts.
export async function parsePasteHtml(html, { signal, fetchImpl = fetch } = {}) {
  const urls = [];
  const compact = html.replace(/(=\s*(["']?))(data:image\/[^"'>]*)/gi, (_, lead, quote, value) => {
    const url = quote ? value : value.split(/\s/, 1)[0]; // an unquoted value ends at whitespace
    urls.push(url.replaceAll("&amp;", "&"));
    return `${lead}data:image/png;base64,${urls.length - 1}_INLINE${value.slice(url.length)}`;
  });
  const req = withTimeout(signal, FETCH_TIMEOUT_MS);
  try {
    const res = await fetchImpl("/api/parse-paste", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ html: compact }), signal: req.signal,
    });
    if (!res.ok) { discard(res); throw httpErr(`HTTP ${res.status}`, res.status); }
    const { parts } = await res.json();
    for (const part of parts) {
      const inline = part.src?.match(/^data:image\/png;base64,(\d+)_INLINE$/);
      if (inline) part.src = urls[inline[1]];
    }
    return parts.length ? parts : null;
  } finally { req.done(); }
}
// A direct image's size, from its header: the browser decodes the pixels only to draw them.
async function measureImage(blob, signal) {
  const img = new Image(), url = URL.createObjectURL(blob);
  try {
    await new Promise((resolve, reject) => {
      img.onload = resolve; img.onerror = () => reject(httpErr("invalid image"));
      signal.addEventListener("abort", () => reject(httpErr("aborted")), { once: true });
      img.src = url;
    });
    return { w: img.naturalWidth, h: img.naturalHeight };
  } finally { img.onload = img.onerror = null; img.src = ""; URL.revokeObjectURL(url); }
}
async function readBoundedBlob(res, maxBytes, type = "") {
  if (Number(res.headers.get("content-length") || 0) > maxBytes) { discard(res); throw httpErr("image too large", 413); }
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
  } finally { reader.releaseLock(); }
  return new Blob(chunks, { type });
}
// A pasted image as a File, or { skip } for a tracking pixel. data: and same-origin URLs are
// read and measured here; any other goes through the daemon's SSRF-checked fetch, which
// reports its size. One too big to draw safely is refused.
export async function fetchPastedImage(src, { signal, fetchImpl = fetch, origin = globalThis.location?.origin || "", maxBytes = MAX_FILE_BYTES, timeout = FETCH_TIMEOUT_MS, measure = measureImage } = {}) {
  let direct = /^data:/i.test(src);
  try { direct ||= !!(origin && (src.startsWith(`blob:${origin}/`) || new URL(src).origin === origin)); } catch {}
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
      if ((res.headers.get("content-type") || "").toLowerCase().includes("application/json")) {
        try { detail = JSON.parse(await (await readBoundedBlob(res, 4096)).text())?.detail || null; } catch {}
      } else discard(res);
      throw httpErr(typeof detail === "string" ? detail : `HTTP ${res.status}`, res.status);
    }
    const mime = normMime(res.headers.get("content-type"));
    if (!MIME_EXT[mime]) { discard(res); throw httpErr("unsupported image type"); }
    const blob = await readBoundedBlob(res, maxBytes, mime);
    const w = Number(res.headers.get("x-image-width")), h = Number(res.headers.get("x-image-height"));
    const size = w && h ? { w, h } : await measure(blob, req.signal);
    if (size.w * size.h > MAX_PIXELS) throw httpErr("image too large", 413);
    if (size.w <= 2 || size.h <= 2) return { skip: true };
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
  // Files held, counting images still loading into a slot they reserved.
  full() {
    let n = this.files.size;
    for (const job of this.pending.values()) if (job.reservesSlot) n++;
    return n >= this.max;
  }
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
  // A removable chip standing in for what is loading. Its job follows the draft if it moves
  // to another composer (append()), so whoever finishes it asks settle() for the owner.
  loadingChip(label, extra = {}) {
    const chip = document.createElement("span");
    chip.className = "attach-chip file loading"; chip.contentEditable = "false"; chip.draggable = false;
    chip.textContent = label; chip.tabIndex = 0; chip.setAttribute("role", "button");
    chip.setAttribute("aria-label", `Cancel ${label.toLowerCase()}`); chip.title = `Cancel ${label.toLowerCase()}`;
    const job = { ctl: new AbortController(), owner: this, placeholder: chip, ...extra };
    this.bindRemove(chip); this.pending.set(chip, job);
    return job;
  }
  paste(data) {
    if (!data) return;
    const all = clipboardImages(data), files = all.filter((file) => this.validFile(file));
    const html = data.getData("text/html"), plain = data.getData("text/plain");
    // A copied file brings its name as its text, which is not worth keeping.
    const worth = (text) => text.trim() && !(all.length === 1 && text.trim() === all[0].name);
    if (all.length && (plain.trim() || !html)) {
      // Into the selection first, so the files can take the slots its chips free.
      this.insert(document.createTextNode(worth(plain) ? plain : ""));
      return this.attachMany(files);
    }
    if (!all.length && !/<img\b/i.test(html)) return this.insert(document.createTextNode(plain));
    const job = this.loadingChip("Pasting…");
    this.insert(job.placeholder);
    this.attachMany(files); // files with text only in HTML: the text comes in ahead of them
    const done = (parts, err) => {
      const owner = settle(job);
      if (!owner) return;
      if (all.length) {
        const text = (parts || []).map((part) => part.text || "").join("");
        if (worth(text)) job.placeholder.before(document.createTextNode(text));
        return owner.drop(job.placeholder);
      }
      if (parts) return owner.pasteHtmlParts(parts, job.placeholder);
      if (plain) job.placeholder.before(document.createTextNode(plain));
      owner.drop(job.placeholder);
      if (err) owner.error(`Some of that paste could not be read${err.status === 413 ? " (too large)" : ""}. Paste again, or copy its images one at a time.`);
    };
    parsePasteHtml(html, { signal: job.ctl.signal }).then((parts) => done(parts), (err) => done(null, err));
  }
  // Insert ordered text and loading chips. The first images that fit reserve the free slots,
  // so paste order holds; the rest wait for a slot that a tracker or a failed image gives up.
  pasteHtmlParts(parts, anchor) {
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
      && ((after?.nodeType === Node.TEXT_NODE && after.nodeValue === "​" && sel.anchorNode === after && sel.anchorOffset <= 1)
        || (sel.anchorNode === anchor.parentNode && anchor.parentNode.childNodes[sel.anchorOffset - 1] === anchor)));
    if (nodes.length) anchor.before(...nodes);
    this.drop(anchor);
    if (nodes.length && atAnchor) {
      const last = nodes[nodes.length - 1], range = document.createRange();
      if (last.nodeType === Node.TEXT_NODE && last.nodeValue === "​") range.setStart(last, 1); else range.setStartAfter(last);
      range.collapse(true); sel.removeAllRanges(); sel.addRange(range);
    }
    if (!waiting.length) return;
    const lastJob = waiting.at(-1); // its owner is this composer, or the one the draft moved to
    let failed = 0, tooLarge = 0;
    // A cancelled image (its chip removed) is aborted and never counts; a failed one leaves its alt text.
    const loadOne = (job) => downloadGate(async () => {
      let res, err;
      try { res = await fetchPastedImage(job.src, { signal: job.ctl.signal }); } catch (e) { err = e; }
      const owner = !job.ctl.signal.aborted && settle(job);
      if (!owner) return;
      if (res?.file && owner.validFile(res.file)) { job.placeholder.replaceWith(owner.chip(res.file)); owner.edited(); return; }
      if (!res) {
        if (job.alt) job.placeholder.before(document.createTextNode(job.alt));
        if (err?.status === 413) tooLarge++; else failed++;
      }
      owner.drop(job.placeholder);
    }, job.ctl.signal).catch(() => {});
    const fill = () => {
      const started = [];
      while (waiting.length) {
        const job = waiting[0], { owner } = job;
        if (owner.pending.has(job.placeholder)) {
          if (owner.full()) break;
          job.reservesSlot = true; started.push(loadOne(job).then(fill));
        }
        waiting.shift();
      }
      return Promise.all(started);
    };
    fill().then(() => {
      const { owner } = lastJob;
      for (const job of waiting) if (job.owner.pending.has(job.placeholder)) { capped = true; job.owner.drop(job.placeholder); }
      if (capped) owner.error(limitMessage(owner.max, owner.images));
      if (tooLarge) owner.error(tooLarge === 1 ? "A pasted image was too large; not attached." : `${tooLarge} pasted images were too large; not attached.`);
      if (failed) owner.error(failed === 1 ? "Could not load 1 pasted image (copy it directly if it needs sign-in)." : `Could not load ${failed} pasted images (copy them directly if they need sign-in).`);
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
