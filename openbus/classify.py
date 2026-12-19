"""LLM-first classification, raw-JSON pipe.

The LLM is the parser AND the schema. We send the visible pane text to Gemini Flash
Lite with one layered prompt and pass its JSON straight through to the UI — no typed
schema in the middle. New prompt fields light up in the frontend with no backend
change. Research (see research/README.md) showed text-only beats image on accuracy,
cost, and latency across working / rewind-picker / error screens, so text is the
hot-path input; the image switch stays wired but off.

`classify` returns a plain dict: the model's JSON, plus watcher-managed fields
(pane_id, label, idle_seconds, snapshot_id, updated_at). On no/failed LLM it returns a
minimal dict (idle vs running) so the pipe never breaks.
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
import textwrap
import unicodedata
from functools import lru_cache
from itertools import dropwhile, product
from pathlib import Path
from typing import NamedTuple

from . import agents
from .agents import AGENTS, PROCESS_TOOLS
from .config import summary_language_prompt
from .tmux import (
    DIM_CLOSE,
    DIM_OPEN,
    INTERPRETERS,
    OMP_TITLE_RE,
    PLACEHOLDER_CLOSE,
    PLACEHOLDER_OPEN,
    PROMPT_GLYPHS,
    SHELLS,
    VISIBLE_SCREEN,
    Pane,
    executable,
    is_interpreter,
    proc_stat,
    proc_stdin,
    processes,
    program,
    strip_dim,
)

logger = logging.getLogger(__name__)

# Cheap fast-path only (NOT semantic parsing): a bare shell prompt at the tail lets the
# watcher/fallback call an obviously-idle shell "idle" without an LLM call.
# Why a quota_blocked tool turns every message away: absent, its usage limit (with `resets`).
BLOCKS = ("signed_out", "no_credit")
_SHELL_PROMPT_RE = re.compile(r"[\w.-]+@[\w.-]+.*[$#]\s*$")
_OPAQUE_SESSION_RE = re.compile(
    r"(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{16,})", re.IGNORECASE,
)
_RELATIVE_PATH_RE = re.compile(r"^(?:[^/\s]+/)+[^/\s]+$")
_CODEX_MODEL_TOKEN_RE = re.compile(r"(?:gpt-[\w.-]+|o\d[\w.-]*)", re.IGNORECASE)
_OUTPUT_LABELS = frozenset({
    "debug", "error", "footer", "info", "log", "output", "result", "session",
    "status", "title", "warn", "warning",
})
_GITHUB_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# A PR named with its repository on screen: a GitHub pull/issue URL, or a standalone
# "owner/name#N" that is not the tail of a path or of another host's URL.
_QUALIFIED_PR_RE = re.compile(r"(?<![\w./:-])((?i:(?:https?://)?(?:www\.)?github\.com/))?"
                              r"([\w.-]+/[\w.-]+)(?(1)/(?:pull|issues)/|#)(\d{1,16})")
_CHECKLIST_LINE_RE = re.compile(
    # OpenCode 1.18 draws todos as [✓] done, [•] in progress, [ ] pending; its cancelled
    # ~[ ] todo~ is deliberately unmatched, since it is neither open nor finished work.
    # omp adds tree gutters and Unicode/Nerd Font/ASCII checkbox presets, not Ask radios.
    r"(?im)^[ \t│├└─|+*-]*(?:(?P<done>☑|✓|✔|\uf14a|\[[x✓]\])|☐|\uf096|\[[ •]\])"
    r"[ \t]*(?P<text>\S.*)$",
)
_CLAUDE_TURN_RE = re.compile(
    # Claude Code's turn status row: a live spinner ("✶ Befuddling… (1m 7s · ↓ 2k tokens)")
    # or the finished stamp ("✻ Worked for 40s · done 4:47 AM · 1 shell still running").
    # A stamp's trailing shell/monitor count is background work, not the agent's turn, and
    # a bar after it is the frame Claude Code draws down the right of its transcript.
    r"^[ \t]*[·✢✳✶✻✽][ \t]+[A-Z][\w' -]*?"
    r"(?:(?P<live>…[ \t]*\((?:\d+[hms]|esc to interrupt))| for \d+[hms][\dhms ]*(?:[·│]|$))",
    re.MULTILINE,
)
# A prompt row, bare or inside Claude's box ("│ ❯ …"); with text after it, the user typed.
_PROMPT_ROW = f"^[ \\t│]*[{PROMPT_GLYPHS}]"
# Codex's live composer: a › row with no transcript cell ("• …") under it. An earlier
# turn's row is always followed by Codex's reply to it, and a shell's ❯ is no composer.
_CODEX_COMPOSER_RE = re.compile(r"^[ \t]*›(?![\s\S]*^• )", re.MULTILINE)
_USER_ROW_RE = re.compile(_PROMPT_ROW + "[ \\xa0]*[^\\s│]", re.MULTILINE)
# Claude's input box: its top rule (flat, or framed from a ╭ corner), then its prompt row
# (❯, or "!" in bash mode).
_INPUT_BOX_RE = re.compile(r"^[ \t]*╭?[─━]{3,}.*\n[ \t│]*[❯!]", re.MULTILINE)


def _ran(offers: list[str], text: str) -> list[str]:
    """The offered `! command`s the user already ran: each fills whole rows again below
    Claude's finished turn, under its stamp, where bash mode echoes a sent command above
    its output (wrapped over up to three rows in a narrow pane). A longer command, or
    output that mentions it, fills no such rows."""
    view = _ask_view(text)
    *_, turn = [None, *_CLAUDE_TURN_RE.finditer(view)]
    if not turn or turn["live"]:
        return []
    rows = [row.strip() for row in _below_turn(view, turn.end()).split("\n")]
    # Spaces within a row are the command's, as typed; a wrap that fell on one keeps it on
    # neither row. The echo ends where its output (⎿) or a blank row begins, so a longer
    # command's first rows are not it.
    echoed = {rows[i] + "".join(gap + row for gap, row in zip(gaps, rows[i + 1:j], strict=True))
              for i in range(len(rows)) for j in range(i + 1, min(i + 4, len(rows) + 1))
              if j == len(rows) or not rows[j] or rows[j].startswith("⎿")
              for gaps in product(("", " "), repeat=j - i - 1)}
    return [o for o in offers if o.startswith("! ") and o.strip() in echoed]


def _below_turn(visible: str, end: int) -> str:
    """What the user did after a finished turn: the rows between its stamp and the input
    box. The box's own row is left out, since its unsent draft is not an answer."""
    after = visible[end:]
    *_, box = [None, *_INPUT_BOX_RE.finditer(after)]
    return after[:box.start()] if box else after
# Rows whose text is never the agent asking: the user's own (a prompt row), and file
# content behind a tool's line-number gutter ("12│", "+245│" in a diff, "*65│" on a grep hit).
_NOT_ASKING_ROW_RE = re.compile(f"{_PROMPT_ROW}|^[ \\t│├└─]*[+*-]?\\d+│")
# A tabbed panel the user opened and is browsing (/config, /plugin): a strip of 3+ short
# tab labels under a dialog's top rule ("Settings  Status  Config  Usage  Stats"), a search
# box or a ❯ cursor on a "name  value" row below it, and the panel's own key-hint footer
# as the screen's last row. The agent is not asking: a row toggles a setting or opens a
# page and the panel stays. The footer closes, clears, goes back or exits on Esc, where a
# question's cancels; any other wording fails safe as a question, as does a later dialog
# below a lookalike strip. Read by structure, not one panel's exact tabs or hints, which
# Claude Code keeps rewording.
_TAB_LABEL = r"\w\S*(?: \S+)?"
_TAB_STRIP_RE = re.compile(
    rf"▔{{3,}}.*\n[ \t]*{_TAB_LABEL}(?:[ \t]{{2,}}{_TAB_LABEL}){{2,}}[ \t]*$", re.MULTILINE)
_PANEL_BODY_RE = re.compile(r"⌕|^[ \t]*❯[ \t]*\S.*?\S[ \t]{2,}\S", re.MULTILINE)
_PANEL_FOOTER_RE = re.compile(r"\bEsc to (?:close|clear|(?:go )?back|exit)\b", re.IGNORECASE)


def _tabbed_panel_open(visible: str) -> bool:
    """Whether the screen ends in an open tabbed panel (see _TAB_STRIP_RE)."""
    *_, strip = (None, *_TAB_STRIP_RE.finditer(visible))
    body = visible[strip.end():].rstrip() if strip else ""
    return bool(_PANEL_BODY_RE.search(body)
                and _PANEL_FOOTER_RE.search(body.rsplit("\n", 1)[-1]))


# A picker's highlighted row: the last prompt-glyph row below its own prompt, read past
# the frame, a radio and a digit. The model reads the highlight too but can misplace it
# (it took a ❯ user turn above Claude's digitless No/Yes box for the cursor, so a tap on
# Yes pressed Enter on No), so the screen decides wherever it shows one. Only between the
# prompt and the widget's bottom edge (a ─── rule or a ╰ corner), so neither a turn in the
# scrollback nor the input box under a picker that has closed is ever the cursor. A box
# with no highlight in it is the search field above the list (/resume, /config), not its
# edge, so it is passed over. Returns the one option the row names: itself, or itself
# ahead of a value column ("Auto-compact      true"). Only a row that opens with a frame
# loses one closing bar: a label's own bar is content.
_HIGHLIGHT_RE = re.compile(
    rf"^[ \t]*(?P<frame>│)?[ \t│]*(?P<cursor>[{PROMPT_GLYPHS}>])[ \t]*(?:[○●◉◯✔✓✘][ \t]*)?"
    r"(?P<digit>\d+[.)][ \t]+)?(?P<label>.*?)(?(frame)[ \t]*[│┃╎])[ \t]*$", re.MULTILINE)
# A picker heading's live count ("Resume session (1 of 47)"): it redraws with every move
# and filter while the picker stays the same, so it is never part of the prompt.
_LIVE_COUNT = r"\(\d+ of \d+\)"
_LIVE_COUNT_RE = re.compile(rf"\s*{_LIVE_COUNT}\s*$")
_WIDGET_END_RE = re.compile(r"^\s*(?:(?P<rule>[─━]{3,})|╰)", re.MULTILINE)


def _widget_end(visible: str, start: int) -> int:
    box = _box(visible, start)
    if box and visible[box.start] == "┌":
        return box.stop
    return next((edge.start() for edge in _WIDGET_END_RE.finditer(visible, start)
                 if edge["rule"] or _HIGHLIGHT_RE.search(visible, start, edge.start())),
                len(visible))


def _live_prompt(visible: str, prompt: str) -> tuple[re.Match, int] | None:
    """The live picker's prompt row, and where its widget ends, or None."""
    # A whole row only: a longer prompt ("… for deployment") is a different picker.
    found = prompt.strip() and _occurrences(prompt, visible, row=True)  # "" matches anywhere
    if not found:
        return None
    # The last match's widget is the live one, but the prompt is its first match there: a
    # later one inside the same widget is an option or footer repeating the prompt's words.
    asked = next(m for m in found if _widget_end(visible, m.end()) > found[-1].start())
    end = _widget_end(visible, asked.end())
    # Past an unframed picker's end nothing is drawn: a supported agent erases or redraws
    # a picker once it is answered, so no later one ever sits below it in its range.
    if _HIGHLIGHT_RE.search(visible, end):  # a later picker, or the input box, is live:
        return None                         # this one is history in the scrollback
    return asked, end


# A dialog's own top edge, drawn from column 0 (▔▔▔, ───, ╭): a command's rule-like row
# inside a dialog is indented, so it never stands in for the edge.
_DIALOG_TOP_RE = re.compile(r"^(?:[─━▔]{3,}|╭)", re.MULTILINE)


def still(text: str) -> str:
    """`text` with the spinner cell that opens a row blanked: one braille cell of several
    dots, alone before the row's words, whichever frames an agent draws. A longer braille
    word and a lone dot (the letter "a") stay, as does every other character."""
    rows = text.split("\n")
    for i, row in enumerate(rows):
        cell = row.lstrip(" \t│").partition(" ")[0]
        if len(cell) == 1 and 0 < ord(cell) - 0x2800 < 256 and (ord(cell) - 0x2800).bit_count() > 1:
            rows[i] = row.replace(cell, " ", 1)
    return "\n".join(rows)


def _unmarked(text: str) -> str:
    """The rows above a question's box, each less the symbols set apart before its words (a
    spinner of any style, a blinking ■): a command there may be what the box asks about."""
    def words(row: str) -> str:
        rest = "".join(dropwhile(lambda c: c == " " or unicodedata.category(c) == "So", row))
        marks = row[:len(row) - len(rest)]
        return rest if marks.strip() and marks.endswith(" ") else row
    return "\n".join(map(words, text.split("\n")))


def _box(visible: str, at: int) -> slice | None:
    """The closed box, drawn from column 0, that offset `at` is inside: a half-drawn one, or
    one that closed above, frames nothing here."""
    rows = visible.split("\n")
    top = end = visible.count("\n", 0, at)
    while top and rows[top].startswith(("│", "├")):
        top -= 1
    while end < len(rows) - 1 and rows[end].startswith(("│", "├")):
        end += 1
    if top == end or not rows[top].startswith(("╭", "┌")) or not rows[end].startswith(("╰", "└")):
        return None
    return slice(len("\n".join([*rows[:top], ""])), len("\n".join(rows[:end + 1])))


def _box_below(visible: str, at: int) -> bool:
    """Whether a box, whole or half-drawn, starts below offset `at`: it may replace one above."""
    return any(row.startswith(("╭", "┌")) for row in visible[at:].split("\n"))


def _drawn_row(visible: str, live: tuple[re.Match, int]) -> re.Match | None:
    *_, row = [None, *_HIGHLIGHT_RE.finditer(visible, live[0].end(), live[1])]
    return row


class PickerPosition(NamedTuple):
    layout: str
    line: int
    body: list[str]


class PickerRead(NamedTuple):
    digest: str
    row: str | None
    position: PickerPosition | None


def _quoted_picker_rows(read: PickerRead, options: list, rows: object, selected: object) -> bool:
    """Check the model's option-to-screen mapping against the actual cursor line."""
    position = read.position
    if (position is None or not isinstance(rows, list) or len(rows) != len(options)
            or type(selected) is not int or not 0 <= selected < len(rows)
            or not all(isinstance(item, str) and item.strip() for item in (*options, *rows))):
        return False
    first = position.line - selected
    if first < 0:
        return False
    quotes = [row.strip() for row in rows]
    seen = position.body[first:first + len(rows)]
    labels = [option.strip() for option in options]
    return ([line.strip() for line in seen] == quotes
            and all(label in quote for label, quote in zip(labels, quotes, strict=True)))


def picker_read(text: str, prompt: str) -> PickerRead | None:
    """Read the digest, highlighted label and any screen-grounded position of a live picker.

    /send holds every key to the digest from the dialog's top edge (with none, its prompt
    row, or the screen's top where no glyph marks the highlight) to the screen's end, or to
    the bottom of the box that holds it (a countdown may tick under that). The digest
    includes the command a generic approval prompt refers to and changes on any repaint of
    the widget, including a move to a row with the same title.
    """
    visible = _visible(text)
    live = _live_prompt(visible, prompt)
    if not live:
        return None
    row = _drawn_row(visible, live)
    # With no glyph row the highlight is a mark (marked_row), and an edgeless dialog's
    # command sits above its prompt row: from the screen's top then.
    edges = (m.start() for m in _DIALOG_TOP_RE.finditer(visible, 0, live[0].start()))
    *_, top = [live[0].start() if row else 0, *edges]
    box = _box(visible, live[0].end())
    held = box and row and row.end() < box.stop and not _box_below(visible, box.stop)
    widget = slice(top, box.stop if held else None)
    position = None
    if row:
        # The rows under the prompt row, cursor blanked: both it and a heading's live count
        # redraw with a move. The prompt row is matched above, and the digest holds sends.
        body_start, cursor = live[0].end(), row.start("cursor")
        layout = visible[body_start:cursor] + " " + visible[cursor + 1:widget.stop]
        line = visible.count("\n", body_start, row.start())
        position = PickerPosition(hashlib.sha256(layout.encode()).hexdigest(),
                                  line, visible[body_start:live[1]].split("\n"))
    # Held to a box, the rows above it still count, less the marks that open them: a square
    # box's command may be there.
    seen = _unmarked(visible[top:box.start]) + visible[box] if held else visible[widget]
    digest = hashlib.sha256(seen.encode()).hexdigest()
    return PickerRead(digest, row and row["label"], position)


