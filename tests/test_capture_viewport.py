import time

import pytest

from openbus import classify, tmux


def _until(cond, tries=100):
    """Poll `cond` for up to 2s: the pane's shell runs on its own clock."""
    for _ in range(tries):
        if cond():
            return
        time.sleep(0.02)


def _wait_for_prompt(run, pane):
    """new-session returns before the pane's shell is up: tmux 3.6 (Ubuntu 26.04) does its
    systemd scope setup before chdir and exec (tmux issue 4719, fixed in 3.7), so keys sent
    at once are echoed by the tty ahead of the prompt and `1` lands on the prompt's row."""
    _until(lambda: run(["capture-pane", "-p", "-t", pane]).rstrip().endswith("$"))


def test_real_tmux_history_boundary(tmp_path, monkeypatch):
    import shutil
    import subprocess

    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    socket = str(tmp_path / "capture.sock")

    def run(args):
        return subprocess.check_output(["tmux", "-S", socket, *args], text=True)

    try:
        pane = run(["new-session", "-d", "-P", "-F", "#{pane_id}",
                    "-x", "80", "-y", "10", "sh"]).strip()
        monkeypatch.setattr(tmux, "_run", run)
        _wait_for_prompt(run, pane)
        run(["send-keys", "-t", pane, "seq 1 30", "Enter"])
        _until(lambda: int(run(["display-message", "-p", "-t", pane, "#{history_size}"])) > 1)
        text = tmux.capture_pane(pane, mark_dim=True)
        history, visible = text.split(tmux.VISIBLE_SCREEN)
        assert "\n1\n" in history
        assert "\n30\n" in visible
        run(["clear-history", "-t", pane])
        cleared = tmux.capture_pane(pane, mark_dim=True)
        parts = cleared.split(tmux.VISIBLE_SCREEN)
        assert len(parts) in (1, 2)
        if len(parts) == 2:
            assert not parts[0].strip()
        assert "\n1\n" not in cleared
        assert "\n30\n" in parts[-1]
        # Terminal controls cannot become stored cells even when the pane writes
        # the complete framed token. Only the capture nonce becomes a boundary.
        run(["send-keys", "-t", pane, r"printf '\036[visible screen]\037\n'", "Enter"])
        _until(lambda: "\n[visible screen]\n" in tmux.capture_pane(pane, mark_dim=True))
        text = tmux.capture_pane(pane, mark_dim=True)
        assert "\n[visible screen]\n" in text
        assert text.count(tmux.VISIBLE_SCREEN) == 1
        assert not text.endswith("\n")  # the cursor is on the shell prompt's row
        run(["send-keys", "-t", pane, "echo done; sleep 9", "Enter"])
        _until(lambda: tmux.capture_pane(pane, mark_dim=True).endswith("\ndone\n"))
        text = tmux.capture_pane(pane, mark_dim=True)
        assert text.endswith("\ndone\n")  # one empty row: the cursor, below the output
    finally:
        subprocess.run(["tmux", "-S", socket, "kill-server"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _prints(screen):
    """A fake tmux for the classifier capture of a pane with no history: `screen` follows
    the nonce."""
    return lambda args: f"0\n{args[19]}\n{screen}"


def test_classifier_capture_splits_before_wrapping(monkeypatch):
    calls = []

    def run(args):
        calls.append(args)
        return f"7\nold menu\n{args[19]}\n› \x1b[2mAsk a question\x1b[0m\n\n-2 80\n"

    monkeypatch.setattr(tmux, "_run", run)
    text = tmux.capture_pane("%12", mark_dim=True)
    assert len(calls[0][19]) == 32 and all(c in "0123456789abcdef" for c in calls[0][19])
    assert calls == [[
        "display-message", "-p", "-t", "%12", "#{history_size}",
        ";", "capture-pane", "-p", "-J", "-e", "-t", "%12", "-S", "-200", "-E", "-1",
        ";", "display-message", "-p", calls[0][19],
        ";", "capture-pane", "-p", "-J", "-e", "-t", "%12", "-S", "0",
        ";", "display-message", "-p", "-t", "%12",
        "#{e|-|:#{cursor_y},#{pane_height}} #{pane_width} #{alternate_on}",
    ]]
    assert text == f"old menu\n{tmux.VISIBLE_SCREEN}\n› ⟪placeholder⟫Ask a question⟪/placeholder⟫"
    assert tmux.strip_dim(text) == "old menu\n› Ask a question"


def test_phone_capture_does_not_add_boundary(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux, "_run", lambda args: calls.append(args) or "plain\n")
    assert tmux.capture_pane("%1") == "plain"
    assert ";" not in calls[0]


def test_bootstrap_capture_uses_its_history_budget(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux, "_run", lambda args: calls.append(args) or f"0\n{args[19]}\n-1 80\n")
    tmux.capture_pane("%1", lines=800, mark_dim=True)
    assert calls[0][12:16] == ["-S", "-800", "-E", "-1"]


def test_printed_boundary_label_is_preserved():
    text = f"history\n{tmux.VISIBLE_SCREEN}\n[visible screen]\ncurrent output"
    assert tmux.strip_dim(text) == "history\n[visible screen]\ncurrent output"
    assert tmux.strip_dim(tmux.VISIBLE_SCREEN) == ""
    assert tmux.strip_dim("history\n" + tmux.VISIBLE_SCREEN) == "history\n"


@pytest.mark.parametrize(("screen", "cursor", "want"), [
    ("Ok? (y) \n\n", -2, "Ok? (y) "),  # the cursor on the prompt's row
    ("Ok? (y) \nworking\n\n", -1, "Ok? (y) \nworking\n"),  # on a blank row below output
    ("box\n\n\x1b[2mfooter\x1b[0m\n", -2, "box\n\n⟪dim⟫footer⟪/dim⟫"),  # above a footer
])
def test_classifier_capture_ends_on_a_blank_cursor_row(monkeypatch, screen, cursor, want):
    monkeypatch.setattr(tmux, "_run", _prints(f"{screen}{cursor} 80\n"))
    assert tmux.capture_pane("%1", mark_dim=True) == f"{tmux.VISIBLE_SCREEN}\n{want}"


def _tall_screen() -> list[str]:
    """A 500-row agent window: an answered question near the top, a long run of later
    output, the current idle prompt, then blank rows to the window's bottom."""
    old = ["Which color should the banner use?", "  1. Teal", "  2. Amber", "❯ 1",
           "Painting the banner teal."]
    work = [f"step {i}" for i in range(300)]
    return ["earlier turn", *old, *work, "Done: banner is teal.", "❯ ", *[""] * 188]


def test_tall_screen_keeps_only_its_bottom_rows_visible(monkeypatch):
    rows = _tall_screen()
    monkeypatch.setattr(tmux, "_run", _prints("\n".join(rows) + "\n-188 80\n"))
    history, visible = tmux.capture_pane("%1", mark_dim=True).split(tmux.VISIBLE_SCREEN)
    assert visible.strip("\n").split("\n") == rows[-188 - tmux.VIEWPORT_ROWS:-188]
    assert visible.endswith("\n")  # the cursor row below the prompt still counts
    # Every row above is still sent, as history, whatever the history budget.
    assert history.rstrip("\n").split("\n") == rows[:-188 - tmux.VIEWPORT_ROWS]


def test_tall_screen_old_question_is_off_the_gated_screen(monkeypatch):
    rows = _tall_screen()
    monkeypatch.setattr(tmux, "_run", _prints("\n".join(rows) + "\n-188 80\n"))
    text = tmux.capture_pane("%1", mark_dim=True)
    assert "Which color should the banner use?" in text  # the model still reads it, as history
    assert "Which color should the banner use?" not in classify._visible(text)
    assert classify.screen_offers(["Painting the banner teal."], text) == []
    assert classify.screen_offers(["Done: banner is teal."], text) == ["Done: banner is teal."]


def test_blank_rows_above_a_pinned_input_box_keep_the_reply_visible(monkeypatch):
    # Claude Code pins its input box to a tall window's bottom: the note it just wrote to
    # paste elsewhere sits above 200 empty rows, and is still the screen, so still copyable.
    note = ("Thanks for spotting the stale cache, Priya! The nightly job now clears it "
            "first, so tomorrow's report should load in seconds.")
    rows = [*[f"step {i}" for i in range(50)], "● Here's a note you can send to Priya:", "",
            "  \x1b[2m▎ \x1b[0mThanks for spotting the stale cache, Priya! The nightly job",
            "  \x1b[2m▎ \x1b[0mnow clears it first, so tomorrow's report should load in seconds.",
            *[""] * 200, "─" * 80, "❯ ", "─" * 80, "  ⏵⏵ auto mode on"]
    monkeypatch.setattr(tmux, "_run", _prints("\n".join(rows) + "\n-3 80\n"))
    text = tmux.capture_pane("%1", mark_dim=True)
    pane = tmux.Pane("work", "0", "bash", "0", "%1", "claude", "t", "/home/x")
    result = classify.classify(pane, text, lambda system, user: {
        "activity": "idle", "copyables": [{"label": "Note to Priya", "text": note}]})
    assert result["copyables"] == [{"label": "Note to Priya", "text": note}]


def test_wrapped_output_counts_its_physical_rows(monkeypatch):
    # -J joins each 200-cell line from the three 80-cell rows it wrapped across.
    rows = ["Which color?", *[f"{i:03} " + "x" * 196 for i in range(100)], "❯ "]
    monkeypatch.setattr(tmux, "_run", _prints("\n".join(rows) + "\n-1 80\n"))
    history, visible = tmux.capture_pane("%1", mark_dim=True).split(tmux.VISIBLE_SCREEN)
    assert "Which color?" in history
    assert visible.strip("\n").split("\n") == rows[-51:]  # 50 x 3 rows: the top straddles


def test_short_screen_is_unchanged(monkeypatch):
    out = "1\nold\n{}\na\n\n" + "\n" * 300 + "-300 80\n"
    monkeypatch.setattr(tmux, "_run", lambda args: out.format(args[19]))
    assert tmux.capture_pane("%1", mark_dim=True) == f"old\n{tmux.VISIBLE_SCREEN}\na\n"


def test_blank_runs_reach_the_model_as_one_blank_row(monkeypatch):
    # A short conversation in a tall window: the input box sits far below the reply.
    box = ["─" * 20, "❯ ", "─" * 20, "  ⏵⏵ auto mode on"]
    screen = ["Shipped the fix.", "", "", "Want a test too?", *[""] * 160, *box]
    def run(alt):
        rows = "\n".join(screen)
        monkeypatch.setattr(tmux, "_run", lambda args: f"{args[9]}\n{rows}\n-3 80 {alt}\n")
        return tmux.capture_pane("%1", mark_dim=True)
    text = run(1)  # a full-screen app, as the phone's keptRows squeezes it
    assert tmux.strip_dim(text) == "\n".join(["Shipped the fix.", "", "Want a test too?", "", *box])
    assert tmux.strip_dim(run(0)) == "\n".join(screen)  # a shell's rows stay as printed
    assert classify.claude_mode(classify._visible(text)) == "auto mode"


def _model_reads(monkeypatch, out: int, draft: str = "", wide: int = 0) -> tuple[str, list[str]]:
    """A tall window's capture of a command streaming `out` rows, padded to `wide`
    cells, under an older turn's dim tool output, with `draft` in the input box, and what
    classify sends the model for it (with itself as prior)."""
    dim = [f"\x1b[2mtool row {i}" for i in range(400)]
    rows = [*dim[:-1], dim[-1] + "\x1b[0m", "❯ run the tests", "● Bash(pytest -q)",
            *[f"out {i}".ljust(wide, "x") for i in range(out)], "", "─" * 40, f"❯ {draft}"]
    monkeypatch.setattr(tmux, "_run", _prints("\n".join(rows) + "\n-1 80\n"))
    text = tmux.capture_pane("%1", mark_dim=True)
    sent = []
    pane = tmux.Pane("work", "0", "bash", "0", "%1", "claude", "t", "/home/x")
    classify.classify(pane, text, lambda system, user: sent.append(user) or {"activity": "idle"},
                      prior=[text])
    return text, sent


@pytest.mark.parametrize(("out", "wide", "first"), [(140, 0, 344), (48, 200, 348)])
def test_model_reads_the_screen_and_only_the_history_that_fits(monkeypatch, out, wide, first):
    # The turn begun on the viewport: the viewport goes whole, history keeps its last
    # HISTORY_ROWS rows, and a dim run the cut lands in is reopened. Output that wraps fills
    # the viewport with fewer captured lines, and buys no more history.
    text, sent = _model_reads(monkeypatch, out, wide=wide)
    view, (_, screen) = tmux.llm_view(text), text.split(tmux.VISIBLE_SCREEN)
    assert view.count(tmux.VISIBLE_SCREEN) == 1 and view.endswith(screen)
    history = view.split(tmux.VISIBLE_SCREEN)[0].split("\n")
    assert sum(map(bool, map(str.strip, history))) == tmux.HISTORY_ROWS
    assert view.startswith(tmux.DIM_OPEN + f"tool row {first}\n")
    assert sent[0].count(f"tool row {first}\n") == 2  # prior too
    assert f"tool row {first - 1}\n" not in sent[0]
    panel = f"{tmux.SIDE_PANEL}\nfiles\n{tmux.VISIBLE_SCREEN}"  # goes whole, like the screen
    assert panel in tmux.llm_view(text.replace(tmux.VISIBLE_SCREEN, panel))
    rows = [f"h{i}" for i in range(tmux.HISTORY_ROWS)]  # a marker-only row is not a row of ink
    marked = "\n".join([tmux.DIM_OPEN, *rows, tmux.DIM_CLOSE + tmux.VISIBLE_SCREEN, "s"])
    assert tmux.llm_view(marked) == marked
    plain = tmux.strip_dim(text)[-2000:]  # no boundary: all of it is the screen
    assert tmux.llm_view(plain) == plain


def test_model_reads_the_opening_of_the_current_turn(monkeypatch):
    # The turn's prompt scrolled into history: its first TURN_ROWS rows go, unmarked, above
    # the cut, and the middle of its output and the older turn do not. A draft in the input
    # box changes nothing.
    opening = "❯ run the tests\n● Bash(pytest -q)\n" + "".join(f"out {i}\n" for i in range(18))
    for draft in ("", "next, fix the flaky one"):
        _, sent = _model_reads(monkeypatch, 300, draft)
        assert sent[0].count(opening) == 2 and sent[0].count("\nout 18\n") == 0
        assert "tool row" not in sent[0]


def test_turn_opening_keeps_its_marks_from_the_row_the_user_sent():
    # A dim run that begins in the opening and goes on past it, its close on a blank screen
    # row: the opening starts at the request, is closed where it is cut, and the rows after
    # the gap are reopened. A slice wholly inside a run is opened in it too.
    dim, undim = tmux.DIM_OPEN, tmux.DIM_CLOSE
    head = ["❯ run the tests", f"{dim}queued: push it", *[f"out {i}" for i in range(300)]]
    screen = [f"row {i}" for i in range(150)]
    view = classify._model_view("\n".join([*head, tmux.VISIBLE_SCREEN, undim, *screen]))
    assert view.startswith(f"❯ run the tests\n{dim}queued: push it\nout 0\n")
    assert f"\nout 17{undim}\n{dim}out 250\n" in view  # the last HISTORY_ROWS
    assert view.count(dim) == view.count(undim) == 2
    assert tmux._balanced(f"{dim}a\n", "b") == f"{dim}b{undim}"
    head[2:2] = [undim]  # a close alone on a history row is no ink either
    view = classify._model_view("\n".join([*head, tmux.VISIBLE_SCREEN, *screen]))
    assert view.startswith(f"❯ run the tests\n{dim}queued: push it\n{undim}\nout 0\n")


def test_real_tall_pane_moves_its_top_rows_into_history(tmp_path, monkeypatch):
    import shutil
    import subprocess

    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    socket = str(tmp_path / "tall.sock")

    def run(args):
        return subprocess.check_output(["tmux", "-S", socket, *args], text=True)

    try:
        pane = run(["new-session", "-d", "-P", "-F", "#{pane_id}",
                    "-x", "80", "-y", "400", "sh"]).strip()
        monkeypatch.setattr(tmux, "_run", run)
        _wait_for_prompt(run, pane)
        run(["send-keys", "-t", pane, "seq 1 300", "Enter"])
        _until(lambda: "\n300\n" in tmux.capture_live(pane)[0])
        history, visible = tmux.capture_pane(pane, mark_dim=True).split(tmux.VISIBLE_SCREEN)
        assert "\n1\n" in history and "\n1\n" not in visible
        assert "\n300\n" in visible
        assert len(visible.strip("\n").split("\n")) == tmux.VIEWPORT_ROWS
        assert "\n1\n" in tmux.capture_live(pane)[0]  # the live view is whole
    finally:
        subprocess.run(["tmux", "-S", socket, "kill-server"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
