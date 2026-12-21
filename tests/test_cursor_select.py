"""A cursor picker's highlight is read off the screen, not trusted from the model: the
parse's `selected` is grounded on the last ❯/› row, and /send takes a walk's key only
while the picker hashes as it did in the frame the step was computed from. The
end-to-end case drives a fake digitless No/Yes menu (the shape of Claude Code's
artifact-delete prompt) in a private tmux server reached only by its own -L socket,
never $TMUX, and closes it by the pane id it created."""

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import server, tmux
from openbus.classify import classify, highlighted_row, picker_digest, picker_read, tagged_row
from openbus.tmux import Pane

# A user turn that starts with the target's own word, above a box highlighting No.
SCREEN = """❯ Yes, please remove it.

● Remove(widget "Demo")

────────────────────
 Permanently remove "Demo"?

 ❯ No
   Yes

 Esc to cancel · Tab to amend"""

TABS = "Settings  Status   Config   Usage   Stats"
PANEL = f"""▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔ ◐ medium · /effort ▔
   {TABS}

   ╭──────────────────────╮
   │ ⌕ Search settings…   │
   ╰──────────────────────╯

   ❯ Auto-compact                true
     Thinking mode               true
     Thinking can't be turned off for Opus 5.5
     Theme                       Auto (match terminal) ›

   Type to filter · Enter/↓ to select · ↑ to tabs · Esc to clear"""

PANE = Pane("work", "0", "claude", "0", "%0", "claude", "t", "/home/x/proj")


def test_highlighted_row_reads_the_pointer_row_below_the_prompt():
    no_yes = ["No", "Yes"]
    assert highlighted_row(SCREEN, 'Permanently remove "Demo"?', no_yes) == "No"
    box = "│ Which color?   │\n│ ❯ ○ Red        │\n│   ○ Green      │"
    assert highlighted_row(box, "Which color?", ["Red", "Green"]) == "Red"
    assert highlighted_row("Effort?\n› 2. Medium\n  3. High", "Effort?", ["Medium"]) == "Medium"
    # No glyph under the prompt: the ❯ turn above it is history, not the cursor.
    assert highlighted_row("❯ Yes\nProceed?\n  No\n  Yes", "Proceed?", no_yes) is None
    assert highlighted_row(SCREEN, "Some other prompt?", no_yes) is None
    assert highlighted_row(SCREEN, "  ", no_yes) is None  # no prompt is no anchor
    # A picker that has closed: the live input box below it is not its highlight.
    closed = "Proceed?\n  No\n  Yes\n────────\n❯ Yes\n────────"
    assert highlighted_row(closed, "Proceed?", no_yes) is None
    # A search box between the prompt and the list is not the widget's edge, and a row
    # names its option ahead of a value column (Claude Code's /resume and /config).
    names = ["Auto-compact", "Thinking mode"]
    assert highlighted_row(PANEL, "Search settings…", names) == "Auto-compact"
    resume = PANEL.replace(TABS, "Resume session")
    assert highlighted_row(resume, "Resume session", names) == "Auto-compact"
    # A label's own double space is kept: only the whole label, or the label then a gap.
    title, pick = "Fix  login bug", "Pick?\n❯ Fix  login bug"
    assert highlighted_row(pick, "Pick?", [title]) == title
    assert highlighted_row(pick, "Pick?", ["Fix", title]) == title  # the row exactly first
    # The prompt's words again inside its own widget (an option, a footer) are not its anchor.
    assert highlighted_row("Pick?\n❯ No\n  Pick?", "Pick?", no_yes) == "No"
    old = "Pick?\n❯ Yes\n────────\nPick?\n  No\n  Yes"  # an earlier widget's match is history
    assert highlighted_row(old, "Pick?", no_yes) is None
    # The prompt is a whole row: a longer one heads a different picker.
    assert highlighted_row("Pick a target?\n❯ No", "Pick", no_yes) is None
    # A picker above a later one (or above the input box) is history, not the live widget.
    stacked = "│ Old?   │\n│ ❯ No   │\n╰───────╯\n│ New?   │\n│ ❯ Keep │\n╰───────╯"
    assert highlighted_row(stacked, "Old?", no_yes) is None
    assert highlighted_row(stacked, "New?", ["Keep"]) == "Keep"
    # A description after a separator ("Pro plan · Billed monthly"), wrapped to a bare "·"
    # in a narrow pane, is not part of the option; more words of a longer label are.
    plans = "Choose a plan:\n\n❯ 1. Pro plan ·\n     Billed monthly\n  2. Team plan · Shared"
    assert highlighted_row(plans, "Choose a plan:", ["Pro plan", "Team plan"]) == "Pro plan"
    # The model may also join each description into its option: the wrapped row is its start.
    joined = ["Pro plan · Billed monthly", "Team plan · Shared"]
    assert highlighted_row(plans, "Choose a plan:", joined) == joined[0]
    assert highlighted_row("Go?\n❯ Yes", "Go?", ["Yes please", "Yes"]) == "Yes"
    # Cut mid-description, the row still shows its separator; with none on the row, a
    # longer label is never inferred from a shorter row.
    cut = "Choose a plan:\n❯ Pro plan · Billed\n   monthly"
    assert highlighted_row(cut, "Choose a plan:", joined) == joined[0]
    assert highlighted_row("Go?\n❯ Yes", "Go?", ["Yes please", "No"]) is None
    assert highlighted_row(plans, "Choose a plan:", ["Pro plan Plus", "Team plan"]) is None
    # A stepper row's arrow-less option is an exact match, so it wins over a prefix of it.
    stepper = "Go?\n❯ Wait ‹ 30s ›"
    assert highlighted_row(stepper, "Go?", ["Start", "Wait", "Wait 30s"]) == "Wait 30s"
    # Beside a value column, the row could be either: it names neither.
    column = "Go?\n❯ Wait ‹ 30s ›  timeout"
    assert highlighted_row(column, "Go?", ["Start", "Wait", "Wait 30s"]) is None
    assert highlighted_row("Go?\n❯ Yes please", "Go?", ["Yes", "No"]) is None
    # Only a row that opens with a frame loses a closing bar; a label's own bar is kept.
    assert highlighted_row("Pick?\n❯ Fix │", "Pick?", ["Fix │"]) == "Fix │"
    assert highlighted_row("│ Pick?   │\n│ ❯ a │   │", "Pick?", ["a │"]) == "a │"