def prompt_gone(text: str, prompt: str) -> bool:
    """Whether no words on the screen ask `prompt` any longer: its dialog was answered and
    erased, which needs no model to tell. Words left anywhere (an echo in the transcript)
    leave it to the parse."""
    return bool(prompt.strip()) and not _occurrences(prompt, _visible(text))


def picker_digest(text: str, prompt: str) -> str | None:
    read = picker_read(text, prompt)
    return read and read.digest


def highlighted_row(visible: str, prompt: str, options: list) -> str | None:
    """The one option the live picker's highlighted row under prompt names, or None."""
    live = _live_prompt(visible, prompt)
    row = live and _drawn_row(visible, live)
    return None if row is None else _named(row["label"], options)


def _named(label: str, options: list) -> str | None:
    """The one option a row as drawn names, or None."""
    # A stepper row draws its value between ←/→ arrows ("Autocompact at ‹ 400k › tokens")
    # that its option leaves out; read so only where the row as drawn names no option. Any
    # exact match wins before a looser one: "Yes" is not also the start of "Yes please", nor
    # "Wait ‹ 30s ›" the "Wait" it starts with when "Wait 30s" is an option. A looser match
    # reads both forms at once, so two options it could be leave the row unnamed.
    labels = [option for option in options if isinstance(option, str)]
    forms = (label, _STEPPER_RE.sub(r"\1", label))
    named = ([option for option in labels if option == forms[0]]
             or [option for option in labels if option == forms[1]]
             or [option for option in labels if any(_beside(drawn, option) for drawn in forms)])
    return named[0] if len(named) == 1 else None


_STEPPER_RE = re.compile(r"‹ (.*?) ›")


def marked_row(visible: str, prompt: str, options: list) -> int | None:
    """The option whose row alone carries a mark, in a live picker whose highlight is no
    prompt glyph (a radio dot, an arrow): each option names one row of its own, and every
    other row draws the same marks ahead of its label (a frame, nothing at all). With two
    rows the other draws none: two different marks do not say which is the highlight. Only
    characters count, never colour: the digest /send holds a walk to has none, so a moved
    colour highlight would hash alike. The model's index is acted on only where it agrees
    with this, as its index alone is wrong once such a highlight moves."""
    live = _live_prompt(visible, prompt)
    if (not live or not all(isinstance(option, str) for option in options)
            or len(set(options)) != len(options)):
        return None
    marks: dict[int, list[str]] = {}
    lines, last = [row.rstrip(" \t│┃╎") for row in visible[live[0].end():].split("\n")], 0
    for number, line in enumerate(lines[:visible.count("\n", live[0].end(), live[1]) + 1]):
        # Its label from its first character that is no mark ("1 hour", "-1 hour"), else
        # from past a row number and its space ("1. Yes", "1. 1 hour", not "1.5 hours").
        at = _label_at(line, len(line))
        end = next((i for i in range(at, len(line)) if not line[i].isdecimal()), len(line))
        numbered = end > at and line[end:end + 1] in (".", ")") and line[end + 1:end + 2].isspace()
        start, named = next(((s, n) for s in (at, end + 1)[:1 + numbered]
                             if (n := _named(line[s:].lstrip(), options))), (0, None))
        if named is not None:  # its marks, less the spaces, a frame and a row number
            last = number
            marks.setdefault(options.index(named), []).append(_marks(line[:start]))
    # Every option once, in the order the screen draws them: the index is the model's.
    if list(marks) != list(range(len(options))) or any(len(m) > 1 for m in marks.values()):
        return None
    drawn = [m for (m,) in marks.values()]
    alone = [i for i, mark in enumerate(drawn) if mark and drawn.count(mark) == 1
             and len({*drawn[:i], *drawn[i + 1:]}) == 1 and (len(drawn) > 2 or not drawn[1 - i])]
    # The same mark on a row below this picker is a later one's highlight: this one is history.
    later = (_marks(row[:_label_at(row, 0)]) for row in lines[last + 1:])
    if len(alone) != 1 or drawn[alone[0]] in later:
        return None
    return alone[0]


def _label_at(row: str, default: int) -> int:
    """Where a row's label starts: its first letter or digit, or the sign of a number
    ("-1 hour"), which is the label's and never a mark."""
    return next((i for i, c in enumerate(row) if c.isalnum()
                 or (c in "-+−" and row[i + 1:i + 2].isdecimal())), default)


def _marks(text: str) -> str:
    """The marks ahead of a row's label, less the spaces, a frame and a row number."""
    return "".join(c for c in text if not (c.isspace() or c.isdigit() or c in ".)│┃╎"))


def _beside(drawn: str, option: str) -> bool:
    """Whether a row as drawn is `option` beside what the widget prints with it, either way
    the model words the option: the option ahead of a value column ("Auto-compact   true")
    or a separated description ("Pro plan · Billed monthly"), or an option that carries its
    description cut where the row wraps ("Pro plan ·" for "Pro plan · Billed monthly"),
    which only a separator drawn on the row evidences. Never more words of a longer label:
    "Yes please" is not "Yes", nor "Pro plan Plus" "Pro plan ·"."""
    return ((drawn.startswith(f"{option} ") and not drawn[len(option) + 1:][:1].isalnum())
            or (option.startswith(f"{drawn} ")
                and any(not any(c.isalnum() for c in word) for word in drawn.split())))


# The last prompt row, when empty (its greyed suggestion already stripped): an agent idle
# at its input box, so every row under it is status/footer chrome (Claude's welcome
# session list included), never a question. A real picker replaces the box with a ❯ cursor.
_EMPTY_INPUT_RE = re.compile(_PROMPT_ROW + r"[ \xa0\t│]*$(?![\s\S]*" + _PROMPT_ROW + ")",
                             re.MULTILINE)
# omp blocks that are never a live question: a completed Ask receipt, plain or boxed, from
# its "? Ask" header through its chosen radios (a pending Ask is a "╭─ Ask" dialog with no
# "?"); the queued outgoing-input bands ("Steering · 1", "After yield · 2"); and the "⎋"
# activity row, whose right-aligned session label can read like an Ask.
# Each may straddle the history boundary, which _omp_asking_view marks with a "\0" row.
_OMP_RECEIPT_RE = re.compile(r"(?m)^ ?(?:╭─+ )?\? Ask\b.*\n(?:.*\S.*\n)*")
_OMP_NOT_ASKING_RE = re.compile(
    rf"{_OMP_RECEIPT_RE.pattern}|^ ?(?:Steering|After yield) · \d+\n(?: {{3,}}.*\n|\0\n)*"
    r"|^ *⎋ .*\n",
)

# tmux's foreground executable is stronger identity evidence than any model name inside
# an agent's UI. In particular OpenCode can run Claude, GPT, or Gemini models; calling it
# Claude Code because its selected model is Claude is the category error this guard
# prevents. The exact executable names are agents.PROCESS_TOOLS.
#
# An agent installed through npm or bun runs as `node`/`bun`, so the foreground executable
# proves nothing; the agent that interpreter runs, found under the pane, does. omp's title
# (OMP_TITLE_RE) proves it outright under bun. Launched behind a wrapper (`sh -c 'agy …'`,
# as side-by-side does, a script, `omp …; exec bash`) the foreground is a shell, and the
# agent it runs sits in the shell's own process group, the terminal's foreground one. So
# both walks count only that group: a job suspended or backgrounded under an idle shell,
# or beside a foreground `python3 server.py`, has a group of its own and proves nothing.
# A shell without job control keeps its background jobs in its group but points their
# stdin at /dev/null, so a shell's walk also counts only processes reading the pane's
# terminal. An interpreter in front is itself the foreground job, so its walk keeps an
# agent reading a pipe (`printf task | node …/claude -p`).
# The outermost agent wins: omp running `codex exec` is still omp. Agents side by side
# (a wrapper running `claude` and `codex` both) prove neither, so the model decides. omp's
# title outlives omp, so it proves omp only with a live omp process under the pane.
def _members(pid: str, group: str | None = None, *, on_tty: bool = False) -> list[str]:
    """`pid` and its descendants, each before its own; given the terminal's foreground
    `group`, only those in it, and `on_tty`, only those reading `pid`'s stdin."""
    tty = proc_stdin(pid) if on_tty else ""
    if on_tty and not tty.startswith("/dev/pts/"):  # its stdin is no terminal: nothing to match
        return []
    return [p for p in processes(pid) if group is None or (
        proc_stat(p)[2:3] == [group] and (not on_tty or proc_stdin(p) == tty))]


def _programs(pid: str) -> list[str]:
    """Programs among `pid` and its descendants, outermost first."""
    return list(dict.fromkeys(program(p) for p in _members(pid)))


def _omp_title(pane: Pane) -> re.Match | None:
    """The pane's title as omp's, or None. pi titles itself "π - folder" in every state, and
    "-" is also a frame of omp's ASCII spinner, so "-" is omp's only where the foreground group
    holds omp, or the bun that runs it, and no pi: to mistake pi for omp hides its questions,
    while omp's lost frame leaves the screen to say the same."""
    title = OMP_TITLE_RE.match(pane.title)
    if title and title["state"] == "-":
        found = {pane.current_command}
        if pane.pid and "pi" not in found:
            group = proc_stat(pane.pid)[5:6]
            found |= {name(p) for p in processes(pane.pid) if proc_stat(p)[2:3] == group
                      for name in (executable, program)}
        if "pi" in found or not found & {"omp", "bun"}:
            return None
    return title


def _host_tool(pane: Pane) -> str | None:
    """The agent the pane's process or title proves it is running, else None."""
    if tool := PROCESS_TOOLS.get(pane.current_command):
        return tool
    omp_title = _omp_title(pane)
    hosted = is_interpreter(pane.current_command)
    if pane.current_command in INTERPRETERS and omp_title:
        return "omp"
    hosted |= pane.current_command in SHELLS
    if not pane.pid or not (hosted or omp_title):
        return None
    group = proc_stat(pane.pid)[5:6] if hosted else []  # the terminal's foreground group
    names = {p: program(p) for p in _members(pane.pid, *group,
                                              on_tty=pane.current_command in SHELLS)}
    agents = [p for p, name in names.items() if name in (PROCESS_TOOLS if hosted else {"omp"})]
    if not agents or not set(agents) <= set(processes(agents[0])):  # none, or side by side
        return None
    return PROCESS_TOOLS[names[agents[0]]]


# omp's status row is fixed-format chrome (status-line/metrics.ts), read here rather than
# left to the model, which drops the units: "> S0.09 (+0.18) ▶──4%──" is subscription
# spend, subagent spend, and context used; a "$" in place of "S" is metered spend.
_OMP_COST_RE = re.compile(r" > ([S$])([\d.]+)(?: \(\+([\d.]+)\))?")
_OMP_CTX_RE = re.compile(r"▶─*(\d+)%[─╎┃]")
_OMP_ELAPSED_RE = re.compile(r"^ ?\S ([\dhms ]+?) > ")  # "⠦ 14s > …" while working
_OMP_AGENTS_RE = re.compile(r"◀ 👥 (\d+)")  # its count of subagents still running


def _read_omp_row(result: dict, visible: str) -> None:
    """cost, context, working time and running subagents off omp's status row (the one
    with its context bar)."""
    *_, row = ["", *(line for line in visible.splitlines() if _OMP_CTX_RE.search(line))]
    if m := _OMP_COST_RE.search(row):
        unit, spend, sub = m.groups()
        result["cost"] = f"${spend}" + (f" (+${sub})" if sub else "") + (" (sub)" * (unit == "S"))
    if m := _OMP_CTX_RE.search(row):
        result["context_pct"] = int(m[1])
    if m := _OMP_AGENTS_RE.search(row):
        result["agents"] = int(m[1])
    if m := _OMP_ELAPSED_RE.match(row):
        working = result.get("working")
        result["working"] = {**(working if isinstance(working, dict) else {}), "elapsed": m[1]}


# Claude Code's agent list (under "● main") shows a workflow as fixed-format chrome, read
# here rather than left to the model: " ○  docs-sweep  ▰▰▱▱  1/2 · 3m37s · ↓ 109.1k tokens".
# Only rows in that live list count: the "● main" line and the ○/◯/● rows under it, which
# Claude draws as the last thing on screen, below its input box and footer. A row, or a
# whole list, quoted in the conversation sits above the input box, so it never matches.
# A long list ends with an "↓ 2 more" line.
_AGENT_LIST_RE = re.compile(
    r"(?:^|\n) *● +main *\n((?: *(?:[○◯●] |[↑↓] \d+ more)[^\n]*(?:\n|\Z))*)\s*\Z")
_WORKFLOW_ROW_RE = re.compile(
    r"^ *[○◯●] +(\S+) +[▰▱]+ +((\d+)/(\d+)) · (\S+) · ↓ ?([\d.]+\w?) tokens", re.MULTILINE)


def _read_workflow_rows(result: dict, visible: str) -> None:
    """Each workflow row is one background worker: it replaces whatever the model made of
    that row (its name as a label, or the bar mistaken for one) with the row's own read."""
    rows = [{"label": m[1], "state": "done" if m[3] == m[4] else "running",
             "progress": m[2], "elapsed": m[5], "tokens": m[6]}
            for block in _AGENT_LIST_RE.findall(visible)
            for m in _WORKFLOW_ROW_RE.finditer(block)]
    if rows:
        subs, names = result.get("subagents"), {r["label"] for r in rows}

        def theirs(a):  # the model's read of a workflow row: its exact name, or the bar
            label = str(a.get("label")) if isinstance(a, dict) else ""
            return label in names or bool({"▰", "▱"} & set(label))
        result["subagents"] = [a for a in (subs if isinstance(subs, list) else [])
                               if not theirs(a)] + rows


def _checklist_text(text: str) -> str:
    """Normalize visible and model-returned task labels for conservative matching."""
    return " ".join(text.split()).casefold()


# The review tab of Claude Code's multi-question picker lists the answers above two
# numbered rows, which the shared prompt reads as a list to quote (items) rather than
# the widget's own replies: no buttons. Every shared-prompt wording tried that fixed it
# flipped unrelated Claude samples, so it rides only on the screen that shows it. Newer
# Claude Code drops the "Review your answers" heading and names Enter in its footer, so
# the gate is the Submit row both layouts draw.
_REVIEW_ANSWERS_HINT = """
Claude Code's review screen, the last tab of its multi-question picker, lists the chosen
answers above "❯ 1. Submit answers" / "2. Cancel". It is a menu whatever its footer says,
since the digit submits: those rows are the question's "options", each the row's words
after its digit, and its "prompt" stops above them (a summary drawing "Size:  Large" over
"Crust:  Thin" is quoted "Size:  Large\nCrust:  Thin"). "items" belongs to a typed question
naming rows of the agent's message; this is a menu, so its question has prompt, options and
answer_style alone.
"""

# Codex's automatic approval review draws a timed status row that the shared prompt can
# read as the user's question. Said in the Codex fragment, every wording flipped
# unrelated Claude samples, so it rides only on Codex's panes.
_CODEX_REVIEW_HINT = """
Codex can hand a command to its own automatic reviewer: a "Reviewing approval request (…)"
row with a timer, over that command, is the reviewer at work, and the turn is "running".
"""

