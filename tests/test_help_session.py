"""Catch up is one session: a tap starts it, finds it at work, or starts it afresh, and restarts no
other pane (docs/design/help.md)."""

import json
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import help_session, live, scratch, server, tmux
from tests.test_new_session import sock  # noqa: F401  (a fixture: a private tmux socket)
from tests.test_push import Watcher, manager, subscription

_REAL_PANE_PID = tmux.pane_pid  # before the autouse stub replaces it: a restart checks it
LAUNCHER = {"label": "Claude", "icon": "claude", "provider": "claude", "command": "sleep 30 #"}


@pytest.fixture
def tap(tmp_path, monkeypatch, request):
    if not shutil.which("tmux"):
        pytest.skip("no tmux")
    request.getfixturevalue("sock")
    monkeypatch.setattr(tmux, "pane_pid", _REAL_PANE_PID)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(help_session, "_asked", 0.0)
    work, scratch, sent = tmp_path / "library", tmp_path / "scratch", []
    work.mkdir()
    scratch.mkdir()
    other = tmux.new_session("library", str(work), "sleep 30")
    here = {"pane_id": other, "birth": tmux.pane_pid(other), "tool": "claude",
            "activity": "idle", "cwd": str(work)}

    usage = []

    def respawn(*a):
        sent.append(a)
        done = respawned(*a)
        go.then()
        return done
    respawned = tmux.respawn
    monkeypatch.setattr(tmux, "respawn", respawn)

    def go(**state):
        """One tap, with the Catch up session (when there is one) reading as `state`."""
        pane = help_session.session()
        mine = [{"pane_id": pane[0], "birth": pane[1], "tool": "claude",
                 "parsed_at": time.time() + 1, **state}] if pane else []
        return help_session.start(LAUNCHER, scratch, [here, *mine], "http://127.0.0.1:1", usage)
    go.then = lambda: None  # what the session does at once
    go.sent, go.page, go.work, go.usage = sent, scratch / "help", work, usage
    return go


def meta(tap) -> dict:
    return json.loads((tap.page / "meta.json").read_text())


def test_a_tap_starts_one_session_where_its_kind_works_and_announces_the_page(tap):
    pane, how = tap()
    assert how == "started"
    found = next(p for p in tmux.list_panes() if p.id == pane)
    assert help_session.session() == (pane, found.pid)
    assert tmux.run("display-message", "-p", "-t", pane, "#{pane_start_path}") == str(tap.work)
    # its own session, though "library" works in that folder
    assert (found.session, found.window_name) == (live.INTERNAL, help_session.WINDOW)
    assert meta(tap)["pane"] == pane
    assert "updating" not in meta(tap)  # no page yet: a placeholder, not an update
    command = tmux.run("display-message", "-p", "-t", pane, "#{pane_start_command}")
    for word in ("help_prompt.txt", "openbus.help_page", str(tap.page), "http://127.0.0.1:1",
                 meta(tap)["created"]):  # the run it draws for
        assert word in command


def test_it_opens_in_the_internal_session_when_that_is_already_there(tap, tmp_path):
    tmux.new_session(live.INTERNAL, str(tmp_path), "sleep 30")
    pane, _ = tap()
    assert {p.session for p in tmux.list_panes() if p.id == pane} == {live.INTERNAL}
    assert tmux.run("display-message", "-p", "-t", pane, "#{pane_start_path}") == str(tap.work)


def test_a_tap_while_it_works_only_opens_the_page(tap):
    pane, _ = tap()
    help_session._asked = 0.0
    for state in ({"activity": "running"}, {"activity": "waiting"}, {},
                  {"activity": "idle", "agents": 2}, {"activity": "idle", "tool": "shell"}):
        assert tap(**state) == (pane, "working")
    assert tap.sent == []


def test_a_tap_once_it_is_done_starts_a_fresh_one_in_the_same_pane_and_nobody_else(tap):
    pane, _ = tap()
    first = help_session.session()
    others = {p.id: p.pid for p in tmux.list_panes() if p.id != pane}
    old_page(tap)
    assert tap(activity="idle") == (pane, "working")  # just started: not yet seen at work
    help_session._asked = 0.0
    assert tap(activity="idle") == (pane, "again")
    assert tap(activity="idle") == (pane, "working")  # the second of two quick taps
    assert [(s[0], s[3]) for s in tap.sent] == [first]
    again = help_session.session()  # the same pane, still marked, a new process with the brief
    assert again[0] == pane and again[1] != first[1]
    assert "help_prompt.txt" in tmux.run("display-message", "-p", "-t", pane,
                                         "#{pane_start_command}")
    assert {p.id: p.pid for p in tmux.list_panes() if p.id != pane} == others
    waits(tap)


