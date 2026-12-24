// Ordered text/file model: what is sent is the draft in the order it was typed.
// A U+200B spacer follows every file to hold the caret after it (see insert()). Every
// U+200B is dropped from what is sent: it is invisible, so a draft that kept the user's own
// could not show it, and the spacer survives typing, copy and paste where no marker could.
const ZW = /\u200B/g;
const spacer = () => document.createTextNode("\u200B");
// The most file bytes one send to this machine's panes may carry: the daemon's upload_max_bytes
// (/api/version), which the app sets here once it knows; until then the daemon's default. A
// peer's panes have their own (app.js uploadLimit), passed to the Composer as `limit`.
export const uploads = { limit: 50 * 2 ** 20 };
const mb = (bytes) => `${Number((bytes / 2 ** 20).toFixed(1))} MB`;
// Why `files` can't go in one send, or "" when they can. Said before sending: a proxy that
// refuses a big upload loses it mid-flight, and all the app could then say is that delivery
// was unconfirmed.
export function tooBig(files, limit = uploads.limit) {
  const total = files.reduce((sum, file) => sum + file.size, 0);
  if (total <= limit) return "";
  // One file over the limit is named; several that only add up to it are totalled.
  const one = files.length === 1 ? files[0] : files.find((file) => file.size > limit);
  return `${one ? `${one.name || "That file"} is` : "These attachments total"} ${mb(one ? one.size : total)}; the limit is ${mb(limit)}.`;
}
const MAX_PASTE_IMAGES = 16;
const PASTE_CONCURRENCY = 4;
const SKIP_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "HEAD", "META", "LINK", "TITLE"]);
const PARA_TAGS = new Set(["P", "H1", "H2", "H3", "H4", "H5", "H6", "BLOCKQUOTE", "PRE", "HR"]);
const LINE_TAGS = new Set(["DIV", "LI", "TR", "TABLE", "SECTION", "ARTICLE", "HEADER", "FOOTER", "FIGURE", "FIGCAPTION", "DT", "DD", "UL", "OL"]);
const MIME_EXT = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif" };