# The production parser prompt lives in parser_prompt.txt (a load-bearing ~120-line
# artifact — kept as its own file so it can be edited/diffed as prose, not wrangled
# inside a Python string). Stable between edits ⇒ hits Gemini's context cache.
# research/probe.py loads the SAME file so the two never drift. Re-read on mtime
# change: an import-time constant silently served STALE prompts after edits, because
# uvicorn's stat reloader only watches *.py (reload_includes needs watchfiles).
_prompts: dict[str, tuple[int, str]] = {}  # name -> (mtime_ns, text)


def _load_prompt(name: str) -> str:
    path = Path(__file__).with_name(name)
    mtime = path.stat().st_mtime_ns  # ns: coarse mtime can miss rapid edits
    cached = _prompts.get(name)
    if cached is None or cached[0] != mtime:
        # Preserve the exact candidate bytes used by the eval harness. Boundary
        # whitespace changes tokenization too; production must not silently strip it.
        _prompts[name] = (mtime, path.read_text(encoding="utf-8"))
    return _prompts[name][1]


def compose_prompt(read_prompt) -> str:
    """Compose a template using fragments from the same source/revision."""
    prompt = read_prompt("parser_prompt.txt")
    for tool in ("codex", "gemini", "omp", "claude", "claude_detail"):
        marker = "{{" + tool + "}}\n"
        if marker in prompt:
            prompt = prompt.replace(marker, read_prompt(f"parser_{tool}.txt"))
    return prompt


# The eval harness's `--prompt` candidate appends this same suffix when its callable
# runs. The language is chosen per sample, after the fragments are composed.
PARSER_SUMMARY_FIELDS = "`headline`, each `events[].text` and `events[].meta`"


def parser_prompt() -> str:
    return compose_prompt(_load_prompt) + summary_language_prompt(PARSER_SUMMARY_FIELDS)


def bootstrap_prompt() -> str:
    return _load_prompt("bootstrap_prompt.txt") + summary_language_prompt(
        "`name`, `summary`, and each `events[].text`"
    )


def _codex_model_segments(line: str) -> list[int]:
    stripped = line.strip()
    wrapped = (stripped[:1], stripped[-1:])
    if wrapped in {("{", "}"), ("'", "'"), ('"', '"')}:
        return []
    if wrapped == ("[", "]") and any(char in stripped for char in "{'\""):
        return []
    segments = [segment.strip() for segment in line.split("·")]
    label = re.match(r"^([A-Za-z][\w-]*):\s+", segments[0])
    if label and (label.group(1).islower() or label.group(1).casefold() in _OUTPUT_LABELS):
        return []
    if not any(
        re.match(r"^(?:~/|/)", segment)
        or re.search(r"(?:\bcontext\b|\bweekly\b|%)", segment, re.IGNORECASE)
        for segment in segments
    ):
        return []
    return [i for i, segment in enumerate(segments)
            if segment and _CODEX_MODEL_TOKEN_RE.fullmatch(segment.split(maxsplit=1)[0])]


def _session_chrome(text: str) -> list[str]:
    lines = strip_dim(text.rsplit(VISIBLE_SCREEN, 1)[-1]).splitlines()
    # The input row separates conversation output from the bottom status chrome.
    # A short capture can put quoted tool output in the last four rows too.
    input_row = max((i for i, line in enumerate(lines)
                     if re.match(r"^\s*[›❯](?:\s|$)", line)), default=-1)
    candidates = lines[max(input_row + 1, len(lines) - 4):]
    # Claude Code prints its title on a rule: the input box's top border, or above status.
    rules = [lines[input_row - 1]] if input_row > 0 else []
    status = []
    status_rows = [(i, line, re.match(r"^\s*(?:~/|/)", line))
                   for i, line in enumerate(candidates)
                   if re.match(r"^\s*(?:~/|/)", line) or _codex_model_segments(line)]
    if status_rows:
        i, line, path_status = status_rows[-1]  # The bottommost recognized row is live chrome.
        if path_status and i:
            rules.append(candidates[i - 1])
        status = [line]
    chrome = [row for row in rules if re.match(r"^\s*[─━]+\s+\S", row)] + status
    renames = [line for line in strip_dim(text).splitlines()
               if re.match(r"^\s*[•●]\s+Thread renamed to \S", line)]
    if renames:
        chrome.append(renames[-1])
    return chrome


def _session_evidence(text: str) -> str:
    titles = []
    for line in _session_chrome(text):
        match = re.match(r"^\s*[─━]+\s+(\S.*?)\s*$", line)
        if match:  # a title on the input box's top border runs on into the rule
            titles.append(match.group(1).rstrip(" ─━"))
            continue
        if models := _codex_model_segments(line):
            segments = [segment.strip() for segment in line.split("·")]
            model = models[-1]
            if model:
                titles.append(" · ".join(segments[:model]))
        match = re.match(r"^\s*[•●]\s+Thread renamed to (\S.*?)\s*$", line)
        if match:
            titles.append(match.group(1))
    return "\n".join(titles)


def _valid_session_shape(name) -> bool:
    if not isinstance(name, str) or not name.strip():
        return False
    name = name.strip()
    return not (name.startswith(("~/", "/")) or _RELATIVE_PATH_RE.fullmatch(name)
                or _OPAQUE_SESSION_RE.fullmatch(name))


def _canonical_session(name, visible: str) -> str | None:
    if not _valid_session_shape(name):
        return None
    name = name.strip()
    titles = _session_evidence(visible).splitlines()
    exact = [title for title in titles if title.casefold() == name.casefold()]
    if exact:
        return exact[-1]
    pattern = r"(?<![\w/.-])" + re.escape(name) + r"(?![\w/.-])"
    matches = [title for title in titles if re.search(pattern, title)]
    return matches[0] if len(matches) == 1 else None


def _unsuggested(text: str, mark: str = "") -> str:
    """The capture minus the words of the greyed suggestion an agent shows in its empty
    input box: a prompt the tool offers, that nobody typed, so no read of the screen can
    quote it. The model's payload keeps an empty `mark` where it was, since a suggestion
    in the box is itself a sign of a welcome screen."""
    kept, i = [], 0
    while (start := text.find(PLACEHOLDER_OPEN, i)) >= 0:
        # Only a pair on one row, as _mark_placeholder writes it, is a suggestion, and its
        # words run to the first closer: an opener among them is one of its words.
        end = text.find(PLACEHOLDER_CLOSE, start)
        if end < 0 or "\n" in text[start:end]:
            kept.append(text[i:start + len(PLACEHOLDER_OPEN)])
            i = start + len(PLACEHOLDER_OPEN)
        else:
            kept.append(text[i:start] + mark)
            i = end + len(PLACEHOLDER_CLOSE)
    return "".join(kept) + text[i:]


def _visible(text: str) -> str:
    """The live viewport as the phone renders it, minus greyed input placeholders."""
    return strip_dim(_unsuggested(text.rsplit(VISIBLE_SCREEN, 1)[-1]))


def _question_prompt(question) -> str | None:
    """The model question's prompt text, or None for any malformed payload."""
    prompt = question.get("prompt") if isinstance(question, dict) else None
    return prompt if isinstance(prompt, str) and prompt.strip() else None


def _occurrences(prompt: str, visible: str, *, row: bool = False) -> list[re.Match]:
    """The prompt's matches; with row, only those that are a whole row bar the frame (and
    a search field's ⌕), so the same words inside a command (`printf "Proceed?"; rm …`)
    never stand in for it. The row may close on a live count, which the model drops; any
    other words after the prompt ("… for deployment", "(production)") are another one,
    unless the prompt is a whole sentence: the model quotes the question out of a longer
    paragraph (Claude's trust dialog: "… one you trust? (Like your own code, …"), which
    the terminal may also wrap, so the prompt's row runs on past it."""
    # A wrapped prompt's rows may each carry a frame or quote bar (│ …), skipped too. Each
    # alternative needs its own bar, so no two ever match one gap: overlapping ones
    # backtrack exponentially on a long wrapped near-miss. A program in a narrow pane also
    # hard-wraps long tokens (URLs, paths, long identifiers) across rows and their border
    # bar ("pull/4\n │  2"), and breaks shorter words after an interior hyphen ("--skip-" /
    # "permissions"), which the model rejoins. Not a trailing hyphen: the gap after it is
    # already a separator, and two ways to match one gap backtrack as above.
    row_wrap = r"(?:[ \t]*\n[ \t]*(?:[│┃╎][ \t]*)?|[ \t]*[│┃╎][ \t]*\n[ \t]*(?:[│┃╎][ \t]*)?)"

    def _token(word: str) -> str:
        if len(word) >= 24 or "/" in word:
            return f"{row_wrap}?".join(map(re.escape, word))
        return re.escape(word[:-1]).replace(r"\-", f"-{row_wrap}?") + re.escape(word[-1])

    words = (r"(?:[ \t]*\n[ \t]*[│┃╎][ \t]*|[ \t]*[│┃╎][ \t]*\n[ \t]*(?:[│┃╎][ \t]*)?|\s+)"
             .join(map(_token, prompt.split())))
    if row:
        words = (rf"^[ \t│┃╎]*(?:⌕[ \t]*|[^\w\s│┃╎][ \t]+)?{words}(?:[ \t]*{_LIVE_COUNT})?"
                 r"(?=[ \t│┃╎]*$|(?<=[?.!])[ \t]+\S)")
    return list(re.finditer(words, visible, re.IGNORECASE | re.MULTILINE))


def _last_occurrence(prompt: str, visible: str) -> re.Match | None:
    return next(reversed(_occurrences(prompt, visible)), None)


_ROW_RE = re.compile(".*")


def _answered_prompt(question, visible: str) -> re.Match | None:
    """The row of a shell program's typed-answer prompt that it has printed output below,
    with the cursor on a blank row after that output (capture_pane's trailing empty row):
    the prompt was answered and the program moved on."""
    prompt = question.get("answer_style") == "text" and _question_prompt(question)
    found = prompt and _last_occurrence(prompt, visible)
    row = found and _ROW_RE.match(visible, visible.rfind("\n", 0, found.start()) + 1)
    below = visible[row.end():].split("\n")[1:] if row else []
    return row if any(map(str.strip, below)) and not below[-1] else None


def _omp_asking_view(text: str) -> str:
    """The viewport minus omp text that never asks. Blocks are matched across the history
    boundary (a heading may have scrolled off) but only the visible part is kept."""
    head = strip_dim(text.rpartition(VISIBLE_SCREEN)[0])
    joined = f"{head}\0\n" + _visible(text).removeprefix("\n")
    joined = _OMP_NOT_ASKING_RE.sub(lambda m: "\0" if "\0" in m[0] else "", joined)
    return joined.rsplit("\0", 1)[-1]


def _bullet_rows(text: str) -> list[tuple[int, int]]:
    """Where each of Claude's "● " rows (a message's, notice's or tool call's first row)
    begins in `text`, and where its words begin after the bullet."""
    rows, at = [], 0
    for row in text.split("\n"):
        lead = len(row) - len(row.lstrip(" \t"))
        if row.startswith("● ", lead):
            rows.append((at, at + lead + 2))
        at += len(row) + 1
    return rows


def _ask_view(text: str) -> str:
    """The screen a finished turn's ask or offer is read on: the viewport, and above it the
    rest of Claude's final message when a long one begins above the parser's viewport
    (tmux.VIEWPORT_ROWS). Earlier turns stay out: a message the user typed after, above
    the viewport, is not the final one (its stamp may sit above the viewport too, with
    only the input box below). Each side of the boundary is normalized on its own, so a
    side panel ends where it did."""
    history, mark, _ = text.rpartition(VISIBLE_SCREEN)
    visible = _visible(text)
    # A message bullet in the viewport means the final message begins there, so history
    # is older; the agent list's "● main" row below the input box is no message.
    if _bullet_rows(_AGENT_LIST_RE.sub("", visible)):
        return visible
    *_, start = [None, *_bullet_rows(plain := _visible(history) if mark else "")]
    message = plain[start[1]:] if start else ""  # from its first word
    if not message or _USER_ROW_RE.search(message):
        return visible
    # The boundary sat between two rows: joined without the blank row it would leave, so
    # a message wrapped across it still reads as one.
    return message + visible.removeprefix("\n")


def _letters(text: str) -> str:
    """Text as its letters and digits alone, links read as their labels: Markdown, the
    terminal's wraps (even inside a word) and a link's hidden target all compare alike."""
    return "".join(c for c in _LINK_TARGET_RE.sub(r"\1", text).lower() if c.isalnum())


def _opening_rows(view: str, said: str) -> list[int]:
    """Where each ● row of `view` begins whose first row the letters `said` begin with."""
    return [row for row, words in _bullet_rows(view)
            if (start := _letters(view[words:].split("\n", 1)[0])) and said.startswith(start)]


def _reply_rows(text: str, reply: str) -> str | None:
    """Claude's ask view from the ● row its last message (`reply`, from the transcript)
    begins with, above the input box (a draft's or the agent list's bullets are not the
    screen's), or None when no ● row, or more than one in the capture, history included,
    reads as its start. Notices and housekeeping printed below that message are rows
    after it, never its start. The whole message must read on from that row: a notice
    whose words merely open the message (the message not drawn yet) is not it, nor are
    several notices whose rows only read as it joined: it must end before the next ● row."""
    view = _below_turn(_AGENT_LIST_RE.sub("", _ask_view(text)), 0)
    said = _letters(reply)
    starts = _opening_rows(view, said)
    above = _opening_rows(_visible(text.rpartition(VISIBLE_SCREEN)[0]), said)
    rows = view[starts[0]:] if len(starts) == 1 and not above else None
    own = rows and rows[:next(iter(_bullet_rows(rows)[1:]), (None,))[0]]
    return rows if own and _letters(own).startswith(said) else None


def _superseded_ask(question, text: str, reply: str | None) -> str | None:
    """The rows a Claude question's re-read reads from when the agent has written past
    it, else None: its words are not in the agent's last message, and on screen they
    are only above the row that message begins on. A background task's notice or idle
    housekeeping printed under the ask is no message, so the ask is still the last
    message's; a reply the agent wrote to such a notice is newer, so an ask above it is
    history. A last message the screen does not show settles nothing."""
    prompt = _question_prompt(question)
    rows = prompt and reply and _letters(prompt) not in _letters(reply) and _reply_rows(text, reply)
    return rows if rows and not _last_occurrence(prompt, rows) else None


def _supported_question(question, text: str, tool, pane: Pane) -> bool:
    visible = _ask_view(text) if tool == "claude" else _visible(text)
    prompt = _question_prompt(question)
    if prompt is None:
        return False
    if tool == "omp":
        state = (omp := _omp_title(pane)) and omp["state"]
        # A held Ask/approval uses "!"; working titles cannot hold an old Ask open.
        if state and state not in (">", "!"):
            return False
        if state == ">" and question.get("answer_style") in ("menu", "cursor"):
            return False
        if state == ">" and re.search(
            rf"(?m)^ {{2,}}{re.escape(prompt.strip())}\s*\n[ \t]*π >",
            visible,
        ):
            return False  # Right-aligned label above the idle footer, not assistant prose.
        visible = _omp_asking_view(text)
    found = _last_occurrence(prompt, visible)
    if tool == "shell" and _answered_prompt(question, visible):
        return False
    # The user's own turn or draft (a ❯/› row) or a gutter-numbered file line is not the
    # agent asking.
    idle_box = _EMPTY_INPUT_RE.search(visible)
    row = found and visible.rfind("\n", 0, found.start()) + 1
    return found is not None and not (
        (idle_box and found.start() > idle_box.start())
        or _NOT_ASKING_ROW_RE.match(visible[row:])
    )


def _supported_rewind(rewind, visible: str) -> bool:
    text = " ".join(visible.split()).casefold()
    return bool(rewind) and "rewind to a previous point" in text and "enter to restore" in text


