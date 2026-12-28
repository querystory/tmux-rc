"""tmux.click turns a frame-relative tap into an SGR mouse report on the pane.

Rows count up from the frame's last line, so they must resolve against the VISIBLE
screen's last line, and nothing may be written to a pane whose app didn't ask for
mouse reports (a shell would echo it as garbage)."""

import pytest

import openbus.tmux as T


def fake_tmux(monkeypatch, screen, mouse="1 1", physical=None, history=""):
    """`screen` is the visible screen joined (-J); `physical` its rows, if it wraps;
    `mouse` the SGR and any-mouse flags."""
    sent = []

    def run(argv):
        if argv[-1] == f"-{T.LIVE_ROWS}":  # capture_live, for an older tab's frame
            nonce = argv[argv.index("display-message", 1) + 2]
            return f"0 80 0\n{nonce}\n{history}{screen}\n"
        if argv[0] == "display-message":  # the size and flags, both screens, in one list
            assert argv.count("-0") == 2 and "-J" in argv and "-N" in argv and "-T" in argv
            nonce = argv[argv.index("display-message", 1) + 2]
            return f"80 {mouse}\n{screen}\n{nonce}\n{screen if physical is None else physical}\n"
        sent.append(argv)
        return ""

    monkeypatch.setattr(T, "pane_pid", lambda _pane_id: "1234")
    monkeypatch.setattr(T, "_run", run)
    return sent


def report(argv):
    return bytes.fromhex("".join(argv[argv.index("-H") + 1:])).decode()


def test_row_counts_up_from_visible_last_line(monkeypatch):
    # 4 visible rows plus the trailing blanks the live frame also rstrips
    sent = fake_tmux(monkeypatch, "a\nb\nc\nd\n\n\n")
    assert T.click("%1", expected_pid="1234",
                       expected_text="a\nb\nc", expected_shown="c",
                       from_bottom=1, col=5)
    assert report(sent[0]) == "\x1b[<0;5;3M\x1b[<0;5;3m"


@pytest.mark.parametrize("mouse", ["0 1", "1 0"])  # no SGR encoding; no mouse tracking
def test_no_mouse_mode_sends_nothing(monkeypatch, mouse):
    sent = fake_tmux(monkeypatch, "a\nb", mouse=mouse)
    assert not T.click("%1", expected_pid="1234",
                       expected_text="b", expected_shown="b",
                       from_bottom=0, col=1)
    assert sent == []


def test_tap_on_history_sends_nothing(monkeypatch):
    sent = fake_tmux(monkeypatch, "a\nb")
    assert not T.click("%1", expected_pid="1234",
                       expected_text="b", expected_shown="b",
                       from_bottom=2, col=1)
    assert sent == []


def test_wrapped_screen_is_not_safe_to_click(monkeypatch):
    sent = fake_tmux(monkeypatch, "long joined line\nlast", physical="long\njoined line\nlast")
    assert not T.click("%1", expected_pid="1234",
                       expected_text="last", expected_shown="last",
                       from_bottom=0, col=1)
    assert sent == []


def test_out_of_bounds_coordinates_send_nothing(monkeypatch):
    sent = fake_tmux(monkeypatch, "a\nb")
    assert not T.click("%1", expected_pid="1234",
                       expected_text="b", expected_shown="b",
                       from_bottom=-1, col=1)
    assert not T.click("%1", expected_pid="1234",
                       expected_text="b", expected_shown="b",
                       from_bottom=0, col=0)
    assert not T.click("%1", expected_pid="1234",
                       expected_text="b", expected_shown="b",
                       from_bottom=0, col=81)
    assert sent == []


def test_recycled_pane_never_receives_a_stale_click(monkeypatch):
    sent = fake_tmux(monkeypatch, "a\nb")
    monkeypatch.setattr(T, "pane_pid", lambda _pane_id: "5678")
    with pytest.raises(T.PaneChangedError):
        T.click("%1",
                       from_bottom=0, col=1, expected_pid="1234",
                       expected_text="a\nb", expected_shown="b")
    assert sent == []