def test_classify_overrides_a_misread_anchor():
    misread = {"tool": "claude", "question": {
        "prompt": 'Permanently remove "Demo"?', "answer_style": "cursor",
        "options": ["No", "Yes"], "selected": 1,
        "keymap": {"next": "Down", "prev": "Up", "select": "Enter"},
    }}
    result = classify(PANE, f"{tmux.VISIBLE_SCREEN}\n{SCREEN}", lambda s, t: misread)
    assert result["question"]["selected"] == 0  # grounded off the screen
    assert result["question"]["picker"] == picker_digest(SCREEN, 'Permanently remove "Demo"?')
    # A colour-only highlight hashes alike whichever row it is on: no walk is held to it.
    plain = SCREEN.replace(" ❯ No", "   No")
    result = classify(PANE, f"{tmux.VISIBLE_SCREEN}\n{plain}", lambda s, t: misread)
    assert "picker" not in result["question"]


# A stepper row (invented wording, Claude Code's shape): its value sits between ←/→ arrows
# the option leaves out, and the footer adds ←/→ to the usual ↑/↓ and enter.
STEPPER = """────────────────────
 Lower the timeout?

   Shorter waits fail faster, and retry more often.

   Want a 30s timeout instead? Switch back any time.

   ❯ Keep default (2m)
     Timeout at ‹ 30s › per call

   ↑/↓ choose · ←/→ change length · enter confirm · esc not now"""


def test_a_stepper_row_is_read_as_its_option():
    """Either row of a stepper picker grounds the highlight, so a walk can drive it."""
    asked, rows = "Want a 30s timeout instead?", ["Keep default (2m)", "Timeout at 30s per call"]
    on = STEPPER.replace("❯ Keep", "  Keep").replace("  Timeout at", "❯ Timeout at")
    def model(system, text):
        return {"tool": "claude", "question": {"prompt": asked, "answer_style": "cursor",
                "options": rows, "keymap": {"next": "Down", "prev": "Up", "select": "Enter"}}}
    for screen, at in ((STEPPER, 0), (on, 1)):
        question = classify(PANE, f"{tmux.VISIBLE_SCREEN}\n{screen}", model)["question"]
        assert (question["selected"], question["picker"]) == (at, picker_digest(screen, asked))
    # Literal arrows in a label stay literal: the row as drawn names its own option.
    literal = ["Keep default (2m)", "Timeout at ‹ 30s › per call", rows[1]]
    assert highlighted_row(on, asked, literal) == literal[1]