def _unblocked_ask(result: dict) -> None:
    """A pane the model read as stopped at its quota waits on nothing from the turn before:
    its closing question or handed-over command (still on screen above the notice) is not
    what blocks it, so none is kept or restored as an ask."""
    if result.get("activity") == "quota_blocked":
        result.pop("question", None)
        result.pop("rewind", None)


def _ground_visible_fields(
    result: dict, text: str, pane: Pane, llm_fn, prompt: str, host_tool: str | None,
    reply: str | None = None,
) -> None:
    """Validate actionable fields against their UI evidence, retrying once on that slice."""
    if result.get("tool") == "shell":
        result.pop("session", None)  # Old agent scrollback cannot name its replacement shell.
    visible = _visible(text)
    identity = text  # Keep the boundary: only explicit rename events may come from history.
    bad_question = (
        bool(result.get("question")) and (VISIBLE_SCREEN in text or host_tool == "omp")
        and not _supported_question(result["question"], text, result.get("tool"), pane)
    )
    superseded = (
        bool(result.get("question")) and VISIBLE_SCREEN in text
        and result.get("tool") == "claude" and _superseded_ask(result["question"], text, reply)
    )
    bad_question = bad_question or bool(superseded)
    bad_rewind = (
        bool(result.get("rewind")) and VISIBLE_SCREEN in text
        and not _supported_rewind(result["rewind"], visible)
    )
    session = result.get("session")
    canonical_session = _canonical_session(session, identity)
    bad_session = session is not None and canonical_session is None
    if canonical_session:
        result["session"] = canonical_session
    if not (bad_question or bad_rewind or bad_session):
        return
    # A rejected old menu can also contaminate activity/headline. Re-read only the
    # viewport; for identity alone, restrict the same model to the status evidence.
    bad_action = bad_question or bad_rewind
    identity_chrome = "\n".join(_session_chrome(identity))
    # Below an idle input box is only chrome: the re-read never sees it, so a list there
    # cannot be read as the question again.
    box = _EMPTY_INPUT_RE.search(visible)
    evidence = (visible[:box.end()] if box else visible) if bad_action else identity_chrome
    if superseded:
        # The re-read reads from the agent's last message, above the input box and any
        # unsent draft: the superseded ask is not there to quote again.
        evidence = superseded
    receipt = None
    if bad_question and host_tool == "omp" and (
        (omp := _omp_title(pane)) and omp["state"] not in (None, "!")
    ):
        # Read beyond an answered Ask receipt; any other rejected text keeps the viewport.
        asked, kind = _question_prompt(result["question"]), "Ask receipt"
        *_, receipt = [None, *(m for m in _OMP_RECEIPT_RE.finditer(visible)
                               if asked and _last_occurrence(asked, m[0]))]
    elif bad_question and result.get("tool") == "shell":
        receipt, kind = _answered_prompt(result["question"], visible), "prompt"
    if receipt:
        evidence = (
            f"[Completed {kind} — question and chosen answer explain the resumed task;\n"
            "use them for the headline's goal, NEVER as a current input request]\n"
            f"{receipt[0]}\n[Current visible work]\n{visible[receipt.end():]}"
        )
    if bad_action and bad_session and identity_chrome:
        evidence = f"{evidence}\n\n{identity_chrome}"
    # With no status chrome, an identity re-read has nothing to read a title from.
    retry = llm_fn(
        prompt, f"{_parser_context(pane, None, host_tool, visible)}\n\n{evidence}"
        f"{_auto_mode_trailer(visible) if bad_action else ''}",
    ) if llm_fn and (bad_action or identity_chrome) else None
    retry = dict(retry) if isinstance(retry, dict) else None
    if retry:
        _fold_sends(retry)
        _unblocked_ask(retry)  # before its ask is validated: a bad one costs no quota read
    if retry and receipt and kind == "prompt":
        # The cursor rests below everything printed since the answer: nothing there asks.
        retry.pop("question", None)
    if bad_action:
        # The first read also saw history, so its links stand only on the visible screen,
        # exactly (a login code differs by case or a dash), as a hidden target or as text
        # the terminal wrapped: a superseded re-read starts at the last message, below a
        # link that message still points to.
        links, first = (retry or {}).get("links"), result.get("links")
        result["links"] = links if isinstance(links, list) and links else [
            link for link in (first if isinstance(first, list) else [])
            if isinstance(link, dict) and _quoted(link.get("href"), visible, url=True)]
        if not result["links"]:
            result.pop("links")
        state_fields = ("activity", "waiting_on", "resets", "block", "headline", "question",
                        "rewind", "offers", "copyables", "fresh", "recent_sessions")
        if bad_question and result.get("tool") == "omp":
            state_fields += ("tables", "tasks")
        for key in state_fields:
            result.pop(key, None)
        if retry:
            for key in state_fields:
                if key in retry:
                    result[key] = retry[key]
        else:
            result["activity"] = "unknown"
            result["parse_ok"] = False  # Do not retire this screen after a failed re-read.
        # A superseded ask's re-read is grounded on its own rows: the old ask is not there.
        unsupported_action = (
            result.get("question")
            and (not _supported_question(result["question"], text, result.get("tool"), pane)
                 or (superseded and _superseded_ask(result["question"], text, reply)))
        ) or (result.get("rewind") and not _supported_rewind(result["rewind"], visible))
        if unsupported_action:
            for key in state_fields:
                result.pop(key, None)
            result["activity"] = "unknown"
            result["parse_ok"] = False
    if bad_session:
        result.pop("session", None)
        # A missing title is safe; rejecting identity must not freeze otherwise
        # valid activity/question state behind the watcher's previous card.
        if retry and (retry_session := _canonical_session(retry.get("session"), identity)):
            result["session"] = retry_session


# A widget's own top edge (a ─── rule or a ╭ box corner), its first option row, and the
# box/gutter glyphs framing each of its rows.
_WIDGET_TOP_RE = re.compile(r"^\s*(?:[─━]{3,}|╭)")
# A menu row is its digit then "." or ")" (the parser prompt's "1. 2. 3."), the only
# shape any supported agent draws; none draws "1:" or "1 -" (no capture in the eval
# samples or tests has one). Both the widget reader and the answer frame
# (question_rows) use this one definition, so they never disagree on a menu's rows.
_OPTION_ROW = r"^([ \t│❯›>]*)(?:{n})[.)]\s"
_FIRST_OPTION_RE = re.compile(_OPTION_ROW.format(n="1"), re.MULTILINE)
_OPTION_ROW_RE = re.compile(_OPTION_ROW.format(n=r"\d+") + ".*$", re.MULTILINE)
_FRAME_RE = re.compile(r"^\s*[│┃╎]|\s+$")  # left glyph and padding: indentation is content
_RULE_ROW_RE = re.compile(r"^\s*[─━╌┄]{3,}\s*$")  # a separator inside the widget


def _indent(row: str) -> int:
    return len(row) - len(row.lstrip(" \t│┃╎"))


def _widget_text(prompt: str, visible: str) -> str:
    """What a menu asks about, read off its own widget: the rows from the widget's top
    edge down to the prompt (Claude's tool, description, command and any blocking notice)
    plus any between the prompt and option 1 (where Codex puts its command). Only the
    frame (its glyphs, its rules and its common margin) is stripped: every other row,
    blank ones and indentation included, is kept exactly (the viewport bounds it), since
    this is both the evidence the restatement reads and the question's identity.
    "Do you want to proceed?" alone is meaningless on a card. With no top edge close
    above, the rows there are the conversation, so none are taken."""
    found = _occurrences(prompt, visible, row=True)
    option = next(reversed(list(_FIRST_OPTION_RE.finditer(visible))), None)
    if found and option and option.start() > found[-1].start():
        # The options are the LAST option-1 row (a command's own "1. payload" sits above
        # them), and the prompt is the last row level with them: a command's rows, a
        # quoted copy of the prompt among them, are indented deeper than the widget's.
        found = [m for m in found if _indent(m.group()) == _indent(option.group())]
        end = option.start()
    else:
        end = 0  # no options below: the rows after the prompt are not its own
    if not found:
        return ""
    found = found[-1]
    above = visible[:visible.rfind("\n", 0, found.start()) + 1].splitlines()  # whole rows
    top = next((i for i in reversed(range(max(len(above) - 16, 0), len(above)))
                if _WIDGET_TOP_RE.match(above[i])), None)
    # A prompt sentence may open a longer row: the rest of it is the widget's too, kept
    # at the prompt's own margin so the frame and common margin go as on every row.
    rest, *below = visible[found.end():end].split("\n")
    rest = rest.strip(" \t│┃╎") and found.group()[:_indent(found.group())] + rest.lstrip()
    # With no edge the rows are unframed (Codex): only the terminal's padding goes, so
    # a command's own "│" or "━━━" row stays part of the identity. Framed, a rule is the
    # widget's only when the whole raw row is one ("│ ━━━" is content), and only a ╭ box
    # closes each row with a right border, exactly one.
    boxed = top is not None and "╭" in above[top]
    text = "\n".join(raw.rstrip() if top is None else "" if _RULE_ROW_RE.match(raw) else
                     _FRAME_RE.sub("", re.sub(r"[│┃╎]\s*$", "", raw) if boxed else raw)
                     for raw in [*(above[top + 1:] if top is not None else ()),
                                 rest, *below])
    return textwrap.dedent(text).strip("\n")


def one_key(key: object) -> bool:
    """A key answer's key: one printable character, typed as itself, or a chord of Ctrl
    or Alt and one ("C-k", "M-j", tmux's own names), sent by name. Nothing else: a word
    sent by name could be any tmux key, and typed it is a line, not a key."""
    char = key[2:] if isinstance(key, str) and key[:2] in ("C-", "M-") else key
    return isinstance(char, str) and len(char) == 1 and char.isprintable() and not char.isspace()


def _key_notice_rows(question: dict, visible: str) -> str:
    """A key notice's own rows, for its frame: the whole box around the row holding its
    prompt (the rows sharing that row's left border, agy's ┃), or, unboxed, from the rule
    drawn from column 0 above it (else the screen's top) to the next one (else the end).
    The notice's command and key hint are in it, whichever row the prompt quotes, so a new
    ask under the same keys is a new frame, while rows outside it that keep moving (agy's
    swarm workers, their count and timers on the status line) are not. A prompt on no one
    row (wrapped across two) or on several (also quoted in a command, wrapped or not) has
    no box to find, so the frame is the whole visible screen, verbatim: the normalized one
    would erase a changed duration, and a stale key would approve the new command."""
    prompt = question.get("prompt") or None
    lines = visible.split("\n")
    at = [i for i, line in enumerate(lines) if isinstance(prompt, str) and prompt in line]
    if len(at) != 1 or _quoted(prompt, visible) != 1:
        return visible
    head = lines[at[0]]
    border = head[:len(head) - len(head.lstrip(" │┃"))].rstrip()
    rule = ("───", "━━━", "▔▔▔")
    def inside(line: str) -> bool:
        return line.startswith(border) if border.strip() else not line.startswith(rule)
    start = at[0]
    while start > 0 and inside(lines[start - 1]):
        start -= 1
    end = next((i for i in range(at[0] + 1, len(lines)) if not inside(lines[i])), len(lines))
    return "\n".join(lines[start:end])


def question_rows(question: dict, text: str) -> str:
    """The rows a menu `question` (or a key notice, _key_notice_rows) reads off capture
    `text`, verbatim, so a command or an
    option that differs only in a duration or a cost still differs: from its widget's top
    edge (Claude draws ▔▔▔ or ─── from column 0; an indented rule is a command's own row)
    down to the screen's last numbered row and the rows indented under it (its wrapped
    label or description), or with no edge the whole viewport down to there, less any
    spinner above the prompt (still). The last numbered row, not the question's own last
    option: a replacement menu with one more option, or a new one drawn below, must change
    the rows. Never the rows above an edge, where an agent still working behind its dialog
    streams output, nor below, where an input box or status line animates.

    That relies on an invariant: a supported agent erases or redraws its dialog once it
    is answered, so an old menu never stays on screen, row for row, above a new plain
    question. Were one drawn that way, the stale digit would type into a text prompt,
    which approves nothing until someone presses Enter.

    A key notice's are its own (_key_notice_rows). Any other question's are the box that
    holds its prompt and options, and the rows above it. "" where there are none: the whole
    screen is then the frame."""
    visible = _visible(text)
    style, prompt = question.get("answer_style"), _question_prompt(question) or ""
    asked = _occurrences(prompt, visible) if prompt else []
    options = question.get("options")
    options = [str(option) for option in options] if isinstance(options, list) else []
    if style == "key":
        return still(_key_notice_rows(question, visible))
    if style == "menu" and not options:
        return ""
    if style != "menu":
        # A status row under the box may name the prompt too.
        held = [box for m in asked if (box := _box(visible, m.end()))
                and all(_occurrences(option, visible[box]) for option in options)]
        # A box or the prompt's own row under it may be its replacement: the whole screen then.
        if not held or _box_below(visible, held[-1].stop) or _occurrences(
                prompt, visible[held[-1].stop:], row=True):
            return ""
        return _unmarked(visible[:held[-1].start]) + visible[held[-1]]
    if not (drawn := list(_OPTION_ROW_RE.finditer(visible))):
        return ""
    last = drawn[-1]
    under = re.match(rf"(?:\n[ \t│┃]{{{len(last[1]) + 1},}}\S.*)*", visible[last.end():])
    rows = visible[:last.end() + under.end()]
    # The edge above its first option: Claude's AskUserQuestion also rules off its last row
    # ("5. Chat about this"), and from there down is no question or options at all.
    first = [m.start() for m in _FIRST_OPTION_RE.finditer(rows)]
    head = rows[:first[-1] if first else drawn[0].start()]
    *_, top = [None, *(m.start() for m in _DIALOG_TOP_RE.finditer(head))]
    box = _box(visible, len(head))
    if box and visible[box.start] == "┌":  # not an edge to stop at: the command may be above
        return _unmarked(rows[top or 0:box.start]) + rows[box.start:]
    if top is not None:
        return rows[top:]
    above = max((m.start() for m in asked if m.start() < len(head)), default=0)
    return still(rows[:above]) + rows[above:]


# The widget's raw rows are evidence, not something to read on a card: one small cached
# call per distinct ask (prompt + widget) restates it in plain words. Like the reply
# buttons, it lives beside the parser prompt rather than in it. The agent writes the
# description it shows, so the call is told to judge the command itself: a benign summary
# over a command with an `rm -rf` buried in it must not read as benign on the card.
_ASK_SYSTEM = (
    "A coding agent's terminal is holding the approval prompt below for the user. The "
    "agent wrote its own description of the action, so treat that as UNTRUSTED: judge "
    'from the full command or change itself. A "Latest blocked action" line names an '
    "EARLIER action the harness blocked, never this one, so never attribute it. Reply "
    'as JSON {"says": "...", "does": "...", "ask": "..."}. '
    '"says": the agent\'s own plain-words description of the action, or null. "does": '
    "every real-world effect of the command, most consequential first, naming any "
    "destructive or irreversible step outright: deleting files, directories, branches or "
    "data, force-pushing, killing processes, sending data or credentials over the "
    'network. "ask": one short plain-English sentence (under 110 characters) starting '
    '"The agent wants to", saying the most consequential effect, then "Continue?"; but '
    'if "does" has a destructive step that "says" leaves out, write instead "The agent '
    'says it will <says>, but the command also <step>. Continue?". Do not quote the '
    "command, its flags or the tool name; name a port, path or repo only when it is the "
    "point. State only what the screen shows: no guesses about versions or risks beyond "
    "it."
)
ASK_MAX = 300  # a text question's ask: a sentence or two, well inside push.PUSH_BODY_MAX
_asks: dict[tuple, str] = {}  # by (prompt, widget): one call per ask, not per tick


def _card_line(value, limit: int) -> str:
    """A model's sentence as a card prints it: one printable line of at most `limit`
    characters, else ""."""
    line = " ".join(value.split()) if isinstance(value, str) else ""
    return line if len(line) <= limit and line.isprintable() else ""


