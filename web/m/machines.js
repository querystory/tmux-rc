// The fleet's machines (docs/design/multi-machine.md): a peer's pane wears a chip naming its
// machine, and the filter menu narrows to machines (docs/design/machine-chip.md). The hub's
// own panes stay bare, and with no peers configured nothing here draws: /api/state's
// `machines` is empty then. No DOM, so node's tests can load it.
// pane-model.js reads the sessions from here, so this keeps its own escape, not that one's.
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

export const MACHINE_COLORS = 6; // style.css: --mach-0 .. --mach-5
let hub = "", peers = new Map(); // name -> { online, error, color }

// Each poll's `machines`: this one first, then each peer in TMUXRC_PEERS order. A peer's colour
// is its place in that order, so it holds across reloads and no two of the first six share one.
export function noteMachines(list = []) {
  hub = list[0]?.name || "";
  peers = new Map(list.slice(1).map((m, i) => [m.name, { ...m, color: i % MACHINE_COLORS }]));
}
export const hasPeers = () => peers.size > 0;
export const isOffline = (name) => peers.get(name)?.online === false;
// A machine's colour as a CSS value: a peer's own, the hub's muted.
export const machineColor = (name) => peers.has(name) ? `var(--mach-${peers.get(name).color})` : "var(--muted)";
export const hubName = () => hub;
// Every machine, the hub first: the filter menu's options. None without peers.
export const machineNames = () => hasPeers() ? [hub, ...peers.keys()] : [];
// The peer a pane runs on, or "" for the hub's own (and for every pane with no peers).
export const peerOf = (pane) => pane && peers.has(pane.machine) ? pane.machine : "";
// The session as a chip beside it leaves it: "lab:main" is "main" next to lab's chip.
// Search and tooltips keep the whole name.
export const bareSession = (pane) => {
  const m = peerOf(pane), s = pane?.session || "";
  return m && s.startsWith(`${m}:`) ? s.slice(m.length + 1) : s;
};
// The machine filter (the URL's `mach`): a pane shows if it is on any machine named; none,
// or no peers, is every machine.
export const onMachines = (pane, on) => !hasPeers() || !on.length || on.includes(pane?.machine || hub);
// An account (accounts.js profile) is on the machines whose dir it has (`on`, "" the hub).
export const accountOnMachines = (profile, on) => !hasPeers() || !on.length || !profile?.on
  || Object.keys(profile.on).some((m) => on.includes(m || hub));
// A meter with no profile (a Google login) is on the machines its dirs name: a peer's come
// prefixed "<peer>:", the hub's bare. One with no dirs stays, as one with no profile `on` does.
export const dirsOnMachines = (dirs, on) => !hasPeers() || !on.length || !dirs?.length
  || dirs.some((d) => { const m = d.split(":")[0]; return on.includes(peers.has(m) ? m : hub); });

// The chip: square corners, an outline and a server icon, in the machine's colour, so it never
// reads as the round, tinted account chip beside it. A machine not answering goes grey and
// dashed, its server struck through, and says "offline". Its look is style.css's `.mach-chip` rules alone, so another style
// (a filled tint, a monospace tag) is a swap there. A tap on one filters to its machine
// (app.js), and so do Enter and Space on it, focused; `tap: false` draws it inert, inside a control that does its own thing.
export function machineChip(name, icon, { tap = true } = {}) {
  const m = peers.get(name);
  if (!m) return "";
  const title = !m.online ? `${name} is offline${m.error ? `: ${m.error}` : ""}` : tap ? `Machine ${name}: tap to show only its panes` : `Machine ${name}`;
  return `<span class="mach-chip${m.online ? "" : " off"}"${tap ? ` data-machine="${esc(name)}" role="button" tabindex="0"` : ""} style="--m:${machineColor(name)}" title="${esc(title)}">${icon(m.online ? "server" : "serverOff", 11)}<span>${esc(name)}</span>${m.online ? "" : "<em>· offline</em>"}</span>`;
}
export const paneMachineChip = (pane, icon) => machineChip(peerOf(pane), icon);
// The scratch news (/api/state) newer than its machine's mark in `marks`. Each machine's news
// is on its own clock, so each has its own mark ("" the hub), set as it is first seen online:
// what a peer lists then is old too.
export function freshNews(news, machines, marks) {
  const fresh = [];
  for (const m of ["", ...machines.slice(1).filter((x) => x.online).map((x) => x.name)]) {
    const its = news.filter((n) => (n.machine || "") === m);
    if (marks.has(m)) fresh.push(...its.filter((n) => n.at > marks.get(m)));
    marks.set(m, Math.max(marks.get(m) ?? 0, ...its.map((n) => n.at)));
  }
  return fresh;
}
