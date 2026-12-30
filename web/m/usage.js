// Plan limits: each Claude, Codex and Google account's 5h and 7d windows, from /api/usage. The session
// list's strip (a phone's list top, the wide sidebar's foot) draws a small ring card per
// window (renderStrip); the dashboard's card draws a meter per window, each wide one swapping
// its bar for the window's trend, dashed on to the reset at the fitted pace (renderUsage).
// See docs/design/plan-usage.md.
import { AGENTS } from './agents.js';
import { esc, LOGOS } from './pane-model.js';
// Each provider's name: its agent's label, but a Gemini meter is the Gemini CLI's own login.
export const NAMES = { ...Object.fromEntries(Object.entries(AGENTS).map(([k, a]) => [k, a.label])), gemini: 'Gemini CLI' };

export function countdown(ms) {
  const m = Math.max(0, Math.round(ms / 60000)), d = Math.floor(m / 1440), h = Math.floor(m / 60) % 24;
  return d ? `${d}d${h}h` : h ? `${h}h${m % 60}m` : `${m}m`; // statusline-compact: 2d12h, 1h8m
}

// A clock time with its day, "Thu 8:00 PM", and its date once that weekday comes round again (7 days on).
export const clock = (t, now) => new Date(t).toLocaleString([], { weekday: 'short', ...(t >= new Date(now).setHours(7 * 24, 0, 0, 0) && { month: 'short', day: 'numeric' }), hour: 'numeric', minute: '2-digit' });
// What a window's use reads as: 100% only once it is full, so never beside a forecast that it may fill.
export const percent = pct => pct < 100 ? Math.min(99, Math.round(pct)) : 100;
// A window's two times, worded apart: when it may fill, a forecast, and when it resets, a fact.
export function times(w, now, at = clock) {
  const live = w.resets_at > now;
  return { fill: live && w.limit_at > now && w.pct < 100 ? `may fill ~${at(w.limit_at, now)}` : '', reset: live ? `resets ${at(w.resets_at, now)}` : '' };
}

// The window's samples held to now, the even pace (a faint diagonal from 0% at its start to 100% at
// its reset) and, dashed, the fitted pace from the latest sample on to the reset, or to
// 100% if it gets there first. x spans the window, y 0..100%.
function spark(w, now) {
  const W = 120, H = 24, span = w.resets_at - w.start;
  const at = ([t, p]) => `${((t - w.start) / span * W).toFixed(1)},${(H - Math.min(p, 100) / 100 * H).toFixed(1)}`;
  const held = [Math.min(Math.max(now, w.start), w.resets_at), w.pct]; // as project() holds it
  const end = w.limit_at ? [w.limit_at, 100] : [w.resets_at, w.projected ?? w.pct];
  return `<svg class="usage-spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">`
    + `<line x1="0" y1="0.5" x2="${W}" y2="0.5" class="limit"/><line x1="0" y1="${H}" x2="${W}" y2="0" class="limit"/>`
    + `<polyline points="${[[w.start, 0], ...w.samples, held].map(at).join(' ')}"/>`
    + (w.resets_at > now ? `<polyline class="proj" points="${at(held)} ${at(end)}"/>` : '') + '</svg>';
}

// agy leaves the account's Google One AI credits unused until its useG1Credits setting is on, so a
// spent pool blocks the pane with credits to spare (docs/agent-setup.md). The setting is per dir,
// so the server says so on the profile a meter is named by (accounts.js), and on each pane.
const CREDITS_OFF = 'credits off';
const creditsOff = a => !!a.acct?.credits_off;
// A quota-blocked agy pane's next step: why it is blocked, as far as the meters of the login it runs
// on can tell (a pool spent, the credits off), and the gcloud ADC launcher to restart it on, if one
// is set up (`adc`, from the server). The model decides it is blocked; this only names why. A pane on
// no metered login (already on ADC) gets none.
export function quotaNext(pane, accounts, now = Date.now()) {
  if (pane?.tool !== 'antigravity' || pane.activity !== 'quota_blocked') return null;
  const mine = accounts.filter(a => a.provider === 'antigravity' && a.panes?.includes(pane.pane_id));
  const why = [...mine.flatMap(a => (a.windows || []).filter(w => w.pct >= 100 && w.resets_at > now).map(w => `${w.window} ${a.family} pool spent`)),
    ...pane.credits_off ? ['Google One AI credits off'] : []];
  return mine.length ? { why: why.join(' · '), launcher: mine.find(a => a.adc)?.adc } : null;
}

