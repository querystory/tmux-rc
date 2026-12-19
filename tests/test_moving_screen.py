"""An agent may keep a spinner, a timer or a countdown moving around a question it holds.
The question must still reach the phone (Watcher._confirmed) and take its tap (/send), and
both must still refuse once anything the question is made of has changed."""

import pytest

from openbus.classify import picker_read, still
from openbus.watcher import _fingerprint
from tests.test_push import Watcher, _screen, _send_app, waiting  # noqa: F401
from tests.test_question_confirm import ASK, WORK, _harness, _tick

# A loose notice, its spinner in the conversation above it.
KEYED = """\
❯ Water the orchard
{spin} pump
Pump needs approval to drain the pond
Run this pump?
  $ drain pond
 [y] Run   [n] Skip
 orchard (main)"""
# A square box under a two-cell spinner and a blinking mark; no row shows a highlight.
SQUARE = """\
{mark} Running for 10s
{wide} Running…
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
CHANGES = [("$ drain pond", "$ drain lake"), ("for 10s", "for 20s"),
           ("│ sleep 10s", "│ sleep 20s"), ("[n] Skip", "[n] Skip all"), ("2. Skip", "2. Flood"),
           ("❯ 1. Run once      │\n│     2.", "  1. Run once      │\n│   ❯ 2.")]


def frame(layout, at):
    return layout.format(spin="⠋⠹⠴"[at], wide=("⠙⠂", "⠳ ", " ⠸")[at], mark="■□■"[at], secs=80 - at)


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


@pytest.mark.parametrize(("layout", "key"), [(KEYED, "y"), (SQUARE, "1")], ids=["keyed", "square"])
def test_a_tap_lands_while_the_screen_around_it_moves(monkeypatch, _screen, layout, key):  # noqa: F811
    watcher = Watcher()
    watcher.states = [waiting(question(layout), frame(layout, 0))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    assert len(changed(layout)) >= 2
    for later in changed(layout):
        _screen[0] = later
        assert tap(token(), key).status_code == 409, later
    assert sent == []
    _screen[0] = frame(layout, 2)
    assert tap(token(), key).status_code == 200
    assert sent == [key]


def test_a_walk_is_held_to_the_box_its_prompt_is_in():
    def digest(screen):  # the position too, which tells repeated titles apart
        read = picker_read(screen, "Run this pump?")
        return read.digest, read.position.layout

    layout = ROUND.replace("▸ Run this pump?  ", "Run this pump?    ")  # a marker hides the row
    read = digest(frame(layout, 0))
    assert read == digest(frame(layout, 2))
    assert len({read, *map(digest, changed(layout))}) == 4
    # A box that closed above the prompt is not the prompt's: everything below still counts.
    loose = "╭────╮\n│ hi │\n╰────╯\nRun this pump?\n ❯ Run\n   Skip\n{}s left"
    assert digest(loose.format(9))[0] != digest(loose.format(8))[0]
    # An older box under the same heading does not stand in for the live one.
    square = "┌────────────────┐\n│ Run this pump? │\n│ {} Run          │\n└────────────────┘\n"
    assert digest(square.format(" ") + square.format("❯")) == digest(square.format("❯"))


@pytest.mark.parametrize("box", ["┌───┬───┐\n│ a │ b │\n└───┴───┘", "┌───┐\n│ a │\n└───┘"])
def test_a_box_above_a_loose_menu_is_not_the_menus(box):
    # Taken for its edge, it would leave out the command above it.
    layout = f"$ sleep {{}}s\n{box}\nRun it?\n  1. Yes\n  2. No"
    ask = {"prompt": "Run it?", "answer_style": "menu", "options": ["Yes", "No"]}
    frame_fp = Watcher().frame_fp
    assert frame_fp(layout.format(10), ask) != frame_fp(layout.format(20), ask)


@pytest.mark.xfail(strict=True, reason="integration: #753 keys a notice on its own rows, verbatim, "
                   "so a countdown in them is a new frame; #909 keeps main's normalized screen")
def test_a_key_question_keeps_the_whole_screen_and_lets_a_countdown_tick():
    # A duration there may be a countdown or a command's argument: both are normalized.
    layout = "Run it?\n r retry  f fork\nPress r to retry in {}s"
    ask = {"prompt": "Run it?", "answer_style": "key", "options": ["Again", "Copy"],
           "keys": ["r", "f"]}
    frame_fp = Watcher().frame_fp
    assert frame_fp(layout.format(3), ask) == frame_fp(layout.format(4), ask)
    assert frame_fp(layout.format(3), ask) != frame_fp(layout.replace("fork", "fix").format(3), ask)


def test_an_input_row_under_a_square_box_is_not_its_highlight():
    box = "┌────────┐\n│ Pick?  │\n│ ❯ Pear │\n│   Plum │\n└────────┘\n"
    assert picker_read(box, "Pick?").row == "Pear"
    assert picker_read(box + "❯ draft", "Pick?") is None  # no walk, as under a round one
    assert picker_read(box.replace("❯", " ") + "❯ draft", "Pick?") is None


def test_only_marks_set_apart_are_dropped_above_a_square_box():
    layout = "{}\n┌─────────┐\n│ Run it? │\n│  1. Yes │\n│  2. No  │\n└─────────┘"
    ask = {"prompt": "Run it?", "answer_style": "menu", "options": ["Yes", "No"]}
    def read(above):
        return Watcher().frame_fp(layout.format(above), ask)

    assert read("■ pump 1") == read("□ pump 1") != read("■ pump 2")
    assert read("■-pump") != read("□-pump")
    assert read("+ pump") != read("- pump")


def test_a_divided_box_is_one_box():
    layout = "╭────────╮\n│ Pick?  │\n├────────┤\n│ ❯ Pear │\n│   Plum │\n╰────────╯\n{}s left"
    assert picker_read(layout.format(9), "Pick?") == picker_read(layout.format(8), "Pick?")


def test_only_a_lone_spinner_cell_opening_a_row_is_blanked():
    loose = "{} pump\nRun it?\n{} copies\n  1. Yes\n  2. No"  # the prompt's letter is content
    ask = {"prompt": "Run it?", "answer_style": "menu", "options": ["Yes", "No"]}
    frame_fp = Watcher().frame_fp
    assert frame_fp(loose.format("⠋", "⠃"), ask) == frame_fp(loose.format("⠹", "⠃"), ask)
    assert frame_fp(loose.format("⠋", "⠃"), ask) != frame_fp(loose.format("⠋", "⠉"), ask)
    assert still("a\n ⠴ pump\n│ ⠙ x") == "a\n   pump\n│   x"
    for text in ("⠁ a lone dot", "⠓⠊ braille words", "pump ⠴", "⣿⣿⠿⣿ art", "* pump"):
        assert still(text) == text
    assert _fingerprint(frame(KEYED, 0)) == _fingerprint(frame(KEYED, 1))


def test_a_square_box_s_walk_holds_the_command_above_it():
    screen = ("────────\n$ drain {}\n┌──────────┐\n│ Run it?  │\n│ ❯ Yes    │\n│   No     │\n"
              "└──────────┘")
    assert picker_read(screen.format("pond"), "Run it?").digest != \
        picker_read(screen.format("lake"), "Run it?").digest


def test_a_box_drawn_under_the_question_s_box_is_not_left_out():
    box = "╭──────────╮\n│ Run it?  │\n│ {}       │\n│ ❯ Yes    │\n│   No     │\n╰──────────╯"
    ask = {"prompt": "Run it?", "answer_style": "cursor", "options": ["Yes", "No"]}
    frame_fp = Watcher().frame_fp
    alone = box.format("ls")
    half = alone + "\n" + box.format("rm").rsplit("\n", 1)[0]  # its bottom edge not yet drawn
    assert frame_fp(alone, ask) != frame_fp(half, ask)
    assert frame_fp(alone, ask) != frame_fp(f"{alone}\nRun it?\n$ rm -r build", ask)
    # A walk is not held to the older box either, even once the newer one is whole.
    assert picker_read(alone, "Run it?").digest != picker_read(half, "Run it?").digest
    assert picker_read(alone, "Run it?").digest != \
        picker_read(f"{alone}\n{box.format('rm').replace('❯', ' ')}", "Run it?").digest