def test_a_picker_digest_changes_with_anything_drawn_from_its_prompt_down():
    """What /send holds a walk's keys to: the parse's own record of the picker."""
    wait = "Delay?\n❯ Wait 30s\n  Now"
    assert picker_digest(wait, "Delay?") == picker_digest("old output\n" + wait, "Delay?")
    assert picker_digest(wait, "Delay?") != picker_digest(wait.replace("30s", "60s"), "Delay?")
    # A replacement drawn with a colour highlight (no glyph) below the old picker.
    assert picker_digest(wait, "Delay?") != picker_digest(wait + "\nNew?\n  Red", "Delay?")
    assert picker_digest(wait, "Other?") is None
    # A generic prompt approves whatever its widget shows above it: that is part of it,
    # and the conversation above the widget's edge is not.
    asked = "Do you want to proceed?"
    dialog = SCREEN.replace('Permanently remove "Demo"?', asked)
    other = dialog.replace("────────────────────", "────────────────────\n rm -rf build")
    assert picker_digest(dialog, asked) != picker_digest(other, asked)
    long = dialog.replace("────────────────────", "────────────────────" + "\n echo step" * 20)
    assert picker_digest(long, asked) != picker_digest(long.replace("echo", "rm -rf"), asked)
    # A command's own rule-like row is indented: the dialog's edge is still the one above.
    ruled = dialog.replace("────────────────────", "────────────────────\n cat x\n   ─────")
    assert picker_digest(ruled, asked) != picker_digest(ruled.replace("cat x", "rm -rf"), asked)
    above = dialog.replace("remove it", "drop it")  # a user turn above the widget's edge
    assert picker_digest(dialog, asked) == picker_digest(above, asked)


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
    assert highlighted_row(RESUME, "Resume session", SESSIONS) == SESSIONS[0]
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
    for asked in (sentence, "Accessing workspace:"):
        assert highlighted_row(TRUST, asked, rows) == rows[0]
    assert picker_digest(TRUST, sentence) == picker_digest(TRUST, "Accessing workspace:")
    misread = {"tool": "claude", "question": {
        "prompt": sentence, "answer_style": "cursor", "options": rows, "selected": 1,
        "keymap": {"next": "Down", "prev": "Up", "select": "Enter"}}}
    question = classify(PANE, f"{tmux.VISIBLE_SCREEN}\n{TRUST}", lambda s, t: misread)["question"]
    assert question["selected"] == 0
    assert question["picker"] == picker_digest(TRUST, sentence)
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
    assert highlighted_row(TABBED, asked, rows) == rows[0]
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
        "prompt": asked, "answer_style": "cursor", "options": rows, "keymap": keymap}}
    text = f"{tmux.VISIBLE_SCREEN}\n{CODEX_TRUST}"
    question = classify(CODEX_PANE, text, lambda s, t: model)["question"]
    assert question["answer_style"] == "cursor" and question["keymap"] == keymap
    assert question["selected"] == 0
    assert question["picker"] == picker_digest(CODEX_TRUST, asked)


def test_a_menu_answer_the_screen_ignores_is_reported(monkeypatch):
    # A digit-taking box that ignored this one anyway (a stuck or busy TUI).
    screens = [CODEX_TRUST.replace("enter continue · esc back", "Press enter to confirm")]
    sent, reparsed = [], []
    monkeypatch.setattr(tmux, "find_pane", lambda p: CODEX_PANE)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: screens[-1])
    monkeypatch.setattr(tmux, "at_password_prompt", lambda p: False)
    monkeypatch.setattr(tmux, "_run", lambda args, *a, **k: sent.append(args) or "")
    monkeypatch.setattr(server, "claim_question", lambda *a: None)
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)
    server.app.state.watcher = SimpleNamespace(request_reparse=reparsed.append,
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


def test_a_walk_down_a_counted_picker_is_sent(monkeypatch):
    sent, reparsed = [], []
    monkeypatch.setattr(tmux, "find_pane", lambda p: PANE)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: f"{tmux.VISIBLE_SCREEN}\n{RESUME}")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda p: False)
    monkeypatch.setattr(tmux, "_run", lambda args, *a, **k: sent.append(args) or "")
    server.app.state.watcher = SimpleNamespace(request_reparse=reparsed.append, states=[])
    read = {"tool": "claude", "question": {
        "prompt": "Resume session (1 of 12)", "answer_style": "cursor", "options": SESSIONS,
        "selected": 1, "keymap": {"next": "Down", "prev": "Up", "select": "Enter"}}}
    question = classify(PANE, tmux.capture_pane(PANE.id), lambda s, t: read)["question"]
    assert question["selected"] == 0  # off the screen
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



@pytest.mark.parametrize("alternate_layout", [False, True])
def test_quoted_rows_distinguish_duplicate_titles(monkeypatch, alternate_layout):
    sample = Path(__file__).resolve().parents[1] / (
        "research/eval/samples/333_codex_resume_duplicate_titles.json"
    )
    second = json.loads(sample.read_text())["capture"]
    first = second.replace("  › 2d", "    2d").replace("    2d", "  › 2d", 1)
    if alternate_layout:
        first = first.replace("  › ", "  > ").replace("ago      ●", "ago  | saved |")
        second = second.replace("  › ", "  > ").replace("ago      ●", "ago  | saved |")
    options = ["Sort garden seeds", "Sort garden seeds", "Repair the greenhouse"]

    def question(screen, rows, selected, quotes=None):
        if quotes is None:
            quotes = [line.strip() for line in screen.splitlines() if "ago" in line]
        read = {"tool": "codex", "question": {"prompt": "Resume a previous session",
                "answer_style": "cursor", "options": options, "selected": 0}}
        reread = {"options": rows, "selected": selected, "rows": quotes}
        calls = iter((read, reread))
        return classify(CODEX_PANE, screen, lambda *_: next(calls))["question"]

    before = question(first, options, 0)
    after = question(second, options, 1)
    assert (before["selected"], after["selected"]) == (0, 1)
    assert before["picker"] != after["picker"]
    assert before["picker_layout"] == after["picker_layout"]
    quotes = [line.strip() for line in second.splitlines() if "ago" in line]
    assert "picker" not in question(second, options[1:], 0, quotes[1:])  # the reread omitted a row
    assert "picker" not in question(second, options[::-1], 1)  # the model reordered labels
    assert "picker" not in question(second, options, 0)  # the model miscounted the cursor
    assert "picker" not in question(second, options, 1, ["fabricated"] * 3)

    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: second)
    body = server.SendBody(keys="Down", prompt=before["prompt"], picker=before["picker"])
    readback = server._picker_after(CODEX_PANE.id, body)
    assert (readback["picker"], readback["layout"], readback["line"]) == (
        after["picker"], before["picker_layout"], before["picker_line"] + 1,
    )


