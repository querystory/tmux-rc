"""A cursor picker's highlighted row is the model's `selected`, bound to the screen
wherever that row's label is on it, and /send takes a walk's key only while the screen
hashes as it did in the frame the step was computed from. The
end-to-end case drives a fake digitless No/Yes menu (the shape of Claude Code's
artifact-delete prompt) in a private tmux server."""

import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import server, tmux
from openbus.classify import classify, picker_digest
from openbus.tmux import Pane
from tests.helpers import until

# A user turn that starts with the target's own word, above a box highlighting No.
SCREEN = """❯ Yes, please remove it.

● Remove(widget "Demo")

────────────────────
 Permanently remove "Demo"?

 ❯ No
   Yes

 Esc to cancel · Tab to amend"""

PANE = Pane("work", "0", "claude", "0", "%0", "claude", "t", "/home/x/proj")


def _cursor(screen, prompt, options, selected, pane=PANE):
    model = {"tool": pane.current_command, "question": {
        "prompt": prompt, "answer_style": "cursor", "options": options, "selected": selected,
        "keymap": {"next": "Down", "prev": "Up", "select": "Enter"}}}
    return classify(pane, f"{tmux.VISIBLE_SCREEN}\n{screen}", lambda s, t: model)["question"]


@pytest.fixture
def sent(monkeypatch):
    """The tmux commands /send runs on PANE, with no wait for its screen to settle."""
    calls = []
    monkeypatch.setattr(tmux, "find_pane", lambda p: PANE)
    monkeypatch.setattr(tmux, "_run", lambda args, *a, **k: calls.append(args) or "")
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)
    return calls


def _seen(screen, prompt):  # the digest of the capture classify read
    return picker_digest(f"{tmux.VISIBLE_SCREEN}\n{screen}", prompt)


def test_the_models_selected_row_binds_the_picker():
    asked = 'Permanently remove "Demo"?'
    question = _cursor(SCREEN, asked, ["No", "Yes"], 0)
    assert question["selected"] == 0
    assert question["picker"] == _seen(SCREEN, asked)
    # The ❯ row is No: a reading of Yes stands but binds nothing, so a tap cannot press No.
    question = _cursor(SCREEN, asked, ["No", "Yes"], 1)
    assert question["selected"] == 1
    assert "picker" not in question
    # A repeated title is told apart by the model's index alone.
    assert _cursor(SCREEN, asked, ["No", "No", "Yes"], 1)["picker"]
    # No row, or one whose label is nowhere on screen: nothing to walk from.
    for selected in (None, 2, -1, "0"):
        assert "picker" not in _cursor(SCREEN, asked, ["No", "Yes"], selected)
    assert "picker" not in _cursor(SCREEN, asked, ["No", "Maybe"], 1)
    # A ❯ row may carry a value or a tick after its label: it still holds the label.
    toggles = "Garden settings\n ❯ Water at dawn      true\n   Frost alerts ✔"
    assert _cursor(toggles, "Garden settings", ["Water at dawn", "Frost alerts"], 0)["picker"]
    assert "picker" not in _cursor(toggles, "Garden settings", ["Water at dawn", "Frost alerts"], 1)


def test_a_picker_digest_changes_with_anything_drawn_from_its_prompt_down():
    """What /send holds a walk's keys to: the parse's own record of the picker."""
    wait = "Delay?\n❯ Wait 30s\n  Now"
    assert picker_digest(wait, "Delay?") != picker_digest("old output\n" + wait, "Delay?")
    # A framed one is held from its top edge: the agent behind it may keep working above.
    framed = "────\n" + wait
    assert picker_digest("✻ Busy (59s)\n" + framed, "Delay?") == picker_digest(
        "✶ Busy (1m 0s)\n" + framed, "Delay?")
    assert picker_digest(framed, "Delay?") != picker_digest(
        framed.replace("❯ Wait 30s\n  Now", "  Wait 30s\n❯ Now"), "Delay?")
    assert picker_digest(wait, "Delay?") != picker_digest(wait.replace("30s", "60s"), "Delay?")
    # A replacement drawn with a colour highlight (no glyph) below the old picker.
    assert picker_digest(wait, "Delay?") != picker_digest(wait + "\nNew?\n  Red", "Delay?")
    assert picker_digest(wait, "Other?") is None
    # A generic prompt approves whatever its widget shows above it: that is part of it.
    asked = "Do you want to proceed?"
    dialog = SCREEN.replace('Permanently remove "Demo"?', asked)
    other = dialog.replace("────────────────────", "────────────────────\n rm -rf build")
    assert picker_digest(dialog, asked) != picker_digest(other, asked)
    long = dialog.replace("────────────────────", "────────────────────" + "\n echo step" * 20)
    assert picker_digest(long, asked) != picker_digest(long.replace("echo", "rm -rf"), asked)


