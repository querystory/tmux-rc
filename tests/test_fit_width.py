"""Fit width (openbus/fit.py): a viewed lone pane's window takes the phone's width, and keeps
it until a terminal attaches or the phone unticks the toggle. Our own resize is not activity.

Runs a REAL tmux on a private socket (TMUXRC_TMUX_SOCKET), never the developer's server.
Cleanup kills that socket's panes and nothing else."""

import fcntl
import os
import shutil
import signal
import struct
import subprocess
import termios
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
from openbus import classify, fit, watcher
from openbus import tmux as T

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


@pytest.fixture
def pane(private_tmux, monkeypatch):
    monkeypatch.setattr(fit, "_resized", {})
    return private_tmux("-s", "s", "-x", "200", "-y", "50", "sleep 60")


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
def attached(session, *attach):
    """A desktop terminal on `session`, on a pty (or another `attach` command line, such as
    tmux-ide's control-mode or ignore-size clients), stopped by its own PID."""
    leader, follower = os.openpty()
    # The test window's own size, status line included, so attaching does not resize it.
    fcntl.ioctl(follower, termios.TIOCSWINSZ, struct.pack("HHHH", 51, 200, 0, 0))
    client = subprocess.Popen(
        ["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], *(attach or ["attach"]), "-t",
         session], stdin=follower, stdout=follower, stderr=follower,
        env={k: v for k, v in os.environ.items() if k != "TMUX"} | {"TERM": "xterm"})
    os.close(follower)
    try:
        while T._run(["display-message", "-p", "-t", session,
                      "#{session_attached}"]).strip() == "0":
            assert client.poll() is None, os.read(leader, 4096)  # it could not attach
        yield
    finally:
        os.close(leader)  # first: a client blocked writing its screen then exits on SIGTERM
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


@pytest.mark.parametrize(("attach", "desk"), [
    (("-C", "attach", "-f", "ignore-size"), False),  # tmux-ide's mirror
    (("attach", "-f", "ignore-size"), False),  # a tmux-ide viewer
    (("-C", "attach"), True),  # iTerm2's tmux integration: a terminal someone is at
], ids=["mirror", "viewer", "iterm2"])
def test_a_client_that_asked_not_to_size_the_window_is_not_a_terminal(pane, attach, desk):
    with attached("s", *attach):
        assert fit.view(pane, 60) is desk
        assert size(pane) == ("200x50 " if desk else "60x50 60")


def test_in_use_counts_only_recent_clients(monkeypatch):
    monkeypatch.setattr(fit.time, "time", lambda: 10_000.0)
    recent, stale = 10_000 - 60, 10_000 - fit.ACTIVE_CLIENT_SECONDS - 1
    assert fit._in_use(f"{recent} desk,{stale} old desk,") == {"desk"}
    assert fit._in_use("") == set()


@pytest.mark.parametrize("session", ["s", "_tmux-ide-view"])  # or a hidden one sharing it
def test_a_terminal_attaching_gets_the_window_back(pane, session, monkeypatch):
    if session != "s":
        T._run(["new-session", "-d", "-t", "s", "-s", session])
    fit.view(pane, 60)
    with monkeypatch.context() as m:  # nobody attached: kept, without a look per window
        m.setattr(fit, "view", lambda *a: pytest.fail("viewed"))
        fit.release_attached(T.list_panes())
    assert size(pane) == "60x50 60"
    with monkeypatch.context() as m:  # the server exits after the watcher listed its panes
        listed = T.list_panes()
        m.setattr(fit, "_run", lambda args: T._run(["-L", "tmuxrc-no-such-server", *args]))
        fit.release_attached(listed)
    with attached(session):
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
    monkeypatch.setattr(fit, "REDRAW_SECONDS", 60)  # mid-redraw until a test expires it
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
    # redrawn at the new width, down to the body's last word
    while len((screen := app.screen()).split("\n")[0]) != cols or "published" not in screen:
        pass