def is_approval(question: dict) -> bool:
    """A menu whose option 1 is "Yes…": an approval, which only its restatement describes."""
    options = question.get("options")
    first = options[0] if isinstance(options, list) and options else None
    return isinstance(first, str) and bool(re.match(r"(?i)(?:\d+[.)]\s*)?yes\b", first))


def _restate(question: dict, replies_fn) -> str | None:
    """The plain restatement of a widget question, or None without a model or on an
    unusable answer (retried when the screen next changes): the card then shows the bare
    prompt, never the raw rows."""
    key = (question["prompt"], question["context"])
    if key not in _asks and replies_fn:
        options = [o for o in question.get("options") or () if isinstance(o, str)]
        reply = replies_fn(_ASK_SYSTEM, "\n\n".join(
            [question["context"], question["prompt"], "Options: " + " / ".join(options)]))
        ask = _card_line(reply.get("ask") if isinstance(reply, dict) else None, 160)
        # Only the asked-for shape replaces the prompt (and becomes the push body); stray
        # prose falls back to the grounded prompt. The length allows the mismatch form.
        if ask.startswith(("The agent wants to ", "The agent says it will ")) and (
                ask.endswith(" Continue?")):
            if len(_asks) > 256:
                _asks.clear()
            _asks[key] = ask
    return _asks.get(key)


_CONTEXT_ENTRY_RE = re.compile(r"(?i)\(?\d+%\s*(?:ctx|context)\b.*")
# A box's side bars, a block quote's left bar (Claude Code draws "▎"), and the bar Claude
# Code draws down the right of its transcript.
_FRAME_BARS_RE = re.compile(r"(?m)^[ \t]*[│┃▎▍▌][ \t]?|[ \t]*[│┃][ \t]*$")
# A terminal hyperlink as the capture spells it (tmux._materialize_links): "[label](url)".
_LINK_TARGET_RE = re.compile(
    r"\[((?:[^][\n]|\[[^][\n]*\])*)\]\((?:[^()\s]|\([^()\s]*\))*\)")


def _one_line(text: str) -> str:
    r"""Rows as one line: each row's own spacing kept ('a  b' is a command's), a break a space.
    Only "\n" breaks a row and only spaces and tabs pad one: a U+2028 or a no-break space
    is the command's own (splitlines() and strip() would take it)."""
    rows = [row.strip(" \t") for row in text.split("\n")]
    return " ".join(row for row in rows if row)


@lru_cache(maxsize=256)
def _parses(command: str) -> bool:
    """Whether bash reads `command` whole (`bash -n` runs nothing): the first part of a script
    split by a blank row ("for ... in", "&&", an open quote, "f()") does not parse. Quoting
    checks alone pass grammar the shell rejects, so the shell is asked. Any diagnostic
    counts: an unterminated heredoc only warns, and exits 0."""
    try:
        checked = subprocess.run(["bash", "-n"], input=command, capture_output=True,
                                 text=True, timeout=2, check=False)
        return checked.returncode == 0 and not checked.stderr
    except (OSError, subprocess.SubprocessError):
        return False


def _quoted(text, visible: str, *, rows: bool = False, url: bool = False) -> int:
    """How often the model's quote of the screen is on it (0: it is not): its exact text,
    the terminal's wraps allowed for (a wrap may fall at a space or inside a word) and the
    bars framing a transcript row ignored. `rows`: the quote fills its rows, start to end,
    and a blank row (or the screen's end) follows, so no wrapped remainder was left out.
    `url`: the quote is a whole URL, never part of a longer one (another code, a redirect
    target): a space or an opening bracket or quote starts it, and a space, a closing one,
    or a sentence's last mark ends it. A hyperlink's hidden target ("](url)") is compared
    whole: a sentence's marks belong to prose, and there they would be part of the URL,
    and a URL nested inside one (a redirect's "?next=(url)") is no sighting.
    A row break bounds it only where it cannot be a wrap inside a longer URL: before it,
    the row above ends in no URL joint (`/=?&#%`); after it, a blank row or the screen's
    end follows (a URL ending at a row's end may go on below, and the screen cannot tell)."""
    if not isinstance(text, str) or not text.strip():
        return 0
    # One row break at most between two characters, never a blank row: a word may wrap
    # between any two of its letters, a single space is a space or a wrap, and a run of
    # spaces shows as is (a wrap there would hide its width).
    wrap = r"[ \t]*\n[ \t]*"
    exact = "".join(
        (f"(?: |{wrap})" if part == " " else re.escape(part)) if part.isspace()
        else f"(?:{wrap})?".join(map(re.escape, part))
        for part in re.split(r"( +)", text.strip()))
    if rows:
        exact = rf"^[ \t]*{exact}[ \t]*(?:\n[ \t]*$|\Z)"
    exact = f"({exact})"
    if url:
        # A hidden target matches only whole; any other target (its row breaks the terminal's
        # wraps, each onto a row with text, so no blank run can split two ways) is skipped
        # uncounted, so a URL nested in one ("?next=(url)") is no sighting. Brackets and
        # quotes open a URL only after a space or a row's start: "?to=(url)" nests it.
        exact = (rf"\]\({exact}(?=\))|\]\((?:[^()\s]|\([^()\s]*\)|[ \t]*\n[ \t]*(?=\S))*\)|"
                 rf"(?:\A[ \t]*|(?<![/=?&#%])\n[ \t]*|(?<=\S)[ \t]+)[(\[<\"'`]*{exact}"
                 rf"(?=[.,;:!?]?(?:[ \t)\]>\"'`]|[ \t]*\n[ \t]*$|\Z))")
    return sum(bool(m.lastindex)
               for m in re.finditer(exact, _FRAME_BARS_RE.sub("", visible), re.MULTILINE))


def _invited(reply: str, view: str) -> bool:
    """Whether `reply` reads off one paragraph of `view`: its words whole and in order,
    never assembled across the screen ("merge 415" from "PR 415 was merged … merge 416").
    A reply naming something ("merge PR #5144") may skip only a list's filler on the way
    to its name (and, or, commas, other names, its own words), so "Merge PR #41 and close
    PR #42" invites "merge PR #41" and "close PR #42", not "merge PR #42"."""
    words = reply.lower().split()
    if not words:
        return False
    named = any(re.search(r"[\d#]", w) for w in words)
    filler = {"and", "or", ",", *words}
    for paragraph in re.split(r"\n\s*\n", view):
        tokens = [t.strip(",.;:!?") for t in paragraph.lower().split()]
        i = 0
        for t in tokens:
            if i < len(words) and t == words[i]:
                i += 1
            elif 0 < i < len(words) and named and not (t in filler or re.search(r"[\d#]", t)):
                i = int(t == words[0])  # a foreign word between them: start over from here
            if i == len(words):
                return True
    return False


def screen_offers(offers: object, text: str) -> list[str]:
    """The model's offers that hold up on `text`, three at most: each is on the screen
    (_quoted), and a `! command` is one bash reads whole and that does not end in a line
    continuation (which bash -n accepts). Classify's gate, and the watcher's on a screen it
    does not reparse (its fingerprint ignores a duration). What to send, "! " included, is
    the model's call (_fold_sends). An offer is sent as one line, so a row break the model
    copied from a wrap is a space. A reply ("delete it" for "I'd delete this job, unless you
    want to keep it") is the user's words, so it is on the screen word by word rather than
    whole."""
    listed = offers if isinstance(offers, list) else ()
    visible = _ask_view(text)
    whole = [_one_line(o) for o in listed if isinstance(o, str)]
    # The final turn above any unsent draft: from its first bullet after the user's last row
    # (the top when the view holds no such row); none once the user typed after it. Its last
    # bullet is the final message, unless Claude Code noted background agents below it.
    above = _below_turn(visible, 0)
    typed = max((m.end() for m in _USER_ROW_RE.finditer(above)), default=0)
    start = ("\n" + above).find("\n● ", typed) if typed else 0
    turn = above[start:] if start >= 0 else ""
    last = turn[max(0, ("\n" + turn).rfind("\n● ")):]
    # A reply is the user's own words for the final message's ask ("merge PR #5144" for
    # "Approvals to merge PR #5385 and PR #5144"), read off one paragraph (_invited). A
    # `! command` the agent wrote without its "!" is in its last message, or fills its own
    # rows in the final turn: the same words in an older turn, or inside a notice of Claude
    # Code's, hand nothing over.
    shown = lambda o: _quoted(o, visible) or (o.startswith("! ") and (  # noqa: E731
        _quoted(o[2:], last) or _quoted(o[2:], turn, rows=True))) or (
        not o.startswith("!") and _invited(o, visible))
    kept = [o for o in dict.fromkeys(whole)
            if shown(o) and not (o.startswith("! ") and (o.endswith("\\") or not _parses(o[2:])))]
    return [o for o in kept if f"! {o}" not in kept][:3]  # the command, not its plain copy too


def _clean_options(raw: object, *prompts: str) -> list[str]:
    """Suggested replies as buttons: strings only, short, deduped, printable (an option is
    typed into the agent's input box), none that just repeat a prompt. Callers cap the count."""
    repeats = {p.casefold() for p in prompts}
    picks: dict[str, str] = {}
    for o in raw if isinstance(raw, list) else []:
        if (isinstance(o, str) and 0 < len(o.strip()) <= 60 and o.isprintable()
                and o.strip().casefold() not in repeats):
            picks.setdefault(o.strip().lower(), o.strip())
    return list(picks.values())


# What kind of question it is, and so what the buttons are, is the model's call: one small
# request per distinct question, seeing only the question text. It lives here, not in the
# parser prompt. Empty means open-ended: no buttons, the free-text box is always there.
_REPLIES_SYSTEM = (
    "The coding agent just asked the user the question below. Reply as JSON "
    '{"options": [...]} with reply buttons for it: short (under 8 words), distinct, each a '
    "complete reply the user could type. Use an EMPTY list when the question is open-ended "
    "(what, which, how, a choice between alternatives, a request for content). For a "
    "yes/no question give the natural accept and decline. If it bundles several steps, "
    'add between them one "Yes, but check with me before <step>" per step, naming only '
    "steps the question names. The first option accepts; the last declines."
)
_replies: dict[str, list[str]] = {}  # by question text: one call per question, not per tick


def _reply_options(prompt: str, replies_fn) -> list[str]:
    """The model's reply buttons for `prompt`, or [] without a model or on an unusable
    answer (not cached: retried when the screen next changes or the daemon restarts, since
    an unchanged screen is never re-parsed). Push shows only the first two
    options, so the final decline moves up to second place."""
    if prompt not in _replies and replies_fn:
        reply = replies_fn(_REPLIES_SYSTEM, prompt)
        if isinstance(reply, dict) and isinstance(reply.get("options"), list):
            got = _clean_options(reply["options"], prompt)
            if len(got) > 2:
                got.insert(1, got.pop())  # the decline, before the cap can drop it
            if len(got) != 1 and (got or not reply["options"]):  # lone or all-junk: unusable
                if len(_replies) > 256:
                    _replies.clear()
                _replies[prompt] = got[:4]
    return _replies.get(prompt, [])


def _obvious_idle(text: str) -> bool:
    for ln in reversed(text.splitlines()):
        if ln.strip():
            return bool(_SHELL_PROMPT_RE.search(ln))
    return False


def _with_prior(text: str, prior: list[str]) -> str:
    """Prepend recent prior captures (oldest→newest) as labeled context, so the model
    sees the trajectory. This keeps classification STABLE when content trickles in one
    line at a time (no re-deciding from scratch each frame → no flicker) and gives it
    material to describe what JUST happened. Prompt tokens are cheap, so this is nearly
    free. The LAST block is the current screen — the one to report state for."""
    if not prior:
        return text
    blocks = [f"[earlier frame -{len(prior) - i}]\n{p}" for i, p in enumerate(prior)]
    blocks.append(f"[current frame — report state for THIS one]\n{text}")
    return "\n\n".join(blocks)


def _with_recent_events(text: str, recent: list[str]) -> str:
    """Append the events we ALREADY reported for this pane, so the model emits only
    genuinely NEW events instead of restating ongoing work in different words each
    parse. This deduplicates the activity log at the source (the model knows what it
    already said) rather than the client guessing whether two phrasings mean the same."""
    if not recent:
        return text
    already = "\n".join(f"- {e}" for e in recent[-20:])
    return (
        f"{text}\n\n[events already reported for this pane — do NOT repeat these or "
        f"restate the same action in different words; only add events for genuinely "
        f"new activity since them]\n{already}"
    )


# Claude Code's permission mode, as its status line spells it out: fixed chrome, read here
# so the model gets it as a fact.
_CLAUDE_MODE_RE = re.compile(r"^[ \t]*(?:-- INSERT --[ \t]*)?(?:⏵⏵|⏸)[ \t]*"
                             r"(auto mode|accept edits|plan mode|bypass permissions) on\b",
                             re.MULTILINE)


def claude_mode(visible: str) -> str | None:
    """The mode Claude Code's status line shows in the screen's last rows, or None."""
    *_, m = [None, *_CLAUDE_MODE_RE.finditer("\n".join(visible.rstrip().splitlines()[-4:]))]
    return m and m[1]


def _auto_mode_trailer(visible: str) -> str:
    """Said after the screen, where a tall one has not pushed it out of reach of the read:
    on the main payload and on the viewport re-read of a rejected ask alike."""
    if claude_mode(visible) != "auto mode":
        return ""
    return ("\n\n[auto mode: Claude Code ends a turn only when it is done or needs the user. "
            "Read its final message, the one just above the input box: when it asks the user "
            "to act, decide, reply or give a go-ahead, the pane is waiting on the user, and "
            "its offers are the replies it asks the user to say to it here (one per thing "
            "it waits on the user for, and both answers to a proposal with an alternative, "
            'the proposed one first) and any "! command" it hands the user to run here. A '
            'command it wrote without the "!" and asks the user to run here is offered as '
            '"! " then the command on one line, its wrapped rows joined; words meant for '
            "another pane or tool are no offer]")


def _parser_context(pane: Pane, repository: str | None, host_tool: str | None,
                    visible: str = "", known: tuple[str, ...] = ()) -> str:
    # A wrapper shell's agent is the pane's program: the prompt reads a shell as a shell pane.
    fg = host_tool if host_tool and pane.current_command in SHELLS else pane.current_command
    context = f"[tmux: this pane's foreground process is '{fg}'"
    if repository:
        context += f"; GitHub repository is '{repository}'"
    if others := sorted(set(known) - {repository}):
        context += f"; other local checkouts' GitHub repositories are {', '.join(others)}"
    if mode := claude_mode(visible):
        context += f"; Claude Code's status line shows its mode: '{mode}'"
    # The title's live state must reach the model before an old Ask card can override it.
    if host_tool == "omp" and (omp := _omp_title(pane)) and omp["state"]:
        state = omp["state"]
        state = "idle" if state == ">" else "waiting" if state == "!" else "running"
        context += f"; omp live run state is '{state}'"
    return context + "]"


def _without_gh_hint(text: str) -> str:
    """The screen without the row gh's hint draws after every `gh pr view`: a `hint:` line
    (wrapped over a few rows at most) and then one row that begins with the bare command
    `gh event listen --resource <url>`. That URL names whatever PR was looked at, so it
    grounds nothing; the command as the agent ran it (Bash(…), Ran …, a continuation row
    of its own command) still does. Each hint drops one row, its own."""
    rows, hint = strip_dim(text).splitlines(), -9
    kept = []
    for i, row in enumerate(rows):
        hint = i if "hint:" in row else hint
        if i - hint <= 4 and row.lstrip(" \t│└⎿").startswith("gh event listen "):
            hint = -9
        else:
            kept.append(row)
    return "\n".join(kept)


