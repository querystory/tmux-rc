"""Presence-aware image delivery (_deliver_image): a locked session cannot read the
clipboard (GNOME blocks unfocused reads), so delivery must fall back to typing the
staged path; unlocked sessions get the clipboard + Ctrl-V inline embed."""

import pytest

from openbus import server
from openbus.tmux import Pane

PNG = b"\x89PNG\r\n\x1a\n" + b"fakepixels"  # magic prefix: skips the Pillow transcode


@pytest.fixture(autouse=True)
def _no_pane(monkeypatch):
    monkeypatch.setattr(server.tmux, "find_pane", lambda target: None)


def test_locked_session_types_the_path(monkeypatch):
    sent = []
    monkeypatch.setattr(server.tmux, "session_locked", lambda: True)
    monkeypatch.setattr(
        server.tmux, "set_clipboard_image",
        lambda png: (_ for _ in ()).throw(AssertionError("clipboard used while locked")),
    )
    monkeypatch.setattr(
        server.tmux, "send_keys",
        lambda pane, keys, **kw: sent.append((keys, kw.get("literal"))),
    )
    mode = server._deliver_image("%1", PNG, "/tmp/x.png", "1234")
    assert mode == "path"
    assert sent == [(" /tmp/x.png ", True)]  # spaced token, literal text, no Ctrl-V


def test_a_file_is_never_offered_to_the_clipboard(monkeypatch):
    """Compose hands a non-image over without its bytes: nothing to offer the clipboard (or
    Pillow), so it is typed as its path."""
    sent = []
    monkeypatch.setattr(server.tmux, "session_locked", lambda: False)
    monkeypatch.setattr(server.tmux, "set_clipboard_image", lambda png: ["wl-copy"])
    monkeypatch.setattr(server.tmux, "send_keys", lambda pane, keys, **kw: sent.append(keys))
    assert server._deliver_image("%1", b"", "/tmp/file-x.pdf", "1234") == "path"
    assert sent == [" /tmp/file-x.pdf "]


def test_unlocked_session_pastes_inline(monkeypatch):
    sent = []
    monkeypatch.setattr(server.tmux, "session_locked", lambda: False)
    monkeypatch.setattr(server.tmux, "set_clipboard_image", lambda png: ["wl-copy"])
    monkeypatch.setattr(
        server.tmux, "send_keys",
        lambda pane, keys, **kw: sent.append((keys, kw.get("literal"))),
    )
    mode = server._deliver_image("%1", PNG, "/tmp/x.png", "1234")
    assert mode == "clipboard:wl-copy"
    assert sent == [("C-v", False)]  # key-name send, not literal text


def test_unlocked_but_no_clipboard_tool_falls_back_to_path(monkeypatch):
    sent = []
    monkeypatch.setattr(server.tmux, "session_locked", lambda: False)
    monkeypatch.setattr(server.tmux, "set_clipboard_image", lambda png: [])
    monkeypatch.setattr(
        server.tmux, "send_keys",
        lambda pane, keys, **kw: sent.append(keys),
    )
    mode = server._deliver_image("%1", PNG, "/tmp/x.png", "1234")
    assert mode == "path"
    assert sent == [" /tmp/x.png "]


def test_freehand_gets_the_path_as_a_paste(monkeypatch):
    """Freehand reads the clipboard only through the display its own environment names,
    which a pane can lack; a pasted image path it attaches. So no clipboard, no Ctrl-V."""
    sent = []
    pane = Pane("s", "0", "w", "0", "%1", "freehand", "")
    monkeypatch.setattr(server.tmux, "find_pane", lambda target: pane)
    monkeypatch.setattr(server.tmux, "session_locked", lambda: False)
    monkeypatch.setattr(
        server.tmux, "set_clipboard_image",
        lambda png: (_ for _ in ()).throw(AssertionError("clipboard used for Freehand")),
    )
    monkeypatch.setattr(
        server.tmux, "send_keys",
        lambda pane, keys, **kw: sent.append((keys, kw.get("paste"))),
    )
    assert server._deliver_image("%1", PNG, "/tmp/x.png", "1234") == "path"
    assert sent == [(" /tmp/x.png ", True)]
