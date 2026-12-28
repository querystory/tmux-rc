"""The ☰ drawer's Recent: what the user opened, kept in the history database
(History.visit), and GET /api/recent, which answers with what of it is still there."""

import os
from types import SimpleNamespace

from fastapi.testclient import TestClient

from openbus import history, scratch, server
from openbus.history import History


def test_a_revisit_moves_up_and_only_the_newest_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "VISITS", 3)
    h = History(tmp_path / "h.db")
    for at, key in enumerate(["a", "b", "a", "c", "d"]):
        h.visit("pane", key, at)
    h.visit("scratch", "mock", 1.5)
    # a, revisited, is one row at its later time; b, the oldest of four, is pruned
    assert h.visits("pane") == [("d", 4), ("c", 3), ("a", 2)]
    assert h.visits("scratch") == []  # older than the newest three, of either kind
    assert History(tmp_path / "h.db").visits("pane")[0] == ("d", 4)  # it survives a restart
    for key in "wxyz":  # at one moment: still only three, the last written
        h.visit("pane", key, 9)
    assert h.visits("pane") == [("z", 9), ("y", 9), ("x", 9)]


def test_opened_skips_folders_gone_and_takes_titles_as_the_gallery_does(tmp_path):
    for name, title in [("one", "First"), ("two", "Second")]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "index.html").write_text(f"<title>{title}</title>")
    (tmp_path / "loose.html").write_text("a file, not a folder")
    os.symlink(tmp_path / "one", tmp_path / "link")
    (tmp_path / "wip").mkdir()  # its page still in progress: the drawer spins for it
    (tmp_path / "wip" / "meta.json").write_text('{"title": "Soon", "updating": "drafting"}')
    (tmp_path / "quit").mkdir()  # its pane gone: stopped, so no spinner
    (tmp_path / "quit" / "meta.json").write_text('{"title": "Never", "pane": "%9"}')
    now = scratch.time.time() + 60  # each opened after it last changed
    visits = [("gone", now + 9), ("loose.html", now + 8), ("link", now + 7), ("..", now + 6),
              ("two", now + 5), ("one", now + 4), ("wip", now + 3), ("quit", now + 2)]
    assert scratch.opened(tmp_path, visits, 5) == [
        {"title": "Second", "href": "two/", "pending": False, "updating": "", "at": now + 5},
        {"title": "First", "href": "one/", "pending": False, "updating": "", "at": now + 4},
        {"title": "Soon", "href": "wip/", "pending": True, "updating": "drafting", "at": now + 3},
        {"title": "Never", "href": "quit/", "pending": False, "updating": "", "at": now + 2}]
    assert len(scratch.opened(tmp_path, visits, 1)) == 1


def test_a_page_changed_since_it_was_opened_comes_first_and_says_what_its_update_is(tmp_path):
    for name in ("seen", "edited", "marked"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "index.html").write_text(f"<title>{name}</title>")
    (tmp_path / "marked" / "meta.json").write_text('{"updating": "adding costs\\ud800"}')
    now = int(scratch.time.time())
    for path in [tmp_path, *tmp_path.rglob("*")]:  # all of it last changed an hour ago, but...
        os.utime(path, (now - 3600, now - 3600))
    visits = [("seen", now - 300), ("edited", now - 3000), ("marked", now - 3000)]
    os.utime(tmp_path / "edited" / "index.html", (now - 2, now - 2))  # ...its page edited in place
    os.utime(tmp_path / "marked" / "meta.json", (now - 5, now - 5))  # ...and an update's mark set
    (tmp_path / "seen" / "thumb.webp").write_text("")  # its thumbnail made just now: no edit
    assert scratch.annotate(tmp_path / "seen" / "meta.json", tmp_path, "description", "here")  # nor
    (tmp_path / "restored").mkdir()  # its description made here: still dated at the epoch
    (tmp_path / "restored" / "index.html").write_text("<title>restored</title>")
    os.utime(tmp_path / "restored" / "index.html", (0, 0))
    assert scratch.annotate(tmp_path / "restored" / "meta.json", tmp_path, "description", "old")
    bad = os.fsencode(tmp_path) + b"/bad-\xff"  # a name no link carries: left out, no 500
    os.mkdir(bad)
    with open(bad + b"/index.html", "w") as f:
        f.write("<title>bad</title>")
    assert [(s["href"], s["at"], s["updating"]) for s in scratch.opened(tmp_path, visits, 5)] == [
        ("edited/", now - 2, ""), ("marked/", now - 5, "adding costs?"),  # a lone surrogate
        ("seen/", now - 300, ""), ("restored/", 0, "")]
    assert scratch.opened(tmp_path / "unmounted", visits, 5) == []  # no scratch: no 500


