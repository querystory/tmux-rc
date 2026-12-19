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
export class Composer {
  // The Live chat (/live-chat.js) reuses this editor under its own id and label.
  constructor(changed, error, { id = "reply", label = "Message this pane", max = Infinity, images = false, limit = () => uploads.limit } = {}) {
    this.changed = changed;
    this.limit = limit; // the upload cap of the machine this draft goes to
    this.error = error;
    this.max = max; // files one draft may hold (the chat turn limit); the pane composer has none
    this.images = images; // only images (the chat sends them to the model inline); a pane takes any file
    this.files = new Map();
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
      const files = [...(event.clipboardData?.files || [])].filter((file) => file.type.startsWith("image/"));
      if (files.length) this.attachMany(files);
      else this.insert(document.createTextNode(event.clipboardData?.getData("text/plain") || ""));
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
    return this.files.has(near) ? near : null;
  }
  // Remove an image and the spacer after it.
  drop(chip) {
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
    if (!this.segments().length) this.editor.replaceChildren();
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
    const holder = this.files.has(node) ? spacer() : null;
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
      if (this.files.size >= this.max) { this.error(`At most ${this.max} images; the rest were not attached.`); return; }
      this.attach(file);
    }
  }
  attach(file) {
    if (!file || this.editor.contentEditable !== "true") return;
    if (this.images && !/^image\/(png|jpeg|webp|gif)$/.test(file.type)) { this.error("Choose a PNG, JPEG, WebP, or GIF."); return; }
    // Chat downscales its images before they go, so the pane's upload cap isn't its; it keeps
    // the original 50 MB guard on what the browser must decode.
    const big = tooBig([file], this.images ? 50 * 2 ** 20 : this.limit());
    if (big) { this.error(`${big} Not attached.`); return; }
    this.insert(this.chip(file));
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
export function sendBlock({ sending, available = true, online = true, secret = false, empty, big = "" }) {
  if (sending) return "Still sending the last message…";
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
