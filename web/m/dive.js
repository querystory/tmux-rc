// The picture of Dive's browser (openbus/dive.py) in the voice panel, and the user's hands on it.
// A whole desktop is unreadable at a phone's width, so the picture follows Dive: zoomed in on
// wherever it last acted. A drag sideways or two fingers look around, and Follow goes back.
const READABLE = 440; // desktop pixels across a phone, following: its text is then near full size
const TAP_PX = 10, SEND_MS = 80;
const clamp = (v, low, high) => Math.min(Math.max(v, low), Math.max(low, high));

// Where the picture sits in a w x h box: `scale`, and the desktop point at the box's middle,
// kept so the picture fills the box where it can and is centered where it can't.
export function fitted({ scale, x, y }, box, size) {
  const least = Math.min(box.w / size.w, box.h / size.h);
  scale = clamp(scale, least, 3);
  const half = { x: box.w / scale / 2, y: box.h / scale / 2 };
  const middle = (at, reach, whole) => (reach * 2 >= whole ? whole / 2 : clamp(at, reach, whole - reach));
  return { scale, x: middle(x, half.x, size.w), y: middle(y, half.y, size.h) };
}
const desktopPoint = (view, box, px, py) => ({ x: view.x + (px - box.w / 2) / view.scale, y: view.y + (py - box.h / 2) / view.scale });