# Claude Code's /resume: a live count after the prompt that the model reads as chrome.
RESUME = """▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
   Resume session (1 of 12)
   ╭──────────────────────────────────╮
   │ ⌕ Search…                        │
   ╰──────────────────────────────────╯
   ❯ Tune the lighthouse scheduler
     4 minutes ago · main · 2.1MB

     Draft the harbor release notes
     1 hour ago · docs/harbor · 880KB

     Type to search · Esc to cancel"""
SESSIONS = ["Tune the lighthouse scheduler", "Draft the harbor release notes"]


def test_a_picker_prompt_may_close_on_a_count():
    assert picker_digest(RESUME, "Resume session") is not None
    assert picker_digest(RESUME, "Resume session (1 of 12)") is not None
    # More words, outside a parenthetical, are still a different picker.
    longer = RESUME.replace("(1 of 12)", "for deployment (1 of 12)")
    assert picker_digest(longer, "Resume session") is None
    other = RESUME.replace("(1 of 12)", "(archived)")  # only a live count is dropped
    assert picker_digest(other, "Resume session") is None


# Claude Code's trust dialog, wrapped at 60 columns: its question opens a paragraph.
TRUST = """────────────────────────────────────────────────────────────
 Accessing workspace:

 /home/x/src/harbor-notes

 Quick safety check: Is this a project you created or one
 you trust? (Like your own code, a well-known open source
 project, or work from your team). If not, take a moment to
 review what's in this folder first.

 ❯ No, exit
   Yes, I trust this folder

 Enter to confirm · Esc to cancel"""


def test_a_prompt_sentence_may_open_a_wrapped_paragraph():
    sentence = "Quick safety check: Is this a project you created or one you trust?"
    rows = ["No, exit", "Yes, I trust this folder"]
    assert picker_digest(TRUST, sentence) == picker_digest(TRUST, "Accessing workspace:")
    assert _cursor(TRUST, sentence, rows, 0)["picker"] == _seen(TRUST, sentence)
    assert "picker" not in _cursor(TRUST, sentence, rows, 1)  # the ❯ row is "No, exit"
    # Only a whole sentence may run on: a phrase cut mid-sentence is not the prompt.
    assert picker_digest(TRUST, "Quick safety check: Is this a project") is None
    assert picker_digest(TRUST, "Quick safety check:") is None  # a colon introduces more


# A multi-question dialog's second tab: Claude quotes the question, a │ on every row.
TABBED = """──────────────────────────────────────────────────
←  ☒ Beds  ☐ Shade  ✔ Submit  →

│ The north bed gets about two hours of sun.
│ Should I move the herbs there?

❯ 1. Yes, swap them
  2. No, keep the draft
──────────────────────────────────────────────────
Enter to select · Tab/Arrow keys to navigate · Esc"""


def test_a_quoted_prompt_is_read_across_its_bars():
    asked = "The north bed gets about two hours of sun. Should I move the herbs there?"
    rows = ["Yes, swap them", "No, keep the draft"]
    assert picker_digest(TABBED, asked)
    read = {"tool": "claude", "activity": "waiting", "waiting_on": "user",
            "question": {"prompt": asked, "answer_style": "menu", "options": rows}}
    state = classify(PANE, f"{tmux.VISIBLE_SCREEN}\n{TABBED}", lambda s, t: dict(read))
    assert state["question"]["prompt"] == asked and state.get("parse_ok", True)