@pytest.mark.parametrize("sent", [False, True])
def test_click_endpoint_canonicalizes_and_always_reparses(monkeypatch, sent):
    """A click moves the input generation on before it knows whether the app takes it, so
    even one that sends nothing must reparse: only a fresh parse reissues menu tokens."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi.testclient import TestClient

    from openbus.server import app

    click = Mock(return_value=sent)
    watcher = SimpleNamespace(request_reparse=Mock(), invalidate_input_actions=Mock())
    monkeypatch.setattr(T, "find_pane", lambda _alias: SimpleNamespace(id="%7", pid="42"))
    monkeypatch.setattr(T, "click", click)
    monkeypatch.setitem(app.state._state, "watcher", watcher)
    response = TestClient(app).post("/api/panes/work:0.0/click",
                                    json={"text": "x", "shown": "y", "frame": "f",
                                          "from_bottom": 2, "col": 4})
    assert response.status_code == 200
    assert response.json() == {"sent": sent}
    click.assert_called_once_with("%7", 2, 4, expected_pid="42", expected_text="x",
                                  expected_shown="y", expected_frame="f")
    assert watcher.invalidate_input_actions.call_count == 2  # before and after delivery
    watcher.request_reparse.assert_called_once_with("%7")


@pytest.mark.parametrize(("failure", "status"), [("missing", 404), ("gone", 404),
                                                ("timeout", 504), ("changed", 409)])
def test_click_endpoint_reports_pane_failures(monkeypatch, failure, status):
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi.testclient import TestClient

    from openbus import server

    pane = None if failure == "missing" else SimpleNamespace(id="%7", pid="42")
    monkeypatch.setattr(T, "find_pane", lambda _id: pane)
    error = subprocess.CalledProcessError(124 if failure == "timeout" else 1, "tmux")
    if failure == "changed": error = T.PaneChangedError("changed")
    click = Mock(side_effect=error)
    audit = Mock()
    monkeypatch.setattr(T, "click", click)
    monkeypatch.setattr(server, "_audit", audit)
    response = TestClient(server.app).post(
        "/api/panes/alias/click", json={"text": "x", "from_bottom": 0, "col": 1},
    )
    assert response.status_code == status
    audit.assert_called_once()
    if failure == "missing": click.assert_not_called()


@pytest.mark.parametrize("body", [{"from_bottom": -1, "col": 1}, {"from_bottom": 0, "col": 0}])
def test_click_endpoint_rejects_invalid_coordinates(monkeypatch, body):
    from unittest.mock import Mock

    from fastapi.testclient import TestClient

    from openbus.server import app

    click = Mock()
    monkeypatch.setattr(T, "click", click)
    response = TestClient(app).post("/api/panes/%1/click", json={"text": "x", **body})
    assert response.status_code == 422
    click.assert_not_called()


@pytest.mark.parametrize(("code", "status"), [(1, 404), (124, 504)])
def test_click_endpoint_audits_and_maps_preflight_failures(monkeypatch, code, status):
    import subprocess
    from unittest.mock import Mock

    from fastapi.testclient import TestClient

    from openbus import server

    lookup = Mock(side_effect=subprocess.CalledProcessError(code, "tmux"))
    monkeypatch.setattr(T, "find_pane", lookup)
    click, audit = Mock(), Mock()
    monkeypatch.setattr(T, "click", click)
    monkeypatch.setattr(server, "_audit", audit)
    response = TestClient(server.app).post(
        "/api/panes/alias/click", json={"text": "x", "from_bottom": 0, "col": 1},
    )
    assert response.status_code == status
    click.assert_not_called()
    audit.assert_called_once()


@pytest.mark.parametrize("seen", ["Delete draft", "Delete project 1", None])
def test_changed_row_under_the_tap_never_receives_click(monkeypatch, seen):
    sent = fake_tmux(monkeypatch, "menu\nDelete project 2")  # the same letters under the tap
    assert not T.click("%1", from_bottom=0, col=1, expected_pid="1234",
                       expected_text=seen and f"menu\n{seen}", expected_shown=seen)
    assert sent == []


@pytest.mark.parametrize(("seen", "sends"), [
    ("Delete draft 1?\n[Yes] [No]", False),  # the same buttons, answering another question
    ("Delete draft 2?\n[Yes] [No]", True),
    ("Drafts:\nDelete draft 2?\n[Yes] [No]", True),  # its text goes on above the screen
])
def test_a_button_is_checked_with_the_text_above_it(monkeypatch, seen, sends):
    sent = fake_tmux(monkeypatch, "Delete draft 2?\n[Yes] [No]")
    assert T.click("%1", from_bottom=0, col=2, expected_pid="1234", expected_text=seen,
                   expected_shown="[Yes] [No]") is sends
    assert len(sent) == sends


def test_repaint_elsewhere_does_not_stop_the_click(monkeypatch):
    # A working agent's spinner and timer repaint other rows between the paint and the tap.
    sent = fake_tmux(monkeypatch, "\x1b[33m* Working (12s)\x1b[0m\n\n+--- x +\n| note |")
    stale = T.frame_id("* Working (11s)\n\n+--- x +\n| note |", 0, "x")  # the phone sends it too
    assert T.click("%1", from_bottom=1, col=6, expected_pid="1234", expected_text="+--- x +",
                   expected_shown="+--- x +", expected_frame=stale)
    assert report(sent[0]) == "\x1b[<0;6;3M\x1b[<0;6;3m"


def test_line_wrapped_in_from_history_is_refused(monkeypatch):
    # The phone joins the history piece to the screen's first row; tmux shows only the row.
    sent = fake_tmux(monkeypatch, "> rest\nmenu\n")
    assert not T.click("%1", from_bottom=1, col=1, expected_pid="1234",
                       expected_text="> history > rest", expected_shown="> history > rest")
    assert T.click("%1", from_bottom=0, col=1, expected_pid="1234", expected_text="> rest\nmenu",
                   expected_shown="menu")
    assert report(sent[0]) == "\x1b[<0;1;2M\x1b[<0;1;2m"


def test_empty_live_frame_can_click_first_visible_row(monkeypatch):
    sent = fake_tmux(monkeypatch, "\n\n\n")
    assert T.click("%1", from_bottom=0, col=1, expected_pid="1234",
                   expected_text="", expected_shown="")
    assert report(sent[0]) == "\x1b[<0;1;1M\x1b[<0;1;1m"


@pytest.mark.parametrize("seen", ["    indented old output", "    "])
def test_blank_screen_with_only_scrollback_does_not_click_history(monkeypatch, seen):
    sent = fake_tmux(monkeypatch, "\n\n")
    assert not T.click("%1", from_bottom=0, col=1, expected_pid="1234", expected_text=seen,
                       expected_shown=seen)
    assert sent == []


def test_significant_trailing_spaces_preserve_freshness(monkeypatch):
    sent = fake_tmux(monkeypatch, "menu  \nitem \n")
    assert T.click("%1", from_bottom=0, col=1, expected_pid="1234",
                   expected_text="menu  \nitem ", expected_shown="item ")
    assert report(sent[0]) == "\x1b[<0;1;2M\x1b[<0;1;2m"


def post_tap(monkeypatch, body):
    """POST a tap at the screen's last row, col 1, to the click endpoint; its answer."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi.testclient import TestClient

    from openbus.server import app

    monkeypatch.setattr(T, "find_pane", lambda _id: SimpleNamespace(id="%1", pid="1234"))
    watcher = SimpleNamespace(request_reparse=Mock(), invalidate_input_actions=Mock())
    monkeypatch.setitem(app.state._state, "watcher", watcher)
    return TestClient(app).post("/api/panes/%1/click",
                                json={"from_bottom": 0, "col": 1, **body}).json()