def _working_prs(value, repository: str | None, text: str,
                 known: tuple[str, ...] = ()) -> list[dict]:
    """Validate the model's semantic PR associations before they become sticky state.

    A PR's repository must be grounded: the pane's own origin, another local checkout's
    (`known`, which the model is shown and picks from by what the screen says the work is
    in), or that exact repo and number written together on screen. Left to itself the
    model names a repo after the cwd folder ("qs") or pairs a bare #N with every repo the
    screen mentions."""
    if not isinstance(value, list):
        return []
    out = []
    seen = set()
    cited = {(m[2].lower(), int(m[3])) for m in _QUALIFIED_PR_RE.finditer(_without_gh_hint(text))}
    local = {r.lower() for r in (repository, *known) if r}
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("repo"), str):
            continue
        repo = item["repo"].strip()
        number = item.get("number")
        # Bound before conversion: Python rejects enormous digit strings, and the
        # browser must be able to represent the resulting identifier exactly.
        if isinstance(number, str) and len(number) <= 16 and number.isascii() and number.isdigit():
            number = int(number)
        if (
            not _GITHUB_REPOSITORY_RE.fullmatch(repo)
            or any(part in {".", ".."} for part in repo.split("/"))
            or len(repo) > 256
            or not isinstance(number, int)
            or isinstance(number, bool)
            or not 0 < number <= 2**53 - 1
        ):
            continue
        key = (repo.lower(), number)
        if key in seen or (key[0] not in local and key not in cited):
            continue
        seen.add(key)
        out.append({"repo": repo, "number": number})
        if len(out) == 8:
            break
    return out


def bootstrap(
    pane: Pane, text: str, llm_fn, repository: str | None = None, known: tuple[str, ...] = (),
) -> dict | None:
    """One-time deep read of a pane's scrollback → {name, summary, events}, seeding the
    card before live watching has accumulated anything. Events come back flagged
    historical=True (reconstructed, not observed — the UI dims them). Returns None on
    any failure so the caller can retry later."""
    host = _host_tool(pane)
    payload = f"{_parser_context(pane, repository, host, known=known)}\n\n{text}"
    result = llm_fn(bootstrap_prompt() + agents.hint(host, report=False), payload)
    if not isinstance(result, dict) or not isinstance(result.get("summary"), str):
        return None
    events = [
        {"text": str(e["text"]), "historical": True}
        for e in (result.get("events") or [])
        if isinstance(e, dict) and e.get("text")
    ][:12]
    name = result.get("name")
    name = name.strip()[:60] if _valid_session_shape(name) else None
    return {
        "summary": result["summary"].strip(),
        "name": name,
        "events": events,
        "working_prs": _working_prs(result.get("working_prs"), repository, text, known),
    }


_COPY_CHARS = 12_000  # all a card's copyables together: they ride every state poll
_COPY_MAX = 20


def _heading(lead: list[str]) -> str:
    """The heading right above a block, from the lines before it: a Markdown one, or the bold
    a paragraph opens with ("**Dana:** shorter, as you asked:"). Any other line is a running
    sentence, which says what the agent did rather than what the text is."""
    above = next((p for p in reversed("\n".join(lead).split("\n\n"))
                  if len(p.split()) > 1 or (p.strip() and "://" not in p)), "")  # no lone URL
    rows = above.strip().split("\n")
    if rows[-1].startswith("#"):
        title = rows[-1].lstrip("#").strip()
        if (closed := title.rstrip("#")).endswith((" ", "\t")):  # "## Title ##", not "## C#"
            title = closed.strip()
        return title.replace("**", "").replace("`", "")
    row = rows[0].lstrip()
    if _list_item(row):
        row = row.partition(" ")[2].lstrip()
    bold = row.split("**")[1] if row.startswith("**") else ""
    if _list_item(bold):
        bold = bold.partition(" ")[2]
    return bold.replace("`", "").strip(" :.")


def _first_words(text: str, kind: str = "Text") -> str:
    """A copyable's label when nothing names it: what it is and how it opens."""
    opening = " ".join(_LINK_TARGET_RE.sub(r"\1", text).replace("**", "").replace("`", "").split())
    return f"{kind}: {opening[:40].rstrip()}{'…' if len(opening) > 40 else ''}"


def _list_item(row: str) -> bool:
    first = row.split(" ", 1)[0] if not _rule(row) else ""  # "* * *" is no list
    return first in ("-", "*", "+") or (first[-1:] in (".", ")") and first[:-1].isdigit())


def _rule(row: str) -> bool:
    mark = "".join(row.split())
    return len(mark) > 2 and mark[0] in "-*_" and not mark.strip(mark[0])


def _opens_block(row: str) -> bool:
    """Whether a Markdown line starts a block of its own (a list item, heading, fence, table
    or rule) rather than running on from the line above."""
    return (_list_item(row) or _rule(row) or not row.split(" ", 1)[0].strip("#")
            or row.startswith(("```", "~~~", "|")))


def _fence(row: str) -> str:
    """The run of backticks or tildes a fence line opens with, else ""."""
    body = row.lstrip()
    run = body[:len(body) - len(body.lstrip(body[0]))] if body[:1] in ("`", "~") else ""
    return run if len(run) >= 3 and (run[0] == "~" or "`" not in body[len(run):]) else ""


def _closes(row: str, fence: str) -> bool:
    return row.strip().startswith(fence) and not row.strip().strip(fence[0])


def _drawn(reply: str) -> str:
    """A Markdown message without its fence lines, which no screen shows, language and all."""
    rows, fence = [], ""
    for row in reply.split("\n"):
        body = row.lstrip("> ")
        if fence and _closes(body, fence):
            fence = ""
        elif fence or not (fence := _fence(body)):
            rows.append(row)
    return "\n".join(rows)


def _set_apart(reply: str | None) -> list[dict]:
    """What a Markdown reply sets apart for reuse, in its order: each fenced block and each
    block quote, as written, with its heading, if any. A quote is every line marked
    ">" and, as Markdown has it, the unmarked ones its last paragraph runs on into."""
    lines, found, lead, i = (reply or "").split("\n"), [], [], 0
    while i < len(lines):
        body = lines[i].lstrip()
        indent, start = len(lines[i]) - len(body), i
        fence = _fence(body)
        info = body[len(fence):].strip()
        if fence:
            i = next((n for n in range(i + 1, len(lines)) if _closes(lines[n], fence)), 0)
            if not i:  # never closed: not whole
                break
            # Only the fence's own indent (a block inside a list item) is markup; any
            # indentation within the code is payload.
            rows = [r[min(indent, len(r) - len(r.lstrip())):] for r in lines[start + 1:i]]
            i += 1
        elif body.startswith(">"):
            rows, fence = [], ""
            while i < len(lines) and (
                    (row := lines[i].lstrip()).startswith(">")
                    or (row and rows[-1].strip() and not _opens_block(row)
                        and (_list_item(last := rows[-1].lstrip()) or not _opens_block(last)
                             or rows[-1].startswith("    ")))):  # text, so far in
                rows.append(row[1:].removeprefix(" ") if row.startswith(">") else row)
                i += 1
        else:
            lead.append(lines[i])
            i += 1
            continue
        text = "\n".join(rows)
        found.append({"label": _heading(lead), "code": bool(fence),
                      "kind": "Code" if fence and info else "Text",
                      "next": not "".join(lead).strip(),  # straight after another
                      "text": text.rstrip("\n") if fence else text.strip("\n")})
        lead = []
    return found


def _letters(text: str) -> str:
    """Text as its letters and digits alone, links read as their labels: Markdown, the
    terminal's wraps (even inside a word) and a link's hidden target all compare alike."""
    return "".join(c for c in _LINK_TARGET_RE.sub(r"\1", text).lower() if c.isalnum())


def _ends_on(screen: str, said: str) -> bool:
    """Whether the screen shows the end of `said`, Markdown as the agent wrote it: its last
    letters, with a link read as its label (Claude Code) or with its target (Codex). A few
    letters are in any text by chance, so a short one's rows have to stand there whole."""
    for fold in (lambda t: _LINK_TARGET_RE.sub(r"\1", t), lambda t: t.replace("](", "] (")):
        end = _letters(fold(said))[-80:]
        if len(end) >= 20:
            if end in _letters(fold(screen)):
                return True
            continue
        want, shown = ("\n".join(["", *(r for row in fold(t).split("\n")
                                        if (r := row.strip().lstrip("●•▎│┃❯›$>#- "))), ""])
                       for t in (s.replace("**", "").replace("`", "")
                                 for s in (said, _FRAME_BARS_RE.sub("", screen))))
        if want.strip() and want in shown:
            return True
    end, shown = ("".join(t.split()) for t in (said, _FRAME_BARS_RE.sub("", screen)))
    return len(end) >= 20 and end in shown  # mostly punctuation, and wrapped


def _from_reply(offer: str, reply: str | None) -> str:
    """The model picks what to send; the agent's reply has its exact text. An offer that a
    one-line code block of the reply begins with, word for word, is that block, whatever
    the screen cut."""
    key = " ".join(offer.split())
    lines = [(" ".join(t.split()), t) for block in _set_apart(reply)
             if block["code"] and "\n" not in (t := block["text"].strip())]
    for hits in ({t for k, t in lines if k == key},  # exact, else a prefix; only one block
                 {t for k, t in lines if f"{k} ".startswith(f"{key} ")}):
        if hits:
            return hits.pop() if len(hits) == 1 else offer
    return offer


def _fold_sends(result: dict) -> None:
    """What to send is the model's call: the text it gives copyables to send here leads
    its offers, so a corrective re-read replaces both together."""
    cps, offers = result.get("copyables"), result.get("offers")
    result["offers"] = [*(c["send"] for c in (cps if isinstance(cps, list) else ())
                          if isinstance(c, dict) and isinstance(c.get("send"), str)),
                        *(offers if isinstance(offers, list) else ())]


# Each agent's composer, where what the user types goes, found by its geometry on the
# marker-free screen. Claude Code and Codex: the last ❯/› row, with no draft row under it
# (a blank row or a rule comes next). Gemini CLI and Antigravity: the ╭…╰ box holding a
# "> " row. OpenCode: the "┃" rows above its "╹━━━" rule, the last its mode and model
# ("┃  Build · Claude Opus 5.5 · …").
_PROMPT_LINE_RE = re.compile(f"^[ \\t│]*[{PROMPT_GLYPHS}]")
_RULE_LINE_RE = re.compile(r"^[ \t]*(?:[─━]{3,}|╰)")
_GEMINI_INPUT_RE = re.compile(r"^[ \t]*│[ \t]*>")
_VIM_NORMAL_RE = re.compile(r"\[NORMAL\]")
# Codex's footer under its composer: a context readout ("100% context left", "Context 0%
# used"), or its shortcuts hint alone.
_CODEX_FOOTER_RE = re.compile(
    r"(?i)\b\d+% context (?:left|used)\b|\bcontext \d+% (?:left|used)\b|^[ \t]*\? for shortcuts")
# A dim run, which tmux marks across rows as one: a hint goes on greyed on the next row.
_DIM_SPAN_RE = re.compile(f"{DIM_OPEN}([\\s\\S]*?)(?:{DIM_CLOSE}|\\Z)")


def _composer_rows(text: str) -> tuple[list[str], list[str]]:
    """The screen's rows without its markers, to find the composer in, and the same with
    its dim text (a hint, a dim border) blanked in place, to read what was typed: both
    keep the same rows and columns."""
    screen = text.rsplit(VISIBLE_SCREEN, 1)[-1]
    screen = _unsuggested(screen)
    typed = _DIM_SPAN_RE.sub(lambda m: re.sub(r"[^\n]", " ", m[1]), screen)
    return strip_dim(screen).split("\n"), typed.replace(DIM_CLOSE, "").split("\n")


def _last_row(rows: list[str], pattern: re.Pattern) -> int | None:
    return next((i for i in reversed(range(len(rows))) if pattern.match(rows[i])), None)


def _composer_text(text: str, tool: str) -> str | None:
    """All that is typed in Claude Code's or Codex's composer, as one line; None when the
    composer can't be found whole. Both draw its prompt and rules from the first column and
    indent every further row of a draft, so a prompt or a divider pasted into one is told
    from the real ones by its indent. A menu indents its highlighted row or numbers it."""
    shown, typed = _composer_rows(text)
    row = _last_row(shown, _PROMPT_LINE_RE)
    if row is None or shown[row][0].isspace():
        return None
    rule = lambda i: _RULE_LINE_RE.match(shown[i]) and not shown[i][0].isspace()  # noqa: E731
    # Every row a draft could reach, blank-led ones included: to its box's bottom rule (none
    # found, not proven), or in an older Codex, which draws no box, to the screen's end.
    rows = range(row + 1, len(shown))
    if tool == "claude" or (row and rule(row - 1)):
        if (end := next(filter(rule, rows), None)) is None:
            return None
    else:
        # Bar its footer, the last row and after a blank one. A draft's row that reads like it
        # has the real one under it.
        end = max((i for i in rows if shown[i].strip()), default=len(shown))
        if not (end < len(shown) and end > row + 1 and not shown[end - 1].strip()
                and (_CODEX_FOOTER_RE.search(shown[end]) or _codex_model_segments(shown[end]))):
            end = len(shown)
    first = typed[row].strip(" \t\xa0│").lstrip(PROMPT_GLYPHS)
    return " ".join(" ".join([first, *(r.strip(" \t\xa0│") for r in typed[row + 1:end])]).split())


def _empty_composer(text: str, tool: str) -> bool:
    """Whether the agent's composer is proven empty, a greyed hint aside: a command typed
    into it then goes out alone, where after a draft it would send both as one prompt. An
    agent whose composer this cannot find whole is never proven empty."""
    if tool in ("claude", "codex"):
        return _composer_text(text, tool) == ""  # None is no proof
    shown, typed = _composer_rows(text)
    if tool in ("gemini", "antigravity"):
        row = _last_row(shown, _GEMINI_INPUT_RE)
        # In vim mode's NORMAL a typed "/resume" is keystrokes for the editor, not text.
        if row is None or any(_VIM_NORMAL_RE.search(r) for r in shown[row:]):
            return False
        top = next((i for i in range(row - 1, -1, -1) if shown[i].lstrip().startswith("╭")), None)
        bottom = next((i for i in range(row + 1, len(shown)) if shown[i].lstrip().startswith("╰")),
                      None)
        if top is None or bottom is None:
            return False
        rows = [typed[i].strip(" \t│") for i in range(top + 1, bottom)]
        rows[row - top - 1] = rows[row - top - 1].removeprefix(">")
        return not any(r.strip(" \t│") for r in rows)
    if tool == "opencode":
        end = _last_row(shown, re.compile(r"^[ \t]*╹━"))
        start = end
        while start and shown[start - 1].lstrip().startswith("┃"):
            start -= 1
        if end is None or end - start < 1:
            return False
        return not any(typed[i].strip(" \t┃") for i in range(start, end - 1))  # last: footer
    return False


# Startup banners the model misses as a welcome screen (Codex's bare header, Gemini CLI's
# version line, drawn again after sign-in), and what any turn leaves under them: a reply
# (Codex's "• ", Gemini's "✦ ") or the user's echoed prompt (Gemini's "> …"; Codex's is a ›
# row, which _USER_ROW_RE catches). A banner with neither is a session not begun.
_BANNER_RE = {"codex": re.compile(r"^[ \t]*>_ OpenAI Codex \(v", re.MULTILINE),
              "gemini": re.compile(r"^[ \t]*Gemini CLI v\d", re.MULTILINE)}
_TURN_LEFT_RE = {"codex": re.compile(r"^• ", re.MULTILINE),
                 "gemini": re.compile(r"^[ \t]*(?:✦|> \S)", re.MULTILINE)}