@pytest.mark.parametrize("lead", ["  ", "│ "])
def test_a_long_wrapped_near_miss_fails_fast(lead):
    rows = [f"{lead}row {i} of the wrapped question" for i in range(40)]
    asked = " ".join(row[2:] for row in rows)
    started = time.monotonic()
    assert picker_digest("\n".join(rows), f"{asked} extra") is None
    assert time.monotonic() - started < 1  # two ways across one gap: 16 rows took 23s

# Codex 0.162's trust dialog: numbered rows, yet "1" only moves the highlight to row 1.
CODEX_TRUST = """  Folder access
  /home/x/src/harbor-notes

  Trust this folder? Codex can read, edit, and run files here, subject to your permission
  settings. Your trust decision will be saved.

› 1. Trust and continue
  2. Back to Agent Command Center

  enter continue · esc back"""
CODEX_PANE = Pane("work", "0", "codex", "0", "%0", "codex", "t", "/home/x/proj")


def test_a_codex_trust_dialog_read_as_a_cursor_list_is_walked():
    asked, rows = "Trust this folder?", ["Trust and continue", "Back to Agent Command Center"]
    keymap = {"next": "Down", "prev": "Up", "select": "Enter", "search": False}
    model = {"tool": "codex", "question": {
        "prompt": asked, "answer_style": "cursor", "options": rows, "selected": 0,
        "keymap": keymap}}
    text = f"{tmux.VISIBLE_SCREEN}\n{CODEX_TRUST}"
    question = classify(CODEX_PANE, text, lambda s, t: model)["question"]
    assert question["answer_style"] == "cursor" and question["keymap"] == keymap
    assert question["selected"] == 0
    assert question["picker"] == _seen(CODEX_TRUST, asked)


# A numbered Codex picker (invented wording) whose "(current)" row is not highlighted.
ROAST = """  Select Roast Level

  1. Light (default)
  2. Dark (current)
› 3. Extra dark

  Press enter to confirm or esc to go back"""


