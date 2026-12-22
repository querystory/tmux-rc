"""Fit width (openbus/fit.py): a viewed lone pane's window takes the phone's width, and keeps
it until a terminal attaches or the phone unticks the toggle. Our own resize is not activity.

Runs a REAL tmux on a private socket (TMUXRC_TMUX_SOCKET), never the developer's server.
Cleanup kills that socket's panes and nothing else."""

import os
import shutil
import signal
import subprocess
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
from openbus import fit, watcher
from openbus import tmux as T

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


@pytest.fixture
def pane(monkeypatch):
    name = f"fit-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", name)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(fit, "_resized", {})
    yield T._run(["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "s", "-x", "200",
                  "-y", "50", "sleep 60"]).strip()
    for p in T._run(["list-panes", "-a", "-F", "#{pane_id}"]).split():  # no kill-server
        subprocess.run(["tmux", "-L", name, "kill-pane", "-t", p], check=False)


def size(pane):
    return T._run(["display-message", "-p", "-t", pane,
                   "#{window_width}x#{window_height} #{@tmuxrc-fit}"]).rstrip("\n")


def local_window_size(pane):
    return T._run(["show-options", "-wqv", "-t", pane, "window-size"]).strip()


def test_fits_width_only_and_keeps_it(pane):
    assert fit.view(pane, 52) is False  # nothing attached
    assert size(pane) == "52x50 52"  # height untouched: scrollback is capture's
    fit.view(pane, 52)  # an unchanged report changes nothing
    assert size(pane) == "52x50 52"


def test_clamps_to_a_usable_width(pane):
    fit.view(pane, 12)
    assert size(pane).startswith(f"{fit.MIN_COLS}x")


def test_split_window_is_left_alone_unless_the_pane_is_zoomed(pane):
    hidden = T._run(["split-window", "-d", "-P", "-F", "#{pane_id}", "-t", pane,
                     "sleep 60"]).strip()
    fit.view(pane, 60)
    assert size(pane) == "200x50 "
    T._run(["resize-pane", "-Z", "-t", pane])
    fit.view(hidden, 60)  # the zoomed pane fills the window, not this one
    assert size(pane) == "200x50 "
    fit.view(pane, 60)
    assert size(pane).startswith("60x")