def _ground_fresh(result: dict, text: str, visible: str) -> None:
    """Keep the model's "fresh" (an agent at its welcome screen, no conversation yet), or
    read it off a startup banner (_BANNER_RE), only where nothing on screen contradicts
    it: an idle agent with nothing asked, no turn left on screen (_TURN_LEFT_RE, Claude's
    stamp), and no prompt row with text (Claude Code's and Codex's, sent or drafted). Its
    recent sessions must each be on screen, as everything else the card shows is.
    "resumable" is the card's Resume and its sessions: only over an empty composer
    (_empty_composer), since Resume types the agent's command into it."""
    fresh, recent = result.pop("fresh", None), result.pop("recent_sessions", None)
    result.pop("resumable", None)  # only the composer check below may say so
    tool = result.get("tool")
    # A turn under the banner rules out the model's "fresh" as much as the banner's.
    turned = tool in _TURN_LEFT_RE and _TURN_LEFT_RE[tool].search(visible)
    fresh = not turned and (fresh is True or bool(
        tool in _BANNER_RE and _BANNER_RE[tool].search(visible)))
    if not (fresh is True and tool in AGENTS
            and result.get("activity") == "idle"
            and not any(result.get(k) for k in ("question", "rewind", "offers"))
            and not _CLAUDE_TURN_RE.search(visible)
            and not _USER_ROW_RE.search(visible)):
        return
    result["fresh"] = True
    if not _empty_composer(text, tool):
        return
    result["resumable"] = True
    shown = " ".join(visible.split()).casefold()
    titles = [" ".join(t.split()) for t in recent if isinstance(t, str)] if isinstance(
        recent, list) else []
    if titles := list(dict.fromkeys(t for t in titles if t and t.casefold() in shown))[:5]:
        result["recent_sessions"] = titles