def test_a_reading_older_than_its_screen_restarts_nothing(tap):
    pane, _ = tap()
    help_session._asked = 0.0
    assert tap(activity="idle", parsed_at=time.time() - 3600) == (pane, "working")
    assert tap.sent == []


def test_a_note_never_claims_another_makers_page(tmp_path):
    (tmp_path / "meta.json").write_text('{"title": "theirs"}')
    with pytest.raises(ValueError, match="did not make"):
        help_session.help_page.note(tmp_path, "%1", made_by="help")
    assert json.loads((tmp_path / "meta.json").read_text()) == {"title": "theirs"}


def test_it_restarts_only_the_process_it_found(tap):
    pane, _ = tap()
    assert not tmux.respawn(pane, ["sleep", "30"], str(tap.work), "1")
    assert help_session.session()[1] == tmux.pane_pid(pane)


@pytest.mark.parametrize("take", [
    lambda pane: tmux.run("set-option", "-p", "-u", "-t", pane, help_session.MARK),
    lambda pane: tmux.run("move-pane", "-d", "-s", pane, "-t", "library:"),
], ids=["unmarked", "moved"])
def test_a_pane_taken_while_the_tap_waits_is_not_restarted(tap, monkeypatch, take):
    pane, _ = tap()
    pid = tmux.pane_pid(pane)
    help_session._asked = 0.0
    anew = help_session._anew
    monkeypatch.setattr(help_session, "_anew", lambda *a: (anew(*a), take(pane))[0])
    with pytest.raises(tmux.PaneChangedError):
        tap(activity="idle")
    assert tmux.pane_pid(pane) == pid


def old_page(tap):
    (tap.page / "index.html").write_text("a page")
    help_session.help_page.note(tap.page, created="2026-01-01T00:00:00+00:00")


def waits(tap):
    """The link shows scratch's placeholder, timed from this run, until its page lands; never
    the last page. Notifications still read it as an update."""
    assert not (tap.page / "index.html").exists()
    assert meta(tap)["updating"]
    i = scratch.read(tap.page.parent, tap.page)
    assert i["pending"] and i["revising"] and time.time() - i["created"] < 60


def test_a_run_that_lands_before_the_tap_returns_stays_landed(tap, monkeypatch):
    def land():
        (tap.page / "index.html").write_text("new")
        help_session.help_page.note(tap.page, updating="", description="Done")

    def landed():
        assert (tap.page / "index.html").read_text() == "new"
        assert meta(tap)["description"] == "Done"
        assert "updating" not in meta(tap)
    opened = live.open_window

    def launch(*a, **k):
        window = opened(*a, **k)
        land()
        return window
    monkeypatch.setattr(live, "open_window", launch)
    tap()
    landed()
    old_page(tap)
    help_session._asked = 0.0
    tap.then = land
    tap(activity="idle")
    landed()


def test_each_run_starts_without_the_last_ones_data(tap):
    data = help_session.accounts.store_path().with_name("help.json")
    data.parent.mkdir(parents=True)
    data.write_text("{half writ")
    tap()
    assert not data.exists()
    data.write_text("{}")
    help_session._asked = 0.0
    assert tap(activity="running")[1] == "working"
    assert data.exists()  # it may be the one being written
    assert tap(activity="idle")[1] == "again"
    assert not data.exists()


def out(config: str, resets: float = 1.8e12, window: str = "7d") -> dict:
    return {"provider": "claude", "dirs": [config],
            "windows": [{"window": window, "pct": 100.0, "resets_at": resets}]}