@contextmanager
def attached(session):
    """A desktop terminal on `session`: a control-mode client, stopped by its own PID."""
    client = subprocess.Popen(["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "-C", "attach",
                               "-t", session], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    try:
        while T._run(["display-message", "-p", "-t", session,
                      "#{session_attached}"]).strip() == "0":
            pass
        yield
    finally:
        client.terminate()
        client.wait()


def restored(pane):
    return size(pane).endswith(" ") and not size(pane).startswith("60x") \
        and local_window_size(pane) == ""  # inherits window-size again, not stuck manual


@pytest.mark.parametrize("session", ["s", "grouped"])  # or a session sharing the window
def test_attached_terminal_needs_the_toggle(pane, session):
    if session != "s":
        T._run(["new-session", "-d", "-t", "s", "-s", session])
    with attached(session):
        assert fit.view(pane, 60) is True
        assert size(pane) == "200x50 "
        fit.view(pane, 60, force=True)
        assert size(pane) == "60x50 60!"
        fit.release_attached(T.list_panes())  # forced: the watcher leaves it
        fit.view(pane, 0)  # nor does a give-back racing a fresh force, read under the lock
        assert size(pane) == "60x50 60!"
        fit.view(pane, 60)  # unticked: given back
        assert restored(pane)


def test_a_terminal_nobody_has_used_lately_does_not_count(pane, monkeypatch):
    """A desk terminal left attached for days must not hold the window at its size."""
    fit.view(pane, 60, mode="tall", rows=300)
    with attached("s"):
        monkeypatch.setattr(fit, "ACTIVE_CLIENT_SECONDS", -60)  # its last use is now "old"
        fit.release_attached(T.list_panes())
        assert size(pane) == "60x300 60x300"  # not given back
        assert fit.view(pane, 70, mode="tall", rows=300) is False  # and it still fits
        assert size(pane) == "70x300 70x300"


def test_in_use_counts_only_recent_clients(monkeypatch):
    monkeypatch.setattr(fit.time, "time", lambda: 10_000.0)
    recent, stale = 10_000 - 60, 10_000 - fit.ACTIVE_CLIENT_SECONDS - 1
    assert fit._in_use(f"{recent} desk,{stale} old desk,") == {"desk"}
    assert fit._in_use("") == set()


def test_a_terminal_attaching_gets_the_window_back(pane):
    fit.view(pane, 60)
    fit.release_attached(T.list_panes())  # nobody attached: kept
    assert size(pane) == "60x50 60"
    with attached("s"):
        fit.release_attached(T.list_panes())
        assert restored(pane)


def test_a_manual_resize_is_never_fought(pane):
    fit.view(pane, 60)
    T._run(["resize-window", "-x", "120", "-t", pane])
    fit.view(pane, 60)  # theirs now: mark dropped, size kept
    assert size(pane) == "120x50 "
    fit.view(pane, 60)  # and the size they set stays put
    assert size(pane) == "120x50 "
    with attached("s"):
        fit.view(pane, 60)
        assert size(pane) == "120x50 "


def test_a_window_size_the_user_chose_is_never_overwritten(pane):
    fit.view(pane, 60)
    T._run(["set-option", "-w", "-t", pane, "window-size", "largest"])  # same width
    with attached("s"):
        fit.view(pane, 60, force=True)  # neither a forced fit...
        fit.release_attached(T.list_panes())  # ...nor a give-back touches their policy
        assert local_window_size(pane) == "largest"
        assert size(pane).endswith(" ")  # and the window is no longer ours


def test_tall_sets_the_height_and_width_only_gives_it_back(pane):
    fit.view(pane, 60, mode="tall", rows=300)
    assert size(pane) == "60x300 60x300"
    fit.view(pane, 60, mode="width")  # back to width only: the height goes back first
    assert size(pane) == "60x50 60"


def test_auto_is_tall_only_on_the_alternate_screen(pane):
    fit.view(pane, 60, mode="auto", rows=300)  # `sleep`: no alternate screen
    assert size(pane) == "60x50 60"
    full = T._run(["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "s:",
                   "tput smcup; sleep 60"]).strip()  # a full-screen app, as Claude Code is
    while T._run(["display-message", "-p", "-t", full, "#{alternate_on}"]).strip() != "1":
        pass
    fit.view(full, 60, mode="auto", rows=300)
    assert size(full) == "60x300 60x300"


def test_a_height_the_user_changed_is_theirs(pane):
    fit.view(pane, 60, mode="tall", rows=300)
    T._run(["resize-window", "-y", "100", "-t", pane])
    fit.view(pane, 60, mode="tall", rows=300)
    assert size(pane) == "60x100 "


def test_off_for_the_pane_gives_it_back(pane):
    fit.view(pane, 60, mode="tall", rows=300)
    fit.view(pane, 60, mode="off")  # the default being Off changes nothing...
    assert size(pane) == "60x300 60x300"
    fit.view(pane, 60, force=True, mode="off")  # ...Off picked for this pane gives it back
    assert restored(pane) and size(pane).startswith("200x50")


def test_endpoint_audits(pane, monkeypatch):
    audits = []
    monkeypatch.setattr(S, "_audit", lambda _r, action, pane_id, detail="", outcome="ok":
                        audits.append((action, detail, outcome)))
    client = TestClient(S.app)
    assert client.post(f"/api/panes/{pane}/fit", json={"cols": 70}).json() == {"attached": False}
    assert size(pane) == "70x50 70"
    assert client.post("/api/panes/%25999/fit", json={"cols": 70}).status_code == 404
    detail = "cols=70 force=False mode=width rows=0"
    assert audits == [("fit", detail, "ok"), ("fit", detail, "error: tmux rc 1")]


@pytest.fixture
def app(pane, monkeypatch, tmp_path):
    """An app alone in its window that lays out at the window's width, as agent TUIs do (a
    rule as wide as the screen, text folded to it), redraws on resize, and prints something
    new on SIGUSR1. Yields a watcher on it, counting parses."""
    script = tmp_path / "app.sh"
    script.write_text(
        "draw() { clear; printf '\u2500%.0s' $(seq $(tput cols)); echo;"
        " echo 'the release ships on thursday once the checkout service passes its load"
        " test and the docs are published' | fold -s -w $(tput cols); }\n"
        "trap draw WINCH; trap 'echo Ship it now?' USR1; draw\n"
        "while :; do sleep 1 & wait $!; done\n")
    tui = T._run(["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "s:",
                  f"bash {script}"]).strip()
    T._run(["kill-pane", "-t", pane])  # the app's window alone
    parses = []
    real = watcher.classify
    monkeypatch.setattr(watcher, "classify", lambda *a, **k: (
        parses.append(1), {**real(*a, **k), "parse_ok": True})[1])
    w = watcher.Watcher(target=None, use_llm=False, history=None)

    def screen():
        return T._run(["capture-pane", "-p", "-t", tui])

    def tick():
        w._tick()
        return next(s for s in w.states if s["pane_id"] == tui)

    while "release" not in screen():
        pass
    tick()
    return SimpleNamespace(id=tui, screen=screen, tick=tick, parses=parses, w=w)


def resize_and_wait(app, cols):
    fit.view(app.id, cols)
    while len(app.screen().split("\n")[0]) != cols:  # redrawn at the new width
        pass


def test_our_resize_is_not_activity(app, monkeypatch):
    """No new parse, and the idle clock runs on (the list doesn't reorder it to "now")."""
    before = app.tick()["last_activity_at"]
    offered = []  # offers read off the screen: never off one held mid-redraw
    real = watcher.screen_offers
    monkeypatch.setattr(watcher, "screen_offers", lambda *a: offered.append(1) or real(*a))
    held = (app.w._seen_fp[app.id], app.w._prev_fp[app.id])
    app.w._state[app.id].update(input_below=2, input_row="gone")  # counted at the old width
    resize_and_wait(app, 50)
    assert app.tick()["last_activity_at"] == before  # mid-redraw: excused
    assert not offered
    # ...by holding the last reading, so no checkpoint can file the old card under the new
    # screen (a restart mid-redraw parses what it finds).
    assert (app.w._seen_fp[app.id], app.w._prev_fp[app.id]) == held
    time.sleep(fit.REDRAW_SECONDS)
    state = app.tick()  # settled: the same content, reflowed
    assert (len(app.parses), len(app.w.snapshots[app.id])) == (1, 1)
    assert state["last_activity_at"] == before
    assert "input_below" not in state  # counted again: its row is not on screen
    deck = watcher.Watcher._deck_fp
    assert deck([state]) != deck([{**state, "input_below": 2}])
    T._run(["resize-window", "-x", "60", "-t", app.id])  # not ours: the app's own change
    while len(app.screen().split("\n")[0]) != 60:
        pass
    app.tick()
    assert len(app.parses) == 2


def test_something_new_during_the_redraw_is_still_read(app):
    before = app.tick()["last_activity_at"]
    resize_and_wait(app, 50)
    app.tick()  # mid-redraw: excused
    os.kill(int(T._run(["display-message", "-p", "-t", app.id, "#{pane_pid}"])), signal.SIGUSR1)
    while "Ship it now?" not in app.screen():
        pass
    app.tick()  # still inside the redraw window: excused too
    time.sleep(fit.REDRAW_SECONDS)
    state = app.tick()  # settled, and not just a reflow of what was last read
    assert len(app.parses) == 2
    assert state["last_activity_at"] > before


def test_a_fit_before_the_first_look_is_read_as_usual(pane, monkeypatch):
    fit.view(pane, 50)
    w = watcher.Watcher(target=None, use_llm=False, history=None)
    w._tick()  # no card yet: the screen is parsed and snapshotted like any other
    assert len(w.snapshots[pane]) == 1


@pytest.mark.parametrize("via", ["s", "grouped"])  # or only a group sibling is attached
def test_target_mode_gives_a_window_back_too(pane, via):
    if via != "s":
        T._run(["new-session", "-d", "-t", "s", "-s", via])
    fit.view(pane, 60)
    with attached(via):
        watcher.Watcher(target="s:0", use_llm=False, history=None)._tick()
        assert restored(pane)


def test_only_a_size_change_arms_the_redraw_hook(pane):
    fit.view(pane, 200)  # already that wide: marked, nothing redraws
    assert size(pane) == "200x50 200"
    assert pane not in fit._resized
    with attached("s"):  # given back to the size it already has: nothing redraws either
        fit.release_attached(T.list_panes())
        assert restored(pane) and size(pane).startswith("200x50")
        assert pane not in fit._resized


def test_a_look_finished_before_the_resize_leaves_the_token(pane, monkeypatch):
    before = time.monotonic()
    fit.view(pane, 60)
    assert fit.just_resized(pane, before) == ""  # the old screen: the token waits
    assert fit.just_resized(pane, time.monotonic()) == "redraw"  # maybe half drawn
    monkeypatch.setattr(fit, "REDRAW_SECONDS", 0)
    assert fit.just_resized(pane, time.monotonic()) == "settled"  # spends it
    assert fit.just_resized(pane, time.monotonic()) == ""  # the next change is the app's


def test_a_second_resize_cannot_hide_the_first_redraw(pane):
    fit.view(pane, 60)
    looked = time.monotonic()  # a look that caught the first redraw...
    fit.view(pane, 70)  # ...before a second resize landed
    assert fit.just_resized(pane, looked) == "redraw"


def test_a_later_resize_gets_its_own_redraw_time(pane, monkeypatch):
    monkeypatch.setattr(fit, "REDRAW_SECONDS", 0.5)
    fit.view(pane, 60)
    time.sleep(0.4)
    fit.view(pane, 70)  # its redraw starts now, not with the first one's
    time.sleep(0.2)  # the first redraw's time is up; the second's is not
    assert fit.just_resized(pane, time.monotonic()) == "redraw"


def test_the_hook_is_spent_on_the_next_look_even_if_nothing_moved(pane, monkeypatch):
    fit.view(pane, 60)  # `sleep` draws nothing, so later looks see no change
    monkeypatch.setattr(fit, "REDRAW_SECONDS", 0)
    watcher.Watcher(target=None, use_llm=False, history=None)._tick()
    assert pane not in fit._resized


def test_reflow_key_ignores_layout_not_content():
    wide = "\u256d\u2500\u2500\u2500\u2500\u256e\nthe release ships on thursday\n"
    narrow = "\u256d\u2500\u256e\nthe release\nships on\nthursday\n"
    assert fit.reflow_key(wide) == fit.reflow_key(narrow)
    assert fit.reflow_key(narrow) != fit.reflow_key(narrow + "Ship it now?")


def test_answer_key_collapses_wraps_and_rules_but_not_a_row_s_own_text():
    """A menu's answer token survives a reflow, but never confuses two commands that differ
    only in their own spacing or a literal box-drawing glyph."""
    def menu(cmd, rule=40, wrap=False):
        tail = "allow in this\n    conversation" if wrap else "allow in this conversation"
        return f"{'\u2500' * rule}\n   {cmd}\n> 1. Yes\n  2. Yes, and always {tail}\n"
    key = fit.answer_key
    assert key(menu("rm -- 'draft backup'")) == key(menu("rm -- 'draft backup'", 120, wrap=True))
    assert key(menu("rm -- 'draft  backup'")) != key(menu("rm -- 'draft backup'"))
    assert key(menu("rm -- 'draft\u2500backup'")) != key(menu("rm -- 'draft backup'"))
    assert key(menu("ls a b")) != key(menu("ls ab"))
    # A command's own rule row is content: dropping it changes the key, its length does not.
    heredoc = "cat > notes <<EOF\n    \u2500\u2500\u2500\n    EOF"
    assert key(menu(heredoc)) != key(menu(heredoc.replace("    \u2500\u2500\u2500\n", "")))
    assert key(menu(heredoc)) == key(menu(heredoc.replace("\u2500" * 3, "\u2500" * 9), 90))
    # Block glyphs are payload, never a rule: a heredoc writing `███` is not one writing `░░░`.
    bar = "cat > bar <<EOF\n    {}\n    EOF"
    assert key(menu(bar.format("\u2588" * 3))) != key(menu(bar.format("\u2591" * 3)))
    assert key(menu(bar.format("\u2500" * 3))) != key(menu(bar.format("\u2550" * 3)))
    # Only a horizontal run is a rule: a row of vertical glyphs keeps its count.
    assert key(menu(bar.format("\u2502\u2502\u2503\u2503"))) \
        != key(menu(bar.format("\u2502\u2503")))
    # Claude's `▔` dialog edge is redrawn at each width too; a `▔` row below it is payload.
    edge = "{}\n Switch model?\n\u276f 1. Yes\n  2. No"
    assert key(edge.format("\u2594" * 40)) == key(edge.format("\u2594" * 90))
    assert key(f"{'\u2500' * 9}\n\u2594\u2594\n1. Yes") != key(f"{'\u2500' * 9}\n\u2594\n1. Yes")


def test_answer_key_ignores_a_box_s_gutters_and_padding_at_any_width():
    """Claude's permission box pads every row to its right edge, and a wrapped prompt
    repeats its left gutter on each row: neither is the menu's content."""
    def box(width, lines):
        inner = width - 4
        rows = [f"\u2502 {line.ljust(inner)} \u2502" for line in lines]
        # No `╰` bottom: question_rows hands over the rows down to the last option.
        return "\n".join([f"\u256d{'\u2500' * (width - 2)}\u256e", *rows])
    body = ["Bash command", "", "  make lint", "", "Do you want to proceed?",
            "\u276f 1. Yes", "  2. No"]
    key = fit.answer_key
    assert key(box(40, body)) == key(box(90, body))
    assert key(box(40, body)) != key(box(90, [r.replace("lint", "test") for r in body]))
    # Only a box's own padding goes: a command's literal edge glyph is content.
    assert key("   rm -- draft\u2502\n> 1. Yes") != key("   rm -- draft\n> 1. Yes")
    assert key(box(40, ["rm -- draft\u2502"])) != key(box(40, ["rm -- draft"]))
    assert key(box(40, ["\u2502 branch"])) != key(box(40, ["branch"]))
    # A box's gutter style is content too: a framed payload whose row swaps `│` for `┃`.
    heavy = box(40, ["tree"]).replace("\u2502 tree", "\u2503 tree")
    heavy = heavy[:heavy.rindex("\u2502")] + "\u2503" + heavy[heavy.rindex("\u2502") + 1:]
    assert key(heavy) != key(box(40, ["tree"]))
    # A box mixing both glyphs keys row by row: which side and row each sits on is content.
    def mixed(*rows):
        return "\n".join(["\u256d\u2500\u2500\u256e", *rows, "\u2570\u2500\u2500\u256f"])
    light, heavy = "\u2502", "\u2503"
    assert key(mixed(f"{light} tree {heavy}")) != key(mixed(f"{heavy} tree {light}"))
    assert key(mixed(f"{light} a {light}", f"{heavy} b {heavy}")) \
        != key(mixed(f"{heavy} a {heavy}", f"{light} b {light}"))
    # Nor does a one-glyph box share a key with a mixed one: it closes with its own glyph.
    assert key(mixed(f"{heavy} tree {heavy}")) != key(mixed(f"{heavy} tree {light}"))
    # A box closed above the options is a command's payload, so its rows never merge.
    def payload(*rows):
        return mixed(*rows) + "\nEOF\n\u276f 1. Yes\n  2. No"
    assert key(payload(f"{light} a {light}", f"{light} b {light}")) \
        != key(payload(f"{light} a b {light}"))


def test_frame_fp_of_a_boxed_menu_is_the_same_at_any_width():
    """frame_fp keys a menu by question_rows, which stop at its last option inside the box,
    before the `╰` bottom: the box's padding still goes, and its command still counts."""
    def box(width, cmd):
        lines = ["Bash command", "", f"  {cmd}", "", "Do you want to proceed?",
                 "\u276f 1. Yes", "  2. No"]
        rows = [f"\u2502 {line.ljust(width - 4)} \u2502" for line in lines]
        edge = "\u2500" * (width - 2)
        return "\n".join([f"\u256d{edge}\u256e", *rows, f"\u2570{edge}\u256f"])
    menu = {"prompt": "Do you want to proceed?", "answer_style": "menu",
            "options": ["Yes", "No"]}
    fp = watcher.Watcher(target=None, use_llm=False, history=None).frame_fp
    assert fp(box(40, "make lint"), menu) == fp(box(90, "make lint"), menu)
    assert fp(box(40, "make lint"), menu) != fp(box(90, "make test"), menu)
    # Narrow enough to wrap the prompt, the box's rows still key as one cell.
    wrapped = box(90, "make lint").replace(
        "\u2502 Do you want to proceed?".ljust(89) + "\u2502",
        "\u2502 Do you want to".ljust(25) + "\u2502\n\u2502 proceed?".ljust(27) + "\u2502")
    assert "\u2502 proceed?" in wrapped
    assert fp(wrapped, menu) == fp(box(40, "make lint"), menu)


def test_answer_key_keeps_a_leading_bar_outside_a_box():
    """With no box framed on its own rows, a row's leading or trailing `│` may be a
    command's payload (a heredoc writing a diagram), so it is never taken for a gutter."""
    def menu(*payload):
        rows = "\n".join(f"   {line}" for line in payload)
        return (f"{'\u2500' * 50}\n   cat > diagram.txt <<'EOF'\n{rows}\n   EOF\n"
                "Do you want to proceed?\n\u276f 1. Yes\n  2. No")
    key = fit.answer_key
    assert key(menu("\u2502 branch")) != key(menu("branch"))
    assert key(menu("\u2502 branch \u2502")) != key(menu("branch"))
    # Unindented too: only a frame that opens with `╭` and closes with `╰` marks a box.
    bare = "\u2500" * 50 + "\n{}\n\u276f 1. Yes\n  2. No"
    assert key(bare.format("\u2502 branch")) != key(bare.format("branch"))
    assert key(bare.format("\u2502 branch \u2502")) != key(bare.format("branch"))
    assert key(bare.format("\u256d\u2500\u256e\n\u2502 branch \u2502\n\u2570\u2500\u256f")) != \
        key(bare.format("\u256d\u2500\u256e\nbranch\n\u2570\u2500\u256f"))


def test_a_reflow_ignores_timers_but_not_news():
    screen = T.VISIBLE_SCREEN
    wide = f"older output\n{screen}\u256d\u2500\u2500\u2500\u256e\nthe release ships on thursday\n"
    narrow = f"older\noutput\nthe release\n{screen}ships on\nthursday\n"  # rows moved up
    assert watcher._reflowed(narrow, wide)
    # A spinner and timer that moved on while it redrew are churn, not news.
    assert watcher._reflowed(narrow + "\u2736 Working for 11s", wide + "\u273b Working for 10s")
    assert not watcher._reflowed(narrow + "Ship it now?", wide)
    # New on screen above a footer that stayed put, or repeating older text, is news.
    q = "Approval required: continue? [y/N]\n"
    assert not watcher._reflowed(f"{screen}{q}ready>", f"{screen}ready>")
    assert not watcher._reflowed(f"{q}{screen}{q}ready>", f"{q}{screen}ready>")
    # So is a draft's placeholder being accepted: the markers are content.
    ghost = f"{screen}\u276f {T.PLACEHOLDER_OPEN}Run the checks{T.PLACEHOLDER_CLOSE}"
    assert not watcher._reflowed(f"{screen}\u276f Run the checks", ghost)
    # Scrollback that fell out of the capture costs a parse rather than risk the above.
    assert not watcher._reflowed(f"the release\n{screen}ships on\nthursday\n", wide)


def test_fit_reflow_with_a_menu_question_keeps_the_card_and_frame(monkeypatch):
    """Reflowing a pane holding a menu question does not reparse when its reflow-invariant
    frame_fp still matches, and still reparses if the menu's command changed under the
    redraw (even when _fingerprint strips the duration)."""
    menu = {"prompt": "Run this command?", "answer_style": "menu",
            "options": ["Yes", "No"]}
    narrow = f"{'─' * 40}\nRun sleep 10s?\n> 1. Yes\n  2. No\n"
    wide = f"{'─' * 100}\nRun sleep 10s?\n> 1. Yes\n  2. No\n"
    changed = f"{'─' * 100}\nRun sleep 20s?\n> 1. Yes\n  2. No\n"
    screens, parses = [narrow], []
    pane = T.Pane("s", "0", "agy", "0", "%1", "agy", "t", "/tmp")
    w = watcher.Watcher(target=None, use_llm=False, history=None)
    monkeypatch.setattr(watcher.tmux, "server_running", lambda: True)
    monkeypatch.setattr(watcher.tmux, "list_panes", lambda: [pane])
    monkeypatch.setattr(watcher.tmux, "capture_pane", lambda *a, **k: screens[0])
    monkeypatch.setattr(fit, "release_attached", lambda *a, **k: None)
    monkeypatch.setattr(watcher.transcript, "last_reply", lambda *a: None)
    monkeypatch.setattr(watcher.transcript, "turn_live", lambda *a: None)
    monkeypatch.setattr(watcher.transcript, "turn", lambda *a: None)
    monkeypatch.setattr(watcher.transcript, "model", lambda *a: None)
    monkeypatch.setattr(watcher, "CONFIRM_SECONDS", 0)

    def fake_classify(*a, **k):
        parses.append(screens[0])
        return {"tool": "antigravity", "activity": "waiting", "waiting_on": "user",
                "headline": "Asking permission", "question": dict(menu)}

    monkeypatch.setattr(watcher, "classify", fake_classify)
    w._tick()
    assert len(parses) == 1
    first_frame = w.states[0]["frame"]

    # Pure width reflow: hold during redraw, skip reparse once settled, keep frame valid.
    screens[0] = wide
    monkeypatch.setattr(fit, "just_resized", lambda *a: "redraw")
    w._tick()
    assert len(parses) == 1
    monkeypatch.setattr(fit, "just_resized", lambda *a: "settled")
    w._tick()
    assert len(parses) == 1
    assert w.frame_fp(wide, menu) == first_frame

    # Command changed under the redraw (sleep 10s -> 20s, same _fingerprint): must reparse.
    screens[0] = changed
    monkeypatch.setattr(fit, "just_resized", lambda *a: "settled")
    w._tick()
    assert len(parses) == 2
    assert w.states[0]["frame"] != first_frame