def test_a_numbered_picker_points_the_walk_at_its_marker_row():
    rows, asked = ["Light (default)", "Dark (current)", "Extra dark"], "Select Roast Level"
    # The model read "(current)" as the highlight: the › row anchors the walk instead.
    misread = _cursor(ROAST, asked, rows, 1, CODEX_PANE)
    assert misread["pointed"] == 2 and misread["picker"] == _seen(ROAST, asked)
    assert misread["selected"] is None  # what a page on the old walk counts from

    # Rows 1 to N once each, each opening on the model's whole label, or nothing is read.
    def pointed(screen, labels):
        return _cursor(screen, asked, labels, 0, CODEX_PANE).get("pointed")
    assert pointed(ROAST, [*rows, "Charcoal"]) is None
    assert pointed(ROAST.replace("1. ", "11. "), rows) is None
    assert pointed(ROAST, ["Light (default)", "Dark (cur", "Extra dark"]) is None
    assert pointed(ROAST.replace("1. Light", "1. Lighter"), ["Light", *rows[1:]]) is None
    assert pointed(ROAST.replace("1. Light (default)", "1. Light\n   1. Light only"),
                   ["Light", *rows[1:]]) == 2  # an indented "1." describes row 1
    assert pointed(ROAST.replace("› 3. Extra dark", "  3. Extra dark\n❯ Type a value"),
                   rows) is None  # the marker is on an input, not a numbered row
    wrap = ROAST.replace("Extra dark", "Extra da\n     rk")
    assert pointed(wrap, rows) == 2
    assert pointed(wrap, [*rows[:2], "Extra da\n     rk"]) == 2  # quoted with its break
    # Scrolled (no `pointed`), a wrapped ❯ row still binds its whole label.
    scrolled_wrap = "  Pick one\n\n  2. Dark\n❯ 3. Extra\n     dark\n\n  ↑↓ move"
    assert "picker" in _cursor(scrolled_wrap, "Pick one", ["Dark", "Extra dark"], 1, CODEX_PANE)
    # A row under a label at its text's column wraps it on; one indented elsewhere
    # describes it, and the label ends above it.
    assert pointed(ROAST.replace("Extra dark", "Extra da\n     rk\n       charcoal"), rows) == 2
    assert pointed(ROAST.replace("Extra dark", "Extra\n     dark"), [*rows[:2], "Extra"]) is None
    # A wrapped row that starts with a number stays on its option.
    chapter = ROAST.replace("1. Light (default)", "1. Open chapter\n     2. Light")
    assert pointed(chapter, ["Open chapter 2. Light", *rows[1:]]) == 2
    # Two markers: no row can be told highlighted, so none binds.
    assert "picker" not in _cursor(ROAST + "\n› ", asked, rows, 1, CODEX_PANE)
    assert pointed(ROAST.replace("  1. Light", "› 1. Light"), rows) is None  # two markers
    allow = ROAST.replace("Light (default)", "Allow, and keep")
    assert pointed(allow, ["Allow", *rows[1:]]) is None  # a mark is no end of a label
    # A row the model left out: its list cannot be mapped onto the rows; a reading whose
    # label is another row's never binds, one on the marked row does, an unclear one is
    # held to the ❯ check as before (a description under the marked row, a lone column).
    assert "picker" not in _cursor(ROAST, asked, rows[:2], 1, CODEX_PANE)
    fast = "  Pick one\n\n› 1. Fast\n     Runs in the background\n  2. Slow\n\n  enter"
    assert "picker" in _cursor(fast, "Pick one", ["Fast", "Slow"], 0, CODEX_PANE)
    assert "picker" not in _cursor(fast, "Pick one", ["Fast", "Slow"], 1, CODEX_PANE)
    lone = "  Pick one\n\n› 1. Fast    Runs in the background\n  2. Slow\n\n  enter"
    assert "picker" in _cursor(lone, "Pick one", ["Fast", "Slow"], 0, CODEX_PANE)
    quoted = "  Pick one\n\n› 1. Preview\n     › example output\n  2. Skip\n\n  enter"
    assert _cursor(quoted, "Pick one", ["Preview", "Skip"], 0, CODEX_PANE)["pointed"] == 0
    hundred = "  Pick one\n\n  99. Birch\n› 100. Cedar\n\n  enter"
    assert "picker" in _cursor(hundred, "Pick one", ["Birch", "Cedar"], 1, CODEX_PANE)
    assert "picker" in _cursor(ROAST, asked, rows[1:], 1, CODEX_PANE)
    assert "picker" not in _cursor(ROAST.replace("Extra dark", "Dark roast"), asked,
                                   ["Dark (current)", "Light (default)"], 0, CODEX_PANE)
    # The marker on an unnumbered row under numbered ones holds the whole label, wrapped.
    cancel_marked = ROAST.replace("› 3.", "  3.") + "\n› Cancel this\n  operation"
    assert "picker" not in _cursor(cancel_marked, asked, rows, 1, CODEX_PANE)
    assert "picker" in _cursor(cancel_marked, asked, [*rows, "Cancel this operation"], 3,
                               CODEX_PANE)
    # A scrolled list numbered from 2: the marked row is still checked whole.
    scrolled = "  Pick one\n\n  2. Dark\n› 3. Extra Dark\n\n  ↑↓ move · enter choose"
    assert "picker" not in _cursor(scrolled, "Pick one", ["Dark", "Extra Dark"], 0, CODEX_PANE)
    # A gap is a description column only where another row's description lines up.
    run = "  Pick one\n\n› 1. Run  without limits\n  2. Preview\n\n  ↑↓ move · enter choose"
    assert "pointed" not in _cursor(run, "Pick one", ["Run", "Preview"], 0, CODEX_PANE)
    table = run.replace("Run  ", "Run    ").replace("2. Preview", "2. Show   what it does")
    assert _cursor(table, "Pick one", ["Run", "Show"], 0, CODEX_PANE)["pointed"] == 0
    # Rows 9 and 10 line their descriptions up on screen, though their numbers differ.
    nine = "  Pick one\n\n" + "".join(f"  {i}. Plain\n" for i in range(1, 9)) + (
        "  9. Pale    first roast\n› 10. Peak   second roast\n\n  ↑↓ move · enter choose")
    peaks = ["Plain"] * 8 + ["Pale", "Peak"]
    assert _cursor(nine, "Pick one", peaks, 8, CODEX_PANE)["pointed"] == 9
    # A gap inside a label is no description column; the one after it lines up.
    spaced = table.replace("Run    without", "Run  (x)  without").replace("w   what", "w (y)  what")
    assert _cursor(spaced, "Pick one", ["Run  (x)", "Show (y)"], 0, CODEX_PANE)["pointed"] == 0
    # Mixed widths line up by screen cells; a labelled row the model reordered binds nothing.
    wide = table.replace("Run    without", "深煎り  without").replace("w   what", "w    what")
    assert _cursor(wide.replace("深煎り", "✈\ufe0f Fly"), "Pick one", ["✈\ufe0f Fly", "Show"], 0,
                   CODEX_PANE)["pointed"] == 0  # VS16 draws ✈ two cells wide
    assert _cursor(wide, "Pick one", ["深煎り", "Show"], 0, CODEX_PANE)["pointed"] == 0
    assert "picker" not in _cursor(table, "Pick one", ["Show", "Run"], 0, CODEX_PANE)
    # An unnumbered Cancel under the numbered rows: the marked row's label binds.
    cancel = table.replace("\n\n  ↑↓", "\n  Cancel\n\n  ↑↓")
    assert "picker" in _cursor(cancel, "Pick one", ["Run", "Show", "Cancel"], 0, CODEX_PANE)
    # A footer under the last row, outdented, is not part of its label.
    footed = table.replace("\n\n  ↑↓", "\n↑↓")
    assert _cursor(footed, "Pick one", ["Run", "Show"], 0, CODEX_PANE)["pointed"] == 0
    # A title that carries a number of its own keeps it.
    intro = "  Pick one\n\n› 1. 1. Intro\n  2. 2. Setup\n\n  ↑↓ move · enter choose"
    assert _cursor(intro, "Pick one", ["1. Intro", "2. Setup"], 1, CODEX_PANE)["pointed"] == 0
    assert pointed(ROAST.replace("3. ", "3.  "), rows) == 2  # padded after the number
    roasts = ROAST.replace("Extra dark", "Extra dark, roasted\n     42 minutes")
    assert pointed(roasts, [*rows[:2], "Extra dark, roasted 42 minutes"]) == 2  # no "42." row
    # The marker row's number names it, though "Dark" is inside "Extra Dark" too.
    dark = "  Pick one\n\n  1. Dark\n› 2. Extra Dark\n\n  ↑↓ move · enter choose"
    assert _cursor(dark, "Pick one", ["Dark", "Extra Dark"], 0, CODEX_PANE)["pointed"] == 1
    assert pointed(ROAST, [*rows[:2], "3. Extra dark"]) == 2  # the model kept the number


