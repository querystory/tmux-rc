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


def _deliver(monkeypatch, png=PNG, path="/tmp/x.png", *, locked=False, clipboard=("wl-copy",)):
    """Deliver one image; returns (mode, the keys sent, what the clipboard was offered)."""
    sent, offered = [], []
    monkeypatch.setattr(server.tmux, "session_locked", lambda: locked)
    monkeypatch.setattr(server.tmux, "set_clipboard_image",
                        lambda data: offered.append(data) or list(clipboard))
    monkeypatch.setattr(server.tmux, "send_keys", lambda pane, keys, **kw: sent.append((keys, kw)))
    return server._deliver_image("%1", png, path, "1234"), sent, offered


def test_locked_session_types_the_path(monkeypatch):
    mode, [(keys, kw)], offered = _deliver(monkeypatch, locked=True)
    assert mode == "path"
    assert offered == [], "clipboard used while locked"
    assert (keys, kw["literal"]) == (" /tmp/x.png ", True)  # spaced token, literal text, no Ctrl-V


def test_a_file_is_never_offered_to_the_clipboard(monkeypatch):
    """Compose hands a non-image over without its bytes: nothing to offer the clipboard (or
    Pillow), so it is typed as its path."""
    mode, sent, _ = _deliver(monkeypatch, b"", "/tmp/file-x.pdf")
    assert mode == "path"
    assert [keys for keys, _ in sent] == [" /tmp/file-x.pdf "]


def test_unlocked_session_pastes_inline(monkeypatch):
    mode, [(keys, kw)], _ = _deliver(monkeypatch)
    assert mode == "clipboard:wl-copy"
    assert (keys, kw["literal"]) == ("C-v", False)  # key-name send, not literal text


def test_unlocked_but_no_clipboard_tool_falls_back_to_path(monkeypatch):
    mode, sent, _ = _deliver(monkeypatch, clipboard=())
    assert mode == "path"
    assert [keys for keys, _ in sent] == [" /tmp/x.png "]


def test_freehand_gets_the_path_as_a_paste(monkeypatch):
    """Freehand reads the clipboard only through the display its own environment names,
    which a pane can lack; a pasted image path it attaches. So no clipboard, no Ctrl-V."""
    pane = Pane("s", "0", "w", "0", "%1", "freehand", "")
    monkeypatch.setattr(server.tmux, "find_pane", lambda target: pane)
    mode, sent, offered = _deliver(monkeypatch, clipboard=())
    assert mode == "path"
    assert offered == []
    assert sent == [(" /tmp/x.png ", {"enter": False, "literal": True, "paste": True})]