def test_it_starts_on_an_account_with_plan_left(tap, monkeypatch):
    usual = str(tap.work / "usual")
    listed = [{"dir": d, "name": n, "provider": "claude", "signed_in": True}
              for d, n in ((usual, "Library"), ("/other", "Museum"))]
    monkeypatch.setattr(help_session.side_by_side, "starts_on", lambda *_a: {"claude": usual})
    monkeypatch.setattr(help_session.accounts, "profiles", lambda: listed)
    look = help_session.account
    assert look(LAUNCHER, "/", []) is None
    assert look(LAUNCHER, "/", [out("/other")]) is None  # not the one it starts on
    assert look(LAUNCHER, "/", [out(usual, window="7d Opus")]) is None  # one model's limit
    listed.append({"dir": "/third", "name": "Archive", "provider": "claude", "signed_in": True})
    some = out("/third")
    some["windows"][0]["pct"] = 40.0
    assert look(LAUNCHER, "/", [out(usual), some]) == "/third"  # over one nobody could read
    listed.pop()
    tap.usage[:] = [out(usual), out("/other")]
    with pytest.raises(ValueError, match=r"Library is out until \w+ \d+:\d\d [AP]M, Museum is"):
        tap()
    assert help_session.session() is None
    tap.usage.pop()
    pane, _ = tap()
    command = tmux.run("display-message", "-p", "-t", pane, "#{pane_start_command}")
    assert "CLAUDE_CONFIG_DIR=/other" in command


def test_it_reads_the_account_of_the_session_it_opens_in(tap, tmp_path, monkeypatch):
    own, spare = str(tmp_path / "own"), str(tmp_path / "spare")
    tmux.new_session(live.INTERNAL, str(tmp_path), "sleep 30")
    tmux.run("set-environment", "-t", live.INTERNAL, "CLAUDE_CONFIG_DIR", own)
    monkeypatch.setattr(help_session.accounts, "profiles", lambda: [
        {"dir": d, "name": d, "provider": "claude", "signed_in": True} for d in (own, spare)])
    assert help_session.account(LAUNCHER, str(tap.work), [out(own)]) == spare


def test_a_session_out_of_plan_says_so(tap):
    tap()
    with pytest.raises(ValueError, match="out of plan"):
        tap(activity="quota_blocked")


def test_a_closed_session_is_started_anew_over_the_last_page(tap):
    first, _ = tap()
    old_page(tap)
    tmux.run("kill-pane", "-t", first)
    pane, how = tap()
    assert how == "started"
    assert pane != first
    assert meta(tap)["pane"] == pane
    waits(tap)


def test_a_launch_that_fails_can_be_tapped_again(tap, monkeypatch):
    opened = live.open_window

    def fail(*_a, **_k):
        raise RuntimeError("no window")
    monkeypatch.setattr(live, "open_window", fail)
    with pytest.raises(RuntimeError):
        tap()
    monkeypatch.setattr(live, "open_window", opened)
    pane, how = tap()
    assert how == "started"
    assert meta(tap)["pane"] == pane


def test_a_page_of_the_same_name_that_is_not_its_own_is_left_alone(tap):
    tap.page.mkdir()
    (tap.page / "meta.json").write_text('{"title": "How to get help"}')
    with pytest.raises(ValueError, match="did not make"):
        tap()
    assert help_session.session() is None
    assert meta(tap) == {"title": "How to get help"}
    elsewhere = tap.page.rename(tap.work / "help")
    (elsewhere / "meta.json").write_text('{"made_by": "help"}')
    (elsewhere / "index.html").write_text("a page")
    tap.page.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="did not make"):
        tap()
    assert (elsewhere / "index.html").exists()


def test_the_route_says_why_it_cannot(monkeypatch):
    monkeypatch.setattr(server.tmux, "server_path", lambda: None)
    monkeypatch.setattr(live, "open_window", lambda *_a, **_k: pytest.fail("nothing starts"))
    client = TestClient(server.app, base_url="http://127.0.0.1")
    monkeypatch.setattr(server, "_scratch_dir", None)
    got = client.post("/api/help")
    assert (got.status_code, "Scratch" in got.json()["detail"]) == (409, True)
    monkeypatch.setattr(server, "_scratch_dir", "/nowhere")
    monkeypatch.setattr(server, "_launchers",
                        lambda: [{"label": "Shell", "icon": "shell", "command": "bash"}])
    got = client.post("/api/help")
    assert (got.status_code, "no agent" in got.json()["detail"]) == (409, True)


def test_the_list_hides_the_same_session_the_app_opens_its_agents_in():
    model = (Path(__file__).parents[1] / "web/m/pane-model.js").read_text()
    assert f'export const INTERNAL = "{live.INTERNAL}";' in model
    assert f'export const CATCH_UP_PAGE = "/scratch/{help_session.PAGE}/"' in model


@pytest.mark.parametrize(("how", "drawn", "ready"), [
    ("working", 10, True), ("working", -10, False), ("working", None, False), ("again", 10, False)])