def test_endpoint_refuses_an_overlong_row(monkeypatch):
    """A row longer than any screen's answers sent:false (no 422, which would drop keys
    queued behind it) and sends nothing."""
    sent = fake_tmux(monkeypatch, "\n\n")
    assert post_tap(monkeypatch, {"text": "x" * 5000, "shown": "x" * 5000}) == {"sent": False}
    assert sent == []


def test_a_link_row_matches_as_the_frame_carries_it(monkeypatch):
    # The frame (and so `text`) has an OSC 8 link as Markdown; the phone and tmux both show
    # its label alone (`shown`). Both must match: the URL, and the columns the tap counts.
    sent = fake_tmux(monkeypatch, "menu\nx \x1b]8;;https://example.org\x07Guide\x1b]8;;\x07 [Keep]")
    md = "x [Guide](https://example.org) [Keep]"
    assert not T.click("%1", from_bottom=0, col=10, expected_pid="1234",
                       expected_text="menu\nx Guide [Keep]", expected_shown="x Guide [Keep]")
    assert T.click("%1", from_bottom=0, col=10, expected_pid="1234",
                   expected_text=f"menu\n{md}", expected_shown="x Guide [Keep]")
    assert report(sent[0]) == "\x1b[<0;10;2M\x1b[<0;10;2m"