@pytest.mark.usefixtures("sent")
def test_a_menu_answer_the_screen_ignores_is_reported(monkeypatch):
    # A digit-taking box that ignored this one anyway (a stuck or busy TUI).
    screens = [CODEX_TRUST.replace("enter continue · esc back", "Press enter to confirm")]
    monkeypatch.setattr(tmux, "find_pane", lambda p: CODEX_PANE)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: screens[-1])
    monkeypatch.setattr(server, "claim_question", lambda *a: None)
    server.app.state.watcher = SimpleNamespace(request_reparse=lambda p: None,
                                               pane_birth=lambda p: None)
    body = {"keys": "1", "enter": False, "literal": True, "question": "d:1:f"}

    def send():
        return TestClient(server.app).post(f"/api/panes/{CODEX_PANE.id}/send", json=body)

    assert send().json() == {"ok": True, "took": False}
    # Only a timer ticking under the box is no answer either.
    ticks = iter([f"{screens[0]}\nWorking ({n}s)" for n in range(99)])
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: next(ticks))
    assert send().json() == {"ok": True, "took": False}
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: screens[-1])
    screens.append("Ask Codex to do anything")  # answered: the dialog is gone
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: screens.pop(0))
    assert send().json() == {"ok": True}


def test_a_walk_down_a_counted_picker_is_sent(monkeypatch, sent):
    reparsed = []
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: f"{tmux.VISIBLE_SCREEN}\n{RESUME}")
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)  # the fake screen never redraws
    server.app.state.watcher = SimpleNamespace(request_reparse=reparsed.append, states=[])
    question = _cursor(RESUME, "Resume session (1 of 12)", SESSIONS, 0)
    assert question["selected"] == 0  # the model's
    assert question["prompt"] == "Resume session"  # the count redraws with every move

    def send(picker):
        body = {"keys": "Down", "enter": False, "literal": False,
                "prompt": question["prompt"], "picker": picker}
        return TestClient(server.app).post(f"/api/panes/{PANE.id}/send", json=body).status_code

    assert send(question["picker"]) == 200
    assert any("Down" in args for args in sent)
    # Read off another frame, or off none: refused, and reread so the walk can go again.
    for stale in ("an earlier frame", ""):
        reparsed.clear()
        assert send(stale) == 409
        assert reparsed
    with monkeypatch.context() as closing:  # the pane closed after it was found
        closing.setattr(tmux, "capture_pane", lambda *a, **k: subprocess.check_output("false"))
        assert send(question["picker"]) == 409