// What a window's meter or card says: its level, when it may fill and resets, how old the
// reading is, and the whole sentence for its tooltip.
function reading(w, a, now) {
  const { fill, reset } = times(w, now);
  const stale = a.as_of ? `as of ${countdown(now - a.as_of)} ago` : ''; // the last read failed: an older reading
  const title = `${who(a)} ${w.window}: ${percent(w.pct)}% used${fill && `, ${fill}`}${reset && `, ${reset}`}${stale && `, ${stale}`}${creditsOff(a) ? `, ${CREDITS_OFF}` : ''}`
    + (w.projected != null ? `; at this pace ${Math.round(w.projected)}% by the reset` : '');
  return { used: Math.min(100, w.pct), level: w.limit_at || w.pct >= 100 ? 'full' : Math.min(100, w.projected ?? w.pct) >= 90 ? 'warn' : '', fill, reset, stale, title };
}

// A meter that fills up: the fill is what is used, the faint stretch past it is where the
// fitted pace ends by the reset, and the tick is the even pace (the share of the window
// gone), so a fill past the tick is ahead of it. Wide, the trend says the same over time.
// Both are coloured by the projection's verdict.
function cell(w, a, wide, now) {
  const projected = Math.min(100, w.projected ?? w.pct), { used, level, fill, reset, stale, title } = reading(w, a, now);
  const note = (fill && `<small class="out">${fill}</small>`) + (reset && `<small>${reset}</small>`) + (stale && `<small>${stale}</small>`) + (creditsOff(a) ? `<small class="out">${CREDITS_OFF}</small>` : '');
  const pace = w.resets_at && Math.min(100, Math.max(0, (now - w.start) / (w.resets_at - w.start) * 100));
  const bar = `<i class="usage-bar"><i style="width:${projected}%" class="ahead"></i><i style="width:${used}%"></i>`
    + (pace ? `<i class="pace" style="left:${pace.toFixed(1)}%"></i>` : '') + '</i>';
  return `<div class="usage-cell ${level}" title="${esc(title)}">${label(a.provider, a.family ? `${w.window} · ${a.family}` : w.window)}<b role="meter" aria-label="${esc([NAMES[a.provider], a.family, a.acct?.name ?? a.label, w.window].filter(Boolean).join(' '))}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${used}" aria-valuetext="${esc(title)}">${percent(w.pct)}%</b><em>used</em>`
    + `${wide && w.resets_at ? spark(w, now) : bar}<div class="usage-foot"><div>${note}</div>${a.chip || ''}</div></div>`;
}

// One flat grid of meters, two to a row, rather than a block per account: a weekly-only
// Codex beside Claude's three windows would leave holes. So each label carries its
// provider's icon, and when a provider has several accounts the meter's foot carries the
// account's chip (accounts.js), across from the reset. Accounts come sorted by provider,
// windows by name (5h, 7d, then per-model "7d Fable").
// A Google login's model pools are series of their own on the plain windows: "Antigravity · Gemini".
const series = a => a.family ? `${NAMES[a.provider]} · ${a.family}` : NAMES[a.provider];
export const who = a => a.label ? `${series(a)} ${a.label}` : series(a);
const label = (provider, text) => `<span><img src="${LOGOS[provider]}" alt="${NAMES[provider]}" width="14" height="14">${esc(text)}</span>`;

// Each account's meters by `draw`, or `failed` for one that can't be read; the DOM is left alone unless they changed.
function drawAll(el, accounts, failed, draw) {
  el.hidden = !accounts.length;
  const markup = accounts.map(a => a.error ? failed(a) : a.windows.map(w => draw(w, a)).join('')).join(''); // a plan without a window shows none
  if (el._html !== markup) el.innerHTML = el._html = markup;
}

// Wide draws each window's trend instead of its bar. Options are named, not positional: a
// page holding an older copy of this module once read a positional flag as `now`, counting
// every reset from 1970 and drawing each trend back to its window's start.
export function renderUsage(el, accounts, options = {}) {
  const { wide = false, now = Date.now() } = options;
  drawAll(el, accounts, a => `<div class="usage-cell none">${label(a.provider, a.error)}${a.chip || ''}</div>`, (w, a) => cell(w, a, wide, now));
}