@pytest.mark.parametrize(("row", "shown"), [
    ("[help](https://example.org) [Keep]", "help [Keep]"),  # Markdown printed as text
    ("x \x1b]8;;https://example.org/a(1)\x07Guide\x1b]8;;\x07 [Keep]", "x Guide) [Keep]"),
])
def test_a_row_the_phone_shows_otherwise_is_refused(monkeypatch, row, shown):
    # Either shows other columns on the phone than in tmux (the second, a link whose URL
    # holds ")", as the phone renders it), so a tap on [Keep] could hit the next button.
    sent = fake_tmux(monkeypatch, f"menu\n{row}")
    assert not T.click("%1", from_bottom=0, col=len(shown) - 3, expected_pid="1234",
                       expected_text="menu\n" + T._ANSI.sub("", T._materialize_links(row)),
                       expected_shown=shown)
    assert sent == []


@pytest.mark.parametrize(("screen", "history", "fresh"), [
    ("menu\nitem\n", "", True),
    ("\n\n", "", True),  # a blank screen's first row: unchanged, so it is safe
    ("\n\n", "old output\n", False),  # history above a blank screen is no screen row
    ("menu\nx \x1b]8;;file:///tmp/a\x07Guide\x1b]8;;\x07 [A][B]", "", False),  # a hyperlink
    ("menu\nx [Guide]\x1b[34m(https://example.org) [A][B]", "", False),  # Markdown, styled
    ("menu\nhandlers[key](event) [A]\n", "", True),  # no link: shown as it is
    ("menu\n[docs](https://example.org [A]\n", "", True),  # unfinished: shown as it is
])
def test_an_older_tab_clicks_only_its_unchanged_frame(monkeypatch, screen, history, fresh):
    # A tab opened before this daemon names only its frame. It cannot say how it showed a
    # row with a link, so such a row's columns are unverified and it is refused.
    sent = fake_tmux(monkeypatch, screen, history=history)
    frame = T.frame_id(*T.capture_live("%1"))
    assert post_tap(monkeypatch, {"frame": T.frame_id("old menu", 0, "x")}) == {"sent": False}
    assert post_tap(monkeypatch, {"frame": frame}) == {"sent": fresh}
    row = len(screen.rstrip("\n").split("\n"))
    assert [report(argv) for argv in sent] == [f"\x1b[<0;1;{row}M\x1b[<0;1;{row}m"] * fresh