MENU = """
import sys, time, tty
rows, at = ["No", "Yes"], 0
tty.setraw(0)
def draw():
    marks = "".join(f" {'❯' if i == at else ' '} {r}\\r\\n" for i, r in enumerate(rows))
    sys.stdout.write("\\x1b[H\\x1b[2J❯ Yes, please remove it.\\r\\n\\r\\n Remove it?\\r\\n" + marks)
    sys.stdout.flush()
draw()
while (key := sys.stdin.read(1)) != "\\r":
    if key == "\\x1b":
        at = min(max(at + {"B": 1, "A": -1}.get(sys.stdin.read(2)[-1], 0), 0), 1)
        draw()
sys.stdout.write(f"\\x1b[H\\x1b[2JSELECTED {rows[at]}\\r\\n")  # erased, as agents do
sys.stdout.flush()
time.sleep(30)
"""


def test_a_step_goes_only_to_the_screen_it_was_read_off(tmp_path, monkeypatch, private_tmux):
    (tmp_path / "menu.py").write_text(MENU)
    pane = private_tmux("-x", "60", "-y", "12", f"{sys.executable} {tmp_path / 'menu.py'}")
    monkeypatch.setattr(tmux, "pane_pid", lambda p: tmux.find_pane(p).pid)
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0.05)  # a real menu redraws in its time
    parsed = {"pane_id": pane, "question": {}}
    def reparse():  # the watcher's parse records the picker as it is drawn now
        screen = tmux.capture_pane(pane, mark_dim=True)
        parsed["question"]["picker"] = picker_digest(screen, "Remove it?")

    dropped = []
    server.app.state.watcher = SimpleNamespace(
        request_reparse=lambda p: None, states=[parsed],
        drop_question=lambda *a: dropped.append(a))
    client = TestClient(server.app)

    def screen_until(text):
        def shown():
            return tmux.capture_pane(pane, lines=0)
        return until(lambda: text in (now := shown()) and now, shown)

    def send(keys, prompt="Remove it?"):
        body = {"keys": keys, "enter": False, "literal": False, "prompt": prompt,
                "picker": parsed["question"]["picker"]}
        return client.post(f"/api/panes/{pane}/send", json=body)

    screen_until(" ❯ No")
    reparse()
    assert send("Down", prompt="Remove that?").status_code == 409  # another picker's
    moved = send("Down")
    assert moved.status_code == 200
    screen_until(" ❯ Yes")
    # The screen moved since the frame the step was read off: nothing goes, not even
    # the select a walk would press here, until it is reread.
    refused = send("Enter")
    assert refused.status_code == 409
    assert "changed" in refused.json()["detail"]
    # /send read the screen its key made back: the next step is held to that, no parse.
    assert moved.json()["picker"] != parsed["question"]["picker"]
    parsed["question"]["picker"] = moved.json()["picker"]
    assert not dropped  # a move leaves the question up
    assert send("Enter").status_code == 200
    assert "SELECTED Yes" in screen_until("SELECTED")
    # Answered and erased: the card drops it with no parse.
    assert dropped == [(pane, "Remove it?")]