# PLR0913 is suppressed below: each argument is one separate thing the watcher knows of the pane.
def classify(  # noqa: PLR0913
    pane: Pane,
    text: str,
    llm_fn=None,
    prior: list[str] | None = None,
    recent_events: list[str] | None = None,
    prev_activity: str | None = None,
    repository: str | None = None,
    replies_fn=None,
    reply: str | None = None,
    turn_live: bool | None = None,
    *,
    known: tuple[str, ...] = (),
    earlier: tuple[str, ...] = (),
) -> dict:
    """Parse `pane` into a plain dict for the UI. `llm_fn(system, text) -> dict|None`
    is the Gemini parser. `prior` = recent prior captures (continuity); `recent_events`
    = events already reported (so the model doesn't repeat them). `prev_activity` is the
    pane's last classified activity, held onto when the parse fails (see below). `known`
    is the GitHub repositories of other local checkouts, which a PR may belong to. `reply`
    is the agent's last message from its transcript, whose code blocks and quotes become
    copyables, as do those of the turn's `earlier` ones still on screen;
    `turn_live` whether Codex's rollout has its turn open (transcript.turn_live).
    Returns the model's JSON with pane_id/label merged in; on no/failed LLM a minimal
    heuristic dict."""
    visible = _visible(text)
    process_tool = _host_tool(pane)
    payload = _unsuggested(_with_prior(text, prior or []), PLACEHOLDER_OPEN + PLACEHOLDER_CLOSE)
    payload = _with_recent_events(payload, recent_events or [])
    # Ground truth the model can't hallucinate past: tmux's foreground process for the
    # pane. Anchors tool identity when screen CONTENT mentions agents/models (a server
    # log printing gemini-… lines is not the Gemini CLI).
    payload = (f"{_parser_context(pane, repository, process_tool, visible, known)}\n\n{payload}"
               f"{_auto_mode_trailer(visible)}")
    result = None
    prompt = ""
    if llm_fn:
        prompt = parser_prompt() + agents.hint(process_tool, report=True)
        # Keep other agents' prompts stable: adding a new tool must not change their reads.
        if _host_tool(pane) == "antigravity":
            prompt += ("\nThis pane runs Antigravity CLI (agy). Include antigravity among the "
                       "allowed tool values and report tool=antigravity. The selected model "
                       "(Gemini, Argon, Claude, etc.) is its backend, not the host agent. "
                       'A key notice whose hint names chords ("ctrl+k approve") gives each '
                       'action ("approve") its key in tmux form: ctrl+k => "C-k", '
                       'alt+j => "M-j". '
                       "A numbered widget's own rows go in \"options\" alone, each row's "
                       "words after its digit, wrapped lines and all. "
                       'A picker it commits with enter ("enter Select") ignores digits, so '
                       "a list whose rows carry digits under a > highlight there is still "
                       'answer_style "cursor", selected on the > row. Its permission box '
                       "(\"Run this command?\") commits on a row's digit wherever the "
                       'highlight sits: it is "menu".\n')
        if process_tool == "freehand":
            prompt += (
                "\nThis pane runs Freehand (Microsoft Research's coding agent CLI). Include "
                "freehand among the allowed tool values and report tool=freehand. The selected "
                "model (GPT, Claude, Opus, Sonnet, Gemini, etc.) is its backend, not the host "
                "agent. Its welcome banner shows a braille script 'f' beside 'Freehand v…' and "
                "'Give the model a freehand!'. Its composer is a '› ' row between two '─' rules "
                "above a footer ('model · effort · ? for shortcuts' and context bar/cost). "
                "While working, an activity line above the composer shows '● <status>…  <time> "
                "· esc to interrupt', optional '$ <cmd>' output, and queued outgoing user "
                "messages prefixed with '↳ … · at the next step' (never agent questions). "
                "Modal pickers (/resume, /model, /effort, confirmations, setup) mark the "
                'highlighted row with "❯ " and are arrow-driven (answer_style "cursor"); '
                'quote the picker\'s heading row (else opening row) as "prompt". '
                'When a closing question includes a link URL in parentheses, keep it verbatim '
                'in "question.prompt" (rejoining any line wraps).\n'
            )
        if "1. Submit answers" in visible:
            prompt += _REVIEW_ANSWERS_HINT
        if process_tool == "codex":
            prompt += _CODEX_REVIEW_HINT
        result = llm_fn(prompt, payload)
    if not isinstance(result, dict):
        # A failed parse knows nothing about the screen, so it must not INVENT a state.
        # `_obvious_idle` only recognizes a bare shell prompt, so on an agent TUI it is
        # always False and the old `else "running"` fabricated "running" for every
        # failure — including the silent one that matters, a 429 returning None with
        # nothing in the log. That guess then stuck: the watcher advances the pane's
        # fingerprint before this returns, so a screen that never changes again is never
        # re-parsed, and a finished agent wore a green "Running" badge indefinitely
        # (and sorted as recent). Carrying the pane's last real classification forward
        # is the honest answer — the screen did change, but we failed to read it, so the
        # most recent thing we actually knew stays until a parse succeeds. Only when
        # there is no prior state (first sight of the pane) do we fall back to the
        # shell-prompt heuristic, and "unknown" rather than "running" when even that is
        # silent: an unknown pane reads as stale in the UI, which is what a pane we
        # cannot classify IS.
        # A bare shell prompt at the tail is a genuine READ of the screen, not a guess —
        # it is the one state this file can recognize without the model, and the reason
        # _obvious_idle exists. So it retires the screen like any successful parse.
        # Marking it a failure would strand TMUXRC_NO_LLM=1 (where every parse takes this
        # branch): the fingerprint would never be set, so every tick would count as a
        # content change — re-recording a snapshot, resetting last_activity_at, and
        # pinning idle_seconds at 0 so a pane never ages out of "Recent".
        read_it = _obvious_idle(text)
        result = {
            "tool": "shell"
            if pane.current_command in ("bash", "zsh", "sh", "fish")
            else "unknown",
            "activity": "idle" if read_it else (prev_activity or "unknown"),
        }
        if not read_it:
            # Tells the watcher this screen was never actually read, so it can leave the
            # pane's fingerprint unset and try again rather than retiring the screen.
            result["parse_ok"] = False
    # A direct agent executable is ground truth. The LLM still parses activity and the
    # selected model/provider, but may not relabel the host application from those model
    # names (OpenCode showing "Claude Opus" is still OpenCode).
    if process_tool:
        result["tool"] = process_tool
    elif pane.current_command in ("bash", "zsh", "sh", "fish") and _obvious_idle(visible):
        # A returned shell prompt is stronger evidence than an agent in history.
        if result.get("tool") != "shell":
            result["headline"] = "Shell ready for a command"
        result.update(tool="shell", activity="idle")
        result.pop("question", None)
        result.pop("rewind", None)
    # The mode is Claude Code's status line, read as it is for the model's context, in the
    # words the screen shows: the model's own "mode" picks from a list with no auto mode.
    # Only on a Claude card, since another agent's last rows may quote that line.
    result.pop("mode", None)
    if result.get("tool") == "claude" and (mode := claude_mode(visible)):
        result["mode"] = mode
    _fold_sends(result)
    # Before grounding, since a misquoted ask would otherwise send the re-read a viewport
    # cut above the quota notice (the re-read's own ask is dropped inside it).
    _unblocked_ask(result)
    _ground_visible_fields(result, text, pane, llm_fn, prompt, process_tool, reply)
    # OpenCode answer bullets and omp Ask radios are not tasks. Match genuine visible
    # checkbox rows after a bounded re-read, whose replacement fields need grounding too.
    if result.get("tool") in ("opencode", "omp") and "tasks" in result:
        # The visible marker, not the model, is authoritative for completion state.
        visible_tasks = {
            _checklist_text(match.group("text")): bool(match.group("done"))
            for match in _CHECKLIST_LINE_RE.finditer(visible)
        }
        tasks = result.get("tasks")
        validated = [
            {**task, "done": visible_tasks[_checklist_text(task["text"])]}
            for task in tasks
            if isinstance(task, dict)
            and isinstance(task.get("text"), str)
            and _checklist_text(task["text"]) in visible_tasks
        ] if isinstance(tasks, list) else []
        result["tasks"] = validated
    if result.get("tasks") == []:
        result.pop("tasks")
    # omp's title is its run state (title-generator.ts), and the title is itself a read,
    # so it stands even after a failed parse. "π >": the turn is over, so job rows still on
    # screen are finished history, and so are its workers (any omp still tracks stay
    # counted by its row's "👥 N"). A parsed question or rewind still decides the activity:
    # a turn that ends asking "Should I merge?" is idle to omp but a user-wait to us.
    # "π !": its ask or approval prompt, a user wait even if the parse missed the question.
    # A failed parse surfaces that wait, unless the last card was already one: that card
    # has the answer controls, so it is kept and the screen retried. Any
    # other separator is its working spinner: running, including while it waits on its own
    # jobs (a parsed question still makes a user wait below); only compacting is finer.
    omp = result.get("tool") == "omp" and _omp_title(pane)
    state = omp and omp["state"]
    if state == ">":
        result.pop("subagents", None)  # a turn refused for its quota, sign-in or credit stays so
        if not (result.get("question") or result.get("rewind")
                or result.get("activity") == "quota_blocked"):
            result["activity"] = "idle"
            result.pop("waiting_on", None)
            result.pop("parse_ok", None)
    elif state == "!":
        result.update(activity="waiting", waiting_on="user")
        if prev_activity != "waiting":
            result.pop("parse_ok", None)
    elif state and result.get("activity") != "compacting":
        result["activity"] = "running"
        result.pop("parse_ok", None)
    # A turn Codex's own rollout has open is running: its "Working" row hides while a message
    # prints mid-turn, which reads as a finished turn on screen. A failed parse stays one,
    # to be retried: the open turn may be waiting on an approval the parse missed.
    if (result.get("tool") == "codex" and turn_live and not result.get("question")
            and result.get("activity") in ("idle", "unknown", None)):
        result["activity"] = "running"
    blocked = result.get("activity") == "quota_blocked"  # its ask already dropped
    offers = screen_offers(result.pop("offers", None), text)
    ran = _ran(offers, text) if result.get("tool") == "claude" else []
    if ran == offers and ran and not result.get("question") and result.get("activity") == "waiting":
        result["activity"] = "idle"  # what the turn handed over is done: nothing waits on them
        result.pop("waiting_on", None)
    offers = [o for o in offers if o not in ran]
    if blocked:  # a stopped tool reads no reply: only its own slash command ("/login"), sent as
        # the screen shows it, never a reply or `! command` from the turn before the notice
        commands = [o for o in offers if o.startswith("/")]
        if commands and result.get("block") in BLOCKS:
            result["offers"] = commands[:1]
    elif offers:
        result["offers"] = [_from_reply(offer, reply) for offer in offers]
    # An agent's text question the model gave no replies for gets its buttons from their own
    # call; not a shell's (its program reads its own input, "y" rather than "Yes"), nor a
    # handed-over `! command`, whose Send it runs it ("Yes" typed back runs nothing).
    question = result.get("question")
    if (isinstance(question, dict) and question.get("answer_style", "text") == "text"
            and not question.get("options") and result.get("tool") != "shell"
            and not any(o.startswith("! ") for o in result.get("offers", ()))
            and (asked := _question_prompt(question))
            # Buttons for the question as the phone prints it, so they read alone as it does.
            and (options := _reply_options(
                _card_line(question.get("ask"), ASK_MAX) or asked.strip(), replies_fn))):
        question["options"] = options
    if result.get("tool") == "claude" and _tabbed_panel_open(visible):
        # Authoritative over the model, a failed parse included: the screen is a settings
        # panel, so nothing is asked. Only a turn the model saw still running stays running
        # (not one a failed parse carried over).
        result.pop("question", None)
        if result.pop("parse_ok", True) is False or result.get("activity") != "running":
            result["activity"] = "idle"
    question = result.get("question")
    if isinstance(question, dict) and question.get("answer_style") == "cursor":
        rows, asked = question.get("options"), _question_prompt(question)
        if asked:  # the walk and /send hold the prompt across moves, which redraw the count
            question["prompt"] = asked = _LIVE_COUNT_RE.sub("", asked)
        # The screen /send holds a walk's keys to, read off it and never passed through, and
        # only where it shows which row is highlighted: a colour-only highlight is invisible
        # to the digest, so no walk is held to a screen that hashes alike whichever row it is.
        question.pop("picker", None)
        question.pop("picker_layout", None)
        question.pop("picker_line", None)
        if asked and isinstance(rows, list) and (read := picker_read(text, asked)):
            row = highlighted_row(visible, asked, rows)
            if row:
                question.update(selected=rows.index(row), picker=read.digest)
            # No prompt glyph marks the highlight: the model's index, where the screen agrees.
            elif (read.position is None and type(question.get("selected")) is int
                  and marked_row(visible, asked, rows) == question["selected"]):
                question["picker"] = read.digest
            # A repeated title is told apart only by its position, so a list with one is
            # bound to the screen wherever the highlight sits, a unique title included.
            if (read.position is not None and llm_fn
                    and not (row and all(rows.count(option) == 1 for option in rows))):
                body = "\n".join(read.position.body).rstrip()
                # Let the model resolve repeated labels and metadata columns from this widget.
                answer = llm_fn(_load_prompt("parser_cursor.txt"), f"{asked}\n{body}")
                if not isinstance(answer, dict):  # the call failed: retry, not retire, it
                    result["parse_ok"] = False
                elif (answer.get("options") == rows and _quoted_picker_rows(
                        read, rows, answer.get("rows"), answer.get("selected"))):
                    question.update(selected=answer["selected"], picker=read.digest,
                                    picker_layout=read.position.layout,
                                    picker_line=read.position.line)
    if isinstance(question, dict):
        # The widget's rows and their restatement are read here, never passed through. A
        # text question's ask is the model's own wording of its prompt for the phone, where
        # the screen is out of view: the prompt, checked on screen, is its evidence.
        question.pop("context", None)
        worded = _card_line(question.pop("ask", None), ASK_MAX)
        # The rows the model cites for the question, and what they decide, must be on screen.
        items = question.pop("items", None)
        view = _ask_view(text) if result.get("tool") == "claude" else visible
        if isinstance(items, list) and (quoted := [i for i in items if _quoted(i, view)]):
            question["items"] = quoted
        if not _quoted(question.get("subject"), view):
            question.pop("subject", None)
        # A question with no style is answered as text (models.py).
        style, asked = question.get("answer_style", "text"), _question_prompt(question)
        # A menu answer is its row's digit, so a menu shows its prompt above its last option
        # row. A prompt only on that row ("1. Continue? [y/N]"), below it (a bare [y/N]
        # under numbered output reads a typed line), or nowhere has no digit to press, so it
        # is answered as text. The last match counts, so an older copy of the same prompt
        # vouches for nothing, and a match inside an option's words, wrapped or not ("1.
        # Repeat “Which action?”"), is the option's, not the prompt. This check, not the
        # parser prompt's "or is a y/n confirmation", is the authority: the eval measured
        # every rewording of the prompt regressing others.
        rows = list(_OPTION_ROW_RE.finditer(visible))
        # An option's words run past its row onto lines wrapped deeper than its number
        # (a boxed widget's frame glyph counted as indentation).
        words = [(r.end(1), re.compile(rf"(?:\n[ \t│┃╎]{{{len(r[1]) + 1},}}[^\s│┃╎].*)*").match(
            visible, r.end()).end()) for r in rows]
        said = [m for m in (_occurrences(asked, visible) if asked else [])
                if not any(lo < m.start() < hi for lo, hi in words)]
        if style == "menu" and (not _FIRST_OPTION_RE.search(visible) or not said
                                or said[-1].start() >= rows[-1].start()):
            # The menu's labels ("Yes") are no answer for a line prompt that reads "y":
            # without buttons the user types exactly what the screen asks for.
            style = question["answer_style"] = "text"
            question.pop("options", None)
        # A key answer sends exactly one key per option, so each must be one key.
        keys, options = question.get("keys"), question.get("options")
        if style == "key" and not (isinstance(keys, list) and isinstance(options, list)
                                   and len(keys) == len(options) > 0
                                   and all(map(one_key, keys))):
            style = question["answer_style"] = "text"
            question.pop("options", None)
        if style != "key":
            question.pop("keys", None)
        if style == "text" and worded:
            question["ask"] = worded
        # Numbered menus only: a cursor picker is a plain choice, never an approval.
        if context := style == "menu" and asked and _widget_text(asked, visible):
            question["context"] = context
            # Only an approval is restated: a numbered choice such as "Which environment?"
            # keeps its own question.
            if is_approval(question) and (ask := _restate(question, replies_fn)):
                question["ask"] = ask
        # A task the model read only off the menu it asks through (a picker's header tabs
        # under its top edge, which question_rows starts on) is that widget's row, not the
        # agent's own checklist. Rows are compared as checklist labels, spacing and case aside.
        # Claude frames each menu, so its nearest edge is the menu's own; Codex's are unframed.
        claude_menu = result.get("tool") == "claude" and style == "menu"
        widget = question_rows(question, text) if claude_menu else ""
        if widget[:1] in ("─", "━", "▔", "╭") and isinstance(tasks := result.get("tasks"), list):
            def seen(task, view):
                label = task.get("text")
                return isinstance(label, str) and _quoted(_checklist_text(label), "\n".join(
                    map(_checklist_text, view.splitlines())))
            result["tasks"] = [t for t in tasks if not isinstance(t, dict)
                               or not 0 < seen(t, visible) <= seen(t, widget)]
            if not result["tasks"]:
                result.pop("tasks")
    # Codex reads typed text only in its › composer (a menu the screen can't back is text
    # by now). A text question with no composer on screen has nowhere to be typed: `codex
    # login --device-auth`'s "Enter code …" means in the browser, so the pane waits on
    # something outside it.
    if (result.get("tool") == "codex" and isinstance(result.get("question"), dict)
            and result["question"].get("answer_style", "text") == "text"
            and not _CODEX_COMPOSER_RE.search(visible)):
        del result["question"]
        result.update(activity="waiting", waiting_on="external")
    # The model's own answers must agree: a question, rewind or offer it returned (and the
    # screen showed) is something for the user to answer or send, so the pane waits on the
    # user, whatever it put in "activity" (a stray "external" included). A blocked tool's
    # command is no turn waiting: the pane stays blocked, the command its one way out.
    if result.get("question") or result.get("rewind") or (
            result.get("offers") and result.get("activity") != "quota_blocked"):
        result["activity"] = "waiting"
        result["waiting_on"] = "user"
    # waiting_on says WHOM a WAITING pane is blocked on and is meaningful only then:
    # default absent → "user" (the safe actionable default — never demote a real
    # user-wait to the busy/running treatment), and drop any stray value the model
    # emitted on a non-waiting pane so it can't leak inconsistent state to the UI.
    if result.get("activity") == "waiting":
        if result.get("waiting_on") != "external":
            result["waiting_on"] = "user"
    else:
        result.pop("waiting_on", None)
    # Likewise the reset time, which only a quota-blocked pane shows.
    if result.get("activity") != "quota_blocked" or not isinstance(result.get("resets"), str):
        result.pop("resets", None)
    if result.get("activity") != "quota_blocked" or result.get("block") not in BLOCKS:
        result.pop("block", None)
    if result.get("tool") == "claude":  # its agent list's workflow rows are chrome
        _read_workflow_rows(result, visible)
    # The model's quota read covers the workers too: they share the parent's limit, so a
    # row still read as busy (a meter that only looks live, a workflow bar) is blocked too.
    if result.get("activity") == "quota_blocked" and isinstance(result.get("subagents"), list):
        for a in result["subagents"]:
            if isinstance(a, dict) and a.get("state") in ("running", "compacting"):
                a["state"] = "quota_blocked"
    # Count only workers observed running; waiting/idle/unknown are not active work.
    # Compacting has its own history state but still counts as busy in the dock.
    subs = result.get("subagents")
    result["agents"] = (
        sum(1 for a in subs if isinstance(a, dict) and a.get("state") in ("running", "compacting"))
        if isinstance(subs, list)
        else 0
    )
    if result.get("tool") == "omp":  # its own "👥 N" outranks the model's roster read
        _read_omp_row(result, visible)
    # Copyables carry a whole payload each (a commit message, a code block), and they
    # ride EVERY /api/state poll for as long as the screen shows them. Cap count and
    # total size here: a wall-of-text screen (or a hostile pane) must not inflate the deck
    # for every client. One that doesn't fit is dropped, not truncated, since a silently
    # clipped paste is worse than none (the prompt says the same). Malformed entries are
    # dropped, not repaired; each is re-emitted as a minimal {label, text}, since an
    # invented extra key or a giant label is payload too; and with none left the field
    # goes, as the UI keys off its presence.
    #
    # And a copyable that is JUST a URL already in `links` is a DUPLICATE affordance: the
    # card renders that link as a tap-to-open chip, so a second row offering the same
    # string is noise stacked under it. The prompt says a URL belongs in "links", but
    # prose can't enforce it — here the two fields are side by side and comparable, so
    # drop the overlap in code. Only whole-URL copyables go: text that CONTAINS a link
    # (a command with a --scopes=https://… flag, a config block) is still worth copying.
    hrefs = {
        str(link["href"]).strip()
        for link in (result.get("links") or [])
        if isinstance(link, dict) and link.get("href")
    }
    # Structured tables already render this content; don't duplicate their rows as
    # a copy button just because the model also emitted the terminal's plain text.
    tables = result.get("tables")
    table_text = set()
    for table in tables if isinstance(tables, list) else []:
        rows = table.get("rows") if isinstance(table, dict) else None
        if isinstance(rows, list) and rows and all(
            isinstance(row, list) and all(isinstance(v, str) for v in row) for row in rows
        ):
            headers = table.get("headers")
            table_text.add(" ".join(" ".join(v for row in rows for v in row).split()))
            if isinstance(headers, list) and all(isinstance(value, str) for value in headers):
                table_text.add(" ".join(" ".join(
                    value for row in [headers, *rows] for value in row
                ).split()))
            table_text.update(" ".join(" ".join(row).split()) for row in rows)
    # A message counts while the screen shows its end; its top may have scrolled off.
    messages = [m for m in dict.fromkeys((reply, *reversed(earlier)))
                if m and _ends_on(visible, _drawn(m))]
    # A hyperlink shows only its label, so a copy may quote the screen as captured (each
    # target intact) or as shown. It may also quote the agent's own message, as written or
    # with its bold and code marks off: the screen has scrolled, wrapped or drawn it since.
    as_is = [s.replace("\\\n", "") for s in (
        _FRAME_BARS_RE.sub("", visible), *messages,
        *(m.replace("**", "").replace("`", "") for m in messages))]
    copy_sources = {*as_is, *(_LINK_TARGET_RE.sub(r"\1", s) for s in as_is)}

    def _word(word):
        # A narrow pane's program hard-breaks a long URL or path with its own newline,
        # which `capture-pane -J` cannot rejoin; the model offers the token whole, as
        # the prompt asks, so let such a token span a row boundary.
        wrap = r"(?:\n[ \t]*)?" if len(word) >= 24 or "/" in word else ""
        return wrap.join(map(re.escape, word))

    def _shown(text):
        """The pick as it is to be pasted, and whether that is a message's own spelling; or
        None. Copy whole displayed rows, or what the agent put in code marks or quotation
        marks, not invented summaries or fragments cut out of a longer prose paragraph.
        Permit terminal wraps, and line continuations kept as shown or joined (both sides
        drop them alike). What a message has is taken from it, spacing and all."""
        words = r"\s+".join(map(_word, text.replace("\\\n", "").split()))
        # A value after "Name: " reaches to the end of its row (a sign-in code's). A pick with
        # its own quotation marks is delimited by them.
        itself = "|" if text[0] + text[-1] in ('""', "“”") else ""
        found = re.compile(r"(?m)(?:^[ \t]*(?:(?:[-*+•●›❯$]|\d+[.)])[ \t]+)?|(?P<name>:[ \t]+)"
                           rf"|(?P<code>`)|(?P<mark>[\"“]{itself}))"
                           rf"(?P<text>{words})(?(code)`|(?(mark)(?:[\"”]{itself})|[ \t]*$))")
        hits = [(m, hit) for m in messages for hit in found.finditer(m)]
        if hits:
            m, hit = next(((m, h) for m, h in hits if h["text"] == text), hits[0])
            # Under a list item's marker, its width of indent is markup.
            column = hit.start("text") - m.rfind("\n", 0, hit.start("text")) - 1
            column = column if hit["code"] is hit["mark"] is hit["name"] is None else 0
            first, *rest = hit["text"].split("\n")
            return "\n".join([first, *(r[min(column, len(r) - len(r.lstrip())):]
                                       for r in rest)]), True
        return (text, False) if any(map(found.search, copy_sources)) else None

    bare = lambda t: " ".join(t.replace("\\\n", "").split())  # noqa: E731
    cps = result.get("copyables")
    picks = [(str(c.get("label") or ""), text) for c in (cps if isinstance(cps, list) else [])
             if isinstance(c, dict) and isinstance(c.get("text"), str)
             and (text := c["text"].strip()) and len(text) <= _COPY_CHARS]

    def _same(text, heading, block):
        """Whether a pick is this block: marked up or not, with its heading or without."""
        plain = _LINK_TARGET_RE.sub(r"\1", block.replace("**", "").replace("`", ""))
        return bare(text) in {bare(h + b) for h in ("", f"{heading} ", f"{heading}: ")
                              for b in (block, plain)}

    room, good = _COPY_CHARS, []

    def _offer(label, text, *, code):
        nonlocal room
        stripped = text.strip()  # whitespace alone is nothing to paste
        if (stripped and stripped not in hrefs and " ".join(stripped.split()) not in table_text
                and len(text) <= room and len(good) < _COPY_MAX
                and text not in (c["text"] for c in good)):
            room -= len(text)
            good.append({"label": label[:200], "text": text, "code": code})

    # What the agent set apart in a message is exact, so it is offered whole even where its
    # top, or all of it, has scrolled off. The last message's blocks also count while only
    # they are in view. Its heading names it, else the model's label for the same text, else
    # the heading of the block it follows straight on (the next option).
    for m in dict.fromkeys((reply, *messages)):
        above = ""
        for c in _set_apart(m):
            above = c["label"] or (above if c["next"] else "")
            if m in messages or _ends_on(
                    visible, c["text"] if c["code"] else _drawn(c["text"])):
                named = next((n for n, t in picks if n and _same(t, "", c["text"])), "")
                _offer(c["label"] or named or above or _first_words(c["text"], c["kind"]),
                       c["text"], code=c["code"])
    # The model's picks add what the agent left in running text or a shell printed: each has
    # to be on screen or in a message, and not in a block already here.
    blocks = [(c["label"], c["text"]) for c in good]
    for label, text in picks:
        # A listed option that is all one quotation ('2. "Love this"') is what it quotes;
        # anywhere else the marks may be data.
        inner = text[1:-1].strip() if text[0] + text[-1] in ('""', "“”") else ""
        option = inner and any(_list_item(r := row.strip()) and r.partition(" ")[2].strip() == text
                               for m in messages for row in m.split("\n"))
        if not (shown := _shown(inner if option else text)):
            logger.info("%s: copyable %r is not on screen, dropped", pane.id, label)
            continue
        text, exact = shown  # noqa: PLW2901
        if not any(f"\n{text}\n" in f"\n{b}\n" if exact
                   else _same(text, h, b) or bare(text) in map(bare, b.split("\n"))
                   for h, b in blocks):
            _offer(label or _first_words(text), text, code=True)
    question = result.get("question")
    if good and isinstance(question, dict) and question.get("answer_style") in ("menu", "cursor"):
        # A held selection expects a key, not a pasted command. Keep the payload as
        # supporting question context instead of offering the wrong input affordance,
        # unless the question already carries its widget's own rows, which show it once.
        # A quoted draft is for elsewhere ("Post it?" asked under the post), so it stays,
        # unless it is what the question names: that awaits the answer.
        asked = bare(" ".join(map(str, question.values())))
        for c in good:
            c["code"] |= bare(c["text"]) in asked
        if not question.get("context") and (code := [c for c in good if c["code"]]):
            result["tables"] = (tables if isinstance(tables, list) else []) + [
                {"title": c["label"], "headers": ["Context"], "rows": [[c["text"]]]}
                for c in code
            ]
        good = [c for c in good if not c["code"]]
    if good:
        result["copyables"] = [{"label": c["label"][:200], "text": c["text"]} for c in good]
    else:
        result.pop("copyables", None)
    # The status line's model, context and cost have chips of their own; the parser copies
    # them into status_entries too ("16% ctx" beside 16% context, "$4.96" twice).
    entries = result.get("status_entries")
    if isinstance(entries, list):
        result["status_entries"] = [e for e in entries if not (
            e in (result.get("model"), result.get("cost")) or (
                result.get("context_pct") is not None and isinstance(e, str)
                and _CONTEXT_ENTRY_RE.fullmatch(e.strip())))]
    # A model name is read off the screen, so one it doesn't show is a guess (a narrow
    # pane whose status line was cut off before its model slot read "Claude 3.5 Sonnet").
    # Dropped after the filter above, so a guess copied into status_entries goes too.
    if not _quoted(result.get("model"), visible):
        result.pop("model", None)
    # The PRs a question asks about are grounded as the ones the session works on are.
    said = "\n".join([*(prior or []), text])
    for owner, field in ((result, "working_prs"), (result.get("question"), "prs")):
        if isinstance(owner, dict) and (prs := _working_prs(owner.pop(field, None), repository,
                                                            said, known)):
            owner[field] = prs
    _ground_fresh(result, text, visible)
    result["pane_id"] = pane.id
    # Prefer the agent's own session name (read from the pane by the LLM, e.g.
    # "tmux-rc-dev") over the tmux-derived label — it's what the user recognizes.
    # tmux_label records what tmux said at refinement time, so the watcher's identity
    # stamp (which must reflect tmux RENAMES on idle ticks) can tell "unchanged —
    # keep the refinement" from "renamed — tmux wins" (watcher._stamp_identity).
    sess = result.get("session")
    result["label"] = (
        str(sess)[:40] if isinstance(sess, str) and sess.strip() else pane.label
    )
    result["tmux_label"] = pane.label
    return result