export function setupDive({ stage, licon, send, stop }) {
  const canvas = stage.querySelector("canvas"), pen = canvas.getContext("2d"), pointer = stage.querySelector(".dive-pointer"), follow = stage.querySelector(".dive-follow"), full = stage.querySelector(".dive-full"), card = stage.querySelector(".dive-ask");
  follow.innerHTML = `${licon("locate", 16)}<span>Follow</span>`;
  const asks = new Map();
  let view, at, following, size, fresh, told, drawn;
  const box = () => ({ w: stage.clientWidth, h: stage.clientHeight });
  function draw() {
    if (!size) return;
    const b = box();
    if (following) view = { scale: Math.max(b.w / READABLE, 0), ...at };
    if (following && b.w > READABLE * 1.5) view.scale = Math.min(b.w / size.w, 1); // wide enough for its full width
    view = fitted(view, b, size);
    const left = b.w / 2 - view.x * view.scale, top = b.h / 2 - view.y * view.scale;
    canvas.style.transform = `translate(${left}px, ${top}px) scale(${view.scale})`;
    pointer.style.transform = `translate(${left + at.x * view.scale}px, ${top + at.y * view.scale}px)`;
    follow.hidden = following;
    stage.classList.toggle("moving", following); // eased while it follows, at once under a finger
  }
  const look = (next) => { following = false; view = next; draw(); };
  function reset() { asks.clear(); size = null; following = true; fresh = 0; at = { x: 0, y: 0 }; view = { scale: 1, x: 0, y: 0 }; canvas.width = 0; pointer.hidden = true; paintAsk(); }
  async function show({ n, jpeg }) {
    const mine = ++fresh, image = new Image();
    image.src = `data:image/jpeg;base64,${jpeg}`;
    try { await image.decode(); } catch { return; } finally { send({ action: "dive_seen" }); } // the next one only now: a slow link keeps its room for sound
    if (mine !== fresh) return;
    if (canvas.width !== image.width || canvas.height !== image.height) {
      Object.assign(canvas, { width: image.width, height: image.height });
      if (!size) at = { x: 0, y: 0 };
      size = { w: image.width, h: image.height }; draw();
    }
    pen.drawImage(image, 0, 0); drawn = n;
  }
  // What waits on the user: over the picture, so it is never scrolled away.
  function paintAsk() {
    const [id, ask] = asks.entries().next().value || [];
    card.hidden = !ask;
    if (!ask) return;
    // Which agent, and what it asked, come first: the same words can answer another's question.
    // Then what the daemon is holding, as "did" is only Dive's: its bare request if no words say it.
    const head = card.querySelector("strong"), rest = card.querySelector("small");
    head.textContent = ask.to ? `Allow this for ${ask.to}?` : `Allow "${ask.did}"?`;
    rest.textContent = [ask.asks && `It asks: ${ask.asks}`, ask.words !== ask.did && `Button: ${ask.did}`, ask.words && `Sends: ${ask.words}`, ask.said && `You said: ${ask.said}`, !ask.plain && ask.request].filter(Boolean).join("\n");
    if (told !== id) { told = id; send({ action: "dive_shown", id }); }
    card.querySelectorAll("button").forEach((b) => { b.onclick = () => { asks.delete(id); send({ action: "dive_answer", id, ok: b.className === "primary" }); paintAsk(); }; });
  }
  // One finger: a tap clicks there, up and down scrolls the app, sideways looks along it.
  // Two: look around and zoom, on this side only.
  const fingers = new Map();
  let start, gap, owed = 0, timer;
  const local = (e) => { const r = stage.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
  // The desktop point drawn at a screen point now, also while the picture is still gliding there.
  const under = (e) => { const r = canvas.getBoundingClientRect(); return { x: (e.clientX - r.left) * size.w / r.width, y: (e.clientY - r.top) * size.h / r.height }; };
  const spread = () => { const [a, b] = [...fingers.values()]; return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, d: Math.hypot(a.x - b.x, a.y - b.y) || 1 }; };
  const scroll = (p, by) => { owed += by; timer ||= setTimeout(() => { timer = 0; if (owed) send({ action: "dive_hand", ...p, by: owed }); owed = 0; }, SEND_MS); };
  stage.addEventListener("pointerdown", (e) => {
    if (!size || e.target.closest("button, .dive-ask")) return;
    stage.setPointerCapture(e.pointerId); fingers.set(e.pointerId, local(e));
    start = fingers.size === 1 ? { ...local(e), on: { ...under(e), n: drawn }, way: null } : null; gap = fingers.size === 2 && spread();
  });
  stage.addEventListener("pointermove", (e) => {
    const was = fingers.get(e.pointerId), now = local(e), b = box();
    if (!was) return;
    fingers.set(e.pointerId, now);
    if (fingers.size === 2 && gap) {
      const next = spread(), held = desktopPoint(view, b, gap.x, gap.y), scale = fitted({ ...view, scale: view.scale * next.d / gap.d }, b, size).scale;
      look({ scale, x: held.x - (next.x - b.w / 2) / scale, y: held.y - (next.y - b.h / 2) / scale }); gap = next;
    } else if (start) {
      const dx = now.x - start.x, dy = now.y - start.y;
      if (!start.way && Math.hypot(dx, dy) > TAP_PX) start.way = Math.abs(dx) > Math.abs(dy) ? "across" : "down";
      if (start.way === "across") look({ ...view, x: view.x - (now.x - was.x) / view.scale });
      else if (start.way) scroll(start.on, (was.y - now.y) / view.scale);
    }
  });
  const lift = (e) => {
    if (!fingers.delete(e.pointerId)) return;
    if (start && !start.way && e.type === "pointerup") send({ action: "dive_hand", ...start.on });
    start = null; gap = false;
  };
  stage.addEventListener("pointerup", lift); stage.addEventListener("pointercancel", lift);
  stage.addEventListener("wheel", (e) => { if (size && !e.target.closest(".dive-ask")) { e.preventDefault(); scroll(under(e), e.deltaY); } }, { passive: false });
  const end = stage.querySelector(".dive-stop"); end.innerHTML = licon("x"); end.onclick = () => stop();
  follow.onclick = () => { following = true; draw(); };
  function fill(on) {
    stage.classList.toggle("full", on);
    full.innerHTML = licon(on ? "minimize" : "fullscreen"); full.title = full.ariaLabel = on ? "Exit full screen" : "Full screen"; draw();
  }
  full.onclick = () => fill(!stage.classList.contains("full"));
  new ResizeObserver(draw).observe(stage);
  // On its side, a phone shows the picture alone.
  const side = matchMedia("(orientation: landscape) and (max-height: 500px)");
  side.addEventListener("change", () => fill(side.matches));
  reset();
  return {
    open: (on) => { stage.hidden = !on; reset(); fill(on && side.matches); },
    // Whether a message from the daemon was Dive's.
    heard(message) {
      if (message.type === "dive_frame") show(message);
      else if (message.type === "dive_at") { at = { x: message.x, y: message.y }; pointer.hidden = false; pointer.classList.toggle("press", !!message.press); draw(); }
      else if (message.type === "dive_back") { asks.clear(); paintAsk(); } // what still waits comes next
      else if (message.type === "dive_ask") { asks.set(message.id, message); paintAsk(); }
      else if (message.type === "dive_asked") { asks.delete(message.id); paintAsk(); }
      else return false;
      return true;
    },
  };
}