def test_ascii_numbered_picker_is_drivable():
    screen = "Choose a palette:\n > 1. Forest\n   2. Ocean\n\n ↑/↓ Navigate · enter Select"
    result = classify(
        Pane("demo", "0", "agy", "0", "%0", "agy", "demo"), screen,
        lambda s, t: {"tool": "antigravity", "question": {
            "prompt": "Choose a palette:", "answer_style": "cursor",
            "options": ["Forest", "Ocean"], "selected": 0, "keymap": {"select": "Enter"},
        }},
    )
    question = result["question"]
    assert question["answer_style"] == "cursor"
    assert question["selected"] == 0
    assert question["picker"] == picker_digest(screen, "Choose a palette:")
    assert question["keymap"]["select"] == "Enter"


# A boxed setup menu (invented wording): a tag after the pointer row's label, and a
# description under every row.
TAGGED = """┌──────────────────────────────────────┐
│ Choose a Greenhouse                  │
│                                      │
│ › Glass House with Heating New       │
│   Warm all year, for tender plants   │
│                                      │
│   Poly Tunnel                        │
│   Cheap cover for the veg beds       │
│                                      │
│   Cold Frame                         │
│   Hardens seedlings off in spring    │
└──────────────────────────────────────┘"""


def test_a_tagged_pointer_row_is_the_models_selected_option():
    asked, rows = "Choose a Greenhouse", ["Glass House with Heating", "Poly Tunnel", "Cold Frame"]
    assert _cursor(TAGGED, asked, rows, 0)["picker"] == _seen(TAGGED, asked)


# Highlights drawn with no prompt glyph (invented wording): a radio dot under a ◆ prompt
# row, and an arrow.
RADIO = """  ▸ shell
    command: touch beacon.txt

◆  May the helper ring the bell?
│  ○ Ring (ring it once)
│  ● Ring always
│  ○ Leave it
└"""
ARROW = """────────────────────
 Ring the bell?
   Yes
 → No
 ↑↓ navigate  enter select
────────────────────"""
BELL = ["Ring", "Ring always", "Leave it"]


@pytest.mark.parametrize(("screen", "prompt", "options", "selected"), [
    (RADIO, "May the helper ring the bell?", BELL, 1),
    (ARROW, "Ring the bell?", ["Yes", "No"], 1),
    (ARROW.replace("   Yes\n → No", " → 1. Yes\n   2. No"), "Ring the bell?", ["Yes", "No"], 0),
])
def test_a_models_index_on_a_marked_picker_lets_the_walk_send(
        monkeypatch, sent, screen, prompt, options, selected):
    question = _cursor(screen, prompt, options, selected)
    assert question["selected"] == selected
    assert question["picker"] == _seen(screen, prompt)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: f"{tmux.VISIBLE_SCREEN}\n{screen}")
    server.app.state.watcher = SimpleNamespace(request_reparse=lambda p: None, states=[])
    body = {"keys": "Down", "enter": False, "literal": False,
            "prompt": question["prompt"], "picker": question["picker"]}
    assert TestClient(server.app).post(f"/api/panes/{PANE.id}/send", json=body).status_code == 200
    assert any("Down" in args for args in sent)


def test_a_marked_walk_is_held_to_the_command_above_its_prompt():
    prompt = "May the helper ring the bell?"
    assert picker_digest(RADIO, prompt) != picker_digest(RADIO.replace("touch", "rm"), prompt)
    ruled = ARROW.replace("\n", "\n $ preview chimes\n", 1)
    footer = ARROW + "\nRing the bell? · Enter to select"  # its closing rule is no top edge
    assert picker_digest(footer, "Ring the bell?") != picker_digest(
        footer.replace("   Yes\n → No", " → Yes\n   No"), "Ring the bell?")
    # The prompt on two rows: which heads the live dialog is unknown, so the whole screen
    # counts, a timer above either edge included.
    for twice in ("✻ Busy (59s)\n" + footer, "✻ Busy (59s)\n────\nRing the bell?\n" + ARROW):
        assert picker_digest(twice, "Ring the bell?") != picker_digest(
            twice.replace("59s", "1m 0s"), "Ring the bell?")
    assert picker_digest(ruled, "Ring the bell?") != picker_digest(
        ruled.replace("preview", "delete"), "Ring the bell?")