def test_a_tap_says_whether_the_run_it_found_has_drawn_its_page(monkeypatch, tmp_path, how, drawn,
                                                               ready):
    """Only a page drawn since the run was asked for, as its meta.json says, which a daemon
    restart keeps: never an older one."""
    (tmp_path / "help").mkdir()
    asked = int(time.time()) - 100
    help_session.help_page.note(tmp_path / "help", made_by="help", created=datetime.fromtimestamp(
        asked).astimezone().isoformat("T", "seconds"))
    if drawn is not None:
        (tmp_path / "help" / "index.html").write_text("a page")
        os.utime(tmp_path / "help" / "index.html", (asked + drawn, asked + drawn))
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
    monkeypatch.setattr(server, "_single_pane", lambda *_a: None)
    monkeypatch.setattr(server, "_launchers", lambda: [{"icon": "claude", "command": "claude"}])
    monkeypatch.setattr(server, "_unavailable", lambda *_a: False)
    monkeypatch.setattr(help_session, "start", lambda *_a: ("%9", how))
    watcher = SimpleNamespace(states=[], request_reparse=lambda _p: None)
    monkeypatch.setitem(server.app.state._state, "watcher", watcher)
    monkeypatch.setitem(server.app.state._state, "usage", SimpleNamespace(report=list))
    got = TestClient(server.app, base_url="http://127.0.0.1").post("/api/help").json()
    assert (got["pane"], got["ready"], got["asked"]) == ("%9", ready, asked)


def test_a_marked_pane_outside_the_apps_session_is_not_reused(tap):
    """An older build opened Catch up among the person's sessions and marked it there: that
    pane is theirs now. A tap starts one in the app's own session and leaves it be."""
    theirs = tmux.new_window("library", "theirs", ["sleep", "30"], str(tap.work))
    tmux.run("set-option", "-p", "-t", theirs, help_session.MARK, "1")
    pid = tmux.pane_pid(theirs)
    tap.page.mkdir()
    help_session.help_page.note(tap.page, theirs, made_by="help")  # it named that pane
    old_page(tap)
    pane, how = tap()
    assert (how, pane != theirs) == ("started", True)
    assert {p.session for p in tmux.list_panes() if p.id == pane} == {live.INTERNAL}
    assert tmux.pane_pid(theirs) == pid and tap.sent == []
    assert not (tap.page / "index.html").exists()  # the old page is gone, not shown
    help_session._asked = 0.0
    assert tap(activity="idle") == (pane, "again")  # the next tap: a fresh run, still there
    assert tmux.pane_pid(theirs) == pid


@pytest.mark.parametrize("page", ["index.html", "meta.json"])  # drawn, or still being made
def test_a_page_that_took_its_place_while_it_waited_is_left_alone(tmp_path, page):
    folder = tmp_path / "help"
    folder.mkdir()
    (folder / page).write_text("{}")
    with pytest.raises(ValueError, match="did not make"):
        help_session._anew(folder, tmp_path / "help.json")
    assert [(f.name, f.read_text()) for f in folder.iterdir()] == [(page, "{}")]


def test_a_folder_swapped_while_it_waited_for_the_lock_is_left_alone(tmp_path, monkeypatch):
    folder, locked = tmp_path / "help", help_session.scratch.locked

    def swap(f):  # another maker's page at the address while the refresh waits
        f.rename(tmp_path / "archived")
        f.mkdir()
        (f / "index.html").write_text("theirs")
        return locked(f)
    monkeypatch.setattr(help_session.scratch, "locked", swap)
    with pytest.raises(ValueError, match="did not make"):
        help_session._anew(folder, tmp_path / "help.json")
    assert [f.name for f in folder.iterdir()] == ["index.html"]


def test_a_pane_joins_no_page_without_its_mark(tmp_path):
    (tmp_path / "index.html").write_text("theirs")  # restored there while its agent launched
    with pytest.raises(ValueError, match="did not make"):
        help_session.help_page.note(tmp_path, "%1", made_by="help")
    assert not (tmp_path / "meta.json").exists()