def test_opening_a_pane_is_a_visit_and_recent_lists_only_live_ones(tmp_path, monkeypatch):
    births, known = {"%1": "100", "%2": "200", "%3": "300"}, {"%1": "100"}
    watcher = SimpleNamespace(states=[{"pane_id": p} for p in ("%1", "%2")],
                              pane_birth=known.get)
    h = History(tmp_path / "h.db")
    monkeypatch.setitem(server.app.state._state, "watcher", watcher)
    monkeypatch.setitem(server.app.state._state, "history", h)
    monkeypatch.setattr(server.tmux, "server_uid", lambda: "boot:1")
    monkeypatch.setattr(server.tmux, "find_pane", lambda p: SimpleNamespace(id=p, pid=births[p]))
    focused = []
    monkeypatch.setattr(server.tmux, "select_pane", focused.append)
    monkeypatch.setattr(server, "_audit", lambda *_a, **_k: None)
    (tmp_path / "s" / "mock").mkdir(parents=True)
    (tmp_path / "s" / "mock" / "index.html").write_text("<title>A mock</title>")
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path / "s"))
    client = TestClient(server.app)
    for pane in ("%1", "%3", "%2", "%1"):  # %3 closes after; %1 again is no second row
        assert client.post(f"/api/panes/{pane}/select").status_code == 200
    assert client.post("/api/panes/%1/select?follow=0").status_code == 200  # a visit, no focus
    assert focused == ["%1", "%3", "%2", "%1"]
    known["%2"] = "200"  # %2, just launched, was opened before the watcher found it
    h.visit("pane", "boot:1:%2:old", 1e12)  # a recycled id: some other pane than %2 now
    h.visit("pane", "boot:0:%2:200", 1e12)  # an earlier tmux server's %2, the same pid
    h.visit("scratch", "mock")
    body = client.get("/api/recent").json()
    assert [p["pane_id"] for p in body["panes"]] == ["%1", "%2"]
    at = h.visits("scratch")[0][1]
    assert body["scratch"] == [{"title": "A mock", "href": "mock/", "pending": False,
                               "updating": "", "at": at}]
    assert client.get("/api/recent?n=1").json()["panes"] == body["panes"][:1]
    assert client.get("/api/recent?n=0").status_code == 422
    monkeypatch.setattr(server.tmux, "same_server",
                        lambda uid, since, _now: uid == "nobootid:1" and since > 1e12)
    h.visit("pane", "nobootid:1:%2:200", 3e12)  # a Mac's, from before its boot id: shown once
    h.visit("pane", "nobootid:1:%1:100", 5e11)  # one from before this server started: another's
    h.visit("pane", "nobootid:1:%1:99", 4e12)  # %1's id, another pid: the pane it replaced
    assert [(p["pane_id"], p["at"]) for p in client.get("/api/recent").json()["panes"]] == [
        ("%2", 3e12), ("%1", max(at for k, at in h.visits("pane") if k == "boot:1:%1:100"))]
    monkeypatch.setitem(server.app.state._state, "history", None)  # no database: nothing opened yet
    body = client.get("/api/recent").json()  # nothing opened yet: the pages changed last
    assert (body["panes"], [s["href"] for s in body["scratch"]]) == ([], ["mock/"])
