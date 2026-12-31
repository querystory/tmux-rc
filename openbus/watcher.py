"""Background poll loop: capture the target pane, classify it, keep the latest
PaneState and a rolling snapshot history for the timeline.

Milestone 1 watches a single target pane. The state is held in a list so the
server and the eventual multi-pane fan-out (Milestone 2) need no change.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import zlib
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from functools import partial

from . import control, expunge, fit, stale, tmux, transcript
from .agents import AGENTS
from .classify import (
    _OMP_CTX_RE,
    _host_tool,
    answered,
    bootstrap,
    classify,
    place_input,
    prompt_gone,
    question_rows,
    screen_offers,
    still,
)
from .history import HEARTBEAT, pane_key
from .llm import _DEADLINE_S, backing_off, classify_text, summarize_events
from .pr_titles import PRTitles, shown
from .repository import github_repository
from .restore import Recorder
from .session_pins import SessionPins
from .telemetry import emit_pane_event

logger = logging.getLogger(__name__)

POLL_SECONDS = 1.5
# One LLM call can take the whole deadline (_DEADLINE_S is TMUXRC_LLM_TIMEOUT_MS/1000
# + 10), and one pane read can make a follow-up call (a grounding re-read or reply
# options) before the heartbeat moves. Stale starts after two deadlines plus the old
# five-poll margin, so the window follows whatever timeout is configured.
STALE_AFTER_SECONDS = 2 * _DEADLINE_S + 5 * POLL_SECONDS
# A user wait no earlier parse read is published only when a second capture this long after
# the first still shows that screen: Codex flashes its own approval review for a moment, and
# a ~1.5s tick plus the parse would otherwise hold that flash on the card (and push it).
CONFIRM_SECONDS = 1.2
MAX_PRS_PER_PANE = 64  # retain recent evidence, bound state/Live payloads
REPOSITORY_REFRESH_SECONDS = 300.0  # origin rarely changes; cd to a new cwd resolves at once
MAX_KNOWN_REPOSITORIES = 20  # each is a few words in every parse's context line
# Without control mode (openbus/control.py), re-check ONLY the focused pane id this often
# between full ticks (one cheap tmux call, no capture/LLM) so a pane switch reflects on the
# phone near-instantly (see _loop). With it, tmux reports focus moves and nothing polls.
FAST_POLL = 0.1
# Panes per batched read (_Waves): a few tmux processes a pass, each read moments before
# the tick's workers reach its panes.
WAVE = 16
BATCH_AGE = 1.0  # seconds a batched screen may wait for its worker before it is read again
# Input re-reads its pane this long after the send, so the capture sees the app's redraw
# rather than the screen the key was typed on (request_reparse).
SETTLE_SECONDS = 0.3
# Full-text snapshots per pane (the timeline). Snapshots append on real content change
# only; a typical capture (~200 scrollback lines plus the visible screen, ~24KB) stored
# as 200 raw strings per pane inflates a large fleet's heap by ~1GB. Keep the hot tail
# uncompressed and zlib-compress older entries (~8-12x smaller, level 1).
SNAPSHOT_HISTORY = 200
# Restart checkpoints (docs/design/activity-clock-persistence.md): the tail of the
# activity log stored with each card.
CHECKPOINT_EVENTS = 100
# A dead tmux server's checkpoints are the only record of what it ran (after a reboot,
# say). Keep them all until the server's newest activity is this old.
DEAD_SERVER_RETENTION = 30 * 86400
# Periodic reconciliation capture for silent panes: catches out-of-band terminal resets
# (`tmux send-keys -R`) that clear/redraw a pane without bumping #{window_activity}.
IDLE_RECAPTURE_SECONDS = 30.0
# Bump when classification or the fingerprint changes meaning: stored cards then miss
# their hash once and every pane is re-read, instead of restoring an older parser's card.
# Its clocks stand while its screen does.
CARD_VERSION = 237
# A restored clock whose screen the new parser has yet to read (_restore).
_REREAD = object()
# LLM parse cadence. We poll pane metadata every tick and reuse the previous capture on
# settled silent panes between periodic reconciliations (IDLE_RECAPTURE_SECONDS),
# capturing whenever activity, geometry/mode, tty echo state, or input may have changed
# the screen; we only PARSE when the content fingerprint CHANGED vs. the last parse (or
# on a forced reparse).
# `changed` compares against _prev_fp, which is written only on a SUCCESSFUL parse — so a
# screen drifting slowly, line by line, still eventually differs from what we last
# parsed and re-parses on content alone. No time-based heartbeat: an unchanged screen
# (idle prompt, a pane blocked on a question) is byte-identical, so re-parsing it on a
# timer only burned money (~58% of all parse spend was duplicate input_sha256) and let
# the non-deterministic model re-roll a stable card's summary for no reason. An agent
# merely working — spinner/timer/token churn — is stripped from the fingerprint ⇒ no
# change ⇒ no call. A parse that FAILS (the model returned nothing) leaves _prev_fp
# unset, so the same screen is retried on the next tick rather than being retired
# unread. That is tracked separately from _seen_fp, which follows the screen itself and
# drives the idle clock and the snapshot ring — see the note in _tick_pane.
# How many times one pane may re-read the SAME screen after a failed parse before we
# give up on it and retire the screen unread. The retry exists so a transient failure
# can't freeze a card, but the failure that is NOT transient is per-pane: a screen whose
# content reliably makes the model emit junk would otherwise be re-sent every 1.5s tick
# forever. The service-health failures (quota, auth, timeouts) are braked globally in
# openbus/llm.py instead — that brake would be wrong here, since one odd screen must not
# pause the other panes. Three tries then let it rest until the screen next changes: the
# card keeps its last good contents either way, so the cost of giving up is staleness,
# not a wrong badge.
PARSE_RETRIES = 3
# Panes are read in parallel, a few at a time. Read one after another, a restart that
# has to re-read every card (a CARD_VERSION bump, a changed screen) queued ~30 model calls
# behind each other, and one slow call held up every card behind it.
TICK_WORKERS = 4
# Input-driven reads (request_reparse) run beside them, this many at a time, so the two
# together stay inside llm._MAX_CALLS and a burst of taps cannot fail the fleet's calls.
INPUT_WORKERS = 2
# One-time deep read of a pane's scrollback that seeds the card (summary + history)
# before live watching has accumulated anything. Fat input ⇒ at most ONE per tick,
# behind the live parses; a few retries with spacing so an LLM hiccup isn't permanent.
BOOTSTRAP_LINES = 800
BOOTSTRAP_ATTEMPTS = 3
BOOTSTRAP_RETRY_SECONDS = 60
# The bootstrap summary narrates "the story so far" — but a busy pane keeps writing
# story, and nothing else ever recomputes session_summary, so it froze at daemon start
# while headline/events stayed current (#127). Re-run the deep read on this cadence,
# gated on NEW events since the last read (an idle pane never re-reads). Refreshes take
# only summary/name — events seed once, a re-seed would duplicate the log.
SUMMARY_REFRESH_SECONDS = 300
# The same cadence while nobody is looking. Summaries only: parses never slow down, since an
# unviewed pane that starts to wait is the one whose push matters most.
SUMMARY_UNVIEWED_SECONDS = max(
    SUMMARY_REFRESH_SECONDS, float(os.environ.get("TMUXRC_SUMMARY_UNVIEWED_S") or 0))
EVENTS_LOG_MAX = 300  # per-pane activity-log cache served to the UI (~45KB/pane worst case)
PRIOR_FRAMES = 2  # recent captures sent alongside the current one, for continuity
# Uncompressed hot tail per pane: current capture + PRIOR_FRAMES + 1 spare, so hot-path
# readers (last, prior, live, restore) never decompress. Older entries store zlib bytes.
SNAPSHOT_HOT = PRIOR_FRAMES + 2
# When a pane has been idle this long with accumulated events, summarize the recent
# activity burst once (a {from,to,text} span). The UI collapses events in that time
# range under the summary. Generated once per idle period; reset when the pane works.
IDLE_SUMMARY_AFTER = 60
# Per-pane activity-history ring (memory only — never sent to the model, so growing it
# costs RAM, not tokens; ~150B/event => ~75KB/pane at 500). The model feedback window
# stays small and separate (_recent_events); the summarizer slices its own input.
BURST_HISTORY = 500
DIGEST_HISTORY = 100  # events returned per pane by /api/digest (slice of the ring)
# How long a reported event's text suppresses an identical re-report. Long enough to
# starve the repetition loop (a model re-emitting every heartbeat), short enough that a
# genuinely repeated action later in the session shows up again.
RECENT_EVENT_TTL = 15 * 60

# Volatile bits that repaint constantly on an agent status line even when nothing
# meaningful is happening. Confirmed by diffing live captures: elapsed timers, token
# counts, spinner glyphs, AND the status-line metrics that drift every tick — cost
# ($38.15→$38.31), context %, and the history counters (prompts/tools/MB). Strip them
# so "is this the same screen?" is judged on real content; otherwise the LLM re-fires
# every tick and the card flickers. (These values still reach the UI via the LLM's
# structured fields — we only ignore them for the change check.)
_OMP_BAR = _OMP_CTX_RE.pattern  # omp's context bar: the mark of its status row
_OMP_ROW = rf".*{_OMP_BAR}"  # lookahead body: the rest of this line holds the bar
_VOLATILE_RE = re.compile(
    # durations; fractional seconds only as omp's job timer ("· 3.4s"), so "1.2s" elsewhere
    # stays content rather than leaving a "1." that half-tracks it
    # Each match takes the spaces before it: they right-align the value, so they shift
    # when it changes width (9s→10s, 99.9k→100.0k) and would sign as new content. The run
    # is taken whole and only from its start, so a wide padded row is scanned once, and
    # only after text on its row: a line's indentation is its nesting, which is content.
    r"(?:(?<=[^ \t\n])[ \t]++)?(?:\d+h\s*\d+m|\d+m\s*\d+s|(?<=· )\d+\.\d+s\b|(?<!\.)\d+s\b"
    r"|↓\s*[\d.]+k?|[\d.]+k tokens"  # token counts
    r"|\$[\d.]+"  # cost
    r"|\d+%\s*ctx"  # context percent
    r"|\d+\s*(prompts|tools|imgs)|[\d.]+\s*[KMG]B"  # history counters
    # Codex's own status bar wording for the same drifting metrics Claude Code's
    # patterns above already cover: "Context 36% left", "4.78M used", "weekly 52% left".
    r"|Context\s+\d+%\s+\w+|[\d.]+[KMG]\s+used|weekly\s+\d+%\s+left"
    # omp's status row and subagent meters: "S0.06 (+0.09)" subscription (or "$" metered)
    # and subagent spend, the "▶──3%──╎──272K─" context bar (its dashes shift with spend),
    # per-job "· 3 🛠 · 3 req · 4.2%/272K" tool/request/context counters, and the working
    # row's spinner cell, whatever its style (braille, pulse ○◔◑, ASCII -\|/), found by
    # the elapsed time after it; the idle " π >" has none, so it still reads as changed.
    # Each is matched in its omp-specific shape, and the spend and spinner only on a row
    # carrying that bar, so "release S1.2", "sent 2 req" or "A 14s > x" elsewhere still
    # counts as a change.
    rf"|(?<= > )S[\d.]+(?={_OMP_ROW})|(?<=\d )\(\+\d+\.\d+\)(?={_OMP_ROW})|{_OMP_BAR}[─╎┃\d.KM]*"
    r"|· \d+ 🛠 · \d+ req · [\d.]+%/[\d.]+[KM]"
    rf"|^ ?\S(?= [\dhms ]+ > {_OMP_ROW})"
    # Freehand's pen spinner, only where it leads a row with an elapsed time after it.
    r"|^ ?[◜◠◝◞◡◟](?= [^\n]*\b\d+[hms]\b)"
    r"|[⏳✳✻✶✷✽❋⣾⣽⣻⢿⡿⣟⣯⣷◐◓◑◒▰▱■⬝]"  # spinner glyphs (OpenCode's blocks too)
    # (Codex's moving "sparkle" animation needs more than deletion — see _SPARKLE_RE.)
    # trailing whitespace, outside the group so one run has one quantifier, and only from
    # the run's start: a padded row's every space would otherwise rescan it to the end
    r")|(?<![ \t])[ \t]+$",
    re.MULTILINE,
)

# Codex's ambient "sparkle" animation: single-dot braille scattered over the rows around
# its input box, reshuffled every frame. Unlike the spinners in _VOLATILE_RE it is not one
# cell in a fixed place — the dots MOVE, so deleting the glyph is not enough: the gap it
# leaves shifts with it and the same screen still signs differently. Left alone it made
# every tick look like new content, firing a classification per 1.5s on a pane where
# nothing was happening (and, with each call free to take 20s, starving the tick that
# drives the "stalled" flag).
#
# ANCHORED to the input box rather than hunting glyphs screen-wide. The animation only
# ever plays on the input row and the row either side; treating a lone dot as decoration
# anywhere would erase real single-cell braille (U+2801 is the letter "a", so "⠁"→"⠂" is
# a genuine change) and would let a stray dot in scrollback drag unrelated rows into the
# flattened band. Anchoring also keeps the band FIXED as dots come and go: derived from
# the dots themselves it grew and shrank between frames, so a boundary row was flattened
# in one and not the next — which reintroduced the very churn this removes.
_SPARKLE_RE = re.compile(r"[⠁⠂⠄⠈⠐⠠⡀⢀]")
# Codex's input line: "›" (U+203A) at the left, usually followed by its placeholder.
# Matched on the prompt glyph alone so it anchors once the user has typed — and so it
# still anchors when a sparkle lands flush against it ("›⠁Ask"), which is exactly the
# frame that most needs normalizing.
_CODEX_INPUT_RE = re.compile(r"^\s*\u203a")
# Rows either side of the input line that the band covers. The animation was measured at
# ±1 on every sparkling pane; ±2 is deliberate headroom so the rows immediately outside it
# — the input box's borders, which carry real spacing — are normalized too. The band MUST
# be a function of the anchor alone: any term that depends on where the dots are this
# frame makes it breathe, and a row flattened in one frame and kept verbatim in the next
# re-creates the exact churn this removes.
_SPARKLE_RADIUS = 2
_WS_RUN_RE = re.compile(r"[ \t]+")


def _agy_conversation(pane: tmux.Pane, text: str) -> str | None:
    """The agy conversation in front in the pane, by the presence lock it holds (expunge)."""
    with contextlib.suppress(expunge.Refused, OSError):
        if (s := expunge.identify(pane.pid, text, title=pane.title)).harness == "antigravity":
            return s.session_id
    return None


def _fingerprint(text: str) -> str:
    """Content signature of a pane, ignoring volatile timer/spinner churn.

    Only the visible screen counts (below tmux.VISIBLE_SCREEN, when marked): rows
    sliding through the fixed-size scrollback window above it are not activity, and
    ignoring them keeps a restart's stored hash valid for a screen that sat still.

    Rows in the sparkle band (Codex's input line ± _SPARKLE_RADIUS) have their dots
    blanked and their whitespace flattened, so a dot cannot change the signature by
    moving. The band is fixed by the input line's position, not by where dots happen to
    be this frame, so it does not breathe between frames. Everywhere else the text is
    untouched — including single-cell braille, which is real content — because
    collapsing spacing globally would erase the indentation that distinguishes one
    screen from another (a diff, a tree, nested output)."""
    return _screen_print(text.rsplit(tmux.VISIBLE_SCREEN, 1)[-1])


@tmux.kept
def _screen_print(text: str) -> str:
    text = still(_VOLATILE_RE.sub("", text))
    lines = text.split("\n")
    anchors = [i for i, ln in enumerate(lines) if _CODEX_INPUT_RE.match(ln)]
    if not anchors:
        return text
    band = {
        i
        for a in anchors
        for i in range(max(0, a - _SPARKLE_RADIUS), min(len(lines), a + _SPARKLE_RADIUS + 1))
    }
    for i in band:
        # Blank, don't delete: a dot can land flush against the text ("›⠁Ask"), and
        # removing it outright would weld the words together on that frame only.
        lines[i] = _WS_RUN_RE.sub(" ", _SPARKLE_RE.sub(" ", lines[i])).strip()
    return "\n".join(lines)


def _reflowed(text: str, before: str) -> bool:
    """Is `text` the screen `before`, laid out at another width? Compared as _fingerprint
    sees them (timers and spinners don't count) over the whole capture, since a reflow
    moves rows between scrollback and the screen. Exactly, deliberately: when a reflow also
    pushes the oldest scrollback out of the capture's row budget the two differ, and that
    costs one parse rather than ever taking new text for old."""
    return len({fit.reflow_key(_fingerprint(t.replace(tmux.VISIBLE_SCREEN, "")))
                for t in (text, before)}) == 1


def _turn(said: str | None, text: str) -> str:
    """The turn a card was read from, as push tells one ask from the next: the agent's
    transcript as it stood (`said`, transcript.turn), else the whole capture at any width
    (a resize moves the visible screen's top, not the turn), words and values kept ("ls a
    b" is not "ls ab"; _fingerprint would make "sleep 10s" and "sleep 20s" one). Never the
    card's reading or CARD_VERSION, so a card read again is the same turn."""
    return said or hashlib.sha256(
        fit.reflow_key(text.replace(tmux.VISIBLE_SCREEN, ""), " ").encode()).hexdigest()


def _stamp_identity(s: dict, p: tmux.Pane, *, secret: bool | None = None) -> None:
    """Copy the pane's NAMES, NUMBERS and per-session focus onto a state dict. These
    live outside the captured text — an agent renames the title, tmux rename-window/
    -session changes the label, moving or closing windows renumbers the index, focus
    shifts — all while the screen sits still, so every state path (parse, cached,
    error stub) must restamp them or the phone shows stale identity. `label` resets
    only on a tmux-side RENAME (tmux_label tracks what tmux last said): the parse
    path may have refined it to the agent's own session name (classify.py), and an
    unchanged-screen tick must not revert that refinement."""
    if s.get("tmux_label") != p.label:
        s["label"] = p.label
    # An explicitly set terminal title wins over an inferred conversation name.
    boot_title = s.get("bootstrap_title")
    tool = s.get("identity_tool", s.get("tool"))
    if tool == "shell" or (
        tool not in (None, "unknown") and s.get("bootstrap_tool") not in (None, "unknown", tool)
    ):
        boot_title = None  # history from a previous agent must not name its replacement
    s["title"] = p.display_title or s.get("agent_title") or boot_title
    s["tmux_label"] = p.label
    s["birth"] = getattr(p, "pid", None)  # the incarnation this snapshot describes
    s["session"] = p.session
    s["cwd"] = getattr(p, "cwd", "")
    s["window_index"] = p.window_index
    s["pane_index"] = getattr(p, "pane_index", "")
    s["window_name"] = p.window_name
    s["name"] = getattr(p, "name", "")  # the user's own name for it, which `title` already is
    s["session_active"] = p.session_active
    # at a password prompt: see Pane.secret
    s["secret"] = getattr(p, "secret", False) if secret is None else secret


def _append_events(log: list[dict], events: list[dict], ts: float) -> None:
    """Append events (stamped with `ts`) to a pane's activity-log cache, in place,
    holding it to EVENTS_LOG_MAX by dropping the oldest. See docs/design/activity-log.md."""
    log.extend({**e, "ts": ts} for e in events)
    del log[:-EVENTS_LOG_MAX]


def _activity_ts(pane) -> float | None:
    """tmux's #{window_activity} as a float epoch, or None when absent/garbage.
    getattr, not attribute access: test fixtures and any Pane-shaped stub without the
    field must keep working (they just don't get restart seeding)."""
    try:
        return float(getattr(pane, "window_activity", "") or 0) or None
    except (TypeError, ValueError):
        return None


def _capture_key(pane) -> tuple[str, str, str, str, str] | None:
    """Tmux-reported pane state that must stay identical to skip capture_pane: activity
    epoch, geometry, copy-mode, and remain-on-exit dead flag. None when activity or
    geometry is absent or invalid (e.g. stub panes in tests), forcing a real capture."""
    act = getattr(pane, "window_activity", "")
    width = getattr(pane, "width", "")
    height = getattr(pane, "height", "")
    if not (act and width and height):
        return None
    ts = _activity_ts(pane)
    if ts is None or not math.isfinite(ts) or ts <= 0:
        return None
    return (act, width, height, getattr(pane, "in_mode", ""), getattr(pane, "dead", ""))


def _past_activity(cap_key: tuple[str, str, str, str, str], cap_at: float, now: float) -> bool:
    """A capture at `cap_at` started clear of its pane's last activity, which tmux stamps
    only to the second: one inside that second may have missed the rest of a burst."""
    act = float(cap_key[0])
    return now > act + 2.0 and cap_at > act + 1.0


def _latest(new: dict, shown: dict | None) -> dict:
    """`new`, unless the deck already shows a later read of its pane: an input-driven read
    (request_reparse) can land while a full pass still holds an older one to publish."""
    if shown and new.get("updated_at") and shown.get("updated_at", 0) > new["updated_at"]:
        return shown
    return new


def _server_alive(server: str, current: str) -> bool:
    """Whether another tmux server uid ('<boot_id>:<pid>') may still be running: same
    boot, and its pid exists. A reused pid only keeps a dead server's rows longer."""
    boot, _, pid = server.rpartition(":")
    if boot != current.rpartition(":")[0] or not pid.isdigit() or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # exists, owned by someone else
    return True


def _snap_text(snap: dict) -> str:
    """Return a snapshot's text, decompressing older ring entries on demand."""
    if "text" in snap:
        return snap["text"]
    return zlib.decompress(snap["z"]).decode()


def _append_snapshot(hist: list[dict], snap_id: str, text: str, ts: float) -> None:
    """Append a hot snapshot, compress entries aging past SNAPSHOT_HOT, and enforce cap."""
    hist.append({"id": snap_id, "text": text, "ts": ts})
    del hist[:-SNAPSHOT_HISTORY]
    # Replace (never mutate in place) entries aging past the hot tail so a concurrent
    # reader on the event-loop thread never sees a half-mutated dict.
    for i in range(len(hist) - SNAPSHOT_HOT - 1, -1, -1):
        old = hist[i]
        if "text" not in old:
            break
        hist[i] = {"id": old["id"], "ts": old["ts"],
                   "z": zlib.compress(old["text"].encode(), 1)}


class _Waves:
    """A pass's screens, read in tmux processes of up to WAVE panes each by the first worker
    to reach one that needs a read: that pane and the next ones the silent-pane skip will
    not reuse (as of then), looking past those it will. A fork per wave rather than per
    pane, and each screen taken just before the workers get to it rather than all at the
    pass's start.
    Each read carries its process's start and end (the capture lies between) and every
    pane's input generation from before it."""

    def __init__(self, watcher, panes, listed_at: float | None = None) -> None:
        self._watcher, self._listed_at = watcher, listed_at
        self._panes = list(panes)
        self._at = {p.id: i for i, p in enumerate(self._panes)}
        self._taken: set[str] = set()  # in a wave, or read without one
        self._lock = threading.Lock()
        self._reads: dict[str, Future] = {}

    def take(self, pane_id: str) -> tuple | None:
        reused = partial(self._watcher._likely_reused, listed_at=self._listed_at)  # noqa: SLF001
        wave = None
        with self._lock:
            # Only a pane that needs a read starts a wave: it and the next such panes.
            if (i := self._at.get(pane_id)) is not None and pane_id not in self._taken:
                self._taken.add(pane_id)
                if not reused(self._panes[i]):
                    wave = [self._panes[i]]
                    for j in range(i + 1, len(self._panes)):
                        if len(wave) == WAVE:
                            break
                        p = self._panes[j]
                        if p.id not in self._taken and not reused(p):
                            wave.append(p)
                            self._taken.add(p.id)
                    done = Future()
                    self._reads.update((p.id, done) for p in wave)
        if wave:
            try:
                before = {p.id: self._watcher.pane_input_generation(p.id) for p in wave}
                began, start = time.time(), time.monotonic()
                screens = tmux.capture_panes(wave, mark_dim=True)  # with each one's prompt check
                end = time.monotonic()
                done.set_result({pid: (text, began, start, end, before[pid])
                                 for pid, text in screens.items()})
            except Exception:  # its panes read alone, and nobody waits on it forever
                logger.warning("batched read failed", exc_info=True)
                done.set_result({})
        with self._lock:
            read = self._reads.pop(pane_id, None)
        return read and read.result().get(pane_id)


class Watcher:
    """Holds current pane state + snapshot history, refreshed by an async loop."""

    def __init__(self, target: str | None, use_llm: bool = True, history=None,
                 on_server=None):
        self.history = history
        self.quota_lifted = None  # PlanUsage.lifted, once the daemon has one
        # Called on the first tick that sees each tmux server (after a reboot the daemon
        # starts first), until it returns true: for what tmux must be told.
        self._on_server, self._told = on_server, None  # the server last told, by server_uid
        self.target = target
        # A one-pane watch list sees one pane, and must never replace a server's snapshot.
        self._recorder = Recorder(history) if history and not target else None
        self.pins = SessionPins()
        self.use_llm = use_llm
        self._warned_no_target = False  # warn once, not every poll
        self.states: list[dict] = []  # raw LLM JSON dicts, piped straight to the UI
        self.events_log: dict[
            str, list[dict]
        ] = {}  # pane_id -> activity-log cache [{text, file?, meta?, ts, historical?}]
        self._events_seq: dict[
            str, int
        ] = {}  # pane_id -> monotonic count of events ever appended (refetch signal)
        self.snapshots: dict[str, list[dict]] = {}  # pane_id -> [{id, ts, text|z}]
        self._prev_fp: dict[str, str] = {}  # pane_id -> fingerprint at last parse
        # pane_id -> (agent reply, Codex turn open) at last parse
        self._parsed_reply: dict[str, tuple] = {}
        self._parsed_turn: dict[str, str | None] = {}  # pane_id -> transcript turn at last parse
        self._seen_fp: dict[str, str] = {}  # pane_id -> fingerprint at last CAPTURE
        # pane_id -> (capture_key, cap_wall_time, quiet_reader, secret_ok, text) from the
        # last real capture_pane, used to skip capture on silent panes.
        self._captured: dict[str, tuple] = {}
        # pane_id -> capture wall time of the screen last parsed (distinguishes a
        # skipped-capture transcript parse from a parse of a post-input screen).
        self._parsed_capture_at: dict[str, float] = {}
        self._collection_failed = False
        # Last tick's answer to "is a tmux server running at all?" — lets the UI tell a
        # host after a reboot (no server) from a server with nothing in it.
        self.tmux_running = True
        self._parse_valid: dict[str, bool] = {}
        self._input_generation: dict[str, int] = {}
        # Each run counts from its own random base, so no answer token survives a restart:
        # a pane bumps once per input, a vanishing slice of 2**62. Not the clock, which a
        # rollback or a restored snapshot can repeat.
        self._generation_base = secrets.randbits(62)
        self._input_generation_lock = threading.Lock()
        # pane_id -> (generation, screen, frame) an answer was claimed at (consume_answer);
        # under _input_generation_lock with the generation it bumped.
        self._answered: dict[str, tuple] = {}
        self._parse_fails: dict[str, int] = {}  # pane_id -> consecutive failed parses
        self._dropped: dict[str, tuple] = {}  # pane_id -> (asks, when) drop_question took
        # pane_id -> (until_epoch_or_None, ask_digest, history_uid_or_None) under _publish_lock.
        self._snoozes: dict[str, tuple[float | None, str, str | None]] = {}
        # uid -> the row SQLite should hold, None for no row, until a write confirms it
        # (_write_snoozes); set under _publish_lock with the change to _snoozes it records.
        self._unsaved_snoozes: dict[str, tuple[str, float | None, str] | None] = {}
        # uid -> the last run's, as in _snoozes, until its pane is read.
        self._preloaded_snoozes: dict[str, tuple[float | None, str, str]] = {}
        self._unchanged_since: dict[str, float] = {}
        # When the pane ENTERED its current state — reset only when the activity value or
        # the pending-question identity changes, NOT on cosmetic content churn. The client
        # ticks `now - state_since` live, so idle/waiting durations stay honest even while
        # the pane doesn't re-parse (unlike idle_seconds, a frozen parse-time snapshot).
        self._state_since: dict[str, float] = {}  # pane_id -> ts state was entered
        self._lifted: dict[str, tuple] = {}  # pane_id -> ((screen change, birth), reset)
        self._state_key: dict[str, tuple] = {}  # pane_id -> (activity, question) at entry
        self._tool: dict[
            str, tuple[str, float]
        ] = {}  # pane_id -> (agent tool, last-seen ts)
        self._live_seen: dict[
            str, float
        ] = {}  # pane_id -> monotonic ts of last live poll; drives has_live_viewer
        self._deck_seen = float("-inf")  # monotonic ts of the last visible app's poll
        self._state: dict[
            str, dict
        ] = {}  # pane_id -> last parsed dict (reused between parses)
        self._recent_events: dict[
            str, list[tuple[str, float]]
        ] = {}  # pane_id -> recently-emitted (event text, ts); TTL-expired on read
        self._last_dropped: dict[
            str, list[str]
        ] = {}  # pane_id -> texts dropped by the dedup guard last parse (log throttle)
        self._burst: dict[
            str, dict
        ] = {}  # pane_id -> {events:[{text,ts}]} for the current activity burst
        self._summary: dict[
            str, dict
        ] = {}  # pane_id -> cached {from,to,text} idle summary
        self._repositories: dict[
            str, tuple[str, str | None]
        ] = {}  # pane_id -> (cwd, GitHub owner/name)
        self._repo_by_cwd: dict[
            str, tuple[str | None, float]
        ] = {}  # cwd -> (GitHub owner/name, monotonic expiry); single TTL cache shared across panes
        self._repo_lock = threading.Lock()
        self._list_panes_lock = threading.Lock()  # orders tmux.list_panes() with _next_repo_seq()
        self._repo_seq: int = 0  # bumped on each tmux pane listing / direct lookup
        self._repo_pane_seq: dict[str, int] = {}  # pane_id -> seq of latest live write
        self._repo_inflight: dict[str, tuple[threading.Event, list[str | None]]] = {}
        self._tick_repos: dict[str, str | None] | None = None  # frozen cwd -> repo for active tick
        self._prs: dict[str, list[dict]] = {}  # pane_id -> accumulated semantic associations
        self._prs_lock = threading.Lock()  # short, so a move never waits on a pane's read
        self._link_seen: dict[str, dict[str, float]] = {}  # pane_id -> screen link -> first shown
        self._pr_titles = PRTitles()
        self._birth: dict[str, str] = {}  # pane_id -> pane pid; detects recycled ids
        self._forgotten: set[str] = set()  # checkpoint keys Expunge deleted
        self._undeleted: set[str] = set()  # ...whose row deletion is still to be retried
        self._forget_lock = threading.Lock()
        # Restart checkpoints: the preload (uid -> row, None until read), the tmux server
        # they are keyed under, and pane_id -> what was last written (skip if unchanged).
        self._checkpoints: dict[str, dict] | None = None
        self._pool = ThreadPoolExecutor(max_workers=TICK_WORKERS, thread_name_prefix="tick")
        self._waves: _Waves | None = None  # this pass's batched screens
        self._looked: dict[str, float] = {}  # pane -> when its newest processed capture ended
        self._server: str | None = None
        self._checkpointed: dict[str, tuple] = {}
        # The ask log (docs/design/ask-log.md): pane_id -> the row of the ask it shows; the
        # open rows the last run left, until read (None until loaded); and what happened
        # to them since the last write, in order.
        self._showing: dict[str, dict] = {}
        self._resumed: dict[str, tuple[str, float]] | None = None
        self._ask_events: list[tuple[str, dict]] = []
        self._asks_retry = 0.0  # a failed write waits until then
        self._asks_writing = threading.Lock()  # one writer, from taking events to commit
        self._boot: dict[
            str, dict
        ] = {}  # pane_id -> bootstrap {summary, name, events, ts, seq}; ts/seq gate refreshes
        self._boot_tries: dict[
            str, tuple[int, float]
        ] = {}  # pane_id -> (attempts, last attempt ts)
        self._last_tick: float = (
            0.0  # wall time of the last loop iteration (staleness check)
        )
        self._booted: bool = False  # set once tmux inventory has been published
        self._task: asyncio.Task | None = None
        self._control: control.Control | None = None  # the running loop's, from start()
        self._focus: str | None = None  # the latest focused pane read, as _read_focus keeps it
        self._focus_read = 0  # ...and which read (counted by _focus_reads) it came from
        self._focus_reads = 0
        self._competing = False  # terminals attached to more than one session (_tick)
        # Input-driven reparse: request_reparse() adds pane ids here and wakes the loop
        # so a submitted answer/keypress re-parses within a capture, not a poll interval.
        self._force_parse: set[str] = set()
        self._forced_this_tick: set[str] = set()  # drained from _force_parse per _tick
        self._queued: dict[str, float] = {}  # pane -> latest input awaiting its own read
        self._pane_locks: dict[str, threading.RLock] = {}  # one read per pane at a time
        self._inputs = ThreadPoolExecutor(max_workers=INPUT_WORKERS, thread_name_prefix="input")
        self._wake = asyncio.Event()
        self._evloop: asyncio.AbstractEventLoop | None = None  # set in start()
        # State long-poll: a monotonic version bumped only when the DECK-relevant view
        # actually changes (pane switch, add/remove, label/activity, new events), so the
        # /api/state hold returns the instant something the phone renders changes — not on
        # every 1.5s tick. _state_changed wakes waiters; it lives on the loop, so _tick
        # (a worker thread) flips it via call_soon_threadsafe.
        self._state_version = 0
        # None (not "") so the FIRST tick always bumps to version 1 — even to an empty
        # deck (tmux down / no panes), whose fingerprint is "". Otherwise version would
        # stay 0 through a prolonged empty state and the long-poll (which only engages at
        # version > 0) would never kick in.
        self._state_fp: tuple | None = None
        self._state_changed = asyncio.Event()
        self._publish_lock = threading.Lock()  # deck writers vs. drop_panes (a request thread)

    def state_version(self) -> int:
        """Monotonic version of the deck-relevant view; bumped only when it changes.
        The /api/state long-poll returns as soon as this passes the client's version."""
        return self._state_version

    # ASYNC109 is suppressed below. The rule wants the caller to wrap this in a cancel
    # scope instead, but that changes the contract: this returns the current version on
    # timeout rather than raising, because the HTTP long-poll behind it has to answer
    # with a version either way.
    async def wait_for_state_change(self, since: int, timeout: float) -> int:  # noqa: ASYNC109
        """Hold until state_version() advances past `since`, or `timeout` elapses; return
        the current version either way. The version is the truth (the Event is only a
        wake nudge). We CLEAR the Event *before* re-checking the version, so a bump that
        lands after our check but before our wait() leaves the Event set and wait()
        returns at once — no missed wakeup. (_bump only ever sets, never clears.)"""
        deadline = time.monotonic() + timeout
        while True:
            self._state_changed.clear()
            if self._state_version > since:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(self._state_changed.wait(), timeout=remaining)
            except TimeoutError:
                break
        return self._state_version

    def is_stale(self) -> bool:
        """True if the loop hasn't ticked recently — the watcher is dead/stalled and
        the served state is frozen. Surfaced to the UI so a dead loop is VISIBLE
        instead of silently serving stale cards (as happened after a resize/reload)."""
        return (
            self._collection_failed
            or (self._last_tick > 0 and (time.time() - self._last_tick) > STALE_AFTER_SECONDS)
        )

    def booted(self) -> bool:
        """Whether tmux inventory is known, not whether classification has finished.
        Before discovery succeeds an empty state means loading. Afterwards, identities
        are visible immediately and unknown activities fill in as parses finish."""
        return self._booted

    def start(self) -> None:
        self._evloop = asyncio.get_running_loop()  # for thread-safe _wake from handlers
        # The stale clock starts now, not at the first tick's end: a boot tick that hangs
        # is the stall the phone most needs to see, and it used to read as healthy.
        self._last_tick = time.time()
        self._control = control.Control(self._check_active_fast)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._write_asks(final=True)  # showings still up stay open for the next run
        self._pr_titles.close()
        stale.close()
        self._pool.shutdown(wait=False)  # queued panes drain: the tick waits on each
        self._inputs.shutdown(wait=False)
        if self._control:
            self._control.close()
        if self._task:
            self._task.cancel()

    def digest(self) -> list[dict]:
        """Per-pane current state PLUS recent history, for agent/programmatic consumers.

        /api/state is shaped for the phone: it carries only the events NEW in the last
        parse (the phone refetches the server-side event log via events_seq), so a
        one-shot reader sees an empty feed and no past. This view exposes what the
        watcher already tracks —
        the burst ring (recent timestamped events) and the cached idle summary — so one
        GET answers "what has been going on in each pane," no client-side accumulation
        and no extra LLM calls."""
        out, now = [], time.time()
        for s in map(dict, self.states):  # copied: an answer on a request thread edits it
            pid = s.get("pane_id")
            snoozed = self.snoozed_ask(s, now)
            q = s["question"] if isinstance(s.get("question"), dict) else {}
            burst = self._burst.get(pid) or {}
            out.append(
                {
                    "pane_id": pid,
                    "label": s.get("label"),
                    "title": s.get("title"),  # self-published title, or bootstrap name
                    "cwd": s.get("cwd"),
                    "session": s.get("session"),  # the list row's session chip
                    "window_index": s.get("window_index"),
                    "pane_index": s.get("pane_index"),  # with the two above: the audit's address
                    "tool": s.get("tool"),
                    "tmux_active": s.get("tmux_active"),  # the pane tmux has focused
                    "pinned": s.get("pinned"),  # when the user pinned it to the list's top
                    "activity": s.get("activity"),
                    "snooze": s.get("snooze"),  # {"until": epoch or None}: put off by the user
                    "birth": s.get("birth") or self._birth.get(pid),  # this pane's process
                    "ask_id": s.get("ask_id"),  # the question shown, as a snooze names it
                    # The phone's Needs you (pane-model.js needsYou), a snoozed ask left out
                    # but still flagged: it waits on the user, just not now.
                    "needs_you": self._is_needs_you(s) and not snoozed,
                    "snoozed": snoozed,
                    "idle_seconds": s.get("idle_seconds"),
                    "state_since": s.get("state_since"),  # ts state entered; client ticks it
                    "headline": s.get("headline"),
                    # The name the user gave the window, else None: tmux.Pane.label is the
                    # window name exactly when it is one (not a "claude" or "<session>:<N>").
                    "window_name": s.get("window_name") if s.get("window_name")
                    == s.get("tmux_label") else None,
                    "prs": shown(self._prs.get(pid, []), s.get("working_prs")),
                    "question": self._question_prompt(s),
                    "ask": q.get("ask"),  # the question restated to read away from the screen
                    "context": q.get("context"),  # the widget it is about, as drawn
                    "menu": self._question_menu(s),
                    # LLM one-liner for the last activity burst (present once the pane
                    # has idled past the summary threshold; None while actively working).
                    "summary": (self._summary.get(pid) or {}).get("text"),
                    # Recent activity, newest last, straight from the burst ring.
                    "history": [
                        {"ts": e["ts"], "text": e["text"]}
                        for e in (burst.get("events") or [])[-DIGEST_HISTORY:]
                    ],
                }
            )
        return out

    def checkpoint_key(self, pane_id: str, pid: str) -> str:
        """The key of this pane incarnation's stored card, under the live tmux server (raises
        if tmux can't name it). Taken before the pane closes: a new server may have started
        by the time it is used."""
        return pane_key(tmux.server_uid(strict=True), pane_id, pid)

    def forget_checkpoint(self, uid: str) -> bool:
        """Delete a stored card (Expunge), and never write it again: a tick that captured
        the pane before it closed can still be on its way to saving."""
        with self._forget_lock:  # never between a tick's filter and its save
            self._forgotten.add(uid)
            self._undeleted.add(uid)
        return self._delete_forgotten()

    def _delete_forgotten(self) -> bool:
        """Delete the forgotten rows not yet deleted; whether none is left. A busy database
        is retried every tick, and meanwhile the tombstone keeps the row from coming back."""
        with self._forget_lock:
            if not self._undeleted:
                return True
            if not self.history:  # no database to clean: can't say the card is gone
                return False
            try:
                uids = list(self._undeleted)
                self.history.delete_checkpoints(uids)
                self.history.save_snoozes(dict.fromkeys(uids))
                self._undeleted.clear()
            except (OSError, sqlite3.Error):
                logger.warning("could not delete an expunged checkpoint; retrying next tick",
                               exc_info=True)
            return not self._undeleted

    def snapshot_text(self, pane_id: str, snap_id: str) -> str | None:
        for s in list(self.snapshots.get(pane_id, ())):
            if s["id"] == snap_id:
                # Snapshots hold LLM-facing dim-marked text; the phone renders raw
                # terminal text, so the markers come off here.
                return tmux.strip_dim(_snap_text(s))
        return None

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self._tick)
            except Exception:  # never let one bad tick kill the loop
                self._collection_failed = True
                logger.warning("watcher tick failed", exc_info=True)
            self._last_tick = time.time()
            # A pane switch is the thing the user notices most (they just moved). Control mode
            # reports it the moment it happens; without, poll ONLY the active pane id between
            # full ticks — a single cheap tmux call, no capture/LLM — so it shows in
            # ≤FAST_POLL instead of up to POLL_SECONDS. A full tick still runs every
            # POLL_SECONDS (or on a request_reparse wake) for content/activity.
            deadline = time.monotonic() + POLL_SECONDS
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                polled = self._competing or not (self._control and self._control.live)
                wait = min(FAST_POLL, remaining) if polled else remaining
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=wait)
                    self._wake.clear()  # a request_reparse wake — do a full tick now
                    break
                except TimeoutError:
                    # Fast slice elapsed with no wake: cheap active-pane check, then keep
                    # slicing until the full-tick deadline.
                    if not polled:
                        break
                    try:
                        await asyncio.to_thread(self._check_active_fast)
                    except Exception:  # a bad fast check must not kill the loop
                        logger.debug("fast active-pane check failed", exc_info=True)

    def _check_active_fast(self) -> None:
        """Cheap check (a worker thread, or control mode's on a focus move): if tmux's focused
        pane changed, flip tmux_active on the CACHED states and bump the version so the
        /api/state hold returns immediately — no capture, no LLM. The next full tick
        reconciles anyway."""
        if not self.states:
            return
        focused = self._read_focus()
        # None means a transient tmux error (not "no pane focused") — don't treat it as a
        # real focus change, or we'd clear tmux_active on every card and bump the version,
        # briefly dropping the UI's active selection. The next full tick reconciles.
        if focused is None:
            return
        with self._publish_lock:  # against drop_panes publishing a smaller deck meanwhile
            focused = self._focus  # a read begun later may have landed meanwhile
            cur = next((s.get("pane_id") for s in self.states if s.get("tmux_active")), None)
            if focused == cur:
                return
            for s in self.states:
                s["tmux_active"] = s.get("pane_id") == focused
            self._bump_state_if_changed(self.states)

    def _read_focus(self) -> str | None:
        """tmux's focused pane, kept as the one every publish marks unless a read begun later
        has landed first: control mode's focus check runs beside the tick, and a tick that read
        focus before a switch must not publish it after the check showed the switch."""
        with self._publish_lock:
            self._focus_reads += 1
            n = self._focus_reads
        focused = tmux.active_pane_id()
        with self._publish_lock:
            if focused is not None and n > self._focus_read:
                self._focus, self._focus_read = focused, n
        return focused

    def request_reparse(self, pane_id: str) -> None:
        """Re-parse `pane_id` because input (a submitted answer, a sent key) changed it:
        on its own thread SETTLE_SECONDS from now, ahead of the full pass, which spends a
        model call on every changed pane and takes tens of seconds on a big fleet. A pane
        the deck does not show (just opened or killed), or a watcher not running, forces it
        into a full tick woken now instead, which discovers or drops it. Called from request
        handler threads; sends landing before the read starts share it."""
        since = time.time()
        if self._evloop is None or all(s.get("pane_id") != pane_id for s in self.states):
            self._force_parse.add(pane_id)
            self.wake()
            return
        with self._publish_lock:
            queued = pane_id in self._queued
            self._queued[pane_id] = since
        if not queued:
            try:
                self._inputs.submit(self._reparse_now, pane_id)
            except RuntimeError:  # shut down: the keys went out, nothing left to show
                pass

    def _reparse_now(self, pane_id: str) -> None:
        """request_reparse's read: the full pass's per-pane path, published alone."""
        time.sleep(SETTLE_SECONDS)  # sends meanwhile join this read
        with self._publish_lock:
            since = self._queued.pop(pane_id)
        try:
            listed_at = time.monotonic()
            rows, obs_seq = self._list_panes_with_seq()
            pane = next(p for p in tmux.dedupe_grouped(rows)  # the pane the tick
                        if p.id == pane_id and p.pid == self._birth.get(p.id))  # knows, not a reuse
            s = self._finish(
                dict(self._tick_pane(pane, since, repo_seq=obs_seq, listed_at=listed_at)), pane,
            )
        except Exception:  # gone, or tmux failed: the full tick reads it instead
            logger.info("input-driven read of %s failed", pane_id, exc_info=True)
            self._force_parse.add(pane_id)
            self.wake()
            return
        now = time.time()
        with self._publish_lock:
            if self._birth.get(pane_id) != pane.pid:  # its id was reused during the read
                return
            merged = []
            for x in self.states:
                if x.get("pane_id") == pane_id:
                    card = dict(_latest({**s, "tmux_active": x.get("tmux_active"),
                                                  "pinned": x.get("pinned")}, x))
                    self._apply_snooze_locked(card, now)
                    merged.append(card)
                else:
                    merged.append(x)
            self.states = merged
            self._bump_state_if_changed(self.states)
        self._write_snoozes()
        self._write_asks()

    def wake(self) -> None:
        """Run a full tick now, re-parsing only what changed on screen: it restamps every
        pane's names (_stamp_identity), so a rename shows without an LLM call."""
        # Nothing is lost if the loop has closed: a pane id stays in _force_parse (if forced)
        # for a running loop's next tick.
        self._set_on_loop(self._wake)

    def _set_on_loop(self, event: asyncio.Event) -> None:
        """Set an event that lives on the loop, from any thread. No loop yet (the very first
        tick, before start finished) or one already closed (shutdown) has nobody waiting, and
        must not fail the caller, whose tmux send may already have succeeded."""
        if self._evloop is not None:
            with contextlib.suppress(RuntimeError):
                self._evloop.call_soon_threadsafe(event.set)

    def pin(self, pane_id: str, birth: str, session: str | None, unpin: float | None) -> bool:
        """Pin this pane's session, or `unpin` the pin made then (session_pins), published at
        once; False if the deck no longer shows this incarnation, or nothing proves which tmux
        server it is on."""
        with self._publish_lock:
            card = next((s for s in self.states
                         if s.get("pane_id") == pane_id and s.get("birth") == birth), None)
            if not (card and self._server):
                return False
            if unpin:
                self.pins.unpin(unpin)
            else:
                self.pins.pin(pane_key(self._server, pane_id, birth), card, session)
            self.states = [{**s, "pinned": self.pins.at(s)} for s in self.states]
            self._bump_state_if_changed(self.states)
        if self._recorder:  # follow it from now, not from up to a minute on
            self._recorder.due()
        self.wake()
        return True

    def drop_panes(self, pane_ids: set[str]) -> None:
        """Unpublish panes the daemon just killed, so the next /api/state omits them rather
        than serving them until a tick notices; then wake that tick to reconcile. A tick
        already running read tmux before the kill and may publish them once more (the client
        hides those, app.js endPane)."""
        with self._publish_lock:  # a tick publishing meanwhile must not swallow the bump
            self.states = [s for s in self.states if s.get("pane_id") not in pane_ids]
            self._bump_state_if_changed(self.states)
        for pane_id in pane_ids:
            self.request_reparse(pane_id)

    def drop_question(self, pane_id: str, prompt: str) -> None:
        """The question asking `prompt` was answered and its screen no longer shows it:
        publish the card without it now. The parse already forced corrects anything else;
        until then the agent is taken to be at work on the answer. A parse of a capture
        taken before now is held to the same (_tick_pane), so a tick already reading the
        old dialog cannot put it back; a different question is never touched."""
        with self._publish_lock:
            if self._held_snooze_locked(pane_id):  # the answer ended its own (pane_input),
                return  # so this one is of a later question under the same prompt
            now = time.time()
            shown = [s for s in self.states if s.get("pane_id") == pane_id]
            cards = [s for s in (self._state.get(pane_id), *shown) if s]
            asked = {self._pending_key(s)[1:] for s in cards if self._question_prompt(s) == prompt}
            if not asked:  # dropped already (a second report): keep that guard as it is
                return
            self._dropped[pane_id] = asked, now
            dropped = [s for s in cards if self._drop_question(s, asked)]
            if any(s is c for s in dropped for c in shown):  # answered on the dashboard:
                self._end_ask_locked(pane_id, now)  # a return is a showing of its own
            if dropped:  # the clock in the new state starts at the answer, not the next parse
                since = self._state_since_for(pane_id, dropped[0], now)
                for s in dropped:
                    s["state_since"] = since
            self._bump_state_if_changed(self.states)

    def invalidate_input_actions(self, pane_id: str, answered: tuple = ()) -> None:
        """Invalidate actions before a pane-input transaction can take its send lock.
        `answered`: the (screen, frame) a claimed answer was read from (consume_answer)."""
        with self._input_generation_lock:
            generation = self._input_generation.get(pane_id, self._generation_base) + 1
            self._input_generation[pane_id] = generation
            if answered:
                self._answered[pane_id] = generation, *answered

    def consume_answer(self, pane_id: str, screen: str, frame: str) -> None:
        """An answer claimed on this capture is about to be sent: invalidate every token,
        and keep the question it answered consumed until a parse reads it gone. send-keys
        returning only queues the key, so the reparse that follows can still capture the
        old menu, and stamping it with the new generation would reissue a token whose
        digit lands on whatever prompt comes next."""
        self.invalidate_input_actions(pane_id, (screen, frame))

    @staticmethod
    def _is_needs_you(state: dict) -> bool:
        return state.get("activity") == "waiting" and state.get("waiting_on") != "external"

    @staticmethod
    def snoozed_ask(state: dict, now: float) -> bool:
        """An ask snoozed only until its deadline, as the phone reads it (pane-model.js
        isSnoozed), not until the watcher next republishes the pane."""
        until = (state.get("snooze") or {"until": 0}).get("until")
        return Watcher._is_needs_you(state) and (until is None or until > now)

    # A tuple, not a set: a binding is model JSON, and a list in its place can't be hashed.
    _CURSOR_KEYS = ("Up", "Down", "Left", "Right", "Enter", "Tab", "BTab",
                    "Space", "Home", "End", "PageUp", "PageDown")

    @staticmethod
    def _ask_digest(state: dict) -> str:
        """Stable SHA-256 digest of a Needs-you prompt's identity. Interactive pickers
        include options, keys, and normalized cursor keymap (not highlight `selected`, and
        not free-text suggested replies); questionless cards include offers and rewind.
        Scrolling a long picker past its edge changes the options it draws, so it wakes a
        snoozed one: two cards can't tell that from new choices under the same prompt, and
        showing a question to whoever is moving in it beats hiding a new one.
        Only the digest is persisted to SQLite."""
        q = state.get("question") if isinstance(state.get("question"), dict) else {}
        style = q.get("answer_style") if isinstance(q.get("answer_style"), str) else None
        choices: tuple = ()
        if style in ("menu", "cursor", "key"):
            opts = tuple(q["options"]) if isinstance(q.get("options"), list) else ()
            keys = tuple(q["keys"]) if isinstance(q.get("keys"), list) else ()
            km = q.get("keymap") if isinstance(q.get("keymap"), dict) else {}
            select = km.get("select") if km.get("select") in Watcher._CURSOR_KEYS else None
            def _dir(name: str) -> str | None:
                v = km.get(name)
                return v if v in Watcher._CURSOR_KEYS and v != select else None
            keymap = (_dir("next"), _dir("prev"), select, km.get("search") is True)
            choices = (opts, keys, keymap)
        offers = ()
        rewind = None
        if not q:
            raw_offers = state.get("offers")
            offers = tuple(raw_offers) if isinstance(raw_offers, list) else ()
            rewind = state.get("rewind")
        raw = json.dumps(
            (Watcher._pending_key(state), style, choices, offers, rewind),
            default=str, sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def _write_snoozes(self) -> bool:
        """Bring SQLite level with memory; whether it now is. Whatever a busy database
        refuses stays in `_unsaved_snoozes`, and every tick tries it again."""
        if not self._unsaved_snoozes:
            return True
        with self._forget_lock:  # one write at a time, and never back over an Expunge
            with self._publish_lock:
                rows = dict(self._unsaved_snoozes)
            try:
                self.history.save_snoozes(
                    {u: None if u in self._forgotten else row for u, row in rows.items()})
            except (OSError, sqlite3.Error):
                logger.warning("Could not save pane snoozes; retrying next tick", exc_info=True)
                return False
            with self._publish_lock:  # what changed during the write is still to be saved
                self._unsaved_snoozes = {u: row for u, row in self._unsaved_snoozes.items()
                                         if u not in rows or rows[u] != row}
        return True

    def _held_snooze_locked(self, pane_id: str) -> tuple[float | None, str, str | None] | None:
        """A pane's snooze, be it one the last run saved and this one has yet to restore.
        Those are all this server's, whose name a failed lookup can lose for a tick."""
        pane = pane_key("", pane_id, self._birth.get(pane_id))
        return self._snoozes.get(pane_id) or next(
            (held for uid, held in self._preloaded_snoozes.items() if uid.endswith(pane)), None)

    def held_snooze(self, pane_id: str) -> tuple | None:
        """The pane's snooze, for wake_pane(only=...) to tell from any later one."""
        with self._publish_lock:
            return self._held_snooze_locked(pane_id)

    def _clear_snooze_locked(self, pane_id: str) -> None:
        held = self._held_snooze_locked(pane_id)
        if held is None:
            return
        self._snoozes.pop(pane_id, None)
        if uid := held[2]:
            self._preloaded_snoozes.pop(uid, None)
            self._unsaved_snoozes[uid] = None
        for s in self.states:
            if s.get("pane_id") == pane_id:
                s.pop("snooze", None)

    def _apply_snooze_locked(self, s: dict, now: float) -> None:
        """Stamp `ask_id` and the active snooze on a card about to be published, or wake the
        pane where its time is up or it no longer asks what was snoozed."""
        s.pop("snooze", None)
        pid = s.get("pane_id")
        if not pid:
            return
        if self._is_needs_you(s):
            s["ask_id"] = self._ask_digest(s)
        else:
            s.pop("ask_id", None)
        # A saved snooze waits for the pane's first real classification or restored
        # checkpoint: startup placeholders lack `parsed_at`, and a startup screen that
        # exhausts its parse retries retires unread with `parse_ok=False`.
        read = (s.get("parsed_at") and s.get("parse_ok") is not False
                and self._parse_valid.get(pid, True))
        if read and s.get("activity") != "unknown" and "unconfirmed" not in s:
            self._track_ask_locked(pid, s, now)
        if read and (held := self._held_snooze_locked(pid)):
            if pid not in self._snoozes:
                self._nudge_at(pid, held)
            self._snoozes[pid] = held
            self._preloaded_snoozes.pop(held[2], None)
        if pid not in self._snoozes:
            return
        until, ask_digest, _ = self._snoozes[pid]
        if (until is not None and now >= until) or (read and s.get("ask_id") != ask_digest):
            self._clear_snooze_locked(pid)
        else:
            s["snooze"] = {"until": until}

    def _nudge_at(self, pane_id: str, held: tuple) -> None:
        """Pass the version on when snooze `held` runs out: digest() drops it at its deadline,
        and Live rereads it then rather than at the pane's next publish, a long tick delays."""
        def arm() -> None:  # on the loop, so the wait counts from now, not from when queued
            loop.call_later(max(0.0, held[0] - time.time()), expire)

        def expire() -> None:
            if self._snoozes.get(pane_id) is not held:  # woken, answered or snoozed anew since
                return
            if time.time() < held[0]:  # the clock stepped back meanwhile
                arm()
            else:
                self.nudge()

        if held[0] is not None and (loop := self._evloop) is not None:
            with contextlib.suppress(RuntimeError):  # loop closed: nobody is listening
                loop.call_soon_threadsafe(arm)

    def is_snoozed(self, pane_id: str, now: float | None = None) -> bool:
        """Whether `pane_id` currently has an active snooze (for push serialization)."""
        now = time.time() if now is None else now
        with self._publish_lock:
            entry = self._snoozes.get(pane_id)
            return entry is not None and (entry[0] is None or entry[0] > now)

    def snooze_pane(self, pane_id: str, until: float | None, *,
                    birth: str = "", ask_id: str = "",
                    stop: threading.Event | None = None) -> tuple[str, str | None]:
        """Suppress a Needs-you pane until `until` (epoch seconds) or the prompt changes.
        With "ok", the birth it snoozed: tmux may give the id to a new pane while this saves.
        A deadline passed, or a `stop` set, while the caller waited for a lock snoozes nothing."""
        with self._publish_lock:
            if stop is not None and stop.is_set():
                raise asyncio.CancelledError
            if until is not None and until <= time.time():
                return "invalid_until", None
            shown = next((s for s in self.states if s.get("pane_id") == pane_id), None)
            if shown is None:
                return "not_found", None
            pane_birth = shown.get("birth") or self._birth.get(pane_id)
            if birth and pane_birth and pane_birth != birth:
                return "birth_mismatch", None
            # The card outlived its process: gone, or its id reused, and not yet republished.
            if pane_birth != self._birth.get(pane_id):
                return "birth_mismatch", None
            if not self._is_needs_you(shown):
                return "not_needs_you", None
            ask_digest, server = shown["ask_id"], self._server
            if ask_id and ask_id != ask_digest:
                return "ask_mismatch", None
            if self.history and not server:  # the saved row can't be named, only left behind
                return "unsaved", None
            uid = pane_key(server, pane_id, pane_birth) if self.history else None
            if uid:
                self._unsaved_snoozes[uid] = (server, until, ask_digest)
            self._snoozes[pane_id] = held = (until, ask_digest, uid)
            self._nudge_at(pane_id, held)
            shown["snooze"] = {"until": until}
            self._bump_state_if_changed(self.states)
        self._write_snoozes()
        return "ok", pane_birth

    def wake_pane(self, pane_id: str, *, birth: str = "", only: tuple | None = None) -> str:
        """Clear any snooze on `pane_id` now, or `only` that one (held_snooze). "unsaved" is
        a pane that is awake while its saved row isn't gone yet, so a restart before a retry
        lands would bring it back."""
        with self._publish_lock:
            shown = next((s for s in self.states if s.get("pane_id") == pane_id), {})
            pane_birth = shown.get("birth") or self._birth.get(pane_id)
            if birth and pane_birth and pane_birth != birth:
                return "birth_mismatch"
            if only and self._held_snooze_locked(pane_id) is not only:
                return "ok"
            self._clear_snooze_locked(pane_id)
            self._bump_state_if_changed(self.states)
        return "ok" if self._write_snoozes() else "unsaved"

    def _tick(self) -> None:
        self._delete_forgotten()
        self._write_snoozes()
        self.tmux_running = tmux.server_running()
        # Not strict: that needs Linux's boot id, and macOS's tmux must be told too.
        if self.tmux_running and self._on_server and (uid := tmux.server_uid()) != self._told:
            self._told = uid if self._on_server() else None
        if not self.tmux_running:
            self._collection_failed, self._told = False, None  # its successor may reuse the pid
            self._gc(set())  # confirmed server absence ends every pane lifetime
            self._publish_states([])
            return
        server = None
        try:
            server = tmux.server_uid(strict=True)
        except (OSError, subprocess.CalledProcessError):
            pass  # Publish UI state, but leave history unobserved without proof.
        history_server = server if self.history is not None else None
        held = self._held()  # before the listing: a window a move opens after it is no closed one
        # Multi-pane: watch every pane (or just the configured target if set). Each
        # pane's per-tick work is keyed by pane.id, so panes are fully independent.
        listed_at = time.monotonic()
        if self.target:
            with self._list_panes_lock:
                p = tmux.find_pane(self.target)
                obs_seq = self._next_repo_seq()
            if p is None and not self._warned_no_target:
                self._warned_no_target = True
                logger.warning(
                    "TMUXRC_TARGET=%r matches no pane — watching nothing. Use a pane id "
                    "(%%3) or a numeric tmux address (session:window_index[.pane_index], "
                    "e.g. work:0.0); those always work. Names match only the pane's "
                    "derived label (named window, else session, else cwd basename), and "
                    "the title shown on a card is not necessarily a valid target.",
                    self.target,
                )
            panes = [p] if p else []
            rows = tmux.list_panes() if p else []
            if p:  # every session's row for it: an attached group sibling counts too
                fit.release_attached([r for r in rows if r.id == p.id])
        else:
            rows, obs_seq = self._list_panes_with_seq()
            fit.release_attached(rows)  # every session's rows: any attached one counts
            panes = tmux.dedupe_grouped(rows)
        if self._control:
            self._control.watch(panes)
            # Terminals on two sessions (group members too) compete for focus by who typed
            # last, which no notification reports: then focus is polled even so.
            self._competing = len({r.session for r in rows if r.is_attached}) > 1
        if history_server and self._checkpoints is None:
            self._load_checkpoints(history_server, None if self.target else panes)
        self._server = server
        if not panes:
            self._collection_failed = False
            if not self.target:
                self._gc(set())  # empty inventory, not just an unmatched target label
            if self._recorder and history_server:  # alive on another tool's sessions alone
                self._recorder.tick([])  # the user closed theirs: nothing to offer back
            self._publish_states([], record_history=history_server is not None,
                                 history_server=history_server)
            return
        alive = {p.id for p in panes}
        # Which panes this tick is seeing for the first time — computed BEFORE the birth
        # bookkeeping below updates _birth (a recycled id counts as new: different pid).
        fresh = {p.id for p in panes if self._birth.get(p.id) != p.pid}
        # tmux recycles pane ids on close ("%3" freed, reassigned to a new pane). If an
        # id's pid changed, it's a different pane wearing the old id — evict the previous
        # pane's buffers so its snapshots/events don't bleed into the new one. Emit
        # lifecycle telemetry at the two birth transitions: a brand-new id, and a recycled
        # id (which is a removal of the old occupant + a fresh creation).
        for p in panes:
            if p.id not in fresh:
                continue
            with self._pane_lock(p.id):  # never under an input-driven read
                if p.id in self._birth:
                    self._forget(p.id)  # recycled id: emits pane_removed for the old occupant
                self._birth[p.id] = p.pid
            self._pane_event("pane_created", pane_id=p.id, label=p.label, tool=None)
        # The saved pins, before any card publishes; moves wait for the sample, taken this tick
        # where a pin's pane has just closed.
        if server and self.pins.resolve(server, panes, {}, 0) and self._recorder:
            self._recorder.due()
        # Publish identity BEFORE the slow work whenever a pane the phone has never seen
        # is in this inventory — at startup (every pane is new) and equally when a window
        # is opened mid-session (#176 generalized). Discovery is cheap; making a brand-new
        # card wait for capture + classification is what made the dock's "+" feel like it
        # had done nothing for a second or more. Panes already classified keep their last
        # state in this pre-publish, so an existing card never flickers back to "unknown".
        # A card still pending (no parsed_at: its first read failed) is the same case: its
        # summary shows the moment it lands, not after the slowest other pane.
        pending = any(not s.get("parsed_at") for s in self.states)
        prepublish = not self._booted or bool(fresh) or pending
        states = []
        if prepublish:
            # Never seed the parse cache with these placeholders.
            self._read_focus()  # every publish marks it
            shown = {s.get("pane_id"): s for s in self.states}
            for p in panes:
                # A pane already classified keeps its last state here, so republishing
                # for a NEW pane's sake never flickers an existing card back to "unknown".
                # The deck's own card, not the parse cache: it carries the fields merged in
                # later in the tick — events_seq, the bootstrap's session_summary and title —
                # so a carried-over card keeps everything the client last saw rather than
                # appearing to reset its activity log every time some OTHER pane opens, and
                # an ask the cache holds unconfirmed (_confirmed) is never published here.
                prior = None if p.id in fresh else shown.get(p.id)
                # A placeholder still has an age: tmux's own last activity, until the
                # pane's first tick (which can be a minute away at startup) replaces it,
                # and the agent its process proves it runs, so a busy pane that a restart
                # could not restore keeps its avatar while it reads "Summarizing…".
                s = {"pane_id": p.id, **(dict(prior) if prior else
                                         {"tool": _host_tool(p) or "unknown", "activity": "unknown",
                                          "prs": [], "last_activity_at": _activity_ts(p)})}
                _stamp_identity(s, p)
                states.append(s)
            self._publish_states(states, record_history=False)
        # Drain the forced-reparse requests for THIS pass in one atomic swap, so a
        # request that arrives mid-tick (handler thread) is never lost to a check-then-
        # discard race in _tick_pane — it either makes this snapshot or stays queued in
        # the fresh set for the next tick. Cleared to a new set so late adds accumulate.
        self._forced_this_tick = self._force_parse
        self._force_parse = set()
        # One bad pane must NEVER wedge the whole watcher (that loses all visibility).
        # Tick each pane defensively: on error, degrade to a stub card, keep going.
        # `collected`: tmux answered for every pane. Only that is the watcher's health; a
        # screen the model could not read is that pane's problem, and flagging it as the
        # whole watcher "Stalled" lit the global status on every odd parse.
        collected = True
        unread = set()
        if not prepublish:
            states = [None] * len(panes)
        if self.use_llm:  # every checkout is known, and current, before a pane is read
            cwds = list(dict.fromkeys(getattr(p, "cwd", "") for p in panes))
            with self._repo_lock:
                for gone in list(self._repositories):  # closed since last tick
                    if gone not in alive:
                        self._repositories.pop(gone, None)  # must not count toward known-repo cap
                        self._repo_pane_seq.pop(gone, None)
            # One lookup per distinct cwd concurrently (each git call may take 2s),
            # updating only the directory cache; then record each listed pane's repo
            # unless a newer input-driven read already moved it, and freeze this tick's
            # cwd -> repo snapshot for pane reads and bootstrap.
            resolved = dict(zip(cwds, self._pool.map(self._resolve_cwd, cwds), strict=True))
            self._tick_repos = resolved
            for p in panes:
                self._record_repository(p, obs_seq)
            with self._repo_lock:
                live_cwds = {c for c, _ in self._repositories.values()}
                for old_cwd in list(self._repo_by_cwd):
                    if old_cwd not in live_cwds and old_cwd not in self._repo_inflight:
                        self._repo_by_cwd.pop(old_cwd, None)
        try:
            with transcript.session_scan():
                ctx = contextvars.copy_context
                self._waves = _Waves(self, panes, listed_at)
                tick_pane = (partial(self._tick_pane, listed_at=listed_at)
                             if getattr(self._tick_pane, "__func__", None) is Watcher._tick_pane
                             else self._tick_pane)
                ticks = {self._pool.submit(ctx().run, tmux.in_proc_pass, tick_pane, p): (i, p)
                         for i, p in enumerate(panes)}  # each pane's look reads a process once
                for future in as_completed(ticks):
                    index, p = ticks[future]
                    try:
                        s = future.result()
                    except subprocess.CalledProcessError as e:
                        # rc=124 is tmux.py's timeout marker: a wedged/slow tmux SERVER, not a
                        # closed pane — labeling it "vanished" would misdirect exactly the
                        # incident class the timeouts exist to expose. "can't find pane" is
                        # the expected pane-closed race (gone between list-panes and
                        # capture-pane): routine, and next tick's gc evicts it. Any other
                        # failure (no server, a bad command) is real and keeps its warning.
                        if e.returncode == 124:
                            logger.warning("tmux timed out mid-tick on pane %s", p.id)
                        elif "can't find pane" in (e.stderr or ""):
                            logger.info("pane %s vanished mid-tick", p.id)
                        else:
                            logger.warning("tmux failed mid-tick on pane %s: %s", p.id, e.stderr)
                        s = None
                    except Exception:  # isolate per-pane failures
                        logger.warning("pane tick failed: %s", p.id, exc_info=True)
                        s = None
                    # A heartbeat per pane, not per tick: a tick that parses several changed
                    # screens runs one model call after another and can outlast the stale window
                    # while it is still making progress. Stale means the loop stopped moving.
                    self._last_tick = time.time()
                    if not isinstance(s, dict):
                        collected = False
                        s = {
                            "pane_id": p.id,
                            "tool": "unknown",
                            "activity": "unknown",
                            "updated_at": time.time(),
                        }
                        _stamp_identity(s, p)  # no tmux_label yet ⇒ stamps label too
                    if not self._parse_valid.get(p.id, True):
                        unread.add(p.id)
                    states[index] = s
                    if prepublish:
                        self._finish(s, p)  # a restored name shows from the first publish
                        self._publish_states(states, record_history=False)
                self._waves = None  # what no pane took (it closed) is stale by the next pass
                # The pane tmux currently has focused, which the publish marks, so the phone can
                # default its selection to the pane the user is actually on.
                self._read_focus()
                # One-time scrollback bootstrap (staggered), then merge its products into the
                # outgoing states. Every state also advertises events_seq (monotonic append
                # counter, not length — see _events_seq) so the client knows when to
                # (re)fetch /api/panes/{id}/events.
                if self.use_llm:
                    for s, p in zip(states, panes, strict=True):  # a switch is no stale read's
                        with self._pane_lock(p.id):
                            self._boot_for(s)
                    self._maybe_bootstrap(panes)
                for s, p in zip(states, panes, strict=True):
                    self._finish(s, p)
        finally:
            self._tick_repos = None
        # Keep tmux's natural order (session/window/pane, as list-panes emits it) —
        # the UI's dock, list, and swipe direction all key off this array order, and
        # it must match the window numbers the user sees in tmux's own status bar.
        # (Activity grouping is a client concern now; we used to sort waiting-first.)
        self._checkpoint(states, panes)
        if r := self._recorder:
            r.tick(states, screens=self.snapshots)
        if server:  # after the sample, in this tick, so a restart finds the pins moved
            self.pins.resolve(server, panes, r.sessions if r else {}, r.sampled if r else 0)
        self._collection_failed = not collected
        self._publish_states(states, record_history=collected and history_server is not None,
                             history_server=history_server, unread=unread)
        self._gc(alive, held)
        self._write_snoozes()

    def _first_seen(self, s: dict) -> dict:
        """Stamp each of a read's screen links `seen`, when it first showed on its pane, so
        the overview can lead with what is new. One that leaves the screen (a read with none
        counts) and comes back is new again. Called once per read, in order, under the
        pane's lock (_tick_pane); a restored card seeds the record (_restore)."""
        links, pid = s.get("links"), s.get("pane_id")
        at = s.get("updated_at") or time.time()
        def valid(link):
            return isinstance(link, dict) and isinstance(link.get("href"), str)
        listed = links if isinstance(links, list) else []
        had = self._link_seen.get(pid, {})
        seen = {link["href"]: had.get(link["href"], at) for link in listed if valid(link)}
        self._link_seen[pid] = seen
        if seen:
            s["links"] = [{**link, "seen": seen[link["href"]]} if valid(link) else link
                          for link in listed]
        return s

    def _finish(self, s: dict, p) -> dict:
        """Merge the per-pane products kept outside the parse into a card for the deck."""
        # Only a card this tick read: a failed parse keeps the last one, maybe "idle".
        s["stale"] = stale.check(s, p) if self.pane_parse_valid(p.id) else None
        with self._pane_lock(p.id):  # against a read accumulating PRs meanwhile
            s["events_seq"] = self._events_seq.get(s.get("pane_id"), 0)
            with self._prs_lock:
                known = self._pr_titles.enrich(self._prs.get(s.get("pane_id"), []))
                if s.get("pane_id") in self._prs:  # a finished PR keeps its state, never read again
                    self._prs[s["pane_id"]] = known
            s["prs"] = shown(known, s.get("working_prs"))
            # The PRs its question asks about, looked up the same way but kept out of the
            # pane's own record: titled, and those not there when it was read left out.
            q = s.get("question")
            if asked := self._pr_titles.enrich([{**pr, "seen": s.get("parsed_at")} for pr in
                                                (isinstance(q, dict) and q.get("prs")) or []]):
                s["asked_prs"] = asked
            else:
                s.pop("asked_prs", None)
            if s["stale"]:  # the Stale view's overview lists them all, and its verdict reads them
                s["stale"]["prs"] = self.session_prs(p.id, s["stale"]["session_id"])
                said = {"headline": s.get("headline"),
                        "summary": (self._boot.get(s.get("pane_id")) or {}).get("summary")}
                s["stale"]["verdict"] = stale.verdict(s["stale"], said) if self.use_llm else None
            b = self._boot_for(s)
            if not b:
                return s
            s["session_summary"] = b["summary"]
            s["bootstrap_title"] = b["name"]
            s["bootstrap_tool"] = b.get("tool")
            _stamp_identity(s, p, secret=s.get("secret"))
            return s

    def _boot_for(self, s: dict) -> dict | None:
        """The pane's bootstrap record, stamped with card `s`'s tool. Its name is never
        resurrected once the tool changes (an explicit title hides it meanwhile, so clearing
        that title on an unchanged screen shows it at once). Another program taking the pane
        replaces the record: its summary told the old one's story ("an idle shell prompt"
        under an agent's menu), a read of it still under way lands in the detached one, and
        the next read, due at once, starts after the card saw the new program."""
        pid = s.get("pane_id")
        b, tool = self._boot.get(pid), s.get("identity_tool", s.get("tool"))
        if not b or tool in (None, "unknown"):
            return b
        if b.get("tool") not in (None, "unknown", tool):
            b = self._boot[pid] = {**b, "name": None, "summary": None, "seq": -1, "ts": 0,
                                   "tries": 0}
        elif tool == "shell":
            b["name"] = None
        b["tool"] = tool
        return b

    def _publish_states(self, states: list[dict], *, record_history: bool = True,
                        history_server: str | None = None, unread: set = frozenset()) -> None:
        # Publish a fresh snapshot so replacing/enriching the next startup result does
        # not mutate the deck already visible to HTTP handlers between version bumps.
        now = time.time()
        with self._publish_lock:
            shown = {s.get("pane_id"): s for s in self.states}
            self.states = [{**_latest(s, shown.get(s.get("pane_id"))), "pinned": self.pins.at(s)}
                           for s in states]
            for s in self.states:
                self._apply_snooze_locked(s, now)
                # The latest read (_read_focus), whoever made it; none yet marks none.
                s["tmux_active"] = s.get("pane_id") == self._focus
            self._booted = True
            self._bump_state_if_changed(self.states)
        self._write_asks()  # whatever this or an earlier publish saw, a failing pane or not
        # Progressive UI publication mixes old and newly parsed pane states. Only
        # the final inventory for a tick belongs in durable history.
        if record_history and self.history is not None:
            try:
                current = tmux.server_uid(strict=history_server is not None)
            except (OSError, subprocess.CalledProcessError):
                self._collection_failed = True
                return
            if history_server is None or current == history_server:
                # An unread screen is recorded as unknown, not as its last card: one pane
                # whose parse keeps failing must not stop the whole fleet's history, which
                # froze it for days when an idle pane's screen never changed again. Its
                # workers are the old card's too, so none of them count as observed.
                self.history.record([{**s, "activity": "unknown", "subagents": [], "agents": 0}
                                     if s.get("pane_id") in unread else s
                                     for s in self.states], current, births=self._birth)
            else:
                self._collection_failed = True

    def _track_ask_locked(self, pid: str, s: dict, now: float) -> None:
        """The ask log's one tracker, fed every card read: a new ask on the pane opens its
        showing and ends the one before, at the same moment; a card asking nothing ends it.
        A showing the last run left open that is still up carries on, start and all."""
        if self._resumed is None or not self._server:
            return
        uid = pane_key(self._server, pid, self._birth.get(pid))
        was = self._showing.get(pid)
        if was is None and (left := self._resumed.pop(uid, None)):
            was = self._showing[pid] = {"uid": uid, "ask_id": left[0], "asked": left[1]}
        if was and was["uid"] == uid and was["ask_id"] == s.get("ask_id"):
            return
        self._end_ask_locked(pid, now)
        if s.get("ask_id"):
            prs = [f'{p["repo"]}#{p["number"]}' for p in s.get("prs") or ()]
            self._showing[pid] = row = {
                "uid": uid, "server": self._server, "ask_id": s["ask_id"], "asked": now,
                "session": s.get("session"), "cwd": s.get("cwd"), "prs": json.dumps(prs)}
            self._ask_events.append(("open", row))

    def _end_ask_locked(self, pid: str, now: float) -> None:
        """End the pane's showing, and any the last run left on it that no read took up."""
        left = [{"uid": u, "asked": a[1]} for u, a in (self._resumed or {}).items()
                if f":{pid}:" in u]  # by pane: this tick's server lookup may have failed
        for was in (self._showing.pop(pid, None), *left):
            if was:
                (self._resumed or {}).pop(was["uid"], None)
                self._ask_events.append(("end", {**was, "at": now}))

    def _write_asks(self, *, final: bool = False) -> None:
        """Write the ask log's events in the order they happened, one writer at a time and
        in one transaction; a failure keeps them (the newest thousand) for a retry a minute
        on, or at once if `final` (shutdown). Reads the last run's open rows first if the
        start could not."""
        now = time.time()
        if self.history is None or self.target or (now < self._asks_retry and not final):
            return
        with self._asks_writing:
            events = []
            try:
                # No tmux since the start (after a reboot): this boot's id tells what is gone.
                server = self._server or (None if self.tmux_running else tmux.server_uid())
                if self._resumed is None and server:
                    self._load_asks(server, tmux.list_panes() if self.tmux_running else [])
                with self._publish_lock:
                    events, self._ask_events = self._ask_events, []
                if events:
                    self.history.record_asks(events)
            except (OSError, sqlite3.Error, subprocess.CalledProcessError):
                self._asks_retry = now + HEARTBEAT
                logger.warning("Could not write the ask log; retrying in a minute",
                               exc_info=True)
                with self._publish_lock:
                    self._ask_events = [*events, *self._ask_events][-1000:]

    def shown_ask(self, pane_id: str) -> dict | None:
        """The showing the pane's card asks, for note_reply once the keys are out: what the
        dashboard showed as the reply went, which is what "answered here" means."""
        with self._publish_lock:
            card = next((s for s in self.states if s.get("pane_id") == pane_id), {})
            was = self._showing.get(pane_id)
            return was if was and self._is_needs_you(card) and was["ask_id"] == card.get(
                "ask_id") else None

    def _load_asks(self, server: str, panes) -> None:
        """Take up the open rows the last run left (History.open_asks, read only): a pane
        in this full listing may carry its showing on; any other's ends at its last sight.
        Not in single-pane mode, whose view cannot tell a closed pane from an unwatched one
        (docs/design/ask-log.md)."""
        if self.target:
            return
        resumed, gone = self.history.open_asks(
            server, partial(_server_alive, current=server),
            {pane_key(server, p.id, p.pid) for p in panes})
        with self._publish_lock:
            self._ask_events += [("end", g) for g in gone]
            self._resumed = resumed

    def note_reply(self, asked: dict, option: str | None) -> None:
        """A reply from tmux-rc reached the showing shown_ask read as it went out."""
        with self._publish_lock:
            self._ask_events.append(("reply", {**asked, "option": option}))

    # Fields the phone's DECK renders (order matters — it drives swipe/list). Live frame
    # text is NOT here (that's /api/live's job); a spinner tick must not wake the state
    # hold. events_seq IS here so new activity on any pane returns the hold (the phone
    # then refetches that pane's /events). question + parsed_at ARE here so a forced
    # reparse after a send/answer wakes the hold — the phone's reparsing spinner settles
    # on the question prompt changing or parsed_at advancing (see isReparsing in app.js),
    # so if the fingerprint omitted them the hold could keep holding and the UI would
    # spin until its timeout instead of reflecting the fresh parse.
    @staticmethod
    def _question_prompt(state: dict):
        # classify() pipes raw model JSON through unvalidated (see classify.py), so
        # "question" is USUALLY the {"prompt": ...} object the parser prompt asks for —
        # but a misbehaving LLM could emit a bare string or other non-dict. Guard the
        # .get so a bad parse can't raise AttributeError here and stall the watcher loop
        # (this runs in the worker thread, on the /api/state hot path).
        q = state.get("question")
        return q.get("prompt") if isinstance(q, dict) else None

    @staticmethod
    def _question_menu(state: dict) -> list[str] | None:
        """The options of a pending question that is a numbered menu, where one key (a digit
        or y/n) picks a row; None for any other question or none."""
        q = state.get("question")
        if not isinstance(q, dict) or q.get("answer_style") != "menu":
            return None
        # Unvalidated model output: any bad entry voids the list, since dropping one would
        # renumber the rows after it.
        options = q.get("options")
        return options if isinstance(options, list) and all(
            isinstance(o, str) for o in options) else []

    @staticmethod
    def _pending_key(state: dict) -> tuple:
        """What the waiting clock is keyed on: the activity and the pending question, by
        prompt AND widget context AND the rows it names and what it decides (the same "Do
        you want to proceed?" over a different command, or "Do 1 now?" over a different row
        1, is a new ask)."""
        q = state.get("question") if isinstance(state.get("question"), dict) else {}
        items = q.get("items")
        return (state.get("activity"), Watcher._question_prompt(state), q.get("context"),
                tuple(items) if isinstance(items, (list, tuple)) else (), q.get("subject"))

    @staticmethod
    def _drop_question(state: dict, asked: set) -> bool:
        """Take an answered question off a card (drop_question): one whose prompt, context
        and items are in `asked`, so a new ask under the same prompt is untouched."""
        if Watcher._pending_key(state)[1:] in asked:
            state.update(question=None, activity="running", waiting_on=None)
            state.pop("offers", None)  # the user is acting on that screen already
            return True
        return False

    @staticmethod
    def _deck_fp(states: list[dict]) -> str:
        # repr() of a tuple, NOT an f-string join: f-strings coerce None -> "None", so a
        # field flipping between None and the literal string "None" would look unchanged
        # and the version wouldn't bump. repr keeps None ('None') distinct from "None"
        # ("'None'").
        parts = [
            repr((
                s.get("pane_id"), s.get("tmux_active"), s.get("session_active"),
                s.get("birth"),  # a recycled %N is a new pane even where nothing else differs
                # The structural identity the phone RENDERS (headers, window numbers):
                # a renumber/rename with unchanged content must still bump the version.
                s.get("session"), s.get("window_index"), s.get("window_name"),
                s.get("label"), s.get("title"), s.get("name"), s.get("cwd"),
                s.get("activity"), s.get("tool"), s.get("events_seq"),
                s.get("model"),  # the transcript's, stamped on an unreparsed screen too
                s.get("secret"),  # the composer mode: a tty change with an unchanged screen
                s.get("pinned"),
                bool(s.get("stale")),  # crossing the line moves the pane to Stale; idle as ever
                (s.get("stale") or {}).get("verdict"),  # judged off the tick: lands on a later one
                *(tuple(tuple(map(p.get, ("repo", "number", "title", "draft", "state")))
                        for p in (s.get(field) or [])) for field in ("prs", "asked_prs")),
                # The card renders it, and a refresh can land with no other deck
                # change (idle pane, cadence elapsed) — the hold must still return.
                s.get("session_summary"),
                Watcher._question_prompt(s), s.get("parsed_at"),
                s.get("last_activity_at"),
                tuple(s.get("offers") or ()),  # re-read on an unreparsed screen (_tick_pane)
                s.get("input_below"),  # counted again on a reflow, which reads nothing
                s["snooze"].get("until") if isinstance(s.get("snooze"), dict) else False,
            ))
            for s in states
        ]
        return "\n".join(parts)

    def _bump_state_if_changed(self, states: list[dict]) -> None:
        # tmux_running is in the fingerprint: an empty deck whose server stops (or starts)
        # changes nothing else, and the phone would hold a stale empty state for a poll.
        fp = (self.tmux_running, self._deck_fp(states))
        if fp == self._state_fp:
            return
        self._state_fp = fp
        self.nudge()

    def nudge(self) -> None:
        """Pass the version on: every /api/state long-poll answers now, for a deck change or
        news that is not the deck's (a scratch page landed, PushManager.news)."""
        self._state_version += 1
        # Runs in a worker thread; the Event lives on the loop. Only SET it —
        # waiters clear it themselves before re-checking the version, so a set that lands
        # between a waiter's check and its wait() is not lost (no clear races the waiter).
        self._set_on_loop(self._state_changed)

    def _maybe_bootstrap(self, panes) -> None:
        """Deep-read ONE pane's scrollback per tick (staggers the fat LLM calls behind
        live parses) and stash {summary, name, events}. First read per pane seeds
        everything; later reads REFRESH summary/name on SUMMARY_REFRESH_SECONDS once
        new events have landed, so session_summary tracks a busy session (#127).
        Failures retry a few times with spacing — a 429 at boot shouldn't be permanent."""
        if backing_off():
            return  # rate-limited: a call now would be refused — don't burn attempts
        now = time.time()
        for p in panes:
            boot = self._boot.get(p.id)
            if boot is not None:
                # A program switch dropped the summary: a failed read retries soon, a few
                # times, then waits for new activity at the usual cadence.
                fast = boot.get("summary") is None and boot.get("tries", 0) < BOOTSTRAP_ATTEMPTS
                refresh = (BOOTSTRAP_RETRY_SECONDS if fast
                           else SUMMARY_REFRESH_SECONDS if self.has_viewer(p.id)
                           else SUMMARY_UNVIEWED_SECONDS)
                if (
                    now - boot["ts"] < refresh
                    or self._events_seq.get(p.id, 0) == boot["seq"]
                ):
                    continue
                # Stamp the ATTEMPT, so a failed refresh waits out a full cadence
                # instead of retrying every tick (the stale summary just lingers).
                boot["ts"] = now
                if fast:
                    boot["tries"] = boot.get("tries", 0) + 1
                    if boot["tries"] == BOOTSTRAP_ATTEMPTS:  # the last: then new activity
                        boot["seq"] = self._events_seq.get(p.id, 0)
            else:
                tries, last = self._boot_tries.get(p.id, (0, 0.0))
                if tries >= BOOTSTRAP_ATTEMPTS or (tries and now - last < BOOTSTRAP_RETRY_SECONDS):
                    continue
                self._boot_tries[p.id] = (tries + 1, now)
            text = ""
            try:
                llm_fn = partial(
                    classify_text,
                    kind="bootstrap",
                    pane_uid=tmux.pane_uid(p),
                    pane_label=p.label,
                )
                text = tmux.capture_pane(p.id, lines=BOOTSTRAP_LINES, mark_dim=True)
                result = bootstrap(
                    p,
                    text,
                    llm_fn,
                    repository=self._tick_repository(p),
                    known=self._known_repositories(),
                )
            except Exception:  # one pane must never wedge the watcher
                logger.warning("bootstrap failed for %s", p.id, exc_info=True)
                result = None
            with self._pane_lock(p.id):  # beside an input-driven read of the pane
                if result:
                    self._accumulate_prs(p.id, result.pop("working_prs", []), p, text)
                if result and boot is not None:
                    # Refresh takes only the narration; keep the old name if the model
                    # dropped it this round.
                    boot["summary"] = result["summary"]
                    boot["name"] = result["name"] or boot["name"]
                    if result["name"] and boot.get("tool") in (None, "unknown"):
                        current = self._state.get(p.id, {})
                        boot["tool"] = current.get("identity_tool", current.get("tool"))
                    boot["seq"] = self._events_seq.get(p.id, 0)
                    logger.info("%s: summary refreshed", p.id)
                elif result:
                    # Reconstructed history seeds the FRONT of the log cache (it predates
                    # anything observed live), and the parser's already-reported list so
                    # the next live parse doesn't restate it as new events.
                    log = self.events_log.setdefault(p.id, [])
                    log[:0] = [{**e, "ts": now} for e in result["events"]]
                    del log[:-EVENTS_LOG_MAX]
                    self._events_seq[p.id] = (
                        self._events_seq.get(p.id, 0) + len(result["events"])
                    )
                    recent = self._recent_events.setdefault(p.id, [])
                    recent.extend((e["text"], now) for e in result["events"])
                    # seq snapshots AFTER seeding: the seeded events themselves must not
                    # count as "new activity" and trigger an immediate refresh.
                    current = self._state.get(p.id, {})
                    self._boot[p.id] = {
                        **result, "ts": now, "seq": self._events_seq[p.id],
                        "tool": current.get("identity_tool", current.get("tool")),
                    }
                    logger.info("%s: bootstrapped (%d events)", p.id, len(result["events"]))
            return  # at most one bootstrap attempt per tick

    # Live-viewer presence (docs/design/live-telemetry.md). The /live handler stamps
    # note_live_poll after each SUCCESSFUL capture (a viewer mid-hold is present, but a
    # 404/wedged pane must not mark presence), giving
    # the daemon a first-class "is anyone watching?" fact — server state, not a log
    # replay — so a later change can throttle LLM parsing for unwatched panes. The
    # recency window bridges the instant between a round returning and the client
    # re-holding, so the flag doesn't flap false; a truly-closed viewer ages out with no
    # cleanup (leak-proof, unlike a refcount or beacon-driven registry).
    LIVE_PRESENCE_WINDOW = 60.0

    def note_live_poll(self, pane_id: str) -> None:
        self._live_seen[pane_id] = time.monotonic()

    def has_live_viewer(self, pane_id: str) -> bool:
        seen = self._live_seen.get(pane_id)
        return seen is not None and (time.monotonic() - seen) < self.LIVE_PRESENCE_WINDOW

    def note_deck_poll(self) -> None:
        self._deck_seen = time.monotonic()

    def has_viewer(self, pane_id: str) -> bool:
        return (self.has_live_viewer(pane_id)
                or time.monotonic() - self._deck_seen < self.LIVE_PRESENCE_WINDOW)

    def tool_for(self, pane_id: str) -> str | None:
        """Last-known agent tool for a pane
        (claude/codex/gemini/antigravity/opencode/omp/freehand/shell), for callers outside the
        tick — e.g. live telemetry attribution. None if unseen."""
        t = self._tool.get(pane_id)
        return t[0] if t else None

    def _resolve_cwd(self, cwd: str) -> str | None:
        """Resolve `cwd` via the shared TTL cache, coalescing concurrent misses so only
        one `git` lookup runs per directory."""
        while True:
            now = time.monotonic()
            with self._repo_lock:
                entry = self._repo_by_cwd.get(cwd)
                if entry is not None and now < entry[1]:
                    return entry[0]
                flight = self._repo_inflight.get(cwd)
                owner = flight is None
                if owner:
                    flight = self._repo_inflight[cwd] = (threading.Event(), [])
            if not owner:
                flight[0].wait()
                if flight[1]:
                    return flight[1][0]
                continue
            try:
                repo = github_repository(cwd)
                with self._repo_lock:
                    self._repo_by_cwd[cwd] = (repo, now + REPOSITORY_REFRESH_SECONDS)
                flight[1].append(repo)
                return repo
            finally:
                with self._repo_lock:
                    self._repo_inflight.pop(cwd, None)
                flight[0].set()

    def _tick_repository(self, pane) -> str | None:
        """Read this tick's frozen cwd -> repo map without mutating _repositories;
        outside a tick, fall back to _repository_for(pane)."""
        tick_repos = self._tick_repos or {}  # read once: the tick's end clears it
        cwd = getattr(pane, "cwd", "")
        if cwd in tick_repos:
            return tick_repos[cwd]
        return self._repository_for(pane)

    def _list_panes_with_seq(self) -> tuple[list, int]:
        with self._list_panes_lock:
            return tmux.list_panes(), self._next_repo_seq()

    def _next_repo_seq(self) -> int:
        with self._repo_lock:
            self._repo_seq += 1
            return self._repo_seq

    def _record_repository(self, pane, obs_seq: int) -> str | None:
        cwd = getattr(pane, "cwd", "")
        tick_repos = self._tick_repos or {}
        repo = tick_repos[cwd] if cwd in tick_repos else self._resolve_cwd(cwd)
        with self._repo_lock:
            if obs_seq >= self._repo_pane_seq.get(pane.id, 0):
                self._repo_pane_seq[pane.id] = obs_seq
                self._repositories[pane.id] = (cwd, repo)
        return repo

    def _repository_for(self, pane) -> str | None:
        return self._record_repository(pane, self._next_repo_seq())

    def _known_repositories(self) -> tuple[str, ...]:
        """The GitHub repositories the fleet's panes sit in: the checkouts an agent can be
        working in from another pane's directory, already looked up and cached."""
        with self._repo_lock:
            found = {cached[1] for cached in list(self._repositories.values()) if cached[1]}
        return tuple(sorted(found)[:MAX_KNOWN_REPOSITORIES])

    def _accumulate_prs(self, pane_id: str, candidates: list[dict], pane=None,
                        text: str = "") -> None:
        """Keep the PR work the classifier confirmed, each tagged with the Claude or Codex
        session last seen on it (`text` is the pane's screen, which names Codex's): a new
        conversation in the same pane must not inherit the last one's PRs into its stale
        verdict (_finish) or its report."""
        if not candidates:
            return
        sid = None
        if pane:
            # Fresh scan: an LLM parse or bootstrap runs after the tick's shared index was
            # built, so a Claude session started mid-tick must still tag its PRs.
            with transcript.session_scan():
                # agy in front: its own or none, never a Claude it runs or one suspended
                sid = (_agy_conversation(pane, text) if _host_tool(pane) == "antigravity"
                       else (transcript.claude_session(pane) or {}).get("sessionId")
                       or (transcript.codex_session(pane, text) or (None, None))[1])
        self._add_prs(pane_id, [{**pr, "session": sid} if sid else pr for pr in candidates])

    def carry_prs(self, pane_id: str, session_id: str, new_id: str, moved_id: str) -> None:
        """A session moved to pane `new_id`, as `moved_id` there: its PRs go with it. One
        never tied to a session stays untied."""
        carried = [{**pr, "session": moved_id} if pr.get("session") else pr
                   for pr in self.session_prs(pane_id, session_id)]
        if carried:
            self._add_prs(new_id, carried, older=True)

    def _add_prs(self, pane_id: str, found: list[dict], *, older: bool = False) -> None:
        """Add to the pane's bounded set, most recently evidenced last: `older` finds go
        behind what the pane already has."""
        with self._prs_lock:  # the bootstrap's, a read's and a move's, against _finish
            prs = self._prs.get(pane_id, [])
            if older:
                found = [*found, *prs]
            indexed = {(p["repo"].lower(), p["number"]): p for p in prs}
            for pr in found:
                key = (pr["repo"].lower(), pr["number"])
                # When it was first seen, or carried with it from a moved session.
                known = indexed.pop(key, None) or {"seen": time.time(), **pr}
                indexed[key] = {**known, "session": pr["session"]} if pr.get("session") else known
            self._prs[pane_id] = list(indexed.values())[-MAX_PRS_PER_PANE:]

    def session_prs(self, pane_id: str, session_id: str) -> list[dict]:
        """The PRs the pane's session worked on, finished ones too. An untagged one (an older
        card's, or a Codex session's whose screen didn't name it) may be its, so it counts."""
        return [q for q in self._prs.get(pane_id, []) if q.get("session") in (None, session_id)]

    def label_for(self, pane_id: str) -> str:
        """Last-known human label for a pane (falls back to the id), for out-of-tick
        callers like live telemetry."""
        return (self._state.get(pane_id) or {}).get("label", pane_id)

    def pane_birth(self, pane_id: str) -> str | None:
        """Return the process identity that disambiguates a recycled tmux pane id."""
        return self._birth.get(pane_id)

    def pane_parse_valid(self, pane_id: str) -> bool:
        """Whether this pane's published classification came from a successful parse."""
        return self._parse_valid.get(pane_id, False)

    def frame_fp(self, text: str, question: dict | None = None) -> str:
        """A capture's hash, as _tick_pane keys its parses. The screen alone: a checkpoint
        keeps its clocks across a parser change, and only its card is versioned
        (_card_version). With a `question` that has rows of its own (classify.question_rows),
        only those, verbatim: the normalized screen can't tell "sleep 10s" from
        "sleep 20s", and an answer token must, yet output still streaming above the menu
        must not make it look stale."""
        rows = question_rows(question, text) if isinstance(question, dict) else ""
        return hashlib.sha256((rows or _fingerprint(text)).encode()).hexdigest()

    @property
    def _card_version(self) -> str:
        """What a stored card was read by: a card from another classifier or LLM mode is
        read again on restart, though its screen and clocks still stand."""
        return f"{CARD_VERSION}:{self.use_llm}"

    def pane_input_generation(self, pane_id: str) -> int:
        """Monotonic token changed immediately after accepted pane input."""
        with self._input_generation_lock:
            return self._input_generation.get(pane_id, self._generation_base)

    # Every per-pane store, keyed by pane id. One tuple so gc (vanished panes) and
    # reuse-eviction (recycled ids) can't drift apart.
    def _stores(self):
        return (
            self._dropped,
            self._looked,
            self._prev_fp,
            self._parsed_reply,
            self._parsed_turn,
            self._seen_fp,
            self._captured,
            self._parsed_capture_at,
            self._parse_fails,
            self._parse_valid,
            self._unchanged_since,
            self._state_since,
            self._lifted,
            self._state_key,
            self._tool,
            self._live_seen,
            self._state,
            self._recent_events,
            self._last_dropped,
            self.snapshots,
            self._burst,
            self._summary,
            self._repositories,
            self._repo_pane_seq,
            self._prs,
            self._link_seen,
            self._birth,
            self._boot,
            self._boot_tries,
            self._checkpointed,
            self.events_log,
            self._events_seq,
        )

    def _pane_event(
        self, event: str, *, pane_id: str, label: str, tool: str | None
    ) -> None:
        """Best-effort pane-lifecycle telemetry. server_uid is constant for this daemon
        run, so a departing pane's uid is reconstructable from its id alone."""
        try:
            emit_pane_event(
                event=event,
                pane_uid=f"{tmux.server_uid()}:{pane_id}",
                label=label,
                tool=tool,
            )
        except Exception:  # telemetry must never break the watcher
            logger.debug("pane-event emit failed", exc_info=True)

    def _forget(self, pane_id: str) -> None:
        # Emit pane_removed from the ONE choke point where a pane's state is dropped
        # (covers both a vanished pane via _gc and the old occupant of a recycled id),
        # using its last-known label/tool before we discard them.
        last = self._state.get(pane_id) or {}
        self._pane_event(
            "pane_removed",
            pane_id=pane_id,
            label=last.get("label", pane_id),
            tool=last.get("tool"),
        )
        with self._pane_lock(pane_id):  # not out from under an input-driven read
            for store in self._stores():
                store.pop(pane_id, None)
        with self._input_generation_lock:  # its answer marker with it, never apart
            self._input_generation.pop(pane_id, None)
            self._answered.pop(pane_id, None)
        with self._publish_lock:
            self._clear_snooze_locked(pane_id)
            self._end_ask_locked(pane_id, time.time())

    def _held(self) -> set[str]:
        """The panes any store holds something for."""
        return {k for store in self._stores() for k in list(store)}

    def _gc(self, alive: set[str], held: set[str] | None = None) -> None:
        """Drop per-pane state for panes that no longer exist (of those `held`, else of
        all), so closing windows doesn't leak memory over a long session.

        _held's `list(store)` snapshots each store's keys before iterating: this runs on the
        watcher WORKER thread, but _live_seen is now also written from the EVENT-LOOP
        thread (note_live_poll, off the async /live handler). The GIL makes each dict op
        atomic but does NOT protect this comprehension — a live poll stamping a new
        pane_id mid-iteration would raise 'dictionary changed size during iteration'. The
        snapshot, not the GIL, is what makes the cross-thread read safe."""
        for pid in (self._held() if held is None else held) - alive:
            self._forget(pid)
        if not alive:
            with self._repo_lock:
                self._repo_by_cwd.clear()

    def _maybe_summarize(self, pane_id: str, idle: int) -> dict | None:
        """Once a pane has been idle past the threshold, summarize its recent activity
        burst into a {from, to, text} span (one LLM call, cached until new activity).
        Returns the cached/new summary, or None if there's nothing to summarize yet."""
        if pane_id in self._summary:
            return self._summary[pane_id]  # already summarized this idle period
        burst = self._burst.get(pane_id)
        if (
            not self.use_llm
            or idle < IDLE_SUMMARY_AFTER
            or not burst
            or not burst["events"]
        ):
            return None
        texts = [e["text"] for e in burst["events"]]
        summary_text = summarize_events(texts)  # may be None on LLM failure
        if not summary_text:
            return None
        span = {
            "from": burst["events"][0]["ts"],
            "to": burst["events"][-1]["ts"],
            "text": summary_text,
            "count": len(texts),
        }
        self._summary[pane_id] = span
        return span

    def _load_checkpoints(self, server: str, panes) -> None:
        """Read every checkpoint once, at startup, keeping this server's rows: no other
        server's pane can be restored. Given the FULL listing (not a TMUXRC_TARGET watch
        list), also prune: this server's preloaded rows whose pane is gone, and every row
        of another tmux server that is provably gone and whose newest activity is older
        than DEAD_SERVER_RETENTION. Any failure leaves the preload empty, which is
        today's seed-from-tmux behavior."""
        self._checkpoints = {}
        try:
            snoozes = self.history.load_snoozes()  # both reads before either cleanup can fail
            self._preloaded_snoozes = {u: (r["until"], r["ask_key"], u)
                                       for u, r in snoozes.items() if r["server"] == server}
            rows = self.history.load_checkpoints()
            self._checkpoints = {u: r for u, r in rows.items() if r["server"] == server}
            with contextlib.suppress(OSError, sqlite3.Error):  # failing, a write retries
                self._load_asks(server, panes or [])
            if panes is not None:
                alive = {pane_key(server, p.id, p.pid) for p in panes}
                newest: dict[str, float] = {}
                for r in rows.values():
                    newest[r["server"]] = max(newest.get(r["server"], 0.0), r["last_activity_at"])
                expired = time.time() - DEAD_SERVER_RETENTION
                gone = [u for u, r in rows.items() if u not in alive and (
                    r["server"] == server or (newest[r["server"]] < expired
                                              and not _server_alive(r["server"], server)))]
                self.history.delete_checkpoints(gone)
                gone_snoozes = [u for u, r in snoozes.items() if u not in alive and (
                    r["server"] == server or not _server_alive(r["server"], server))]
                self.history.save_snoozes(dict.fromkeys(gone_snoozes))
        except Exception:
            logger.warning("pane checkpoints unavailable; seeding clocks from tmux",
                           exc_info=True)

    def _restore(self, pane, fp: str, now: float) -> dict | None:
        """Consume this pane's preloaded checkpoint; return it only if the screen is
        unchanged, so its clocks stand. Its parsed card, if this parser wrote it, then goes
        back in as if just parsed, so an unchanged screen costs no LLM call. The session's
        own record (the bootstrap's name and summary, and the activity log) belongs to the
        process, not the screen, so it comes back whatever the screen shows now, however
        its last parse went and whichever parser wrote it. So do its PRs: they were checked
        when added and GitHub retires them, so a re-read (a new screen, a CARD_VERSION bump)
        must not cost the pane the ones scrolled away."""
        uid = pane_key(self._server, pane.id, self._birth.get(pane.id))
        row = (self._checkpoints or {}).pop(uid, None)
        same = row is not None and row["fp"] == fp
        card, pid = (row or {}).get("card") or {}, pane.id
        state = card.get("state") if same else None
        current = card.get("version") == self._card_version
        if state:  # an older parser's too: a new one's first reading of this screen in the
            # same activity, however it words the ask, keeps the clock (_state_since_for)
            self._state_key[pid] = (self._pending_key(state) if current
                                    else (_REREAD, fp, state.get("activity")))
            # Never after the screen last changed: an ask read off it was there by then, so a
            # card stamped at its re-read (an older daemon's version bump) gets its age back.
            self._state_since[pid] = min(row["idle_since"] or state.get("state_since") or now,
                                         row["last_activity_at"], now)
        if state and current:
            state.pop("last_activity_at", None)  # the row's column is the source of truth
            state.pop("input_generation", None)  # the last run's counter, not this one's
            self._state[pid], self._prev_fp[pid], self._parse_valid[pid] = state, fp, True
            self._checkpointed[pid] = None  # see _checkpoint
            if state.get("summary"):
                self._summary[pid] = state["summary"]
            self._link_seen[pid] = {link["href"]: link["seen"] for link in state.get("links") or []
                                    if isinstance(link, dict) and isinstance(link.get("href"), str)
                                    and isinstance(link.get("seen"), (int, float))}
        prs = card.get("prs", (card.get("state") or {}).get("prs"))
        if prs:
            self._prs[pid] = list(prs)
        if card:  # its log and counter, whatever the screen or parser
            self.events_log[pid] = card["events"]
            # The counter the phone last saw, never a smaller one it could match again.
            self._events_seq[pid] = card.get("events_seq",
                                             (card.get("state") or {}).get("events_seq", 0))
            self._recent_events[pid] = [(e["text"], e["ts"]) for e in card["events"][-30:]]
        if card.get("boot"):
            # Its own seq, so a refresh still owed at the restart is still owed after it.
            self._boot[pid] = {"seq": self._events_seq[pid], **card["boot"], "events": [],
                               "ts": now}
        return row if same else None

    def _checkpoint(self, states: list[dict], panes) -> None:
        """Write through the panes whose checkpoint would change: a new screen, idle
        entered or left, or a new parse or summary. Never every tick, and never a
        startup's "now": the clocks written are the ones the watcher holds."""
        if self._checkpoints is None or self._server is None:
            return
        rows, keys = [], {}
        for s, p in zip(states, panes, strict=True):
            with self._pane_lock(p.id):  # never half way through an input-driven read
                fp = self._seen_fp.get(p.id)
                if fp is None or s is not self._state.get(p.id):
                    continue  # this tick failed for the pane; keep its last checkpoint
                valid = self._parse_valid.get(p.id, False)
                idle_since = s.get("state_since") if s.get("activity") == "idle" else None
                key = (fp, idle_since, valid, s.get("parsed_at"), s.get("events_seq"),
                       (s.get("summary") or {}).get("text"), s.get("session_summary"),
                       s.get("bootstrap_title"),
                       *map((self._boot.get(p.id) or {}).get, ("seq", "tries")),
                       tuple((q["repo"], q["number"], q.get("state"), q.get("draft"))
                             for q in self._prs.get(p.id) or []))
                held = self._checkpointed.get(p.id, ())
                if held is None:  # restored this tick: the row already holds this card
                    self._checkpointed[p.id] = key
                if held is None or held == key:
                    continue
                boot = self._boot.get(p.id)
                rows.append({
                    "uid": pane_key(self._server, p.id, self._birth.get(p.id)),
                    "server": self._server, "fp": fp, "idle_since": idle_since,
                    "last_activity_at": s["last_activity_at"],
                    # A card from a failed parse describes an older screen: store no state,
                    # so a restart re-parses instead of restoring it against this hash.
                    "card": {
                        "version": self._card_version,
                        "state": dict(s) if valid else None,  # a later read updates s
                        "events": self.events_log.get(p.id, [])[-CHECKPOINT_EVENTS:],
                        "events_seq": s.get("events_seq", 0),
                        "prs": self._prs.get(p.id),  # finished ones too, with their states
                        "boot": boot and {k: boot.get(k)
                                          for k in ("summary", "name", "tool", "seq", "tries")},
                    },
                })
                keys[p.id] = key
        if not rows:
            return
        # tmux may have restarted mid-tick; never file a new server's panes under the old
        # key (the history inventory makes the same check in _publish_states).
        try:
            same = tmux.server_uid(strict=True) == self._server
        except (OSError, subprocess.CalledProcessError):
            same = False
        with self._forget_lock:
            rows = [r for r in rows if r["uid"] not in self._forgotten]
            if same and rows and self.history.save_checkpoints(rows):
                self._checkpointed.update(keys)

    def _state_since_for(
        self, pane_id: str, state: dict, now: float, activity_ts: float | None = None
    ) -> float:
        """Timestamp the pane ENTERED its current state, for the client's live duration
        clock. Resets only when the activity value changes (idle→running, running→waiting,
        …) or the pending question's identity changes — a NEW question restarts the
        waiting clock, the SAME question persisting keeps it counting. Cosmetic screen
        churn (a spinner/clock that trips the fingerprint) does NOT reset it, so
        time-in-state stays honest even across re-parses. Persisted per pane so an
        unchanged re-parse leaves it put and the clock keeps climbing. A failed read with
        nothing to show ("unknown"), fresh or cached, is no reading: it keeps any
        timestamp already on the pane (or stamps the first sighting) without keying the
        state, leaving the clock to the next read that succeeds. One that keeps a card —
        or retires a vanished question — keys it as usual (a fallback can move it)."""
        if not self._parse_valid.get(pane_id) and state.get("activity") == "unknown":
            return self._state_since.setdefault(pane_id, now)
        key, held = self._pending_key(state), self._state_key.get(pane_id)
        if held == (_REREAD, self._seen_fp.get(pane_id), state.get("activity")):  # _restore
            self._state_key[pane_id] = key
        elif held != key:
            # Restart amnesia (#129): these clocks live in daemon memory, so a restart
            # used to stamp every long-parked pane "went idle just now" — the whole
            # fleet flashed recent and the dock unfolded for PARKED_IDLE_SECS after
            # every deploy. tmux never forgot: on the FIRST sighting of a pane that is
            # already idle, seed from #{window_activity}. Only first sighting, only
            # idle — a transition this process actually observed genuinely is "now".
            first = pane_id not in self._state_key
            self._state_key[pane_id] = key
            self._state_since[pane_id] = (
                min(activity_ts, now)
                if first and state.get("activity") == "idle" and activity_ts
                else now
            )
        return self._state_since[pane_id]

    def _lift_quota(self, state: dict, pane_id: str, now: float) -> None:
        """A limit notice outlives its reset on a screen that never changes again: once the
        account's own meter shows the reset (PlanUsage.lifted), the card reads idle from
        then, and its workers, blocked on the same limit, idle too. Kept while the screen
        has not moved since, so a reparse of it cannot bring the notice back. The notice is
        dated by the screen's last change: a retry's new notice moves it, and a restart
        restamps state_since but not that."""
        if state.get("activity") != "quota_blocked" or not self.quota_lifted:
            return
        moved, birth = state.get("last_activity_at") or now, self.pane_birth(pane_id)
        kept = self._lifted.get(pane_id)
        try:
            at = kept[1] if kept and kept[0] == (moved, birth) else self.quota_lifted(
                pane_id, birth, moved, now)
        except Exception:  # no meter reading is no evidence: the model's read stands
            logger.debug("quota meter unreadable", exc_info=True)
            return
        if at:
            self._lifted[pane_id] = (moved, birth), at
            state.pop("resets", None)
            state["activity"] = "idle"
            if isinstance(subs := state.get("subagents"), list):  # copies: a deck shares these
                state["subagents"] = [{**a, "state": "idle"} if isinstance(a, dict) and
                                      a.get("state") == "quota_blocked" else a for a in subs]
            self._state_since_for(pane_id, state, now)  # re-keyed to idle, entered at the reset
            self._state_since[pane_id] = state["state_since"] = at

    def _tick_pane(
        self, pane, since: float = 0.0, repo_seq: int | None = None,
        *, listed_at: float | None = None,
    ) -> dict:
        """One pane's read, the full pass's and request_reparse's alike, which share its
        buffers and so take turns. `since`: parse even an unchanged screen, unless a parse
        of a capture taken after then has landed meanwhile (input changed the pane)."""
        # This pass's batched screen, fetched before the pane's lock so a slow batch never
        # holds up an input-driven read of the pane; _read_pane checks it under the lock.
        read = None if since or self._waves is None else self._waves.take(pane.id)
        with self._pane_lock(pane.id):
            return self._first_seen(
                self._read_pane(pane, since, repo_seq=repo_seq, listed_at=listed_at,
                                read=read),
            )

    def _pane_lock(self, pane_id: str) -> threading.RLock:
        return self._pane_locks.setdefault(pane_id, threading.RLock())

    def _likely_reused(self, pane, listed_at: float | None = None) -> bool:
        """The silent-pane skip will most likely reuse this pane's last capture: its cached
        checks hold (_cached_capture), it is not due its periodic reread before a worker
        gets to it (within a poll), and a pane listing (`listed_at`) is still young enough
        to trust. A pane it does not reuse after all is read alone."""
        return (self._cached_capture(pane, _capture_key(pane), time.time(),
                                     IDLE_RECAPTURE_SECONDS - POLL_SECONDS) is not None
                and (listed_at is None or time.monotonic() - listed_at < POLL_SECONDS))

    def _cached_capture(self, pane, cap_key, now: float, horizon: float) -> tuple | None:
        """The pane's last capture (`_captured`), if every in-memory reason to trust it
        holds: a valid parsed card with frame and snapshot from it, no forced reparse, the
        same geometry, no password prompt, younger than `horizon`, and the pane silent since:
        no `%output` from its control client, or without one the same activity with the
        capture started clear of the activity's second."""
        prev = self._captured.get(pane.id)
        cached = self._state.get(pane.id)
        fp = self._seen_fp.get(pane.id)
        if (
            cap_key is None
            or prev is None
            or cached is None
            or fp is None
            or pane.id in self._forced_this_tick
            or self._prev_fp.get(pane.id) != fp
            or "frame" not in cached
            or not self._parse_valid.get(pane.id, False)
            or not self.snapshots.get(pane.id)
            or cap_key[1:] != prev[0][1:]
            or not prev[3]  # its password check passed
            or cached.get("secret")
            or not 0 <= now - prev[1] < horizon
        ):
            return None
        silent = self._control and self._control.silent_since(pane.session, pane.id, prev[1])
        if silent is None:  # no control client watched since: tmux's activity clock decides
            silent = cap_key[0] == prev[0][0] and _past_activity(cap_key, prev[1], now)
        return prev if silent else None

    def _reuse_capture(
        self, pane, since: float, now: float, captured: float,
        cap_key: tuple[str, str, str, str, str] | None, listed_at: float | None,
    ) -> tuple[str, bool | None] | None:
        """Return `(text, cached_secret)` to skip capture_pane on a silent pane, or None.

        Skip only when every observable tmux and tty invariant proves the screen cannot
        have changed since the last real capture:
        - Inventory row is fresh (`captured - listed_at < POLL_SECONDS`, not delayed
          behind slow LLM parses on other panes or a slow terminal probe).
        - We hold a valid, confirmed, parsed card with a frame and snapshot.
        - No forced reparse (`_forced_this_tick` / `since` newer than the capture that
          was actually parsed) and no pending fit resize.
        - Geometry (`width`, `height`), `in_mode` and `dead` all match.
        - The pane printed nothing since the last capture began, as its session's control
          client reports. Without one, tmux's activity clock stands in: `window_activity`
          unchanged, `now > activity + 2` and `prev_cap_at > activity + 1` (it has 1-second
          resolution; the prior capture starting after `activity + 1` catches same-second
          bursts). It is the window's, so a busy sibling pane recaptures this one too.
        - `0 <= now - prev_cap_at < IDLE_RECAPTURE_SECONDS`: periodic reconciliation
          catches out-of-band terminal resets (`tmux send-keys -R`), which print nothing.
        - Previously confirmed not at a password prompt (`prev_secret_ok`, so a failed
          check retries), and the tty's `quiet` state is readable (when `tty` is set) and
          unchanged — probed only after cheap in-memory checks pass so active panes are
          never probed twice, with listing age rechecked after the probe."""
        if (
            (listed_at is not None and captured - listed_at >= POLL_SECONDS)
            or (prev := self._cached_capture(pane, cap_key, now, IDLE_RECAPTURE_SECONDS)) is None
            or self._parsed_capture_at.get(pane.id, 0.0) < since
            or fit.just_resized(pane.id, captured, consume=False)
        ):
            return None
        _, _, prev_quiet, _, prev_text = prev
        tty = getattr(pane, "tty", "")
        quiet = (pane.quiet if hasattr(pane, "quiet")
                 else tmux.quiet_reader(tty, getattr(pane, "pid", "") or ""))
        if (
            quiet != prev_quiet
            or (tty and quiet is None)
            or (listed_at is not None and time.monotonic() - listed_at >= POLL_SECONDS)
        ):
            return None
        # When `tty` is set, `quiet` is a verified bool matching `prev_quiet` and
        # `prev_secret_ok` confirmed no password prompt — skip Pane.secret's tmux calls.
        return prev_text, (False if tty else None)

    def _remember_capture(
        self, pane, cap_key: tuple[str, str, str, str, str] | None,
        cap_at: float, state: dict, text: str, *, hold: bool,
    ) -> None:
        if hold or cap_key is None:
            self._captured.pop(pane.id, None)
            return
        tty = getattr(pane, "tty", "")
        # `pane.quiet` and `pane.secret_state` are cached_properties already populated by
        # `_stamp_identity`, so reading them here adds zero syscalls/subprocesses.
        quiet = (pane.quiet if hasattr(pane, "quiet")
                 else tmux.quiet_reader(tty, getattr(pane, "pid", "") or ""))
        secret_ok = ((getattr(pane, "secret_state", None) is False)
                     if tty else (not bool(state.get("secret"))))
        self._captured[pane.id] = (cap_key, cap_at, quiet, secret_ok, text)

    def _read_pane(
        self, pane, since: float, repo_seq: int | None = None,
        listed_at: float | None = None, read: tuple | None = None,
    ) -> dict:
        # Dim-marked so the parser can tell drafts/suggestions/chrome from output.
        # Snapshots store the marked text too (prior frames must match the current
        # one); snapshot_text() strips the markers at the phone-facing boundary.
        # Before the capture: drop_question compares it with an answer's, and a parse stamped
        # after an input (request_reparse's `since`) never carries a token from before it.
        now = time.time()
        generation = self.pane_input_generation(pane.id)  # read first: later input wins
        captured = time.monotonic()  # and what _confirmed's second capture waits out
        cap_key = _capture_key(pane)
        # A batched screen (_Waves) stands only while it is what a read now would have seen:
        # no input since, begun after the last read ended, young, and no resize of ours
        # pending (whose settling needs the capture's own moment). One that stands is this
        # pass's look, the silent-pane skip's periodic reread included: never fetched to be
        # thrown away.
        batched = (read and read[4] == generation and not fit.resize_pending(pane.id)
                   and read[2] >= self._looked.get(pane.id, float("-inf"))
                   and time.monotonic() - read[2] < BATCH_AGE)
        if read and not batched:  # its prompt check is as old as its screen: look afresh
            pane.__dict__.pop("secret", None)
            pane.__dict__.pop("secret_state", None)
        # Nor is the last capture reused in a rejected batch's place: input may have landed since.
        reused = None if read else self._reuse_capture(pane, since, now, captured, cap_key,
                                                       listed_at)
        if reused is not None:
            text, cached_secret = reused
            capture_at = self._captured[pane.id][1]
            fp = self._seen_fp[pane.id]
            row = None
            skipped, hold, moved, phase = True, False, False, ""
        else:
            skipped, cached_secret = False, None
            # A batched screen's process start is when it may be from (stamps, the skip's
            # clock, freshness); its end is when it may be as late as (the confirmation
            # wait, a resize begun before).
            if batched:
                text, now, _, captured, _ = read
                capture_at, looked = now, captured
            else:
                capture_at = now
                captured = time.monotonic()  # and what _confirmed's recapture waits out
                text = tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
                looked = time.monotonic()  # a resize begun before this may be in the capture
            self._looked[pane.id] = looked  # its end: a batch overlapping it may be older
            fp = self.frame_fp(text)  # cheap to hold per pane; the checkpoint stores it too
            # First sighting since startup (or since a recycled id): resume from the
            # checkpoint when the screen is unchanged, else seed the clocks from tmux.
            row = None if pane.id in self._seen_fp else self._restore(pane, fp, now)
            # Two different questions, and conflating them is a bug. `moved` = did the SCREEN
            # change since we last looked (drives the snapshot ring, the idle clock and
            # last_activity_at — all of which describe the pane, not our reading of it).
            # `changed` = is this screen different from the one we last PARSED (drives
            # whether to spend an LLM call). They come apart exactly when a parse fails: the
            # screen is unread, so it must still be parsed, but it has not MOVED, so the
            # timers must keep running. Tracking only _prev_fp made a failing parse re-record
            # a snapshot every tick and pin idle_seconds at 0, so the pane never aged out of
            # "Recent" for as long as the outage lasted.
            moved = fp != self._seen_fp.get(pane.id)  # screen changed (timers stripped)
            # Our own resize (openbus/fit.py) makes the app redraw at the new width: the same
            # screen, reflowed, is not activity and not worth a parse. While the redraw may be
            # half done the pane holds its last reading (nothing moved, nothing to parse or
            # checkpoint); the look after that checks the settled screen against it, and
            # anything new (a question that arrived meanwhile) is the app's own. Read as usual:
            # a screen never parsed or still unread, and a pending question, whose answer is
            # checked against the rows on screen.
            phase = fit.just_resized(pane.id, looked)
            parsed = self._prev_fp.get(pane.id)
            hold = False
            if phase and parsed is not None and parsed == self._seen_fp.get(pane.id) \
                    and not (self._state.get(pane.id) or {}).get("question"):
                hist = self.snapshots.get(pane.id)
                last = _snap_text(hist[-1]) if hist else ""
                if phase == "redraw":
                    hold, moved = True, False
                elif _reflowed(text, last):
                    moved = False
                    # The rows under the input were counted at the old width: count them
                    # again, or read the screen when the input row itself rewrapped (a draft).
                    if place_input(self._state.get(pane.id) or {}, text, pane.id):
                        self._prev_fp[pane.id] = fp
                    else:
                        self._prev_fp.pop(pane.id)
                else:
                    self._prev_fp.pop(pane.id)  # changed under the redraw: read it
                    moved = True
            if not hold:
                self._seen_fp[pane.id] = fp
            if moved:
                self._parse_fails.pop(pane.id, None)  # the retry budget is per SCREEN
        seed = row["last_activity_at"] if row else _activity_ts(pane)
        idle_seed = (row and row["idle_since"]) or seed
        # The agent's transcript can land after its screen settles; a reply or turn end
        # the last parse didn't have re-reads the card even though the screen is unchanged.
        # Resolved once for all four fields (reply, live turn, turn token, exact model).
        reply, turn_live, said, ran = transcript.read_pane(pane, text)
        told = reply, turn_live
        changed = not hold and (fp != self._prev_fp.get(pane.id)  # differs from the last parse
                                # A restored card has no parsed reply: the first seen stands
                                # in. Its turn state is unknown, so a known one re-reads it once.
                                or told != self._parsed_reply.setdefault(pane.id, (told[0], None)))
        previous = self._state.get(pane.id)
        # A screen that moved across our resize is read, but is no activity while the agent's
        # conversation stands where the last reading left it: a window grown to 500 rows shows
        # history it already had. With no transcript to say so, it counts.
        redrawn = moved and phase and said is not None and said == (previous or {}).get("turn")
        # Seed from tmux on restart; only observed content changes advance this clock.
        last_activity = (previous or {}).get("last_activity_at")
        if last_activity is None:
            last_activity = min(seed or now, now)
        elif moved and not redrawn:
            last_activity = now
        if moved and not redrawn:
            self._unchanged_since[pane.id] = last_activity
        entered = last_activity if redrawn else now  # what a redraw shows was there before it
        idle = int(now - self._unchanged_since.get(pane.id, now))

        # Record a snapshot whenever content changed (bounded ring buffer, for timeline).
        if moved:
            _append_snapshot(
                self.snapshots.setdefault(pane.id, []),
                f"{int(now * 1000)}",
                text,
                now,
            )

        # Decide whether to PARSE (call the LLM). Parse on real content change vs. the
        # last parse, or on a FORCED reparse (the phone just sent input — an answered
        # question must clear from the card promptly, even if the screen hasn't changed
        # enough to trip the fingerprint yet). Merely-working churn (spinner/timer/tokens)
        # is stripped from the fingerprint ⇒ no change ⇒ no call. An unchanged screen is
        # never re-parsed on a timer — that was pure duplicate cost (see the parse-cadence
        # note at the top of this module).
        cached = self._state.get(pane.id)
        # Key off the capture timestamp that was actually parsed: a skipped-capture
        # transcript parse bumps parsed_at on old text, and an unchanged reconciliation
        # capture updates _captured without parsing — neither satisfies phone input.
        forced = (
            pane.id in self._forced_this_tick
            or self._parsed_capture_at.get(pane.id, 0.0) < since
        )
        # A card checkpointed before frames were kept is read again: a frame taken off
        # today's screen would vouch for a question parsed from an older one.
        # So is an ask whose agent has moved on (a second, identical approval), once per turn
        # like a screen (a failing parse retires it), a restored card's own turn standing in.
        moved_on = said and cached and cached.get("activity") == "waiting" \
            and said != self._parsed_turn.setdefault(pane.id, cached.get("turn"))
        if cached is not None and not changed and not forced and "frame" in cached \
                and not moved_on:
            cached["idle_seconds"] = idle  # just tick the timer, reuse everything else
            # Offers send what they say: held to this very screen, which the fingerprint
            # may call unchanged while a command's "10s" became "20s". Not off a screen held
            # mid-redraw (see `hold`), and unchanged when capture was skipped.
            if not hold and not skipped and (
                offers := screen_offers(cached.pop("offers", None), text)
            ):
                cached["offers"] = offers
            cached.setdefault("input_generation", generation)  # a restored card has none
            cached["screen"] = fp  # nor, from before it was kept, this
            if "turn" not in cached:  # nor one checkpointed before turns were kept
                cached["turn"] = _turn(said, text)
            # Same activity/question as the last parse (nothing re-classified), so this
            # returns the persisted entry time unchanged — the client's clock keeps
            # climbing while the pane sits still.
            cached["state_since"] = self._state_since_for(pane.id, cached, entered, idle_seed)
            cached["updated_at"] = now
            cached["last_activity_at"] = last_activity
            self._lift_quota(cached, pane.id, now)
            cached["snapshot_id"] = self.snapshots[pane.id][-1]["id"]  # a restore's is stale
            # Names/numbers/focus change while the screen sits still (see
            # _stamp_identity) — refresh even when nothing re-parses, or a titleless
            # pane keeps a stale spoken name and focus reads stale.
            _stamp_identity(cached, pane, secret=cached_secret)
            if not skipped:
                self._remember_capture(pane, cap_key, now, cached, text, hold=hold)
            if ran:
                cached["model"] = ran
            # Idle a while with unsummarized activity → summarize the burst once, so the
            # UI can collapse those events under a {from,to,text} span.
            cached["summary"] = self._maybe_summarize(pane.id, idle)
            return cached

        # Recent prior captures (before the current one) give the model continuity, so
        # slow line-by-line output doesn't make it re-decide each frame (anti-flicker)
        # and it can describe what just happened. Cheap — prompt tokens are cheap.
        hist = self.snapshots.get(pane.id, [])
        prior = [_snap_text(s) for s in hist[-(PRIOR_FRAMES + 1) : -1]]
        # Feed back events we already reported so the model emits only NEW ones instead
        # of restating ongoing work in slightly different words each parse (the source
        # fix for near-duplicate log entries — dedup at the model, not the client).
        # Entries expire after RECENT_EVENT_TTL so a LEGITIMATE later repeat of the same
        # action (rerunning the same command an hour on) isn't suppressed forever — the
        # cost is a bounded worst case of one duplicate per TTL for a persistently
        # re-emitting model, which the guard below re-drops on the next parse.
        recent = [
            (t, ts)
            for t, ts in self._recent_events.get(pane.id, [])
            if now - ts < RECENT_EVENT_TTL
        ]
        recent_texts = [t for t, _ in recent]
        # Bind `changed` (whether this parse followed a real content change) and the
        # pane's stable identity into the parser so they ride through to telemetry without
        # widening the generic llm_fn seam. Label falls back to the tmux label; the
        # classifier may refine it (agent session name) before emitting.
        llm_fn = (
            partial(
                classify_text,
                changed=changed,
                pane_uid=tmux.pane_uid(pane),
                pane_label=pane.label,
            )
            if self.use_llm
            else None
        )
        self._parsed_reply[pane.id] = told
        self._parsed_turn[pane.id] = said
        state = classify(
            pane,
            text,
            llm_fn=llm_fn,
            replies_fn=llm_fn and partial(llm_fn, kind="replies"),
            reply=reply,
            turn_live=turn_live,
            prior=prior,
            recent_events=recent_texts,
            # What we last knew, so a failed parse holds that instead of guessing.
            prev_activity=(previous or {}).get("activity"),
            repository=(
                (
                    self._record_repository(pane, repo_seq)
                    if repo_seq is not None else self._tick_repository(pane)
                )
                if self.use_llm
                else None
            ),
            known=self._known_repositories(),
        )
        state["turn"] = _turn(said, text)
        # Preserve the parsed conversation name before session is stamped with the
        # tmux session. It must survive cached ticks and tmux renames independently.
        parsed_title = state.get("session")
        # The short sticky-tool bridge is for icons, not proof that the old
        # conversation still exists after the classifier explicitly sees a shell.
        state["identity_tool"] = state.get("tool")
        if previous:
            for key in ("bootstrap_title", "bootstrap_tool"):
                state[key] = previous.get(key)
        state["agent_title"] = (parsed_title.strip()[:200]
                                if isinstance(parsed_title, str) and parsed_title.strip() else None)
        previous_title_tool = (previous or {}).get("agent_title_tool")
        title_tool = state.get("tool")
        # A name can scroll out of view; absence is not evidence of a rename.
        # Do not carry it into a different tool after the conversation exits.
        if not state["agent_title"] and previous and (
            title_tool in (None, "unknown", previous_title_tool)
        ):
            state["agent_title"] = previous.get("agent_title")
        if title_tool in (None, "unknown"):
            title_tool = previous_title_tool
        state["agent_title_tool"] = title_tool if state["agent_title"] else None
        self._parse_valid[pane.id] = state.get("parse_ok", True)
        if state.get("parse_ok", True):
            self._accumulate_prs(pane.id, state.get("working_prs") or [], pane, text)
        # Remember the events this parse produced (bounded) for the next call's context,
        # and add them (timestamped) to the current activity burst. New activity clears
        # any cached idle summary — it'll be regenerated when the pane goes idle again.
        #
        # Drop events whose text we already reported recently (whether the model re-emits
        # one — the feedback list only SHOWS it the last 20, so re-emitting an older
        # entry isn't disobedience — or duplicates one within a single response, which
        # `seen` also catches). Without this guard a repeated event is appended to
        # _recent_events again each parse, the feedback section becomes a wall of the
        # same line, and that repetition-primed prompt tail degenerates the model's
        # output — observed in production as it emitting a SECOND copy of the whole JSON
        # object ("Extra data" parse failures), a self-reinforcing loop.
        seen = set(recent_texts)
        new_events, dropped = [], []
        for e in state.get("events") or []:
            if not (isinstance(e, dict) and e.get("text")):
                continue
            (dropped if e["text"] in seen else new_events).append(e)
            seen.add(e["text"])
        # Visibility without spam: log only when the dropped set changes — a pane that
        # keeps re-emitting the same text across parses stays quiet after the first.
        dropped_texts = [e["text"] for e in dropped]
        if dropped_texts and dropped_texts != self._last_dropped.get(pane.id):
            logger.info(
                "%s: dropped %d re-emitted event(s), e.g. %r",
                pane.id,
                len(dropped_texts),
                dropped_texts[0][:80],
            )
        self._last_dropped[pane.id] = dropped_texts
        state["events"] = new_events  # dups also don't reach the UI activity feed
        # Per-pane activity-log cache (what /api/panes/{id}/events serves): the phone's
        # feed no longer starts from zero on page reload. Memory is authoritative; its
        # tail rides the restart checkpoint, restored only for an unchanged screen, and
        # otherwise bootstrap reconstructs an approximation from scrollback. See
        # docs/design/activity-log.md.
        if new_events:
            _append_events(self.events_log.setdefault(pane.id, []), new_events, now)
            # Monotonic append counter, NOT len(log): the log is capped, so once it's
            # full its length stops changing while content still rotates — a length
            # signal would freeze and the client would stop refetching. The counter
            # only ever grows, so "seq changed ⇒ refetch" survives the cap.
            self._events_seq[pane.id] = self._events_seq.get(pane.id, 0) + len(new_events)
        recent.extend((e["text"], now) for e in new_events)
        self._recent_events[pane.id] = recent[-30:]
        if new_events:
            burst = self._burst.setdefault(pane.id, {"events": []})
            for e in new_events:
                burst["events"].append({"text": e["text"], "ts": now})
            burst["events"] = burst["events"][-BURST_HISTORY:]
            self._summary.pop(pane.id, None)  # activity invalidates the idle summary
        state["summary"] = self._summary.get(
            pane.id
        )  # may be None (only set once idle)
        # Only a SUCCESSFUL parse retires the screen. The fingerprint is the "we have
        # read this screen" mark, so advancing it on a failed parse (a 429, a timeout)
        # told the next tick there was nothing new to look at — and since an unchanged
        # screen is never re-parsed on a timer, one failure froze the pane's card until
        # the screen next changed. A finished agent's screen does not change again, so
        # the freeze was permanent. Leaving the mark unset on failure costs one re-read
        # of the same text on the next tick, which is exactly the retry this needs.
        retired = False  # this screen given up on: no read is coming, so the card is not pending
        if state.get("parse_ok", True):
            self._prev_fp[pane.id] = fp
            self._parse_fails.pop(pane.id, None)
        elif backing_off():
            # The SERVICE refused (quota, auth, timeout — llm.py armed the shared brake
            # and classify_text now returns None without calling). That says nothing
            # about this screen, so it must not spend this pane's retry budget: the
            # brake lasts up to 120s and a tick is 1.5s, so counting these would retire
            # every pane's screen unread ~4.5s into an outage, and when the brake lifted
            # nothing would re-parse — the same freeze this PR exists to fix, now
            # fleet-wide. Leave the screen unread; the first post-brake tick retries it.
            self._prev_fp.pop(pane.id, None)
        elif self._parse_fails.get(pane.id, 0) + 1 >= PARSE_RETRIES:
            # Budget spent: retire the screen unread so this pane stops re-sending the
            # same text every tick. A screen that reliably breaks the parse would
            # otherwise retry forever — the per-pane half of the storm Copilot flagged,
            # which the global brake in llm.py must not cover (one odd screen must not
            # pause the other panes). The card keeps its last good contents, and the
            # next real content change clears the counter and tries again.
            self._parse_fails[pane.id] = 0
            self._prev_fp[pane.id] = fp
            retired = True
            logger.warning("%s: parse failed %dx, leaving the screen unread",
                           pane.id, PARSE_RETRIES)
        else:
            # CLEAR it, don't merely decline to set it. A forced reparse (the phone just
            # answered a question) runs on an UNCHANGED screen, so _prev_fp already
            # matches this text from the earlier successful parse. Leaving that value in
            # place means `changed` stays False and the retry never happens — the
            # answered question sits on the card until the screen moves on its own,
            # which is the same stuck-card failure this PR exists to fix, just reached
            # by the path the user actually notices.
            self._parse_fails[pane.id] = self._parse_fails.get(pane.id, 0) + 1
            self._prev_fp.pop(pane.id, None)
        if not state.get("parse_ok", True) and previous is not None:
            # An unread screen must not REDACT the card either. classify()'s fallback can
            # only carry `activity` forward, so a waiting pane came back without its
            # `question` — and the phone gates the answer controls on that field
            # (show("question", !!pane.question && needsYou(pane))). The card kept its
            # "Needs you" badge while the buttons to answer it silently vanished, which
            # is worse than a stale card. We failed to read the screen, so the honest
            # card is the last one we actually read: keep it whole and retry next tick.
            # Identity, timers and the snapshot id are re-stamped below from live tmux.
            # Links are the exception: a parse fails when its question or rewind is
            # rejected, yet the URLs it read off the screen still stand, and a login
            # link printed in that turn would otherwise never reach the card. Offers are the
            # other: buttons that send, held to this screen alone (classify.screen_offers),
            # never the last card's, which the user may have answered since. So is the count
            # of rows under the input: a menu may have taken its place.
            offers = state.get("offers")
            replacement_tool = state.get("identity_tool")
            previous_tool = previous.get("identity_tool", previous.get("tool"))
            known_replacement = (
                replacement_tool not in (None, "unknown")
                and replacement_tool != previous_tool
            )
            state = {**previous, "links": state.get("links") or previous.get("links")}
            state.pop("offers", None)
            state.pop("input_below", None)
            state.pop("input_row", None)
            if offers:
                state["offers"] = offers
            if known_replacement:
                state.update(tool=replacement_tool, identity_tool=replacement_tool,
                             agent_title=None, agent_title_tool=None)
            # Its question too, once no words on a screen that held through every retry
            # ask it (not a frame caught mid-repaint): answered and replaced (a
            # multi-question dialog's next tab), so its buttons would answer the new ask.
            # Or, on the parser's own evidence, the user's turn below it answered it.
            if (retired and prompt_gone(text, self._question_prompt(state) or "")) or answered(
                    state.get("question"), text, state.get("tool")):
                state.update(question=None, activity="unknown", waiting_on=None)
                self._state_key[pane.id] = self._pending_key(state)
                self._state_since[pane.id] = now
            # Codex's rollout is a read even when the screen was not: an open turn is
            # running on the kept card too, unless it still holds a question (one just
            # retired above no longer counts).
            if (turn_live and state.get("tool") == "codex" and not state.get("question")
                    and state.get("activity") in ("idle", "unknown", None)):
                state["activity"] = "running"
        state.pop("parse_ok", None)
        state["prs"] = list(self._prs.get(pane.id, []))

        # Tool identity. The model's read stands: a "shell" it reports is a shell (a stale
        # sticky value once put the Claude icon on a bash pane). Only an "unknown" or
        # missing read is bridged with an agent seen in the last few seconds, which covers
        # the moment a parse cannot tell while an agent shells out.
        tool = state.get("tool")
        if tool in AGENTS:
            self._tool[pane.id] = (tool, now)
        elif tool in ("unknown", None):
            prev = self._tool.get(pane.id)
            if prev and now - prev[1] < 8:
                state["tool"] = prev[0]
            else:
                self._tool.pop(pane.id, None)  # agent is genuinely gone; forget it

        # The pane's display name, window number as shown in tmux's status bar, and
        # per-session focus — see _stamp_identity. Drop the pre-classify secret cache
        # on this slow parse path so a prompt answered or opened mid-classify is rechecked.
        if isinstance(pane, tmux.Pane):
            pane.__dict__.pop("secret", None)
            pane.__dict__.pop("secret_state", None)
            pane.__dict__.pop("quiet", None)
        _stamp_identity(state, pane, secret=cached_secret)
        if not skipped:
            self._remember_capture(pane, cap_key, now, state, text, hold=hold)
        if ran:
            state["model"] = ran
        state["snapshot_id"] = self.snapshots[pane.id][-1]["id"]  # recorded on first sight
        if redrawn and state.get("question") and not (previous or {}).get("question"):
            # An ask the redraw brought is news, its transcript written yet or not.
            last_activity = entered = self._unchanged_since[pane.id] = now
            idle = 0
        state["idle_seconds"] = idle
        # When this pane entered its current activity/question state — the client ticks
        # `now - state_since` live so idle/waiting durations stay honest between parses.
        state["state_since"] = self._state_since_for(pane.id, state, entered, idle_seed)
        state["updated_at"] = now
        state["last_activity_at"] = last_activity
        self._lift_quota(state, pane.id, now)
        # parsed_at advances ONLY on a real LLM parse (this path), unlike updated_at
        # which also bumps on idle-timer ticks. The phone watches it to know a forced
        # reparse has actually landed — so it can stop spinning the answered control.
        # A pane never read successfully keeps no parsed_at: the phone shows it as pending.
        # This attempt's own outcome (_parse_valid): a failure's fallback copies `previous`.
        # A first read retired unread stamps it too: nothing more is scheduled, so a spinner
        # would promise a summary that never comes.
        if self._parse_valid[pane.id] or retired or "parsed_at" in state:
            state["parsed_at"] = now
        if self._parse_valid[pane.id] or retired:
            self._parsed_capture_at[pane.id] = capture_at
        # The input generation and frame this question was read from, on the state itself
        # so they publish with it: input since (a menu answer above all) or a screen that
        # has moved on leaves the question unanswerable from the app (server.send).
        state["frame"] = self.frame_fp(text, state.get("question"))
        state["screen"] = fp  # the screen alone, whatever was read off it (push._held)
        # Until then a parse of the answered screen keeps the consumed generation: the same
        # normalized screen (its key not drawn yet) or the same question rows (output still
        # streaming above a menu). Fail-safe: a key the agent ignored, or a successor that
        # differs only in a duration, waits for the screen to move or the keyboard.
        # A claim newer than this tick's capture is left for a later parse to judge.
        with self._input_generation_lock:
            claimed, *seen = self._answered.get(pane.id, (0,))
            if {fp, state["frame"]} & set(seen):
                generation = (self._state.get(pane.id) or {}).get("input_generation", 0)
            elif claimed <= generation:
                self._answered.pop(pane.id, None)
        state["input_generation"] = generation
        with self._publish_lock:  # read off a capture older than an answer: that answer holds
            asked, at = self._dropped.get(pane.id, ((), 0))
            if now < at and self._drop_question(state, asked):
                self._state_since_for(pane.id, state, now)  # re-keyed to the answered state,
                self._state_since[pane.id] = state["state_since"] = at  # entered at the answer
            self._state[pane.id] = state
        return self._confirmed(pane.id, state, captured)

    def _confirmed(self, pane_id: str, state: dict, captured: float) -> dict:
        """The card for a parse: a user wait the deck does not show yet only once a second
        capture still shows its frame, else the agent at work on the clock the deck shows.
        Until then the screen counts as unread (a failed recapture included), and a held ask
        is cached as held, so neither the cache nor a failed parse can publish it."""
        key = self._pending_key(state)
        shown = next((s for s in self.states if s.get("pane_id") == pane_id), {})
        if (not self._is_needs_you(state)
                or (key == self._pending_key(shown) and shown.get("waiting_on") == "user")):
            return state
        read = self._prev_fp.pop(pane_id, None)
        time.sleep(max(0.0, captured + CONFIRM_SECONDS - time.monotonic()))
        recapture = tmux.capture_pane(pane_id, mark_dim=True)
        self._looked[pane_id] = time.monotonic()  # a batch from before it is older
        if self.frame_fp(recapture, state.get("question")) == state["frame"]:
            if read is not None:
                self._prev_fp[pane_id] = read
            return state
        held = dict(state, unconfirmed=state.get("question"))  # still held by push.typed_held
        self._drop_question(held, {key[1:]})
        if shown.get("state_since") is not None:  # the unread wait started no clock
            self._state_key[pane_id] = self._pending_key(shown)
            self._state_since[pane_id] = shown["state_since"]
        held["state_since"] = self._state_since_for(pane_id, held, time.time())
        with self._publish_lock:
            self._state[pane_id] = held
        return held