def test_a_new_run_in_the_same_pane_has_a_writer_of_its_own(tmp_path):
    """The conversation a restart closed is not the new page's author, on disk or remembered."""
    folder = tmp_path / help_session.PAGE
    folder.mkdir()
    help_session.help_page.note(folder, "%1", made_by="help")
    (folder / "index.html").write_text("the last run's")
    first = scratch.named(tmp_path, help_session.PAGE)
    scratch.annotate(folder / "meta.json", tmp_path, "agent_session", "closed")
    help_session._anew(folder, tmp_path / "help.json", "%1")
    help_session.help_page.note(folder, updating="")
    (folder / "index.html").write_text("this run's")
    again = scratch.named(tmp_path, help_session.PAGE)
    assert (again["pane"], again["session_id"]) == ("%1", None)
    assert again["inode"] == first["inode"]
    assert scratch._key(again) != scratch._key(first)


def test_a_search_outlived_by_its_run_names_no_writer_for_the_next(tmp_path, monkeypatch):
    folder = tmp_path / help_session.PAGE
    folder.mkdir()
    help_session.help_page.note(folder, "%1", made_by="help", created="2030-01-01T09:00:00+00:00")
    (folder / "index.html").write_text("the last run's")
    found = ["closed", "current"]

    def writers(_pattern, due, **_):
        if len(found) == 2:  # tapped again while the first search reads the transcripts
            help_session.help_page.note(folder, created="2030-01-01T10:00:00+00:00")
        return {name: {"session_id": found.pop(0)} for name in due}

    monkeypatch.setattr(scratch, "_found", {})
    monkeypatch.setattr(scratch, "_missed", {})
    monkeypatch.setattr(scratch.agent_history, "reconcile", lambda: None)
    monkeypatch.setattr(scratch.agent_history, "writers", writers)
    scratch._search([scratch.named(tmp_path, help_session.PAGE)], lambda _e: None)
    assert scratch.named(tmp_path, help_session.PAGE)["session_id"] is None
    scratch._search([scratch.named(tmp_path, help_session.PAGE)], lambda _e: None)
    assert scratch.named(tmp_path, help_session.PAGE)["session_id"] == "current"


def test_a_runs_page_is_told_once_and_not_again_after_a_restart(tmp_path):
    """The button and the push both hear of the page from scratch's news (push.py landed)."""
    root = tmp_path / "scratch"
    folder = root / help_session.PAGE
    folder.mkdir(parents=True)
    help_session.help_page.note(folder, made_by="help")
    (folder / "index.html").write_text("the last run's")

    def daemon():  # its first scan: what is already drawn is old news
        service, sender = manager(tmp_path, Watcher(), [100.0])
        service.scratch, service.shoot = root, lambda _item: None
        service.store.upsert(subscription())
        service.landed()
        return service, sender

    service, sender = daemon()
    help_session._anew(folder, tmp_path / "help.json", "%1")
    service.landed()
    (folder / "index.html").write_text("this run's")
    help_session.help_page.note(folder, updating="")
    service.landed()
    service.landed()
    _, after_restart = daemon()
    assert [(p["tag"], p["url"]) for p in sender.payloads] == [
        ("scratch:help", "/m#view=scratch&open=%2Fscratch%2Fhelp%2F")]
    # the news names the run, by when it was asked for, as the tap's answer does
    assert [(n["url"], n["created"]) for n in service.news] == [
        (sender.payloads[0]["url"], help_session.run(root)[0])]
    assert after_restart.payloads == []


def test_a_taps_answer_is_read_under_the_lock_that_starts_the_run(monkeypatch, tmp_path):
    """Two taps at once: each answer names one run's process, start and page, never the
    first run's page with the process a second tap restarted meanwhile."""
    runs, second = [], threading.Event()

    def start(*_a):
        runs.append(len(runs) + 1)
        if len(runs) == 2:
            second.set()
        return "%9", "working" if len(runs) == 1 else "again"  # one joins a drawn run, one restarts

    def pid(_pane):  # the first tap's lookup gives a second tap every chance to cut in
        second.wait(0.5)
        return f"p{runs[-1]}"
    monkeypatch.setattr(help_session, "start", start)
    monkeypatch.setattr(help_session, "run", lambda _root: (float(runs[-1]), runs[-1] == 1))
    monkeypatch.setattr(help_session.tmux, "pane_pid", pid)
    got = []
    taps = [threading.Thread(target=lambda: got.append(help_session.tap({}, tmp_path, [], "", [])))
            for _ in range(2)]
    for t in taps:
        t.start()
    for t in taps:
        t.join(5)
    assert sorted((g["birth"], g["asked"], g["how"], g["ready"]) for g in got) == [
        ("p1", 1.0, "working", True), ("p2", 2.0, "again", False)]
