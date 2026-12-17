"""An agent may keep a spinner, a timer or a countdown moving around a question it holds.
The question must still reach the phone (Watcher._confirmed) and take its tap (/send), and
both must still refuse once anything the question is made of has changed."""

import pytest

from openbus.classify import picker_digest, still
from openbus.watcher import _fingerprint
from tests.test_push import Watcher, _screen, _send_app, waiting  # noqa: F401
from tests.test_question_confirm import ASK, WORK, _harness, _tick

# A loose notice, its spinner in the conversation above it.
KEYED = """\
❯ Water the orchard
{spin} pump(sleep 10s)
Pump needs approval
Run this pump?
  $ sleep 10s
 [y] Run   [n] Skip
 orchard (main)"""
# A square box under a spinner, its timer and a blinking mark; no row shows a highlight.
SQUARE = """\
{mark} Running sleep 10s
{spin}  Running… ({secs}s)
┌──────────────────────┐
│ Run this pump?       │
│ sleep 10s            │
│                      │
│   1. Run once        │
│   2. Skip            │
└──────────────────────┘
 orchard (main)"""
# A round box with a highlight, over a countdown and a spinner row of its own.
ROUND = """\
✓ Checked the valves
╭─ Input needed ───────╮
│ ▸ Run this pump?     │
│ sleep 10s            │
│   ❯ 1. Run once      │
│     2. Skip          │
╰──────────────────────╯
  Enter to confirm ({secs} left)
── {spin} Run this pump? · {secs}s"""
QUESTIONS = {
    KEYED: {"answer_style": "key", "options": ["Run", "Skip"], "keys": ["y", "n"]},
    SQUARE: {"answer_style": "menu", "options": ["Run once", "Skip"]},
    ROUND: {"answer_style": "cursor", "options": ["Run once", "Skip"]},
}
LAYOUTS = pytest.mark.parametrize("layout", QUESTIONS, ids=["keyed", "square", "round"])
CHANGES = [("$ sleep 10s", "$ sleep 20s"), ("│ sleep 10s", "│ sleep 20s"),
           ("[n] Skip", "[n] Skip all"), ("2. Skip", "2. Flood"),
           ("❯ 1. Run once      │\n│     2.", "  1. Run once      │\n│   ❯ 2.")]


def frame(layout, at):
    return layout.format(spin="⠋⠹⠴"[at], mark="■□■"[at], secs=80 - at)


def question(layout):
    return {"prompt": "Run this pump?", **QUESTIONS[layout]}


def changed(layout):
    """Each change to the command, an option or the highlight that `layout` has."""
    later = frame(layout, 2)
    return [later.replace(old, new) for old, new in CHANGES if old in later]


def _card(monkeypatch, layout, recapture):
    ask = {**ASK, "question": question(layout)}
    w = _harness(monkeypatch, ["working", frame(layout, 0), recapture], [WORK, ask])
    _tick(w)
    return _tick(w)


@LAYOUTS
def test_a_question_is_published_while_the_screen_around_it_moves(monkeypatch, layout):
    assert _card(monkeypatch, layout, frame(layout, 1))["question"] == question(layout)


@LAYOUTS
def test_a_question_that_changed_or_is_half_drawn_is_held_back(monkeypatch, layout):
    whole = frame(layout, 1)
    half = whole[:whole.index("Skip")]
    for later in [*changed(layout), half, "working again"]:
        assert _card(monkeypatch, layout, later)["question"] is None, later


@pytest.mark.parametrize("layout", [KEYED, SQUARE], ids=["keyed", "square"])
def test_a_tap_lands_while_the_screen_around_it_moves(monkeypatch, _screen, layout):  # noqa: F811
    watcher = Watcher()
    watcher.states = [waiting(question(layout), frame(layout, 0))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    assert len(changed(layout)) == 2
    for later in changed(layout):
        _screen[0] = later
        assert tap(token()).status_code == 409, later
    assert sent == []
    _screen[0] = frame(layout, 2)
    assert tap(token()).status_code == 200
    assert sent == ["1"]


def test_a_walk_is_held_to_the_box_its_prompt_is_in():
    def digest(screen):
        return picker_digest(screen, "Run this pump?")

    layout = ROUND.replace("▸ Run this pump?  ", "Run this pump?    ")  # a marker hides the row
    read = digest(frame(layout, 0))
    assert read == digest(frame(layout, 2))
    assert len({read, *map(digest, changed(layout))}) == 4
    # A box that closed above the prompt is not the prompt's: everything below still counts.
    loose = "╭────╮\n│ hi │\n╰────╯\nRun this pump?\n ❯ Run\n   Skip\n{}s left"
    assert digest(loose.format(9)) != digest(loose.format(8))


def test_a_table_above_a_loose_menu_is_not_its_box(monkeypatch):
    # Its rows would end the compared ones short of the command above it.
    layout = "$ sleep {}s\n┌───┬───┐\n│ a │ b │\n└───┴───┘\nRun it?\n  1. Yes\n  2. No"
    ask = {"prompt": "Run it?", "answer_style": "menu", "options": ["Yes", "No"]}
    frame_fp = Watcher().frame_fp
    assert frame_fp(layout.format(10), ask) != frame_fp(layout.format(20), ask)


def test_only_a_lone_spinner_cell_opening_a_row_is_blanked():
    assert still("a\n ⠴ pump\n│ ⠙ x") == "a\n   pump\n│   x"
    for text in ("⠁ a lone dot", "⠓⠊ braille words", "pump ⠴", "⣿⣿⠿⣿ art", "* pump"):
        assert still(text) == text
    assert _fingerprint(frame(KEYED, 0)) == _fingerprint(frame(KEYED, 1))
