"""Live screens' one read (POST /api/screens): the newest screen of each pane asked for, cut to
the rows a tile shows, and left out for a pane still on the screen the wall already has."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from openbus import server, tmux, watcher


def test_the_wall_gets_each_panes_tail_and_only_what_moved(monkeypatch):
    w = watcher.Watcher(None, use_llm=False)
    hint = f"{tmux.DIM_OPEN}hint{tmux.DIM_CLOSE}"
    screen = f"old row\n{tmux.VISIBLE_SCREEN}\n{hint}\n" + "x" * 300 + "\n\n\n"
    watcher._append_snapshot(w.snapshots.setdefault("%1", []), "7", screen, 1.0)
    stub = SimpleNamespace(screen=w.screen)
    monkeypatch.setattr(server.app.state, "watcher", stub, raising=False)
    client = TestClient(server.app)

    def read(**body):
        return client.post("/api/screens", json={"panes": ["%1", "%2"], **body})
    # %2 has no capture yet
    assert read(rows=2).json() == {"%1": {"id": "7", "text": "hint\n" + "x" * server.SCREEN_COLS}}
    assert read(have={"%1": "7"}).json() == {}
    assert read(have={"%1": "6"}).json()["%1"]["id"] == "7"
    assert read(rows=server.SCREEN_ROWS_MAX + 1).status_code == 422
