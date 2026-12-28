"""Live screens' one read (POST /api/screens): the newest screen of each pane asked for, without
its scrollback, cut to the rows a tile shows, and left out for a pane still on the screen the wall
already has."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from openbus import server, tmux, watcher


def test_the_wall_gets_each_panes_screen_and_only_what_moved(monkeypatch):
    w = watcher.Watcher(None, use_llm=False)
    hint = f"{tmux.DIM_OPEN}hint{tmux.DIM_CLOSE}"
    for snap, rows in (("6", "older"), ("7", f"{hint}\n" + "x" * 300 + "\n\n\n")):
        watcher._append_snapshot(w.snapshots.setdefault("%1", []), snap,
                                 f"scrollback\n{tmux.VISIBLE_SCREEN}\n{rows}", 1.0)
    asked = []
    stub = SimpleNamespace(screen=lambda pane_id: asked.append(pane_id) or w.screen(pane_id))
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
    # an empty screen under dim history is empty, not the history: the boundary survives dim marks
    tmux_says = "1\n\x1b[2mOld prompt\n{}\n\n-2 80\n"  # one blank row, the cursor two up
    monkeypatch.setattr(tmux, "_run", lambda args: tmux_says.format(args[19]))  # the nonce
    watcher._append_snapshot(w.snapshots["%1"], "8", tmux.capture_pane("%1", mark_dim=True), 2.0)
    assert read().json() == {"%1": {"id": "8", "text": ""}}
    assert read(rows=server.SCREEN_ROWS_MAX + 1).status_code == 422