function parsePx(value) {
  if (value == null) return null;
  const match = String(value).trim().match(/^(\d+(?:\.\d+)?)(?:px)?(?:\s*!important)?$/i);
  return match ? Number(match[1]) : null;
}
function isHidden(el) {
  if (el.hasAttribute?.("hidden")) return true;
  return /(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b/i.test(el.getAttribute?.("style") || "");
}
function isTinyImg(el) {
  const style = el.getAttribute?.("style") || "";
  const stylePx = (prop) => parsePx(style.match(new RegExp(`(?:^|;)\\s*${prop}\\s*:\\s*([^;]+)`, "i"))?.[1]);
  const w = parsePx(el.getAttribute?.("width")) ?? stylePx("width");
  const h = parsePx(el.getAttribute?.("height")) ?? stylePx("height");
  return (w !== null && w <= 2) || (h !== null && h <= 2);
}
function usableImageSrc(src, origin) {
  if (/^https?:\/\//i.test(src)) return true;
  if (/^data:image\/(png|jpeg|jpg|webp|gif)(?:[;,]|$)/i.test(src)) return true;
  return !!(origin && src.startsWith(`blob:${origin}/`));
}
// Extract ordered { text } and { src, alt } parts from clipboard HTML when it carries at
// least one usable raster <img>. Returns null otherwise so plain-text pastes stay verbatim.
export function extractHtmlParts(html, { origin = globalThis.location?.origin || "", parse } = {}) {
  if (!html || !/<img\b/i.test(html)) return null;
  const doc = parse ? parse(html) : new DOMParser().parseFromString(html, "text/html");
  const parts = [];
  let text = "", started = false, lineStart = true, pending = 0;
  const flushBreaks = () => {
    if (!started || !pending) return;
    text = text.replace(/[ \t]+$/, "") + "\n".repeat(pending);
    pending = 0; lineStart = true;
  };
  const flushText = () => {
    if (text) { parts.push({ text }); text = ""; }
  };
  const emitInline = (chunk, pre) => {
    const clean = chunk.replace(ZW, "").replace(/\r\n?/g, "\n");
    if (!clean) return;
    if (pre) { flushBreaks(); text += clean; started = true; lineStart = clean.endsWith("\n"); return; }
    let collapsed = clean.replace(/[\t\n ]+/g, " ");
    if (collapsed === " " && (lineStart || pending > 0 || text.endsWith(" "))) return;
    flushBreaks();
    if (lineStart || text.endsWith(" ")) collapsed = collapsed.replace(/^ /, "");
    if (collapsed) { text += collapsed; started = true; lineStart = false; }
  };
  const walk = (node, pre) => {
    for (const child of node.childNodes) {
      if (child.nodeType === 3) { emitInline(child.nodeValue || "", pre); continue; }
      if (child.nodeType !== 1) continue;
      const tag = child.nodeName.toUpperCase();
      if (SKIP_TAGS.has(tag) || isHidden(child)) continue;
      if (tag === "BR") { if (started) pending = Math.min(pending + 1, 2); continue; }
      if (tag === "IMG") {
        if (isTinyImg(child)) continue;
        const src = (child.getAttribute("src") || "").trim();
        const alt = (child.getAttribute("alt") || "").trim();
        if (usableImageSrc(src, origin)) {
          flushBreaks(); flushText();
          parts.push({ src, alt }); started = true; lineStart = false;
        } else if (alt) emitInline(alt, pre);
        continue;
      }
      const isPara = PARA_TAGS.has(tag), isLine = LINE_TAGS.has(tag);
      if (isPara && started) pending = Math.max(pending, 2);
      else if (isLine && started) pending = Math.max(pending, 1);
      if ((tag === "TD" || tag === "TH") && child.previousElementSibling && started && !pending) text += "\t";
      walk(child, pre || tag === "PRE");
      if (isPara && started) pending = Math.max(pending, 2);
      else if (isLine && started) pending = Math.max(pending, 1);
    }
  };
  walk(doc.body || doc, false);
  text = text.replace(/[ \t]+$/, "");
  flushText();
  return parts.some((p) => p.src) ? parts : null;
}
function tinyRasterBytes(bytes, mime) {
  if (mime === "image/gif" && bytes.length >= 10) {
    const w = bytes[6] | (bytes[7] << 8), h = bytes[8] | (bytes[9] << 8);
    return w <= 2 || h <= 2;
  }
  if (mime === "image/png" && bytes.length >= 24) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    return view.getUint32(16) <= 2 || view.getUint32(20) <= 2;
  }
  return false;
}
export function decodeDataImage(src) {
  const comma = src.indexOf(",");
  if (!/^data:/i.test(src) || comma < 0) return null;
  const meta = src.slice(5, comma).split(";").map((s) => s.trim().toLowerCase());
  const rawMime = meta[0] === "image/jpg" ? "image/jpeg" : meta[0];
  if (!MIME_EXT[rawMime]) return null;
  const base64 = meta.slice(1).includes("base64");
  const payload = src.slice(comma + 1);
  let bytes;
  try {
    if (base64) {
      const bin = atob(payload.replace(/\s+/g, ""));
      bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    } else {
      const text = decodeURIComponent(payload);
      bytes = new Uint8Array(text.length);
      for (let i = 0; i < text.length; i++) bytes[i] = text.charCodeAt(i) & 0xff;
    }
  } catch { return null; }
  if (!bytes.length) return null;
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
export async function fetchPastedImage(src, { signal, fetchImpl = fetch, origin = globalThis.location?.origin || "" } = {}) {
  if (/^data:/i.test(src)) {
    const decoded = decodeDataImage(src);
    if (!decoded) throw new Error("invalid data image");
    return decoded;
  }
  let sameOrigin = false;
  try {
    sameOrigin = !!(origin && (src.startsWith(`blob:${origin}/`) || new URL(src).origin === origin));
  } catch {}
  const response = sameOrigin
    ? await fetchImpl(src, { credentials: "same-origin", signal })
    : await fetchImpl("/api/fetch-image", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: src.split("#", 1)[0] }),
        signal,
      });
  if (!response.ok) {
    const detail = await response.json().then((body) => body?.detail, () => null);
    const error = new Error(detail || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  const w = Number(response.headers?.get?.("x-image-width") || 0);
  const h = Number(response.headers?.get?.("x-image-height") || 0);
  if ((w > 0 && w <= 2) || (h > 0 && h <= 2)) return { skip: true };
  const blob = await response.blob();
  const mime = (blob.type || response.headers?.get?.("content-type") || "").split(";")[0].trim().toLowerCase();
  if (!/^image\/(png|jpeg|webp|gif)$/.test(mime)) throw new Error("unsupported image type");
  return { file: new File([blob], imageName(src, mime), { type: mime }) };
}
function clipboardImages(data) {
  const direct = [...(data?.files || [])].filter((file) => file?.type?.startsWith("image/"));
  if (direct.length) return direct;
  return [...(data?.items || [])]
    .filter((item) => item.kind === "file" && item.type?.startsWith("image/"))
    .map((item) => item.getAsFile?.())
    .filter(Boolean);
}
export class Composer {
  // The Live chat (/live-chat.js) reuses this editor under its own id and label.
  constructor(changed, error, { id = "reply", label = "Message this pane", max = Infinity, images = false, limit = () => uploads.limit, fetchImage = fetchPastedImage } = {}) {
    this.changed = changed;
    this.limit = limit; // the upload cap of the machine this draft goes to
    this.error = error;
    this.max = max; // files one draft may hold (the chat turn limit); the pane composer has none
    this.images = images; // only images (the chat sends them to the model inline); a pane takes any file
    this.fetchImage = fetchImage;
    this.files = new Map();
    this.pending = new Map(); // loading placeholder chip -> AbortController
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
    const ctl = this.pending.get(chip);
    if (ctl) { ctl.abort(); this.pending.delete(chip); }
    const after = chip.nextSibling;
    if (after?.nodeType === Node.TEXT_NODE && after.nodeValue.startsWith("\u200B")) after.deleteData(0, 1);
    chip.remove(); this.edited();
  }
  edited(typed = true) { // the user's edit, not replace()'s
    for (const [chip] of this.files) {
      if (!this.editor.contains(chip)) { URL.revokeObjectURL(chip.src); this.files.delete(chip); }
      // WebKit has no caret position after a non-editable chip that ends its block (iOS drew
      // the caret outside the box), so give it a filler <br> to sit before.
      else if (this.block(chip.parentNode) && !chip.nextElementSibling && !chip.nextSibling?.nodeValue) {
        chip.parentNode.append(document.createElement("br"));
      }
    }
    for (const [chip, ctl] of this.pending) {
      if (!this.editor.contains(chip)) { ctl.abort(); this.pending.delete(chip); }
      else if (this.block(chip.parentNode) && !chip.nextElementSibling && !chip.nextSibling?.nodeValue) {
        chip.parentNode.append(document.createElement("br"));
      }
    }
    if (!this.segments().length && !this.pending.size) this.editor.replaceChildren();
    this.changed(typed);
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
  // A multi-select or multi-paste: attach in order what fits under `max`, and say so
  // for the rest, rather than dropping them silently.
  attachMany(files) {
    for (const file of files) {
      if (this.files.size + (this.pending?.size || 0) >= this.max) { this.error(`At most ${this.max} images; the rest were not attached.`); return; }
      this.attach(file);
    }
  }
  validFile(file) {
    if (!file || this.editor.contentEditable !== "true") return false;
    if (this.images && !/^image\/(png|jpeg|webp|gif)$/.test(file.type)) { this.error("Choose a PNG, JPEG, WebP, or GIF."); return false; }
    // Chat downscales its images before they go, so the pane's upload cap isn't its; it keeps
    // the original 50 MB guard on what the browser must decode.
    const big = tooBig([file], this.images ? 50 * 2 ** 20 : this.limit());
    if (big) { this.error(`${big} Not attached.`); return false; }
    return true;
  }
  attach(file) {
    if (this.validFile(file)) this.insert(this.chip(file));
  }
  loadingChip(ctl) {
    const chip = document.createElement("span");
    chip.className = "attach-chip file loading"; chip.contentEditable = "false"; chip.draggable = false;
    chip.textContent = "Loading image…"; chip.tabIndex = 0; chip.setAttribute("role", "button");
    chip.setAttribute("aria-label", "Cancel loading image"); chip.title = "Cancel loading image";
    const remove = () => {
      if (this.editor.contentEditable !== "true") return;
      this.editor.focus({ preventScroll: true }); this.drop(chip);
    };
    chip.onclick = remove;
    chip.onkeydown = (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); event.stopPropagation(); remove(); }
    };
    this.pending.set(chip, ctl);
    return chip;
  }
  paste(data) {
    if (!data) return;
    const files = clipboardImages(data);
    const html = data.getData?.("text/html") || "";
    const plain = data.getData?.("text/plain") || "";
    const parts = html ? extractHtmlParts(html) : null;
    if (parts && (!files.length || parts.some((p) => p.text?.trim()))) {
      const htmlImages = parts.filter((p) => p.src);
      if (files.length && files.length === htmlImages.length) {
        let index = 0;
        for (const part of parts) {
          if (part.text) this.insert(document.createTextNode(part.text));
          else if (this.files.size + this.pending.size < this.max) this.attach(files[index++]);
          else { this.error(`At most ${this.max} images; the rest were not attached.`); index++; }
        }
        return;
      }
      this.pasteHtmlParts(parts);
      return;
    }
    if (files.length) {
      if (plain.trim() && !(files.length === 1 && plain.trim() === files[0].name)) {
        this.insert(document.createTextNode(plain));
      }
      this.attachMany(files);
      return;
    }
    this.insert(document.createTextNode(plain));
  }
  pasteHtmlParts(parts) {
    const budget = Math.max(0, Math.min(this.max - this.files.size - this.pending.size, MAX_PASTE_IMAGES));
    const queue = [];
    let taken = 0, capped = false, failed = 0;
    for (const part of parts) {
      if (part.text) { this.insert(document.createTextNode(part.text)); continue; }
      if (taken >= budget) { capped = true; continue; }
      if (/^data:/i.test(part.src)) {
        const decoded = decodeDataImage(part.src);
        if (decoded?.skip) continue;
        if (decoded?.file) { if (this.validFile(decoded.file)) { this.insert(this.chip(decoded.file)); taken++; } }
        else { if (part.alt) this.insert(document.createTextNode(part.alt)); failed++; }
        continue;
      }
      const ctl = new AbortController();
      const placeholder = this.loadingChip(ctl);
      this.insert(placeholder);
      queue.push({ placeholder, ctl, src: part.src, alt: part.alt });
      taken++;
    }
    if (capped) {
      this.error(this.max < Infinity
        ? `At most ${this.max} images; the rest were not attached.`
        : `At most ${MAX_PASTE_IMAGES} pasted images at once; the rest were not attached.`);
    }
    if (!queue.length) {
      if (failed) this.reportPasteFailed(failed);
      return;
    }
    let next = 0, tooLarge = 0;
    const worker = async () => {
      while (next < queue.length) {
        const item = queue[next++];
        if (!this.pending.has(item.placeholder) || !this.editor.contains(item.placeholder)) continue;
        try {
          const result = await this.fetchImage(item.src, { signal: item.ctl.signal });
          if (!this.pending.has(item.placeholder) || !this.editor.contains(item.placeholder)) continue;
          this.pending.delete(item.placeholder);
          if (result?.skip) { this.drop(item.placeholder); continue; }
          const file = result?.file;
          if (!file) { this.failPlaceholder(item); failed++; continue; }
          if (this.files.size >= this.max) { this.drop(item.placeholder); this.error(`At most ${this.max} images; the rest were not attached.`); continue; }
          if (!this.validFile(file)) { this.drop(item.placeholder); continue; }
          item.placeholder.replaceWith(this.chip(file));
          this.edited();
        } catch (error) {
          if (item.ctl.signal.aborted || !this.pending.has(item.placeholder) || !this.editor.contains(item.placeholder)) continue;
          this.pending.delete(item.placeholder);
          this.failPlaceholder(item);
          if (error?.status === 413) tooLarge++; else failed++;
        }
      }
    };
    Promise.all(Array.from({ length: Math.min(PASTE_CONCURRENCY, queue.length) }, worker)).then(() => {
      if (tooLarge) this.error(tooLarge === 1 ? "A pasted image was too large; not attached." : `${tooLarge} pasted images were too large; not attached.`);
      if (failed) this.reportPasteFailed(failed);
    });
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
  // Take another composer's draft onto the end of this one, in order. Its files become
  // this composer's own chips (fresh handlers and URLs); the old ones are released.
  append(other) {
    const segments = other.segments();
    this.replace([...this.segments(), ...this.adopt(segments)]);
    segments.forEach((s) => s.chip && URL.revokeObjectURL(s.chip.src));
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
        if (value) { content(); text += value; }
        else if (this.files.has(child)) { content(); flush(); segments.push({ file: this.files.get(child), chip: child }); }
        else if (this.pending.has(child)) return;
        else if (child.nodeName === "BR") {
          const filler = this.block(node) && index === children.length - 1;
          if (started && !filler) pending++;
        } else { if (child.nodeName === "DIV" && started) pending++; walk(child); }
      });
    };
    walk(this.editor); text += "\n".repeat(pending); flush();
    return segments;
  }
  // What is lost if this draft goes unsent, for a person to read, or "": blank lines are nothing.
  unsent(where) {
    const segments = this.segments(), files = segments.filter((s) => s.file).length;
    const attached = `${files} attached file${files === 1 ? "" : "s"}`;
    if (!segments.some((s) => s.text?.trim())) return files ? attached + where : "";
    return `a draft${where}${files ? ` with ${attached}` : ""}`;
  }
  replace(segments) {
    this.editor.replaceChildren(...segments.flatMap((s) => s.chip ? [s.chip, spacer()] : [document.createTextNode(s.text)]));
    this.edited(false);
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

// Why a Send can't go now, or "" when it can: one answer for both the greyed look and what
// a tap on it says. A greyed Send with no reason left the user relaunching the app to learn
// it was waiting on a send that would never finish.
export function sendBlock({ sending, loading = false, available = true, online = true, secret = false, empty, big = "" }) {
  if (sending) return "Still sending the last message…";
  if (loading) return "Loading pasted image…";
  if (!available) return online ? "This pane is not available right now." : "Reconnecting to tmux-rc…";
  if (big) return big;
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