// The session list's strip: one small card per window (the tab bar mock's modern pass), a ring
// that fills with what is used, "89% · resets Thu 8:00 PM", then the account by the
// rows' chip, or with one account the provider by its logo, and the window. A forecast ("· may
// fill ~Sun 5:26 PM", red) takes the first line, and the reset moves to the end of the second.
// Nothing in it truncates; the strip swipes, and the next card peeks in at its edge.
// `named`: the provider in its alt, where the logo is all that tells two accounts apart (Plan usage).
export const logo = (provider, named = false) => `<img src="${LOGOS[provider]}" alt="${named ? NAMES[provider] : ''}" width="12" height="12">`;
// A chip for an account no profile names (an Antigravity or Gemini CLI login): its tool, its email on hover.
export const bareChip = a => `<span class="acct-badge" title="${esc(a.name || '')}">${logo(a.provider)}<span>${esc(who(a))}</span></span>`;
function card(w, a, now) {
  const { used, level, fill, reset, title } = reading(w, a, now);
  const note = fill ? ` <small class="out">· ${fill}</small>` : reset && ` <small>· ${reset}</small>`;
  const credits = creditsOff(a) ? ` <small class="out">· ${CREDITS_OFF}</small>` : '';
  return `<div class="usage-card ${level}" title="${esc(title)}" style="--p:${used}"><i class="usage-ring"></i>`
    + `<b role="meter" aria-label="${esc([NAMES[a.provider], a.family, a.acct?.name ?? a.label, w.window].filter(Boolean).join(' '))}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${used}" aria-valuetext="${esc(title)}">${percent(w.pct)}%${note}${credits}</b>`
    + `<span>${a.chip || `${logo(a.provider)}${esc(who(a))}`} · ${esc(w.window)}${fill && ` · ${reset}`}</span></div>`;
}
export function renderStrip(el, accounts, { now = Date.now() } = {}) {
  drawAll(el, accounts, a => `<div class="usage-card none"><span>${a.chip || `${logo(a.provider)}${esc(who(a))}`} · ${esc(a.error)}</span></div>`, (w, a) => card(w, a, now));
}
// A reading kept through failed reads, said once by the strip rather than on each card: the
// oldest one's age.
export const staleUsage = (accounts, now = Date.now()) => {
  const oldest = Math.min(...accounts.map(a => a.as_of || Infinity));
  return oldest < Infinity ? `<small class="usage-stale">as of ${countdown(now - oldest)} ago</small>` : '';
};

// One entry per meter: already full first, then full soonest, then the highest pace at the
// reset; unreadable last.
const urgency = w => !w ? -1 : w.pct >= 100 ? Infinity : w.limit_at ? 1e15 - w.limit_at : w.projected ?? w.pct;
export const byUrgency = list => list.flatMap(a => a.windows?.length ? a.windows.map(w => ({ ...a, windows: [w] })) : [a])
  .sort((a, b) => urgency(b.windows?.[0]) - urgency(a.windows?.[0]));
// The phone's Usage setting: "on" is every meter, "off" none, and "auto" the meters worth a
// glance, those the server's projection has filling before the reset (limit_at) or already
// past HIGH_PCT, with the rest folded into the strip's "+N" (moreUsage); with none, the most
// urgent one still shows, so the strip never stands empty. `list` is one meter per entry,
// most urgent first (byUrgency).
export const HIGH_PCT = 50;
export function shownUsage(list, mode) {
  if (mode !== 'auto') return { shown: mode === 'on' ? list : [], quiet: [] };
  const hot = list.filter(a => a.windows?.some(w => w.limit_at || w.pct >= HIGH_PCT)), shown = hot.length ? hot : list.slice(0, 1);
  return { shown, quiet: list.filter(a => !shown.includes(a)) };
}
// The strip's last card: the quiet meters as "+N", named in its tooltip; a tap opens Plan usage.
export function moreUsage(quiet) {
  const names = quiet.flatMap(a => a.error ? [who(a)] : a.windows.map(w => `${who(a)} ${w.window} ${percent(w.pct)}%`));
  return names.length ? `<button type="button" id="usage-more" title="${esc(`Quiet: ${names.join(', ')}`)}">+${names.length}</button>` : '';
}

// The instant the usage view charts readings taken at `at` up to, on the server's clock however
// wrong the phone's is: `at` itself while it is recent (a refresh is a minute apart, and one
// instant draws the same pixels), then moved on by the time since, so a window that has reset
// meanwhile says so even while fetches fail. That time adds up, between two asks, the more of
// the two clocks: the monotonic one ignores a phone setting its clock back, the wall one counts
// a sleep that paused the monotonic one. A server too old to say `at` reads the phone's clock.
export const READING_FRESH_MS = 120000;
export function readingClock(at, read = () => [performance.now(), Date.now()]) {
  let [mono0, wall0] = read(), since = 0;
  return () => {
    const [mono, wall] = read();
    since += Math.max(mono - mono0, wall - wall0);
    [mono0, wall0] = [mono, wall];
    return at === undefined ? wall : at + (since < READING_FRESH_MS ? 0 : since);
  };
}
