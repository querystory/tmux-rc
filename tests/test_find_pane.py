"""find_pane() target resolution.

The display label prefers a user-named window over the session, so the numeric tmux
address ("work:0.0" — window/pane INDEX, not the window name) has to be matched on its
own — see issue #146.
"""

import pytest

from openbus import tmux
from openbus.tmux import Pane, find_pane

# session, window_index, window_name, pane_index, id, cmd, title, cwd
NAMED = Pane("work", "0", "Resolve PR 38", "0", "%0", "node", "t", "/home/x/proj")
AUTO = Pane("other", "1", "bash", "2", "%7", "bash", "t", "/home/x/thing")


def _panes(monkeypatch, panes):
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)


def test_canonical_address_matches_named_window(monkeypatch):
    """A window named like another window's address cannot take it over."""
    earlier = Pane("work", "1", "work:0", "0", "%1", "bash", "t")
    _panes(monkeypatch, [earlier, NAMED])
    assert earlier.label == "work:0"
    assert NAMED.label == "Resolve PR 38"  # label is NOT session:window
    assert find_pane("work:0") is NAMED
    assert find_pane("work:0.0") is NAMED


def test_pane_id_and_label_still_match(monkeypatch):
    earlier = Pane("work", "1", "%0", "0", "%1", "bash", "t")
    _panes(monkeypatch, [earlier, NAMED])
    assert earlier.label == "%0"
    assert find_pane("%0") is NAMED
    assert find_pane("Resolve PR 38") is NAMED
    assert find_pane("Resolve PR 38.0") is NAMED


def test_auto_named_window_falls_back_to_session_and_index(monkeypatch):
    """tmux auto-names windows after the command; the label falls back to the session
    QUALIFIED BY the window index, so sibling windows don't share one label."""
    _panes(monkeypatch, [AUTO])
    assert AUTO.label == "other:1"
    assert find_pane("other:1") is AUTO
    assert find_pane("other:1.2") is AUTO


@pytest.mark.parametrize(("pane", "label"), [
    # Every unnamed window in a session used to render as the bare session name, so a fleet
    # of agents was a column of identical headings.
    *((Pane("work", str(i), "node", "0", f"%{i}", "node", "t", "/home/x/proj"), f"work:{i}")
      for i in range(3)),
    # tmux names a window after the command that launched it, so a fleet of agents self-names
    # into a wall of "claude" rows: generic, like any other command name...
    (Pane("work", "6", "claude", "0", "%6", "node", "t", "/home/x/proj"), "work:6"),
    *((Pane("work", "8", cmd, "0", "%8", cmd, "OpenCode", "/home/x/proj"), "work:8")
      for cmd in ("opencode", "bun", "freehand")),
    # ... while a user-chosen name still wins.
    (Pane("work", "7", "review the PR", "0", "%7", "node", "t", "/home/x/proj"), "review the PR"),
    # No meaningful window OR session name: the cwd basename identifies the project, the
    # index identifies the window.
    (Pane("0", "2", "bash", "0", "%9", "bash", "t", "/home/x/thing/"), "thing:2"),
], ids=["sibling-0", "sibling-1", "sibling-2", "claude", "opencode", "bun", "freehand",
        "user-named", "cwd"])
def test_label(pane, label):
    assert pane.label == label


def test_no_match_returns_none(monkeypatch):
    _panes(monkeypatch, [NAMED, AUTO])
    assert find_pane("nope:9") is None
    assert find_pane("%99") is None


def test_none_target_picks_first(monkeypatch):
    _panes(monkeypatch, [NAMED, AUTO])
    assert find_pane(None) is NAMED


def test_empty_server(monkeypatch):
    _panes(monkeypatch, [])
    assert find_pane(None) is None
    assert find_pane("work:0") is None


def test_missing_target_warns_once(monkeypatch, caplog):
    """A target that matches nothing used to serve an empty deck silently. Warn — but
    only on the first tick, not once per poll for the life of the daemon."""
    from openbus import watcher

    monkeypatch.setattr(watcher.tmux, "server_running", lambda: True)
    monkeypatch.setattr(watcher.tmux, "find_pane", lambda t: None)
    monkeypatch.setattr(watcher.tmux, "list_panes", list)

    w = watcher.Watcher(target="nope:9", use_llm=False)
    with caplog.at_level("WARNING", logger="openbus.watcher"):
        w._tick()
        w._tick()

    hits = [r for r in caplog.records if "matches no pane" in r.getMessage()]
    assert len(hits) == 1, f"expected exactly one warning, got {len(hits)}"
    assert "nope:9" in hits[0].getMessage()


def test_display_title_ignores_kitty_graphics_probe_payload():
    """tmux files APC strings as the pane title; a Kitty graphics query must not win."""
    def title(t):
        return Pane("s", "0", "claude", "0", "%0", "node", t).display_title
    assert title("Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA") is None
    assert title("✳ Fix login bug") == "Fix login bug"


@pytest.mark.parametrize(("raw", "shown"), [
    ("π ⠋ Configure and Verify OMP OpenTelemetry", "Configure and Verify OMP OpenTelemetry"),
    ("π > Fix login bug", "Fix login bug"),
    ("π ! Fix login bug", "Fix login bug"),
    ("π: Fix login bug", "Fix login bug"),
    ("π >", None),  # omp before it has a session label
    ("πr² calculator", "πr² calculator"),  # not omp's brand + separator
])
def test_display_title_strips_omp_state_prefix(raw, shown):
    """omp's working separator animates; the card title must be just the session label."""
    assert Pane("s", "0", "omp", "0", "%0", "bun", raw).display_title == shown