def test_our_resize_is_not_activity(app, monkeypatch):
    """No new parse, and the idle clock runs on (the list doesn't reorder it to "now")."""
    before = app.tick()["last_activity_at"]
    offered = []  # offers read off the screen: never off one held mid-redraw
    real = watcher.screen_offers
    monkeypatch.setattr(watcher, "screen_offers", lambda *a: offered.append(1) or real(*a))
    held = (app.w._seen_fp[app.id], app.w._prev_fp[app.id])
    # Counted at the old width, under a row that holds at the new one (the 50-wide rule).
    app.w._state[app.id].update(input_below=9, input_row=classify._row_key("\u2500" * 50, app.id))
    resize_and_wait(app, 50)
    assert app.tick()["last_activity_at"] == before  # mid-redraw: excused
    assert not offered
    # ...by holding the last reading, so no checkpoint can file the old card under the new
    # screen (a restart mid-redraw parses what it finds).
    assert (app.w._seen_fp[app.id], app.w._prev_fp[app.id]) == held
    monkeypatch.setattr(fit, "REDRAW_SECONDS", 0)  # the redraw's time is up
    state = app.tick()  # settled: the same content, reflowed
    assert (len(app.parses), len(app.w.snapshots[app.id])) == (1, 1)
    assert state["last_activity_at"] == before
    assert state["input_below"] == 3  # counted again: the text folded to three rows under it
    deck = watcher.Watcher._deck_fp
    assert deck([state]) != deck([{**state, "input_below": 9}])
    resize_and_wait(app, 40)  # the row itself rewraps, as a draft does: the screen is read
    state = app.tick()
    assert (len(app.parses), len(app.w.snapshots[app.id])) == (2, 1)
    assert state["last_activity_at"] == before  # still no activity
    T._run(["resize-window", "-x", "60", "-t", app.id])  # not ours: the app's own change
    while len(app.screen().split("\n")[0]) != 60:
        pass
    app.tick()
    assert len(app.parses) == 3


@pytest.mark.parametrize("said", [None, "kept", "moved", "asked"])
def test_something_new_during_the_redraw_is_still_read(app, monkeypatch, said):
    """It is read, and it is activity unless the agent's transcript stands where the last
    reading left it and the reading brings no new ask: then the redraw only shows what the
    agent already had (a window grown to 500 rows), and neither clock moves to it."""
    turn = [said and "turn-1"]
    monkeypatch.setattr(watcher.transcript, "read_pane",
                        lambda *_: watcher.transcript.PaneTranscript(None, None, turn[0], None))
    read = watcher.classify
    monkeypatch.setattr(watcher, "classify", lambda pane, text, **k: {**read(pane, text, **k), **(
        {"activity": "waiting", "question": {"prompt": "Ship it now?"}}
        if said == "asked" and "Ship it now?" in text else {})})
    app.w.request_reparse(app.id)
    first = app.tick()
    before, since = first["last_activity_at"], first["state_since"]
    turn[0] = "turn-2" if said == "moved" else turn[0]
    resize_and_wait(app, 50)
    app.tick()  # mid-redraw: excused
    os.kill(int(T._run(["display-message", "-p", "-t", app.id, "#{pane_pid}"])), signal.SIGUSR1)
    while "Ship it now?" not in app.screen():
        pass
    app.tick()  # still inside the redraw window: excused too
    monkeypatch.setattr(fit, "REDRAW_SECONDS", 0)  # the redraw's time is up
    state = app.tick()  # settled, and not just a reflow of what was last read
    assert len(app.parses) == 3
    if said == "kept":
        assert (state["last_activity_at"], state["state_since"]) == (before, since)
    else:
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
    clock = [100.0]
    monkeypatch.setattr(fit, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    fit.view(pane, 60)
    clock[0] += 0.6 * fit.REDRAW_SECONDS  # inside the first redraw...
    fit.view(pane, 70)  # ...the second's starts now, not with the first one's
    clock[0] += 0.6 * fit.REDRAW_SECONDS  # the first redraw's time is up; the second's is not
    assert fit.just_resized(pane, clock[0]) == "redraw"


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
