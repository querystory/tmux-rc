"""The /live long-poll (docs/design/live-view.md): a round returns a new colored frame
the instant the screen's hash changes, or a tiny no-change reply after the hold expires;
tmux failures map through _pane_err. Drives the async handler directly with monkeypatched
capture / sleep / clock so no real tmux or wall-time is involved."""

import asyncio
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import server


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _inline_to_thread(monkeypatch):
    """Run the capture inline instead of on a real worker thread, so the test doesn't
    depend on the event loop's own clock (which shares time.monotonic with the code
    under test) advancing between iterations."""

    async def inline(fn, *a, **k):
        return fn(*a, **k)

    monkeypatch.setattr(server.asyncio, "to_thread", inline)
    monkeypatch.setattr(server.footers, "count", lambda pane_id, text: 2)  # nor of a model
    monkeypatch.setitem(server.app.state._state, "watcher",
                        SimpleNamespace(states=[{"pane_id": "%1"}]))


def test_changed_frame_returns_immediately(monkeypatch):
    monkeypatch.setattr(server.tmux, "capture_live", lambda pid: ("hello", 7, "80"))
    # client is showing an empty/old hash, so the first capture already differs
    out = _run(server.live_frame("%1", frame=""))
    assert out["text"] == "hello"
    assert (out["top"], out["screen"]) == (7, "80")  # where the client pages back from
    assert out["frame"] and "text" in out


def test_unchanged_holds_then_replies_no_text(monkeypatch):
    monkeypatch.setattr(server.tmux, "capture_live", lambda pid: ("same", 0, "80"))
    # Don't fake the clock (it's shared with asyncio's loop) — just collapse the hold
    # and check interval to ~0 so the real timing loop expires almost immediately.
    monkeypatch.setattr(server, "LIVE_HOLD_SECONDS", 0.0)
    monkeypatch.setattr(server, "LIVE_CHECK_SECONDS", 0.0)
    h = server.tmux.frame_id("same", 0, "80")  # client already holds the current hash
    out = _run(server.live_frame("%1", frame=h, footer=2))
    assert out == {"frame": h, "alt": False, "footer": 2}  # no change, past deadline → no "text"


def test_a_new_footer_count_is_answered_without_the_frame(monkeypatch):
    """The count lands after the frame it was read from, on a screen that may not change."""
    monkeypatch.setattr(server.tmux, "capture_live", lambda pid: ("same", 0, "80"))
    monkeypatch.setattr(server, "LIVE_CHECK_SECONDS", None)  # sleeping at all would raise
    h = server.tmux.frame_id("same", 0, "80")
    assert _run(server.live_frame("%1", frame=h, footer=0)) == {
        "frame": h, "alt": False, "footer": 2}


def test_a_page_that_sends_no_count_still_holds(monkeypatch):
    """One loaded before the count existed: answered a count, it would ask again at once."""
    monkeypatch.setattr(server.tmux, "capture_live", lambda pid: ("same", 0, "80"))
    monkeypatch.setattr(server.footers, "count", lambda *_: pytest.fail("read for nobody"))
    monkeypatch.setattr(server, "LIVE_HOLD_SECONDS", 0.05)
    monkeypatch.setattr(server, "LIVE_CHECK_SECONDS", 0.01)
    h, t = server.tmux.frame_id("same", 0, "80"), server.time.monotonic()
    assert _run(server.live_frame("%1", frame=h))["footer"] is None
    assert server.time.monotonic() - t >= 0.05


def test_a_screen_is_not_read_for_a_viewer_who_left(monkeypatch):
    """They leave while the screen is captured: the capture ran, its screen is not read."""
    left = []

    class Gone:
        async def is_disconnected(self):
            return bool(left)

    def capture(pid):
        left.append(pid)
        return "since", 0, "80"

    monkeypatch.setattr(server.tmux, "capture_live", capture)
    monkeypatch.setattr(server.footers, "count", lambda *_: pytest.fail("read for nobody"))
    assert _run(server.live_frame("%1", request=Gone(), footer=0)) == {}
    assert left == ["%1"]


