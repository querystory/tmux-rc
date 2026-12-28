"""Live screens' one read (POST /api/screens): the newest screen of each pane asked for, without
its scrollback, cut to the rows a tile shows, and left out for a pane still on the screen the wall
already has."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from openbus import classify, server, tmux, watcher


def test_the_wall_gets_each_panes_screen_and_only_what_moved(monkeypatch):
    w = watcher.Watcher(None, use_llm=False)
    hint = f"{tmux.DIM_OPEN}hint{tmux.DIM_CLOSE}"
    for snap, rows in (("6", "older"), ("7", f"{hint}\n" + "x" * 300 + "\n\n\n")):
        watcher._append_snapshot(w.snapshots.setdefault("%1", []), snap,
                                 f"scrollback\n{tmux.VISIBLE_SCREEN}\n{rows}", 1.0)
    asked = []
    cards = []
    stub = SimpleNamespace(screen=lambda pane_id: asked.append(pane_id) or w.screen(pane_id),
                           states=cards)
    monkeypatch.setattr(server.app.state, "watcher", stub, raising=False)
    client = TestClient(server.app)

    def read(**body):
        return client.post("/api/screens", json={"panes": ["%1", "%2", "%1"], **body})
    # %2 has no capture yet; the newest screen, its rows from the bottom, never the scrollback
    assert read(rows=1).json() == {"%1": {"id": "7", "text": "x" * server.SCREEN_COLS}}
    assert asked == ["%1", "%2"]  # each pane read once
    newest = {"%1": {"id": "7", "text": "hint\n" + "x" * server.SCREEN_COLS}}
    assert read(rows=9, have={"%1": "6"}).json() == newest
    assert read(have={"%1": "7"}).json() == {}
    assert read(rows=server.SCREEN_ROWS_MAX + 1).status_code == 422
    # A tile ends at the input, as the open terminal does: the card's input row, found on this
    # snapshot, and the status rows under it cut, even in a one-row tile.
    footer = "~/src on main\n● main\n"
    watcher._append_snapshot(w.snapshots["%1"], "8", f"{tmux.VISIBLE_SCREEN}\nout\n❯\n{footer}",
                             1.0)
    cards.append({"pane_id": "%1", "input_row": classify._row_key("❯", "%1")})
    assert read(have={"%1": "8"}).json() == {"%1": {"id": "8-2", "text": "out\n❯"}}
    assert read(rows=1, have={"%1": "8"}).json() == {"%1": {"id": "8-2", "text": "❯"}}
    assert read(have={"%1": "8-2"}).json() == {}
    # An empty box's greyed suggestion is no part of the row the card keeps.
    hint = f"❯ {tmux.PLACEHOLDER_OPEN}try this{tmux.PLACEHOLDER_CLOSE}"
    watcher._append_snapshot(w.snapshots["%1"], "8s",
                             f"{tmux.VISIBLE_SCREEN}\nout\n{hint}\n{footer}", 1.0)
    assert read().json()["%1"] == {"id": "8s-2", "text": "out\n❯ try this"}
    # A newer snapshot the card was not read from (a menu in the input's place) shows whole.
    menu = f"Run it?\n❯ 1. Yes\n  2. No\n{footer}"
    watcher._append_snapshot(w.snapshots["%1"], "9", f"{tmux.VISIBLE_SCREEN}\n{menu}", 1.0)
    assert read(have={"%1": "8-2"}).json() == {"%1": {"id": "9", "text": menu.rstrip()}}