def test_a_counted_pickers_layout_survives_a_move():
    first = picker_read("Resume session (1 of 2)\n  › Sow basil\n    Sow basil", "Resume session")
    second = picker_read("Resume session (2 of 2)\n    Sow basil\n  › Sow basil", "Resume session")
    assert first.digest != second.digest
    assert first.position.layout == second.position.layout
    assert second.position.line == first.position.line + 1


def test_quoted_picker_rows_preserve_whitespace_inside_labels():
    prompt = "Resume a previous session"
    screen = f"{prompt}\n  › Saved | Sow basil\n    Saved | Sow  basil"
    rows = ["› Saved | Sow basil", "Saved | Sow  basil"]

    def question(options):
        answers = iter((
            {"tool": "codex", "question": {"prompt": prompt, "answer_style": "cursor",
                                           "options": options}},
            {"options": options, "rows": rows, "selected": 0},
        ))
        return classify(CODEX_PANE, screen, lambda *_: next(answers))["question"]

    assert question(["Sow basil", "Sow  basil"]).get("picker")
    assert "picker" not in question(["Sow  basil", "Sow basil"])


def test_unambiguous_highlight_keeps_the_picker_when_other_titles_repeat():
    screen = ("Resume a previous session\n  › Sort garden seeds\n"
              "    Water seedlings\n    Water seedlings")
    response = {"tool": "codex", "question": {
        "prompt": "Resume a previous session", "answer_style": "cursor",
        "options": ["Sort garden seeds", "Water seedlings", "Water seedlings"],
    }}
    rows = [line.strip() for line in screen.splitlines()[1:]]

    def read(reread):
        answers = iter([response, reread])
        return classify(CODEX_PANE, screen, lambda *_: next(answers))

    unquoted = read({})  # an unquotable reread keeps the highlight's own grounding
    assert unquoted["question"]["selected"] == 0 and "parse_ok" not in unquoted
    assert unquoted["question"].get("picker") and "picker_layout" not in unquoted["question"]
    # A tap on either repeated title needs the rows bound to the screen from the start.
    bound = read({"options": response["question"]["options"], "rows": rows, "selected": 0})
    assert bound["question"]["picker_layout"]
    assert read(None)["parse_ok"] is False  # a failed call is retried, not retired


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


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_a_step_goes_only_to_the_screen_it_was_read_off(tmp_path, monkeypatch):
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    socket = f"tmuxrc-cursor-{uuid.uuid4().hex[:12]}"

    def run(args, stdin=None):
        return subprocess.run(["tmux", "-f", "/dev/null", "-L", socket, *args], input=stdin,
                              env=env, text=True, capture_output=True, check=True).stdout

    (tmp_path / "menu.py").write_text(MENU)
    pane = run(["new-session", "-d", "-x", "60", "-y", "12", "-P", "-F", "#{pane_id}",
                f"{sys.executable} {tmp_path / 'menu.py'}"]).strip()
    try:
        monkeypatch.setattr(tmux, "_run", run)
        monkeypatch.setattr(tmux, "pane_pid", lambda p: tmux.find_pane(p).pid)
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
            for _ in range(100):
                if text in (shown := tmux.capture_pane(pane, lines=0)):
                    return shown
                time.sleep(0.05)
            raise AssertionError(shown)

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
        assert moved.json()["row"] == "Yes"
        parsed["question"]["picker"] = moved.json()["picker"]
        assert not dropped  # a move leaves the question up
        assert send("Enter").status_code == 200
        assert "SELECTED Yes" in screen_until("SELECTED")
        # Answered and erased: the card drops it with no parse.
        assert dropped == [(pane, "Remove it?")]
    finally:
        subprocess.run(["tmux", "-L", socket, "kill-pane", "-t", pane], env=env,
                       check=False, capture_output=True)