@pytest.mark.parametrize(("pane", "site"), [("%1", "cross-site"), ("%9", "same-origin")])
def test_a_frame_is_not_read_for_a_foreign_page_or_an_unwatched_pane(monkeypatch, pane, site):
    monkeypatch.setattr(server.tmux, "capture_live", lambda pid: ("x", 0, "80"))
    monkeypatch.setattr(server.footers, "count", lambda *_: pytest.fail("read"))
    out = TestClient(server.app).get(f"/api/panes/{pane.replace('%', '%25')}/live?footer=0",
                                     headers={"Sec-Fetch-Site": site}).json()
    assert (out["text"], out["footer"]) == ("x", 0)


def test_full_not_truncated_hash(monkeypatch):
    monkeypatch.setattr(server.tmux, "capture_live", lambda pid: ("x", 0, "80"))
    out = _run(server.live_frame("%1", frame=""))
    assert len(out["frame"]) == 32  # full md5 hex, not truncated (collision → stall)


def test_missing_pane_maps_to_404(monkeypatch):
    def boom(pid):
        raise subprocess.CalledProcessError(returncode=1, cmd=["tmux"])

    monkeypatch.setattr(server.tmux, "capture_live", boom)
    with pytest.raises(server.HTTPException) as e:
        _run(server.live_frame("%1", frame=""))
    assert e.value.status_code == 404


def test_tmux_timeout_maps_to_504(monkeypatch):
    def boom(pid):
        raise subprocess.CalledProcessError(returncode=124, cmd=["tmux"])  # _run's timeout code

    monkeypatch.setattr(server.tmux, "capture_live", boom)
    with pytest.raises(server.HTTPException) as e:
        _run(server.live_frame("%1", frame=""))
    assert e.value.status_code == 504


def test_a_full_screen_switch_alone_still_reaches_the_view(monkeypatch):
    """Entering a blank alternate screen from a blank one changes no text: the answer says so
    all the same, for the view's Auto fit, and without asking tmux again for what the capture
    already told."""
    screens = iter([("", 0, "80.x"), ("", 0, "80a.x")])
    monkeypatch.setattr(server.tmux, "capture_live", lambda pid: next(screens))
    monkeypatch.setattr(server.tmux, "server_uid", lambda: "s")  # telemetry, not the read
    monkeypatch.setattr(server.tmux, "_run", lambda *a, **k: pytest.fail("a second tmux call"))
    first = _run(server.live_frame("%1"))
    second = _run(server.live_frame("%1", frame=first["frame"]))
    assert (first["alt"], second["alt"]) == (False, True)


def test_a_key_question_s_token_rides_with_its_frame_and_ends_the_hold(monkeypatch):
    """A chord answers with the token beside the frame the phone painted (server._live),
    so a token the client does not hold yet is news even when the screen is unchanged."""
    monkeypatch.setattr(server, "_live", lambda pid: ("same", 0, "80", "t1"))
    h = server.tmux.frame_id("same", 0, "80")
    assert _run(server.live_frame("%1", frame=h)) == {"frame": h, "alt": False, "footer": None,
                                                         "question": "t1"}
    monkeypatch.setattr(server, "LIVE_HOLD_SECONDS", 0.0)
    monkeypatch.setattr(server, "LIVE_CHECK_SECONDS", 0.0)
    assert _run(server.live_frame("%1", frame=h, question="t1"))["question"] == "t1"


def test_reread_reparses_a_pane_on_the_deck_only(monkeypatch):
    """A chord tap held back for a token /live no longer shows asks for a fresh parse."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi.testclient import TestClient

    watcher = SimpleNamespace(states=[{"pane_id": "%1"}], request_reparse=Mock())
    monkeypatch.setitem(server.app.state._state, "watcher", watcher)
    client = TestClient(server.app)
    assert client.post("/api/panes/%251/reread").json() == {"ok": True}
    client.post("/api/panes/%259/reread")
    watcher.request_reparse.assert_called_once_with("%1")
