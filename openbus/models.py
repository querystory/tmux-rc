"""Shared state model. Kept deliberately small and list-shaped so the single-pane
PoC (Milestone 1) generalizes to all panes (Milestone 2) with no schema change."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from .agents import AGENTS

Activity = Literal["running", "idle", "waiting", "compacting", "quota_blocked", "unknown"]
# WHOM a `waiting` pane is blocked on: "user" (an input affordance the human must fill —
# actionable) vs "external" (a background subagent / Copilot / CI / poll it spawned —
# just busy). Absent ⇒ treat as "user" (the safe default; never hide a real user-wait).
WaitingOn = Literal["user", "external"]
Tool = Literal[*AGENTS, "shell", "unknown"]
# Permission/interaction mode, mirroring Claude Code's shift-tab cycle.
Mode = Literal["auto mode", "accept edits", "plan mode", "bypass permissions", "unknown"]


# HOW an answer reaches the widget. "text" types the option and hits Enter; "menu"
# sends one keystroke (the row's digit). "cursor" is a highlighted list you ARROW through
# — neither of the other two works on it, because both a digit and the option's text
# land in the picker's search box instead of selecting (the /resume bug, issue #206).
# "key" sends the option's own one-key shortcut from `keys` ("r" for Codex's "r retry"),
# no Enter: a notice that takes no typed line, only a key.
AnswerStyle = Literal["text", "menu", "cursor", "key"]


class Keymap(BaseModel):
    """How a picker is driven, read off its footer where it has one ("↑/↓ to navigate ·
    Enter to select · Type to search · Esc to cancel"). The point is the UNUSUAL widget:
    one binding j/k, or Tab, or nothing at all to commit with, drives correctly here
    instead of receiving our hardcoded guess. A plain ❯-list still reports Up/Down/Enter
    even where the footer omits them — being arrow-driven is what makes it a cursor list
    — but `search` has no default, since typing into a list that does not filter is just
    stray keystrokes. Every field is optional, and the UI must not invent one it was not
    given: firing a key the widget has no binding for is the failure this replaced."""

    next: str | None = None  # tmux key-name to move DOWN one row, e.g. "Down", "j"
    prev: str | None = None  # tmux key-name to move UP one row
    select: str | None = None  # commit the highlighted row, e.g. "Enter"
    # True when the footer advertises type-to-filter ("Type to search"). Lets the UI
    # jump straight to a row by typing it instead of walking the cursor.
    search: bool = False
    # True when each row shows its number and that digit moves the highlight onto it, Enter
    # then committing (Codex): the walk presses the row's digit instead of counting arrows
    # from `selected`, the model's reading of where the highlight is.
    digits: bool = False


class Question(BaseModel):
    """A detected prompt awaiting user input."""

    prompt: str
    options: list[str] = []  # empty ⇒ free-text answer expected
    answer_style: AnswerStyle = "text"
    keys: list[str] = []  # key style only: each option's one key, in order
    # cursor style only: which option the highlight (❯) currently sits on, so the UI can
    # compute how far to move. None ⇒ unknown; the UI must then NOT walk the cursor
    # blind, since a wrong anchor silently selects the wrong row.
    selected: int | None = None
    keymap: Keymap | None = None  # bindings the footer advertises (cursor style)


class Task(BaseModel):
    """One item in the agent's OWN visible plan/TODO checklist (a ☐/☑ list on screen).
    Distinct from a spawned sub-agent — see SubAgent."""

    text: str
    done: bool = False


class SubAgent(BaseModel):
    """A background agent THIS agent spawned to run in parallel (e.g. Claude Code's
    `general-purpose  <task>  Nm  ↓Nk tokens` rows, or a "waiting for N background
    agents" line). Not a checklist item — it is an independently observed worker with
    a live `state` and whatever cheap on-screen signal (elapsed/tokens) is shown."""

    label: str  # what the sub-agent is doing, e.g. "In-depth review PR 4012"
    # Unknown is not proof of active work. Only running/compacting are busy.
    state: Literal["running", "waiting", "idle", "compacting", "quota_blocked", "unknown",
                   "done"] = "unknown"
    elapsed: str | None = None  # e.g. "2m", if the row shows it
    tokens: str | None = None  # e.g. "88.7k", if the row shows it
    progress: str | None = None  # a workflow row's "done/total" steps, e.g. "1/2"


class RewindEntry(BaseModel):
    """One entry in Claude Code's Esc-Esc Rewind picker (a past message you can
    restore to). `selected` marks the one under the ❯ cursor."""

    text: str  # the message summary line
    note: str = ""  # e.g. "No code changes" / a code-change note
    selected: bool = False


class Rewind(BaseModel):
    """The Rewind/restore-history picker. `more_above` is how many entries scrolled
    off the top (from tmux's "↑ N more above"). Navigated with ↑/↓ (moves the ❯
    cursor) and Enter (restores)."""

    entries: list[RewindEntry] = []
    more_above: int = 0
    more_below: int = 0


class Copyable(BaseModel):
    """Text on screen whose purpose is to be pasted somewhere else — a command to run
    in another terminal, a drafted commit message, a generated token, a code block.
    Copying out of a raw terminal capture on a phone is the thing this exists to avoid
    (wrapped lines, box-drawing borders and gutter glyphs land inside the selection), so
    the parser reconstructs clean paste-ready text and the card offers one-tap copy."""

    label: str  # one-line summary of WHAT it is: "Commit message", "gcloud auth command"
    text: str  # the verbatim paste-ready content (unwrapped, chrome stripped)


class PaneState(BaseModel):
    """Everything the phone needs to render one pane. The rich fields (model, cost,
    mode, working_*) are populated by the LLM pass from an agent's status line — see
    classify.py — since regex-picking one line grabs the wrong thing (e.g. the vim/
    tmux "-- INSERT --" footer)."""

    pane_id: str
    label: str  # best human name (window > session > cwd; LLM may refine)
    # Structural tmux identity, so the client can group windows under their session
    # and follow focus per session (label collapses all of this into one string).
    session: str = ""  # tmux session name, e.g. "gtm"
    window_index: str = ""  # window number as shown in tmux's status bar
    window_name: str = ""
    # Focused pane WITHIN its session (current window's active pane). One per session —
    # meaningful with several sessions attached, unlike the global tmux_active.
    session_active: bool = False
    tool: Tool = "unknown"
    activity: Activity = "unknown"
    waiting_on: WaitingOn | None = None  # only meaningful when activity == "waiting"
    resets: str | None = None  # quota_blocked only: when the usage limit resets, "2:10pm"
    idle_seconds: int = 0
    status_line: str = ""  # one short human phrase: "Editing models.py", "14/52 tests"
    question: Question | None = None
    rewind: Rewind | None = None  # Claude Code's Esc-Esc restore-history picker

    # Agent status-line detail (mostly Claude Code; nullable when not applicable).
    model: str | None = None  # e.g. "Sonnet 5", "Opus 4.8"
    context_pct: int | None = (
        None  # context-window % USED (parser converts 'left' displays)
    )
    cost: str | None = None  # e.g. "$10.64"
    mode: Mode = "unknown"  # Claude Code's status line: "auto mode", "plan mode", ...

    # Present while actively working: the whimsical verb, elapsed, and tokens streamed.
    working_verb: str | None = None  # e.g. "Cultivating"
    elapsed: str | None = None  # e.g. "11m46s"
    tokens: str | None = None  # e.g. "13.3k"
    # The agent's own plan checklist (tasks) vs. background workers it spawned
    # (subagents) — two genuinely different things, kept apart. `agents` (running
    # sub-agent count) stays derivable for the dock badge, computed in classify.py.
    tasks: list[Task] = []
    subagents: list[SubAgent] = []
    agents: int = 0  # count of RUNNING subagents (derived from subagents[])
    copyables: list[Copyable] = []  # paste-me-elsewhere text, one-tap copy in the card
    offers: list[str] = []  # replies a finished turn hands over to type: tap to send

    snapshot_id: str | None = None  # latest snapshot for the timeline
    updated_at: float = 0.0
    last_activity_at: float | None = None  # content change; seeded from tmux on restart