def test_ascii_numbered_picker_is_drivable():
    screen = "Choose a palette:\n > 1. Forest\n   2. Ocean\n\n ↑/↓ Navigate · enter Select"
    result = classify(
        Pane("demo", "0", "agy", "0", "%0", "agy", "demo"), screen,
        lambda s, t: {"tool": "antigravity", "question": {
            "prompt": "Choose a palette:", "answer_style": "cursor",
            "options": ["Forest", "Ocean"], "keymap": {"select": "Enter"},
        }},
    )
    question = result["question"]
    assert question["answer_style"] == "cursor"
    assert question["selected"] == 0
    assert question["picker"] == picker_digest(screen, "Choose a palette:")
    assert question["keymap"]["select"] == "Enter"
    moved = screen.replace(" > 1. Forest", "   1. Forest").replace("   2. Ocean", " > 2. Ocean")
    assert highlighted_row(moved, "Choose a palette:", ["Forest", "Ocean"]) == "Ocean"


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
    assert highlighted_row(TAGGED, asked, rows) is None  # the tag is more words
    assert tagged_row(TAGGED, asked, rows, 0) == rows[0]  # the model's reading of them
    assert tagged_row(TAGGED, asked, rows, 1) is None  # the screen disagrees
    assert tagged_row(TAGGED, asked, ["Glass House", *rows], 1) is None  # two open it
    assert tagged_row(TAGGED, asked, [*rows, rows[0]], 0) is None  # a repeated title
    column = "Go?\n❯ Wait ‹ 30s ›  timeout"  # the row that highlighted_row finds ambiguous
    assert tagged_row(column, "Go?", ["Start", "Wait", "Wait 30s"], 1) is None
    wrapped = "Go?\n❯ Wait ‹ 30s › ·"  # and one it finds ambiguous with a cut description
    assert tagged_row(wrapped, "Go?", ["Wait", "Wait 30s · timeout"], 0) is None
    split = "Go?\n❯ Use Local Endpoint\n  ○ Use Local"  # a row of its own may be the option
    assert tagged_row(split, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    numbered = "Go?\n❯ 1. Use Local Endpoint\n     Local Endpoint connects\n  2. Use Local"
    assert tagged_row(numbered, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    padded = "Go?\n❯ 1.  Plan New\n  2.\tManual"  # any gap after a row number
    assert tagged_row(padded, "Go?", ["Plan", "Manual"], 0) == "Plan"
    decorated = ("Go?\n❯ 1. Use Local Endpoint\n     Local Endpoint connects\n"
                 "  2.  Use Local  · offline")
    assert tagged_row(decorated, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    colon = decorated.replace("  Use Local  · offline", "Use Local: offline")
    assert tagged_row(colon, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    mixed = "Go?\n❯ 1. Use Local Endpoint\n  2. Local Endpoint\n  ○ Use Local"
    assert tagged_row(mixed, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    dashed = "Go?\n❯ 1. Use Local Endpoint\n  2. Use Local—offline\n  3. Local Endpoint"
    assert tagged_row(dashed, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    unnumbered = "Go?\n❯ Use Local Endpoint\n    Local Endpoint connects\n  Use Local—offline"
    assert tagged_row(unnumbered, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    badged = unnumbered.replace("Use Local—offline", "[offline] Use Local")
    assert tagged_row(badged, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    planet = "Go?\n❯ Plan New\n    Pick a plan\n  Planet"  # a longer word is no mention
    assert tagged_row(planet, "Go?", ["Plan", "Planet"], 0) == "Plan"
    cpp = "Go?\n❯ C++ With Unsafe Extensions\n  C++17\n  Cancel"
    assert tagged_row(cpp, "Go?", ["C++", "Cancel"], 0) is None
    versions = "Go?\n❯ 1. C++ New\n     Fast\n  2. C++17"  # exactly another option
    assert tagged_row(versions, "Go?", ["C++", "C++17"], 0) == "C++"
    tagged = "Go?\n❯ 1. Use Local Endpoint\n  2. Use Local New"  # its option may carry a tag
    assert tagged_row(tagged, "Go?", ["Use Local", "Use Local New"], 0) is None
    for other in ("Use Local: offline", "[offline] Use Local"):
        quoted = tagged.replace("Use Local New", other)
        assert tagged_row(quoted, "Go?", ["Use Local", other], 0) is None
    spaced = unnumbered.replace("Use Local—offline", "Use  Local")
    assert tagged_row(spaced, "Go?", ["Use Local", "Local Endpoint"], 0) is None
    cut = "Go?\n❯ 1. Plan New\n     Billed by the seat, see section\n     2.\n  2. Manual"
    assert tagged_row(cut, "Go?", ["Plan", "Manual"], 0) == "Plan"  # "2." alone is no row
    assert tagged_row("Go?\n❯ Read/write access\n  Cancel", "Go?", ["Read", "Cancel"], 0) is None
    shared = "Go?\n❯ Plan New\n    Pick a plan\n  Manual\n    By hand\n  Manual Setup"
    assert tagged_row(shared, "Go?", ["Plan", "Manual", "Manual Setup"], 0) == "Plan"
    # A description that opens with a label could be a row: unread, never misread.
    echoed = TAGGED.replace("Warm all year, for tender plants", "Glass House with Heating is")
    assert tagged_row(echoed, asked, rows, 0) is None

    def read(selected):
        model = {"tool": "qwen", "question": {
            "prompt": asked, "answer_style": "cursor", "options": rows, "selected": selected,
            "keymap": {"next": "Down", "prev": "Up", "select": "Enter", "search": False}}}
        return classify(PANE, f"{tmux.VISIBLE_SCREEN}\n{TAGGED}", lambda s, t: model)["question"]

    assert read(0)["picker"] == picker_digest(TAGGED, asked)
    assert "picker" not in read(2)


# Highlights drawn with no prompt glyph (invented wording): a radio dot under a ◆ prompt
# row, and an arrow. The model's index is used only where that mark alone confirms it.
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


def _marked_question(screen, prompt, options, selected):
    model = {"tool": "unknown", "question": {
        "prompt": prompt, "answer_style": "cursor", "options": options, "selected": selected,
        "keymap": {"next": "Down", "prev": "Up", "select": "Enter"}}}
    return classify(PANE, f"{tmux.VISIBLE_SCREEN}\n{screen}", lambda s, t: model)["question"]


@pytest.mark.parametrize(("screen", "prompt", "options", "selected"), [
    (RADIO, "May the helper ring the bell?", BELL, 1),
    (ARROW, "Ring the bell?", ["Yes", "No"], 1),
    (ARROW.replace("   Yes\n → No", " → 1. Yes\n   2. No"), "Ring the bell?", ["Yes", "No"], 0),
    (ARROW.replace("   Yes\n → No", "│ → Yes │\n│   No  │"), "Ring the bell?", ["Yes", "No"], 0),
    (ARROW.replace("   Yes\n → No", " → 1 hour\n   2 hours"), "Ring the bell?",
     ["1 hour", "2 hours"], 0),
    (ARROW.replace("   Yes\n → No", " → 1. 1 hour\n   2. 2 hours"), "Ring the bell?",
     ["1 hour", "2 hours"], 0),
    (ARROW.replace("   Yes\n → No", " → ١. Yes\n   ٢. No"), "Ring the bell?", ["Yes", "No"], 0),
    (ARROW.replace("   Yes\n → No", " → -1 hour\n   2 hours"), "Ring the bell?",
     ["-1 hour", "2 hours"], 0),
])
def test_a_mark_that_confirms_the_models_index_lets_the_walk_send(monkeypatch, screen, prompt,
                                                                   options, selected):
    question = _marked_question(screen, prompt, options, selected)
    assert question["selected"] == selected
    assert question["picker"] == picker_digest(f"{tmux.VISIBLE_SCREEN}\n{screen}", prompt)
    sent = []
    monkeypatch.setattr(tmux, "find_pane", lambda p: PANE)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: f"{tmux.VISIBLE_SCREEN}\n{screen}")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda p: False)
    monkeypatch.setattr(tmux, "_run", lambda args, *a, **k: sent.append(args) or "")
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)
    server.app.state.watcher = SimpleNamespace(request_reparse=lambda p: None, states=[])
    body = {"keys": "Down", "enter": False, "literal": False,
            "prompt": question["prompt"], "picker": question["picker"]}
    assert TestClient(server.app).post(f"/api/panes/{PANE.id}/send", json=body).status_code == 200
    assert any("Down" in args for args in sent)


@pytest.mark.parametrize(("screen", "options", "selected"), [
    (RADIO, BELL, 0),                                     # the index disagrees with the mark
    (RADIO.replace("○ Leave", "● Leave"), BELL, 1),       # two rows marked
    (RADIO.replace("●", "○"), BELL, 1),                   # no mark: a colour-only highlight
    (RADIO.replace("○ Leave it\n", ""), BELL[:2], 1),     # two rows, two marks: either may be it
    (RADIO.replace("│  ○ Ring (ring it once)\n", ""), BELL, 1),  # an option with no row
    (RADIO, ["Ring always", "Ring", "Leave it"], 1),     # the options in another order
    (f"{RADIO}\n◆  Mute it?\n│  ● Mute\n│  ○ Keep\n└", BELL, 1),  # a later picker's below
    (RADIO.replace("│  ●", "│→ ●") + "\n◆  Mute it?\n│  ○ Mute\n│→ ● Keep\n└",
     BELL, 1),                                            # with a mark of two parts too
    # A decimal is no row number: "5 hours" is not the row "1.5 hours".
    (RADIO.replace("○ Ring (ring it once)", "○ 1.5 hours"), ["5 hours", *BELL[1:]], 1),
    # A sign is the label's, not a mark: "1 hour" is not the row "-1 hour".
    (RADIO.replace("● Ring always", "● -1 hour"), [BELL[0], "1 hour", BELL[2]], 1),
    # Every option on one row, the highlight in colour alone (Crush's permission box).
    (RADIO.replace("│  ○ Ring (ring it once)\n│  ● Ring always\n│  ○ Leave it",
                   "│     Ring      Ring always      Leave it"), BELL, 0),
])
def test_an_unconfirmed_index_gets_no_picker(screen, options, selected):
    question = _marked_question(screen, "May the helper ring the bell?", options, selected)
    assert "picker" not in question


def test_a_marked_walk_is_held_to_the_command_above_its_prompt():
    prompt = "May the helper ring the bell?"
    assert picker_digest(RADIO, prompt) != picker_digest(RADIO.replace("touch", "rm"), prompt)
    # A rule between the command and the prompt is no dialog edge a mark can vouch for.
    ruled = "$ preview chimes\n" + ARROW
    assert picker_digest(ruled, "Ring the bell?") != picker_digest(
        ruled.replace("preview", "delete"), "Ring the bell?")


# Colour-only pickers (invented wording, the shape Crush/Kilo draw): no glyph, radio or
# arrow marks the row, only a background or inverse video. Marked capture encodes that
# highlight as ⟪hl⟫ so the parser reads the selected row deterministically.
def _marked_capture(raw: str) -> str:
    return tmux._ANSI.sub(
        "", tmux._mark_placeholder(tmux._mark_dim(tmux._materialize_links(raw)))
    )


COLOR_GATE = " Which gate?\n   Open\n\x1b[7m   Hold\n\x1b[0m   Close\n"
COLOR_CELLS = " Which bell?\n   Ring      \x1b[48;5;62mRing always\x1b[0m      Leave it\n"


def _style_question(raw: str, prompt: str, options: list[str], selected=None):
    model = {"tool": "claude", "question": {
        "prompt": prompt, "answer_style": "cursor", "options": options,
        "selected": selected, "keymap": {"next": "Down", "prev": "Up", "select": "Enter"}}}
    text = f"{tmux.VISIBLE_SCREEN}\n{_marked_capture(raw)}"
    return classify(PANE, text, lambda s, t: model)["question"]


def test_a_colour_highlight_fills_the_selected_row_and_grounds_the_digest():
    prompt = "Which gate?"
    marked = _marked_capture(COLOR_GATE)
    for selected in (None, 0, 2):
        question = _style_question(COLOR_GATE, prompt, ["Open", "Hold", "Close"], selected)
        assert question["selected"] == 1
        assert question["picker"] == picker_digest(f"{tmux.VISIBLE_SCREEN}\n{marked}", prompt)
    assert "\x1b" not in marked and tmux.HL_OPEN in marked
    # A moved colour highlight changes the digest, so a walk's key is refused on the old
    # screen instead of landing on whatever row the widget had highlighted meanwhile.
    moved_raw = " Which gate?\n   Open\n   Hold\n\x1b[7m   Close\n\x1b[0m"
    moved = _style_question(moved_raw, prompt, ["Open", "Hold", "Close"])
    assert moved["selected"] == 2
    assert moved["picker"] != question["picker"]
    assert (picker_digest(f"{tmux.VISIBLE_SCREEN}\n{_marked_capture(moved_raw)}", prompt)
            != picker_digest(f"{tmux.VISIBLE_SCREEN}\n{marked}", prompt))
    # The plain phone view is unchanged: highlight markers are stripped.
    assert tmux.strip_dim(marked) == " Which gate?\n   Open\n   Hold\n   Close\n"


def test_a_colour_highlight_in_a_one_row_picker_picks_its_cell():
    prompt, rows = "Which bell?", ["Ring", "Ring always", "Leave it"]
    question = _style_question(COLOR_CELLS, prompt, rows)
    assert question["selected"] == 1
    assert question["picker"] == picker_digest(
        f"{tmux.VISIBLE_SCREEN}\n{_marked_capture(COLOR_CELLS)}", prompt)
    other_raw = COLOR_CELLS.replace("\x1b[48;5;62mRing always\x1b[0m", "Ring always").replace(
        "Leave it", "\x1b[44mLeave it\x1b[0m")
    other = _style_question(other_raw, prompt, rows)
    assert other["selected"] == 2
    assert other["picker"] != question["picker"]


def test_glyph_and_colour_evidence_must_agree():
    prompt, rows = "Which gate?", ["Open", "Hold", "Close"]
    conflict = " Which gate?\n ❯ Open\n\x1b[7m   Hold\n\x1b[0m   Close\n"
    assert "picker" not in _style_question(conflict, prompt, rows, 0)
    agree = " Which gate?\n   Open\n ❯ \x1b[7mHold\x1b[0m\n   Close\n"
    question = _style_question(agree, prompt, rows, 1)
    assert question["selected"] == 1
    assert question["picker"] == picker_digest(
        f"{tmux.VISIBLE_SCREEN}\n{_marked_capture(agree)}", prompt)


def test_ambiguous_colour_highlight_gets_no_picker():
    prompt, rows = "Which gate?", ["Open", "Hold", "Close"]
    two_rows = " Which gate?\n\x1b[7m   Open\n   Hold\n\x1b[0m   Close\n"
    assert "picker" not in _style_question(two_rows, prompt, rows, 1)
    # The whole list shares one background fill: no row stands out.
    filled = " Which gate?\n\x1b[44m   Open\n   Hold\n   Close\n\x1b[0m"
    assert "picker" not in _style_question(filled, prompt, rows, 1)
    # A highlighted prose line naming an option's words is not an option row.
    prose = " Which gate?\n\x1b[7m   Hold the latch\x1b[0m\n   Open\n   Hold\n   Close\n"
    assert "picker" not in _style_question(prose, prompt, rows, 1)


def test_a_style_grounded_walk_sends_to_the_screen_it_was_read_off(monkeypatch):
    prompt, rows = "Which gate?", ["Open", "Hold", "Close"]
    marked = _marked_capture(COLOR_GATE)
    question = _style_question(COLOR_GATE, prompt, rows)
    sent = []
    monkeypatch.setattr(tmux, "find_pane", lambda p: PANE)
    monkeypatch.setattr(tmux, "capture_pane",
                        lambda *a, **k: f"{tmux.VISIBLE_SCREEN}\n{marked}")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda p: False)
    monkeypatch.setattr(tmux, "_run", lambda args, *a, **k: sent.append(args) or "")
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)
    server.app.state.watcher = SimpleNamespace(request_reparse=lambda p: None, states=[])
    client = TestClient(server.app)

    def send(picker, key="Down"):
        body = {"keys": key, "enter": False, "literal": False,
                "prompt": question["prompt"], "picker": picker}
        return client.post(f"/api/panes/{PANE.id}/send", json=body)

    assert send(question["picker"]).status_code == 200
    assert any("Down" in args for args in sent)
    # A step computed from another highlight (the picker moved) is refused unsent.
    assert send("an earlier highlight").status_code == 409


COLOR_MENU = """
import sys, time, tty
rows, at = ["No", "Yes"], 0
tty.setraw(0)
def draw():
    lines = []
    for i, row in enumerate(rows):
        text = f"   {row}"
        lines.append(f"\\x1b[7m{text}\\x1b[0m" if i == at else text)
    sys.stdout.write("\\x1b[H\\x1b[2J Remove the crate?\\r\\n" + "\\r\\n".join(lines))
    sys.stdout.flush()
draw()
while (key := sys.stdin.read(1)) != "\\r":
    if key == "\\x1b":
        at = min(max(at + {"B": 1, "A": -1}.get(sys.stdin.read(2)[-1], 0), 0), 1)
        draw()
sys.stdout.write(f"\\x1b[H\\x1b[2JSELECTED {rows[at]}\\r\\n")
sys.stdout.flush()
time.sleep(30)
"""


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_a_colour_only_picker_is_walked_on_a_real_tmux_screen(tmp_path, monkeypatch):
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    socket = f"tmuxrc-color-{uuid.uuid4().hex[:12]}"

    def run(args, stdin=None):
        return subprocess.run(["tmux", "-f", "/dev/null", "-L", socket, *args], input=stdin,
                              env=env, text=True, capture_output=True, check=True).stdout

    (tmp_path / "menu.py").write_text(COLOR_MENU)
    pane = run(["new-session", "-d", "-x", "60", "-y", "12", "-P", "-F", "#{pane_id}",
                f"{sys.executable} {tmp_path / 'menu.py'}"]).strip()
    try:
        monkeypatch.setattr(tmux, "_run", run)
        server.app.state.watcher = SimpleNamespace(
            request_reparse=lambda p: None, states=[], pane_birth=lambda p: None,
            drop_question=lambda *a: None)

        def screen_until(text):
            for _ in range(100):
                if text in (shown := tmux.capture_pane(pane, lines=0)):
                    return shown
                time.sleep(0.05)
            raise AssertionError(shown)

        screen_until("   No")
        marked = tmux.capture_pane(pane, lines=0, mark_dim=True)
        assert tmux.HL_OPEN in marked and "❯" not in tmux.strip_dim(marked)
        def model():
            return {"tool": "unknown", "question": {
                "prompt": "Remove the crate?", "answer_style": "cursor",
                "options": ["No", "Yes"], "selected": None,
                "keymap": {"next": "Down", "prev": "Up", "select": "Enter"}}}
        pane_obj = tmux.find_pane(pane)
        first = classify(pane_obj, f"{tmux.VISIBLE_SCREEN}\n{marked}", lambda s, t: model())
        question = first["question"]
        assert question["selected"] == 0 and question["picker"]
        client = TestClient(server.app)

        def send(picker, keys):
            body = {"keys": keys, "enter": False, "literal": False,
                    "prompt": question["prompt"], "picker": picker}
            return client.post(f"/api/panes/{pane}/send", json=body)

        moved = send(question["picker"], "Down")
        assert moved.status_code == 200
        screen_until("   Yes")
        new_marked = tmux.capture_pane(pane, lines=0, mark_dim=True)
        second = classify(pane_obj, f"{tmux.VISIBLE_SCREEN}\n{new_marked}",
                          lambda s, t: model())["question"]
        assert second["selected"] == 1
        assert second["picker"] != question["picker"]
        # The digest /send read back after the move is the next frame's digest.
        assert moved.json()["picker"] == second["picker"]
        assert send(moved.json()["picker"], "Enter").status_code == 200
        assert "SELECTED Yes" in screen_until("SELECTED")
    finally:
        subprocess.run(["tmux", "-L", socket, "kill-pane", "-t", pane], env=env,
                       check=False, capture_output=True)
