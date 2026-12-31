"""The /scratch/ gallery (openbus/scratch.py): what it lists, in what order, and who it
says made each folder."""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from html import unescape
from pathlib import Path
from types import SimpleNamespace

import pytest

from openbus import agent_history, scratch
from openbus.server import WEB_DIR

STYLE = WEB_DIR / "m" / "style.css"
DAEMON_PANES = scratch.daemon_panes  # the real one: the fixture stubs it for every test


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch, tmp_path):
    # An empty agent-history: never a grep of this machine's transcripts, which held
    # scratch's search lock for seconds into the next test that waited on it.
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "agent-history"))
    monkeypatch.setattr(scratch, "_missed", {})
    monkeypatch.setattr(scratch, "_found", {})
    monkeypatch.setattr(scratch, "_roots", {})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {})
    monkeypatch.setattr(agent_history, "reconcile", lambda: None)  # never this machine's index
    monkeypatch.setattr(scratch, "daemon_panes", set)  # nor this machine's Codex daemons
    yield
    _searched()  # none outlives its test's stubs


def _searched():
    """Wait for the author searches under way."""
    for t in threading.enumerate():
        if t.name == scratch.SEARCHER:
            t.join(10)
            assert not t.is_alive()


def _folder(root, name, at, meta=None, page="<title>Its own title</title>"):
    folder = root / name
    folder.mkdir()
    (folder / "index.html").write_text(page)
    if meta is not None:
        (folder / "meta.json").write_text(meta if isinstance(meta, str) else json.dumps(meta))
    for path in folder.iterdir():
        os.utime(path, (at, at))
    return folder


def _resolved(root, states=(), profiles=(), pane_of=lambda _entry: None):
    listed = scratch.items(root)
    scratch.resolve(listed, list(states), list(profiles), pane_of, wait=True)
    return {i["name"]: i for i in listed}, [i["name"] for i in listed]


def test_newest_first_and_titles_fall_back(tmp_path, monkeypatch):
    _folder(tmp_path, "old", 1000, {"title": "Named", "description": "Said so"})
    _folder(tmp_path, "new", 3000, "{not json")  # malformed: as if absent
    _folder(tmp_path, "mid", 2000, ["a", "list"], page="no title here")
    _folder(tmp_path, "amp", 500, None, page="<title>Build &amp; review</title>")
    _folder(tmp_path, "typed", 1500, {"title": 7, "pane": ["%1"]})  # wrong types: ignored
    (tmp_path / "loose.html").write_text("a file, not a folder")
    htm = tmp_path / "htm"
    htm.mkdir()
    (htm / "report.htm").write_text("<title>From an htm</title>")
    os.utime(htm / "report.htm", (100, 100))
    items, order = _resolved(tmp_path)
    assert order == ["new", "mid", "typed", "old", "amp", "htm"]
    assert items["amp"]["title"] == "Build & review" and items["htm"]["title"] == "From an htm"
    assert [items[n]["title"] for n in order[:4]] == ["Its own title", "mid", "Its own title",
                                                      "Named"]
    assert items["old"]["description"] == "Said so"
    assert items["new"]["who"] == "unknown" and items["typed"]["pane"] is None


def test_a_live_pane_names_its_window_and_account(tmp_path, monkeypatch):
    _folder(tmp_path, "mock", 1000, {"pane": "%7", "created": "2026-01-02T03:04:05+00:00"})
    states = [{"pane_id": "%7", "tool": "claude", "session": "web", "window_name": "ui"}]
    profiles = [{"name": "Work", "dir": "/c", "panes": ["%7"], "color": 2}]
    items, _ = _resolved(tmp_path, states, profiles)
    want = {"who": "claude · Work", "where": "web:ui", "pane": "%7", "color": 2}
    assert items["mock"] | want == items["mock"]
    assert items["mock"]["created"] == 1767323045
    page = scratch.page(tmp_path, states, profiles, STYLE)
    assert 'href="/m/#pane=%257"' in page and 'href="mock/"' in page and ":root.light {" in page
    # The account wears the app's own chip, its rules carried over with the colours.
    assert ('<button type="button" class="who tool">claude</button><button type="button" '
            'class="who acct-badge" style="--a:var(--acct-2)"><i class="acct-dot"></i>'
            '<span>Work</span></button>') in page
    assert re.search(r"^\.acct-badge \{", page, re.MULTILINE)


def test_a_closed_pane_falls_back_to_the_transcript_once(tmp_path, monkeypatch):
    calls = []

    def writers(pattern, due, **_):
        calls.append(due)
        return {"gone": {"session_id": "s1"}}

    monkeypatch.setattr(agent_history, "writers", writers)
    running = {"s1": {"session_id": "s1", "harness": "codex", "title": "Billing",
                      "source": "/c/projects/x/s1.jsonl", "running": {"tmux_pane": "%9"}}}
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: running)
    _folder(tmp_path, "gone", 1000, {"pane": "%3", "session": "forged"})  # the agent's key
    _folder(tmp_path, "nobody", 2000)
    items, _ = _resolved(tmp_path, [], [{"name": "Lab", "dir": "/c"}])
    assert items["gone"] | {"who": "codex · Lab", "where": "Billing", "pane": None} == items["gone"]
    assert items["nobody"]["who"] == "unknown"
    # %9 is where its writer runs now, and once the watcher has it, the card links there
    items, _ = _resolved(tmp_path, [{"pane_id": "%9", "tool": "codex", "session": "s",
                                     "window_name": "w"}],
                         pane_of=lambda e: e.get("running", {}).get("tmux_pane"))
    assert items["gone"]["pane"] == "%9"
    # The author is kept in its meta.json, so a restarted daemon never searches again.
    meta = json.loads((tmp_path / "gone" / "meta.json").read_text())
    assert meta == {"pane": "%3", "session": "forged", "agent_session": "s1",
                    "agent_for_pane": "%3",
                    "generated": ["agent_session", "agent_for_pane"]}
    (tmp_path / "gone" / "index.html").write_text("rewritten")
    items, _ = _resolved(tmp_path)
    assert items["gone"]["where"] == "Billing"
    once = [{"gone": (1000, 1000), "nobody": (2000, 2000)}]
    assert calls == once  # found is stored, a miss waits to retry
    later = time.time() + scratch._RETRY + 1
    monkeypatch.setattr(scratch.time, "time", lambda: later)
    _resolved(tmp_path)
    assert calls == once  # nor ever again: a day old, never found


def test_the_gallery_never_waits_for_the_author_search(tmp_path, monkeypatch):
    asked, answer, searches = threading.Event(), threading.Event(), []

    def writers(_pattern, due, **_):
        searches.append(set(due))
        asked.set()
        assert answer.wait(10)
        return {n: {"session_id": f"s-{n}"} for n in due}

    monkeypatch.setattr(agent_history, "writers", writers)
    # Named by Codex's shared daemon, so %6 may not be its writer's: no card says so yet.
    _folder(tmp_path, "tides", time.time(), {"pane": "%6"})
    states = [{"pane_id": "%6", "tool": "codex", "session": "s", "window_name": "first"}]
    try:
        page = scratch.page(tmp_path, states, [], STYLE)  # answered while the search runs
        assert asked.wait(10)
        assert "tides" in page and "s:first" not in page
        _folder(tmp_path, "late", time.time())  # landed meanwhile: searched for after
        _folder(tmp_path, "later", time.time())  # and this one, in the same next search
        scratch.page(tmp_path, states, [], STYLE)
        assert sum(t.name == scratch.SEARCHER for t in threading.enumerate()) == 1
        before = scratch.tag(scratch.items(tmp_path), states)
    finally:
        answer.set()
    _searched()
    assert searches == [{"tides"}, {"late", "later"}]
    assert json.loads((tmp_path / "late" / "meta.json").read_text())["agent_session"] == "s-late"
    assert scratch.tag(scratch.items(tmp_path), states) != before  # the open gallery reloads


def test_folders_of_one_name_are_searched_for_apart(tmp_path, monkeypatch):
    now, searches = time.time(), []
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, **_: searches.append(due) or {
        n: {"session_id": "old" if at < now - 50 else "new"} for n, (at, _) in due.items()})
    archived, live = tmp_path / ".archive", tmp_path
    archived.mkdir()
    _folder(archived, "tides", now - 100)
    _folder(live, "tides", now)
    queued = {scratch._key(i): i for root in (archived, live) for i in scratch.items(root)}
    monkeypatch.setattr(scratch, "_queued", queued)  # both came while a search ran
    scratch._work(lambda _entry: None)
    assert [len(due) for due in searches] == [1, 1]
    assert [json.loads((root / "tides" / "meta.json").read_text())["agent_session"]
            for root in (archived, live)] == ["old", "new"]


def test_a_search_that_ends_as_the_page_is_drawn_still_reloads_it(tmp_path, monkeypatch):
    _folder(tmp_path, "tides", time.time(), {"pane": "%6"})
    states = [{"pane_id": "%6", "tool": "codex", "session": "s", "window_name": "first"}]
    resolve = scratch.resolve
    monkeypatch.setattr(scratch, "resolve", lambda *a, **k: (resolve(*a, **k), _searched()))
    page = scratch.page(tmp_path, states, [], STYLE)
    assert "s:first" not in page
    assert f"seen={scratch.tag(scratch.items(tmp_path), states)}" not in page


def test_a_page_being_made_has_not_stopped_while_its_writer_is_searched_for(tmp_path,
                                                                          monkeypatch):
    (tmp_path / "wip").mkdir()
    (tmp_path / "wip" / "meta.json").write_text(json.dumps({"pane": "%6"}))
    listed = scratch.items(tmp_path)
    states = [{"pane_id": "%6", "tool": "codex", "session": "s", "activity": "running"}]
    scratch.resolve(listed, states, [])
    assert (listed[0]["pane"], listed[0]["sure"], listed[0]["state"]) == (None, False, "working")
    _searched()
    scratch._missed.clear()
    listed = scratch.items(tmp_path)
    before = scratch.tag(listed)
    scratch.resolve(listed, [], [])  # the pane it names closed: its writer may be in another
    assert listed[0]["state"] == "working"
    _searched()
    assert scratch.tag(scratch.items(tmp_path)) != before  # nobody found: the card says so


def test_a_codex_panes_meta_json_is_checked_against_the_transcript(tmp_path, monkeypatch):
    # Codex's shared app-server daemon writes the first Codex pane into every session's
    # meta.json: the transcript's writer wins, where it runs (named as the phone names that
    # pane: its title, not tmux's "Codex") or by its title once it has gone; with no writer
    # found, the named pane stands.
    found = {"moved": {"session_id": "t2"}, "gone": {"session_id": "t3"}}
    monkeypatch.setattr(agent_history, "writers",
                        lambda _p, due, **_: {n: found[n] for n in due if n in found})
    running = {"t2": {"session_id": "t2", "harness": "codex", "running": {"thread": "t2"}},
               "t3": {"session_id": "t3", "harness": "codex", "title": "Billing"}}
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: running)
    for name in ("moved", "unfound"):  # unfound: nothing in the transcripts yet
        _folder(tmp_path, name, time.time() - scratch.STALL - 60, {"pane": "%6"})
    _folder(tmp_path, "gone", time.time() - 60, {"pane": "%6"})  # made just now
    states = [{"pane_id": "%6", "tool": "codex", "session": "s", "window_name": "first"},
              {"pane_id": "%44", "tool": "codex", "session": "s", "window_name": "Codex",
               "title": "Crawlspace export", "activity": "running"}]
    items, _ = _resolved(tmp_path, states, pane_of=lambda e: e.get("running") and "%44")
    assert (items["moved"]["pane"], items["moved"]["where"]) == ("%44", "s:Crawlspace export")
    assert (items["gone"]["pane"], items["gone"]["where"]) == (None, "Billing")
    assert (items["unfound"]["pane"], items["unfound"]["where"]) == ("%6", "s:first")
    assert all(items[n]["who"] == "codex" for n in items)
    # progress follows the writer's pane too: %6 has sat idle since long before STALL, and a
    # writer that has left every pane has stopped, however new the folder
    assert [items[n]["state"] for n in ("moved", "gone", "unfound")] == [
        "working", "stopped", "stopped"]
    # Without the binary the index still names the writer, but not where it is: the pane
    # named stands, state and all, rather than passing for a writer that has gone
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: None)
    monkeypatch.setattr(agent_history, "indexed", lambda ids: {k: running[k] for k in ids})
    items, _ = _resolved(tmp_path, states, pane_of=lambda e: e.get("running") and "%44")
    assert all(items[n]["pane"] == "%6" and items[n]["where"] == "s:first" for n in items)
    assert [items[n]["state"] for n in ("moved", "gone")] == ["stopped", "quiet"]
    # So does a writer whose liveness the binary could not tell (its process scan failed);
    # one it knows alive, in a pane no status bar names, has not stopped: unlinked, it
    # works on until STALL
    running["t2"]["running_unknown"] = True
    running["t3"] = {**running["t3"], "running": {"thread": "t3"}}
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: running)
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: None)
    assert (items["moved"]["pane"], items["moved"]["state"]) == ("%6", "stopped")
    assert (items["gone"]["pane"], items["gone"]["state"]) == (None, "working")


def test_where_names_a_pane_as_the_phone_does():
    pane = {"session": "dev", "window_name": "bash", "label": "dev:4", "pane_id": "%2"}
    assert scratch.where(pane) == "dev:4"  # the label of an unnamed window says the session
    assert scratch.where({**pane, "title": "Build"}) == "dev:Build"
    assert scratch.where({**pane, "label": "Resolve PR 38"}) == "dev:Resolve PR 38"


def test_a_pane_id_from_an_earlier_tmux_server_is_not_trusted(tmp_path, monkeypatch):
    _folder(tmp_path, "old", 1000, {"pane": "%7"})  # this test's process began long after
    states = [{"pane_id": "%7", "tool": "claude", "session": "s", "window_name": "w",
               "birth": str(os.getpid())}]
    items, _ = _resolved(tmp_path, states)
    assert items["old"]["pane"] is None and items["old"]["who"] == "unknown"
    page = scratch.page(tmp_path, states, [], STYLE)
    assert '<p class="by"><span class="tool">unknown</span><span' in page


def test_a_pane_respawned_under_its_recorded_tmux_server_keeps_its_page(tmp_path, monkeypatch):
    # A server never reuses a %N: once a listing has noted the pane's server in meta.json,
    # the pane keeps its page after its program restarts (respawn-pane, a resume) younger
    # than the folder; a record from before (another server's) is replaced. A page imported
    # from another machine or boot names another server, whatever its pid and start.
    _folder(tmp_path, "kept", 1000, {"pane": "%7"})
    _folder(tmp_path, "revised", 1000, {"pane": "%7", "server": "old-boot:3:3"})
    started = {"41": 500, "40": 10}  # the pane's pid, then its server's
    monkeypatch.setattr(scratch.tmux, "proc_stat",
                        lambda pid: ["S", "40" if pid == "41" else "1", *["0"] * 17, str(pid)])
    monkeypatch.setattr(scratch.tmux, "started_at", lambda ticks: started.get(ticks, 5000))
    states = [{"pane_id": "%7", "tool": "antigravity", "session": "s", "window_name": "w",
               "birth": "41"}]
    _resolved(tmp_path, states)
    started["41"] = 5000  # respawned since
    _folder(tmp_path, "imported", 1000, {"pane": "%7", "server": "other-boot:40:40"})
    items, _ = _resolved(tmp_path, states)
    assert {n: i["pane"] for n, i in items.items()} == {
        "kept": "%7", "revised": "%7", "imported": None}


def test_nothing_outside_scratch_is_listed_or_read(tmp_path, monkeypatch):
    root, outside = tmp_path / "scratch", tmp_path / "outside"
    root.mkdir()
    _folder(tmp_path, "outside", 1000, {"title": "OUTSIDE-TITLE"})
    (root / "escape").symlink_to(outside)
    inner = _folder(root, "inner", 1000, page="<title><script>x</script></title>")
    (inner / "meta.json").symlink_to(outside / "meta.json")
    (inner / "leak.html").symlink_to(outside / "index.html")
    loop = _folder(root, "loop", 700)
    (loop / "meta.json").symlink_to(loop / "meta.json")  # a symlink loop: as if absent
    linked = _folder(root, "linked", 900, {"description": "no title"}, page="local")
    (linked / "index.html").unlink()
    (linked / "index.html").symlink_to(outside / "index.html")
    (linked / "report.pdf").write_text("pdf")
    os.utime(linked / "report.pdf", (900, 900))  # published long ago, not landing now
    items, order = _resolved(root)
    assert sorted(order) == ["inner", "linked", "loop"]
    assert items["inner"]["title"] == "inner"  # its <title> has no text
    assert items["linked"]["href"] == "linked/report.pdf" and items["linked"]["title"] == "linked"
    _folder(root, "xss", 1000, {"title": "<img src=x onerror=alert(1)>"})
    page = scratch.page(root, [], [], STYLE)
    assert "OUTSIDE-TITLE" not in page and "<img src=x" not in page and "&lt;img" in page


def _entry(index, harness, sid, source, started, last, parent=None, *, noted=True):
    """`noted`: its parent in its front matter too, not only in where it is filed."""
    path = index / harness / (f"{parent}/{sid}.md" if parent else f"{sid}.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = {"harness": harness, "session_id": sid, "parent_session": noted and parent,
              "source": str(source), "title": sid, "started": started, "last_active": last}
    path.write_text("---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in fields.items() if v)
                    + "---\n\n# body\n")


def test_indexed_opens_only_the_entries_asked_for(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    when = "2026-01-01T10:00:00Z"
    for sid, parent in (("a", None), ("sub", "a"), ("other", None)):
        _entry(tmp_path / "index", "claude", sid, "/none", when, when, parent)
    real, opened = Path.open, []
    monkeypatch.setattr(Path, "open", lambda p, *a: opened.append(p.stem) or real(p, *a))
    assert set(agent_history.indexed(["a", "sub", "gone"])) == {"a", "sub"}
    assert sorted(opened) == ["a", "sub"]


def test_indexed_walks_the_index_again_only_for_an_entry_not_where_it_was(tmp_path, monkeypatch):
    # The gallery asks for the same few entries on every load: one walk of thousands answers
    # them until one is new, has moved, or was copied (a subagent under another parent), or
    # for at most a minute (a copy into a parent dir already there shows in no harness dir).
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(agent_history.time, "monotonic", lambda: 0)  # within one minute
    index, when = tmp_path / "index", "2026-01-01T10:00:00Z"
    _entry(index, "claude", "a", "/none", when, when)
    for parent in "bc":  # there before the walks: what lands in them below shows in no harness dir
        (index / "codex" / parent).mkdir(parents=True)
    real, walks = Path.glob, []
    monkeypatch.setattr(Path, "glob", lambda p, *a, **k: walks.append(p) or real(p, *a, **k))
    assert set(agent_history.indexed(["a"])) == {"a"}
    assert set(agent_history.indexed(["a"])) == {"a"}
    (index / "claude" / ".tmp-1").write_text((index / "claude" / "a.md").read_text())
    assert set(agent_history.indexed(["a"])) == {"a"}  # an active entry, mid-rewrite
    (index / "claude" / ".tmp-1").rename(index / "claude" / "a.md")
    os.utime(index / "claude", (2, 2))  # what that does, however coarse the clock
    assert set(agent_history.indexed(["a"])) == {"a"}
    assert len(walks) == 1
    _entry(index, "codex", "sub", "/none", when, when, parent="b")
    assert set(agent_history.indexed(["a", "sub"])) == {"a", "sub"}
    assert len(walks) == 2
    (index / "codex" / "b" / "sub.md").rename(index / "codex" / "c" / "sub.md")
    assert agent_history.indexed(["sub"])["sub"]["entry"] == str(index / "codex/c/sub.md")
    assert len(walks) == 3
    assert agent_history.indexed(["sub"])["sub"]["entry"] == str(index / "codex/c/sub.md")
    assert len(walks) == 3
    _entry(index, "codex", "sub", "/copy", when, when, parent="d")  # a copy, under a new parent
    assert {e["source"] for e in agent_history._entries(only={"sub"})} == {"/none", "/copy"}
    assert len(walks) == 4
    _entry(index, "codex", "other", "/none", when, when, parent="e")
    assert {e["source"] for e in agent_history._entries(only={"sub"})} == {"/none", "/copy"}
    assert len(walks) == 5
    _entry(index, "codex", "sub", "/again", when, when, parent="e")  # into a dir already there
    assert {e["source"] for e in agent_history._entries(only={"sub"})} == {"/none", "/copy"}
    monkeypatch.setattr(agent_history.time, "monotonic", lambda: agent_history._REWALK)
    assert {e["source"] for e in agent_history._entries(only={"sub"})} == {
        "/none", "/copy", "/again"}
    assert len(walks) == 6


def test_writers_finds_the_session_that_named_the_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    index = tmp_path / "index"
    for name, text in {"a": "wrote $TMUXRC_SCRATCH_DIR/mock/index.html", "b": "/scratch/mockup/ "
                       "/scratch/mock+draft/x /scratch/design%20v2/",
                       "sub": '{"path":"/x/scratch/report/index.html"}',
                       "late": "/scratch/mock/ again", "long": "/scratch/mock/ passed on",
                       "w": json.dumps({"cmd": 'K=${TMUXRC_SCRATCH_DIR:-"$HOME/s/scratch"}/kit'}),
                       "talk": "why does /scratch/kit/ say choose a pane"}.items():
        (tmp_path / f"{name}.jsonl").write_text(text)
    _entry(index, "claude", "a", tmp_path / "a.jsonl", "2026-01-01T10:00:00Z",
           "2026-01-01T11:00:00Z")
    day = tmp_path / "sessions" / "2026" / "01" / "01"  # where Codex keeps its rollouts
    day.mkdir(parents=True)  # (not tmp_path: their glob would walk every pytest dir)
    (tmp_path / "b.jsonl").rename(rollout := day / "rollout-2026-01-01T09-00-00-b.jsonl")
    _entry(index, "codex", "b", rollout, "2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z")
    _entry(index, "claude", "mid", tmp_path / "none.jsonl", "2026-01-01T10:20:00Z",
           "2026-01-01T10:50:00Z", parent="a")
    _entry(index, "claude", "sub", tmp_path / "sub.jsonl", "2026-01-01T10:30:00Z",
           "2026-01-01T10:40:00Z", parent="mid", noted=False)  # as Codex's v2 subagents
    _entry(index, "claude", "long", tmp_path / "long.jsonl", "2025-12-01T10:00:00Z",
           "2026-01-03T11:00:00Z")  # open all along: it only passed the link on
    _entry(index, "claude", "late", tmp_path / "late.jsonl", "2026-01-02T10:00:00Z",
           "2026-01-02T11:00:00Z")
    _entry(index, "claude", "w", tmp_path / "w.jsonl", "2025-11-01T10:00:00Z",
           "2026-01-01T11:00:00Z")  # wrote "kit", then a later one's subagent talked of it
    _entry(index, "claude", "talk", tmp_path / "talk.jsonl", "2026-01-01T10:05:00Z",
           "2026-01-01T11:00:00Z", parent="a")
    # a resumed, segmented Codex thread
    (day / "rollout-2026-01-01T09-00-00-t1_1.jsonl").write_text("/scratch/resumed/")
    (day / "rollout-2026-01-01T09-30-00-t1.jsonl").write_text("later turns")
    _entry(index, "codex", "t1", day / "rollout-2026-01-01T09-30-00-t1.jsonl",
           "2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z")
    at = 1767262200  # 2026-01-01T10:10:00Z
    found = agent_history.writers(scratch._MENTION, {"mock": at, "report": at + 1500,
                                                     "mockup": at, "missing": at,
                                                     "resumed": at, "mock+draft": at,
                                                     "design v2": at, "kit": at})
    # "mock" is not "mockup"; a subagent's work, nested or not, its parent noted or only where it
    # is filed, is its root's; the later one that only mentions it is not its writer
    assert {n: e["session_id"] for n, e in found.items()} == {"mock": "a", "mockup": "b",
                                                              "report": "a", "resumed": "t1",
                                                              "mock+draft": "b", "design v2": "b",
                                                              "kit": "a"}
    # unless the one preferred (in the pane its meta.json names) named it too
    found = agent_history.writers(scratch._MENTION, {"kit": at, "mock": at}, pick=lambda _n, rs:
                                  next((r for r in rs if r["session_id"] == "w"), rs[0]))
    assert {n: e["session_id"] for n, e in found.items()} == {"kit": "w", "mock": "a"}


def test_of_sessions_naming_a_page_the_one_in_its_pane_wrote_it(tmp_path, monkeypatch):
    # "w" wrote "kit" from %5; a subagent of "a", started later, only talked of it since
    history, root = tmp_path / "agent-history", tmp_path / "s"
    root.mkdir()
    for sid, text, started, parent in (
            ("w", "mkdir ${TMUXRC_SCRATCH_DIR:-$HOME/s/scratch}/kit", "2025-11-01T10:00:00Z", None),
            ("a", "", "2026-01-01T09:00:00Z", None),
            ("talk", "why does /scratch/kit/ say choose a pane", "2026-01-01T10:05:00Z", "a")):
        (tmp_path / f"{sid}.jsonl").write_text(text)
        _entry(history / "index", "claude", sid, tmp_path / f"{sid}.jsonl", started,
               "2026-01-01T11:00:00Z", parent)
    _folder(root, "kit", 1767262200, {"pane": "%5"})  # 2026-01-01T10:10:00Z
    at = {"w": "%5", "a": "%7"}
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        s: {"session_id": s, "running": {"tmux_pane": at[s]}} for s in ids})
    monkeypatch.setattr(agent_history, "binary", lambda: "agent-history")
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    states = [{"pane_id": p, "tool": "claude", "session": "s"} for p in at.values()]
    pane_of = lambda e: e["running"]["tmux_pane"]  # noqa: E731
    assert scratch.maker(root, "kit", states, pane_of)["pane_id"] == "%5"
    assert json.loads((root / "kit" / "meta.json").read_text())["agent_session"] == "w"
    # a Codex writer ahead keeps its place: every Codex session stamps the daemon's pane
    day = history / "sessions" / "2026" / "01" / "01"
    day.mkdir(parents=True)
    (rollout := day / "rollout-2026-01-01T10-06-00-cx.jsonl").write_text(
        "*** Add File: /scratch/plan/index.html")
    _entry(history / "index", "codex", "cx", rollout, "2026-01-01T10:06:00Z",
           "2026-01-01T11:00:00Z")
    (tmp_path / "w.jsonl").write_text("talked of /scratch/plan/ in %5")
    _folder(root, "plan", 1767262200, {"pane": "%5"})
    at["cx"] = "%9"
    scratch.maker(root, "plan", states, pane_of)
    assert json.loads((root / "plan" / "meta.json").read_text())["agent_session"] == "cx"
    # nor does a Codex daemon's pane, whatever runs there now: only a Codex session claims it
    monkeypatch.setattr(scratch, "daemon_panes", lambda: {"%5"})
    (tmp_path / "w.jsonl").write_text("/scratch/map/")
    (tmp_path / "talk.jsonl").write_text("/scratch/map/")
    _folder(root, "map", 1767262200, {"pane": "%5"})
    scratch.maker(root, "map", states, pane_of)
    assert "agent_session" not in json.loads((root / "map" / "meta.json").read_text())
    # the gallery's background search picks the same way
    monkeypatch.setattr(scratch, "daemon_panes", set)
    (tmp_path / "w.jsonl").write_text("cp page.html /scratch/atlas/")
    (tmp_path / "talk.jsonl").write_text("/scratch/atlas/")
    _folder(root, "atlas", 1767262200, {"pane": "%5"})
    monkeypatch.setattr(scratch, "_queued", {scratch._key(i): i for i in scratch.items(root)
                                             if i["name"] == "atlas"})
    scratch._work(pane_of)
    assert json.loads((root / "atlas" / "meta.json").read_text())["agent_session"] == "w"


def test_a_page_saved_as_a_subagents_goes_to_its_root_session(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "history"))
    index, when = tmp_path / "history" / "index", "2026-01-01T10:00:00Z"
    for sid, parent in (("a", None), ("mid", "a"), ("sub", "mid")):
        _entry(index, "codex", sid, "/none", when, when, parent, noted=False)
    (index / "codex" / "a" / "torn.md").write_text("")  # incomplete: no session's
    assert [e["session_id"] for e in agent_history.family("a", tmp_path / "history")] == [
        "a", "mid", "sub"]
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        sid: {"session_id": sid, "harness": "codex", "running": sid == "a"} for sid in ids})
    root = tmp_path / "scratch"
    root.mkdir()
    _folder(root, "tides", 1000, {"agent_session": "sub", "generated": ["agent_session"]})
    _folder(root, "named", 1000, {"agent_session": "sub"})  # an agent's own word stands
    states = [{"pane_id": "%4", "tool": "codex", "session": "s"}]
    pane_of = lambda e: "%4" if e["running"] else None  # noqa: E731
    (mid := index / "codex" / "a" / "mid.md").rename(tmp_path / "mid.md")
    assert _resolved(root, states, pane_of=pane_of)[0]["tides"]["session_id"] == "sub"
    (tmp_path / "mid.md").rename(mid)  # indexed since: looked up again
    items, _ = _resolved(root, states, pane_of=pane_of)
    assert (items["tides"]["pane"], items["named"]["pane"]) == ("%4", None)
    assert [json.loads((root / n / "meta.json").read_text())["agent_session"]
            for n in ("tides", "named")] == ["a", "sub"]
    assert scratch.tag(list(items.values())) == scratch.tag(scratch.items(root))  # no reload


def test_an_empty_gallery_says_how_agents_publish_there(tmp_path):
    page = scratch.page(tmp_path, [], [], STYLE, docs="/docs/x/")
    assert '<section id="empty">' in page and 'class="empty"' in page  # Archived, Back stay
    assert page.count('href="/docs/x/"') == 2  # the header's About, and the empty state's
    # the snippet shown is the one documented, word for word
    doc = (WEB_DIR.parent / "docs/scratch.md").read_text()
    block = doc.split("## The agent snippet\n\n", 1)[1].split("\n\n", 1)[0]
    shown = re.search(r"<pre>(.*?)</pre>", page, re.DOTALL).group(1)
    assert unescape(shown) == " ".join(line.strip() for line in block.splitlines())  # unwrapped
    assert all(f"{t}-template/" in shown for t in ("page", "pr-status", "diagram"))
    _folder(tmp_path, "one", 1000)
    assert '<section id="empty" hidden>' in scratch.page(tmp_path, [], [], STYLE)


def test_the_tag_changes_with_what_the_open_gallery_shows(tmp_path, monkeypatch):
    """The open gallery reloads when its tag changes: a folder coming, its page or
    thumbnail landing, a folder archived. Nothing else, or it would reload for nothing."""
    monkeypatch.setattr(scratch, "_writers", lambda *_, **__: set())
    tag = lambda: scratch.tag(scratch.items(tmp_path))  # noqa: E731
    _folder(tmp_path, "one", 1000)
    before = tag()
    assert tag() == before
    wip = tmp_path / "wip"
    wip.mkdir()
    (wip / "meta.json").write_text('{"title": "wip"}')  # a page in progress shows at once
    assert tag() != before
    seen = tag()
    (wip / "index.md").write_text("# wip")
    assert tag() != seen
    seen = tag()
    (wip / "thumb.webp").write_bytes(b"x")
    assert tag() != seen
    seen = tag()
    (wip / "meta.json").write_text('{"title": "wip", "description": "Generated later."}')
    assert tag() != seen
    page = scratch.page(tmp_path, [], [], STYLE)  # sorted its own way: still the same tag
    assert "seen=LISTING_TAG" not in page and tag() in page
    seen = tag()
    scratch.act(tmp_path, "archive", ["one"])
    assert tag() != seen


def test_a_page_in_progress_changes_the_tag_only_when_it_stops(tmp_path, monkeypatch):
    """Not with the clock: one being made keeps the open gallery as it is until its agent's
    pane closes or it gets too old, and one abandoned long ago never reloads it again."""
    now = time.time()
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    tag = lambda at, states: (monkeypatch.setattr(scratch.time, "time", lambda: at),  # noqa: E731
                              scratch.tag(scratch.items(tmp_path), states))[1]
    _folder(tmp_path, "old", now - scratch.STUCK - 60, {"updating": "more charts", "pane": "%2"})
    wip = _folder(tmp_path, "wip", now, {"updating": "a new section", "pane": "%1"})
    os.utime(wip / "meta.json", (now, now))
    running = [{"pane_id": "%1", "activity": "running"}]
    assert tag(now, running) == tag(now + 600, running) == tag(now + 600, [{"pane_id": "%1"}])
    assert tag(now, running) != tag(now, [])  # its pane closed: stopped
    assert tag(now, running) != tag(now + scratch.STUCK + 1, running)
    assert tag(now, []) != tag(now, [{"pane_id": "%1"}])  # its pane back: going again
    before = tag(now, [])
    (wip / "meta.json").write_text(json.dumps({"updating": "a new section", "pane": "%3"}))
    assert tag(now, []) != before  # another agent took it over


def test_a_page_whose_writer_moved_changes_the_tag_when_that_writer_stops(tmp_path,
                                                                          monkeypatch):
    """The card follows its writer to the pane it runs in now (resolve): the tag does too,
    with no search of its own."""
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, **_: {n: {"session_id": "t"}
                                                                  for n in due})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {"t": {
        "session_id": "t", "harness": "codex", "running": {"thread": "t"}}})
    _folder(tmp_path, "wip", time.time() - 60, {"updating": "more", "pane": "%6"})
    writer = [{"pane_id": "%44", "tool": "codex", "activity": "running", "birth": "1"}]
    _resolved(tmp_path)  # its search, answered
    page = scratch.page(tmp_path, writer, [], STYLE, pane_of=lambda _e: "%44")  # %6 closed
    monkeypatch.setattr(agent_history, "writers", lambda *_, **__: pytest.fail("no search"))
    tag = lambda states: scratch.tag(scratch.items(tmp_path), states)  # noqa: E731
    assert f"seen={tag(writer)}" in page  # the open gallery's next check: no reload
    scratch.opened(tmp_path, [("wip", 0)], 1, writer)  # Recent: by meta.json's pane alone
    assert tag(writer) == tag([{**writer[0], "activity": "idle"}]) != tag([])
    assert tag(writer) != tag([{**writer[0], "birth": "another"}])  # its id, recycled
    drawn = lambda states: scratch.drawn_from(scratch.items(tmp_path), states)  # noqa: E731
    assert drawn(writer) != drawn([{**writer[0], "activity": "idle"}])  # kept gallery: drawn again


def test_a_folder_with_only_its_meta_json_is_a_page_being_made(tmp_path, monkeypatch):
    now = scratch.time.time()
    for name, pane in (("wip", "%1"), ("idle", "%2"), ("long", "%3"), ("gone", "%9"),
                       ("bare", None), ("old", None)):
        meta = {"title": name, "pane": pane, "created": scratch.datetime.fromtimestamp(
            now - (7200 if name in ("old", "long") else 60)).isoformat()}
        _folder(tmp_path, name, now, meta).joinpath("index.html").unlink()
    (tmp_path / "idle" / "thumb.webp").write_bytes(b"")  # a sidecar is no page either
    _folder(tmp_path, "done", now, {"pane": "%1"})
    (tmp_path / "empty").mkdir()  # nothing at all: not listed
    states = [{"pane_id": "%1", "activity": "waiting", "waiting_on": "external",
               "headline": "running the visual tests", "session": "dev", "window_name": "ui"},
              {"pane_id": "%2", "activity": "idle", "state_since": now - 60},
              {"pane_id": "%3", "activity": "idle", "state_since": now - scratch.STALL - 1}]
    items, _ = _resolved(tmp_path, states)
    assert "empty" not in items and not items["done"]["pending"]
    assert items["wip"]["href"] == "wip/" and items["wip"]["page"] is None
    assert {n: i["state"] for n, i in items.items() if i["pending"]} == {
        "wip": "working", "idle": "quiet", "long": "stopped", "gone": "stopped",
        "bare": "working", "old": "stopped"}
    assert scratch.progress({"activity": "idle", "agents": 1}, "%1", now) == "working"
    card = scratch._card(items["wip"])
    assert '<span class="working">In progress' in card
    assert 'aria-label="wip: In progress">wip</a>' in card  # the thumb's state, read aloud
    # an earlier page's thumbnail neither hides the state nor is polled in its place
    assert '<span class="quiet">In progress' in scratch._card(items["idle"])
    assert '<span class="stopped">' in scratch._card(items["long"])  # nothing left to poll for
    shot = []
    out = scratch.page(tmp_path, states, [], STYLE, sidecars=shot.extend)
    assert sorted(i["name"] for i in shot) == ["done"]  # nothing to shoot while pending
    order = [m[1] for m in re.finditer(r'data-name="([^"]+)"', out)]  # in progress: first
    assert set(order[:3]) == {"wip", "idle", "bare"}  # not those whose agent stopped
    def who():  # the panes, accounts and stylesheet, asked only of a pending folder
        return states, [], STYLE
    page = scratch.placeholder(tmp_path, "wip", who)
    assert "<h1>wip</h1>" in page and "Now: running the visual tests" in page
    assert 'href="/m/#pane=%251">dev:ui</a> · started 1m ago' in page
    assert "setTimeout(ask, 5000)" in page and 'class="working"' in page
    assert "setTimeout(ask, 60000)" in scratch.placeholder(tmp_path, "old", who)
    assert scratch.placeholder(tmp_path, "done", who) is None
    (tmp_path / "bare" / "app.css").write_text("")  # a site's asset before its index
    assert "<h1>bare</h1>" in scratch.placeholder(tmp_path, "bare", who)
    os.utime(tmp_path / "bare" / "app.css", (now - 120, now - 120))  # loose files, finished
    assert scratch.placeholder(tmp_path, "bare", who) is None
    assert scratch.placeholder(tmp_path, "nope", who) is None
    (tmp_path / "wip" / "report.html").write_text("")  # a page not at its index: no spinner
    assert scratch.placeholder(tmp_path, "wip", who) is None


def test_a_page_never_made_stops_however_busy_its_pane(tmp_path, monkeypatch):
    # The pane named a page hours ago, then went on to publish others while it ran on.
    now = scratch.time.time()
    old = scratch.datetime.fromtimestamp(now - scratch.STUCK - 60).isoformat()
    _folder(tmp_path, "story", now, {"title": "Story", "pane": "%5", "created": old,
                                     "updating": "being built"}).joinpath("index.html").unlink()
    _folder(tmp_path, "overview", now, {"title": "Overview", "pane": "%5", "created": old})
    _folder(tmp_path, "rev", now, {"pane": "%5", "updating": "the intro"})
    _folder(tmp_path, "other", now, {"title": "Other", "pane": "%8"})
    os.utime(tmp_path / "rev" / "meta.json", (now - scratch.STUCK - 60,) * 2)  # marked long ago
    states = [{"pane_id": "%5", "activity": "running", "headline": "reshooting a screenshot"}]
    items, _ = _resolved(tmp_path, states)
    assert (items["story"]["state"], scratch.status(items["rev"])) == ("stopped", "Update stopped")
    page = scratch.placeholder(tmp_path, "story", lambda: (states, [], STYLE))
    assert 'class="stopped"' in page and "Now:" not in page and "No page was made." in page
    assert "<p>Its newer pages: " in page and '<a href="/scratch/overview/">Overview</a>' in page
    assert "Other" not in page  # another pane's


def test_an_updating_page_keeps_its_thumbnail_and_says_so(tmp_path, monkeypatch):
    now = scratch.time.time()
    for name, pane in (("rev", "%1"), ("gone", "%9"), ("idle", "%3"), ("done", "%1")):
        meta = {"title": name, "pane": pane, "created": "2020-01-01T00:00:00"}
        _folder(tmp_path, name, now, {**meta, "updating": "the intro"} if name != "done" else meta)
        (tmp_path / name / "thumb.webp").write_bytes(b"")
    os.utime(tmp_path / "idle" / "meta.json", (now - scratch.STALL - 1,) * 2)  # marked long ago
    # a pane opened since the page was published, but before its update began
    monkeypatch.setattr(scratch, "made_in", lambda _pane, at, *_: at > now - scratch.STALL)
    states = [{"pane_id": "%1", "activity": "running"},
              {"pane_id": "%3", "activity": "idle", "state_since": now - scratch.STALL - 1}]
    items, _ = _resolved(tmp_path, states)
    assert not any(i["pending"] for i in items.values())  # published: never "In progress"
    assert {n: (i["updating"], i["state"]) for n, i in items.items() if i["updating"]} == {
        "rev": ("the intro", "working"), "gone": ("the intro", "stopped"),
        "idle": ("the intro", "stopped")}
    assert not items["done"]["updating"]
    assert items["done"]["pane"] == "%1"  # an update just finished: its reviser still named
    card = scratch._card(items["rev"])
    assert (f'rev/thumb.webp?v={items["rev"]["thumb"]}" alt="" loading="lazy">'
            '<span class="badge working">Updating</span>') in card
    assert 'aria-label="rev: Updating">rev</a>' in card
    assert '<span class="badge stopped">Update stopped</span>' in scratch._card(items["gone"])
    assert "badge" not in scratch._card(items["done"]) and "aria-label" not in scratch._card(
        items["done"])
    label, bar = scratch.bar(tmp_path, "rev", states)
    assert label == "Updating" and "Updating: the intro · reloads when done" in bar
    assert "setTimeout(ask, 5000)" in bar and 'id="offline"' in bar
    assert scratch.bar(tmp_path, "gone", states)[0] == "Update stopped"
    assert scratch.bar(tmp_path, "done", states) is None
    assert scratch.bar(tmp_path, "no", states) is None


def test_a_revision_is_read_from_its_revisers_pane_not_its_authors_session(tmp_path,
                                                                          monkeypatch):
    # Session a made the page and has exited; session b, in a Codex pane, revises it now.
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {
        "a": {"session_id": "a", "harness": "claude", "title": "First draft"}})
    _folder(tmp_path, "page", time.time(), {"pane": "%7", "agent_session": "a",
                                            "updating": "the intro"})
    states = [{"pane_id": "%7", "tool": "codex", "session": "s", "activity": "running"}]
    items, _ = _resolved(tmp_path, states)
    assert (items["page"]["pane"], items["page"]["state"]) == ("%7", "working")
    # Its mark names %6, the first Codex pane (Codex's shared daemon names it for every
    # session), closed since: the reviser is searched for from the mark, found in %44, and
    # never saved as the author; the page's own bar finds it too.
    due = []
    monkeypatch.setattr(agent_history, "writers", lambda _p, d, **_: due.append(d) or {
        "page": {"session_id": "b"}})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {
        "b": {"session_id": "b", "harness": "codex", "running": {"thread": "b"}}})
    meta = tmp_path / "page" / "meta.json"
    meta.write_text(json.dumps({"pane": "%6", "agent_session": "a", "updating": "the intro"}))
    states = [{"pane_id": "%44", "tool": "codex", "session": "s", "activity": "running"}]
    items, _ = _resolved(tmp_path, states, pane_of=lambda e: e.get("running") and "%44")
    assert (items["page"]["pane"], items["page"]["state"]) == ("%44", "working")
    assert scratch.bar(tmp_path, "page", states,
                       lambda e: e.get("running") and "%44")[0] == "Updating"
    assert due == [{"page": (meta.stat().st_mtime,) * 2}]
    assert json.loads(meta.read_text())["agent_session"] == "a"


def test_one_find_lists_scratch_and_none_means_an_empty_gallery(tmp_path, monkeypatch):
    _folder(tmp_path, "a", 1000)
    _folder(tmp_path, "b", 1000).joinpath(".git").mkdir()
    (tmp_path / "b" / ".git" / "x.html").write_text("hidden, at any depth")
    _folder(tmp_path, ".hidden", 1000)
    (tmp_path / "loose.html").write_text("not in a folder")
    run, calls = scratch.subprocess.run, []
    monkeypatch.setattr(scratch.subprocess, "run", lambda cmd, **kw: calls.append(cmd)
                        or run(cmd, **kw))
    listed = scratch.items(tmp_path)
    assert sorted(i["name"] for i in listed) == ["a", "b"] and len(calls) == 1
    assert calls[0][1] == str(tmp_path)  # scratch itself, never one argument per folder

    def missing(*_a, **_kw):
        raise FileNotFoundError("find")
    monkeypatch.setattr(scratch.subprocess, "run", missing)
    assert scratch.items(tmp_path) == []


def test_annotate_never_clobbers_and_never_repeats(tmp_path, monkeypatch):
    folder = _folder(tmp_path, "f", 1000)
    meta = folder / "meta.json"
    assert scratch.annotate(meta, tmp_path, "description", "d")
    assert json.loads(meta.read_text()) == {"description": "d", "generated": ["description"]}
    meta.write_text(json.dumps({"title": "", "generated": ["title", {}, ["x"]]}))  # malformed
    os.utime(meta, (2000, 2000))  # when the agent named its pane, which a generated field keeps
    assert scratch.annotate(meta, tmp_path, "title", "t")
    assert json.loads(meta.read_text())["generated"] == ["title"]
    assert meta.stat().st_mtime == 2000
    # An agent's meta.json landing after the check is kept: the create is exclusive.
    meta.write_text('{"title": "the agent\'s"}')
    monkeypatch.setattr(scratch.os.path, "lexists", lambda _p: False)
    assert not scratch.annotate(meta, tmp_path, "description", "d")
    assert json.loads(meta.read_text()) == {"title": "the agent's"}
    assert sorted(p.name for p in folder.iterdir()) == ["index.html", "meta.json"]  # no tmp


def test_dot_dot_is_not_inside(tmp_path):
    assert not scratch.inside(tmp_path / "..", tmp_path)
    assert scratch.inside(tmp_path / "x", tmp_path)


def test_the_maker_is_its_writers_pane_never_a_pane_id_alone(tmp_path, monkeypatch):
    # The pane meta.json names (%7) is open, but nothing says who runs there now: a tmux
    # restart may have dealt the id out again, or a Codex daemon stamped its own. Only the
    # writer found by session id, in the pane it runs in now, is sent to.
    monkeypatch.setattr(agent_history, "writers", lambda *_, **__: {})
    running = {}
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: running)
    _folder(tmp_path, "mine", 1000, {"pane": "%7", "agent_session": "w1"})
    _folder(tmp_path, "unsigned", 1000, {"pane": "%7"})
    _folder(tmp_path, "none", 1000)
    live = [{"pane_id": "%7", "session": "s", "tool": "claude"},
            {"pane_id": "%8", "session": "s", "tool": "claude"}]
    assert [scratch.maker(tmp_path, n, live) for n in ("mine", "unsigned", "none", "gone",
                                                       "..")] == [None] * 5
    running["w1"] = {"session_id": "w1", "harness": "claude", "running": {"pid": 1}}
    assert scratch.maker(tmp_path, "mine", live, lambda _e: "%7") == live[0]
    assert scratch.maker(tmp_path, "mine", live, lambda _e: "%8") == live[1]  # moved on
    assert scratch.maker(tmp_path, "mine", [], lambda _e: "%7") is None  # closed


def test_a_codex_page_goes_to_its_writer_never_to_the_pane_codex_stamped(tmp_path, monkeypatch):
    # Every Codex session stamps the app-server daemon's pane (%6) into meta.json: the
    # viewer sends to the writer the transcript finds, and to nobody while none is found.
    found = {}
    monkeypatch.setattr(agent_history, "writers",
                        lambda _p, due, **_: {n: found[n] for n in due if n in found})
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        "t2": {"session_id": "t2", "harness": "codex", "running": {"thread": "t2"}}})
    _folder(tmp_path, "plan", 1000, {"pane": "%6"})
    states = [{"pane_id": p, "tool": "codex", "session": "s"} for p in ("%6", "%44")]
    assert scratch.maker(tmp_path, "plan", states, lambda _e: "%44") is None
    found["plan"] = {"session_id": "t2"}
    scratch._missed.clear()
    assert scratch.maker(tmp_path, "plan", states, lambda _e: "%44")["pane_id"] == "%44"
    assert scratch.maker(tmp_path, "plan", states, lambda _e: None) is None  # in no pane


def test_the_codex_daemons_pane_is_distrusted_whatever_it_runs_now(tmp_path, monkeypatch):
    # The daemon was forked from %3 by a Codex long since quit there; %3 runs Claude now. A
    # page a Codex session wrote names %3 all the same: the transcript's writer wins, while
    # a page %5's Claude wrote stays its own while no writer is found.
    monkeypatch.setattr(scratch, "daemon_panes", lambda: {"%3"})
    searched = []
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, **_: searched.append(set(due))
                        or {"atlas": {"session_id": "t2"}})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {
        "t2": {"session_id": "t2", "harness": "codex", "running": {"thread": "t2"}}})
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    _folder(tmp_path, "atlas", 1000, {"pane": "%3"})
    _folder(tmp_path, "notes", 2000, {"pane": "%5"})
    states = [{"pane_id": "%3", "tool": "claude", "session": "s", "window_name": "idle"},
              {"pane_id": "%5", "tool": "claude", "session": "s", "window_name": "notes"},
              {"pane_id": "%44", "tool": "codex", "session": "s", "window_name": "Codex",
               "title": "Tide tables"}]
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: "%44")
    assert (items["atlas"]["pane"], items["atlas"]["who"]) == ("%44", "codex")
    assert items["atlas"]["where"] == "s:Tide tables" and items["atlas"]["sure"]
    assert (items["notes"]["pane"], items["notes"]["sure"]) == ("%5", False)  # unchecked
    assert searched == [{"atlas", "notes"}]
    assert scratch.maker(tmp_path, "atlas", states, lambda _e: "%44")["pane_id"] == "%44"
    assert scratch.maker(tmp_path, "atlas", states, lambda _e: None) is None  # in no pane
    # A subagent only the index knows has no pane to follow, and the daemon's is not one.
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {})
    monkeypatch.setattr(agent_history, "indexed", lambda ids: {
        sid: {"session_id": sid, "harness": "codex", "title": "Survey tides"} for sid in ids})
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: "%44")
    found = {"pane": None, "who": "codex", "where": "Survey tides"}
    assert items["atlas"] | found == items["atlas"]


def test_a_page_follows_its_writer_session_not_a_pane_id_dealt_out_again(tmp_path, monkeypatch):
    # tmux restarted: the pane id meta.json names (%20) now runs another session, and the
    # writer was restored into %15. A subagent resumed after the restart wrote the old id
    # afresh, so the pane's age cannot tell. The writer's session wins: in its pane, in none
    # once it has exited, and the id stands only while
    # nobody can say where the writer runs.
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    running = {"w1": {"session_id": "w1", "harness": "claude", "running": {"pid": 1},
                      "title": "Tide tables"}}
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: running)
    _folder(tmp_path, "mock", 1000, {"pane": "%20", "agent_session": "w1"})
    states = [{"pane_id": "%20", "tool": "claude", "session": "s", "window_name": "other"},
              {"pane_id": "%15", "tool": "claude", "session": "s", "window_name": "tides"}]
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: "%15")
    assert (items["mock"]["pane"], items["mock"]["where"], items["mock"]["sure"]) == (
        "%15", "s:tides", True)
    assert scratch.maker(tmp_path, "mock", states, lambda _e: "%15") == states[1]
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: None)  # alive, its pane not found
    assert (items["mock"]["pane"], items["mock"]["sure"]) == ("%20", False)  # a link only
    assert scratch.maker(tmp_path, "mock", states, lambda _e: None) is None
    running["w1"] = {**running["w1"], "running": None}  # exited
    assert scratch.maker(tmp_path, "mock", states, lambda _e: None) is None
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: None)
    assert (items["mock"]["pane"], items["mock"]["where"]) == (None, "Tide tables")
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: None)  # no binary
    monkeypatch.setattr(agent_history, "indexed", lambda _ids: {})
    assert scratch.maker(tmp_path, "mock", states) is None  # %20 runs another session now


def test_a_writer_whose_pane_lookup_misses_keeps_its_link_not_that_panes_progress(
        tmp_path, monkeypatch):
    # The writer runs, but no pane is found for it: the Claude pane named stays its link,
    # while its progress is not that pane's work (it may be another session's by now).
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {
        "w1": {"session_id": "w1", "harness": "claude", "running": {"pid": 1}}})
    _folder(tmp_path, "mock", time.time() - scratch.STALL - 60,
            {"pane": "%20", "agent_session": "w1"})
    states = [{"pane_id": "%20", "tool": "claude", "session": "s", "window_name": "busy",
               "activity": "running"}]
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: None)
    assert (items["mock"]["pane"], items["mock"]["state"]) == ("%20", "stopped")
    # moved to a busy pane by hand: that pane's progress, as chosen
    monkeypatch.setattr(scratch, "BINDINGS", tmp_path / "bindings.json")
    scratch.save(scratch.BINDINGS, {"mock": {"pane": "%21", "birth": "7"}})
    states.append({"pane_id": "%21", "tool": "claude", "birth": "7", "activity": "running"})
    items, _ = _resolved(tmp_path, states, pane_of=lambda _e: None)
    assert (items["mock"]["pane"], items["mock"]["state"]) == ("%21", "working")


def test_daemon_panes_are_what_codex_app_servers_inherited(monkeypatch):
    here, there = "TMUX=/tmp/tmux-1/default,500,0\0", "TMUX=/tmp/tmux-1/other,600,0\0"
    procs = {"11": ("codex", "/opt/codex\0app-server\0daemon\0", f"{here}TMUX_PANE=%3\0"),
             "12": ("codex", "/opt/codex\0resume\0", f"{here}TMUX_PANE=%9\0"),  # a client
             "16": ("codex", "/opt/codex\0exec\0app-server\0", f"{here}TMUX_PANE=%5\0"),  # a prompt
             "13": ("bash", "bash\0-c\0codex app-server\0", f"{here}TMUX_PANE=%7\0"),
             "17": ("codex", "/opt/codex\0app-server\0", f"{there}TMUX_PANE=%4\0"),  # elsewhere
             "600": ("tmux: server", "tmux\0", ""),  # elsewhere is still running
             "700": ("tmux: server", "tmux\0", ""),  # exited, not reaped yet: a zombie
             "19": ("codex", "/opt/codex\0app-server\0", "TMUX=/s,700,0\0TMUX_PANE=%2\0"),
             "20": ("codex", "/opt/codex\0app-server\0",  # a comma in its socket's dir
                    "TMUX=/tmp/a,b/other,600,0\0TMUX_PANE=%1\0"),
             "800": ("tmux: server", "tmux\0", ""),  # a later server that took a gone one's pid
             "21": ("codex", "/opt/codex\0app-server\0", "TMUX=/s,800,0\0TMUX_PANE=%11\0"),
             "18": ("codex", "/opt/codex\0app-server\0",  # a server gone: its %6 is ours now
                    "TMUX=/tmp/tmux-1/default,400,0\0TMUX_PANE=%6\0"),
             "14": ("codex", "/opt/codex\0app-server\0", "HOME=/h\0")}  # outside tmux
    fields = ("comm", "cmdline", "environ")
    monkeypatch.setattr(scratch.os, "listdir", lambda _d: [*procs, "self"])
    monkeypatch.setattr(scratch.tmux, "proc_read",
                        lambda pid, name: procs.get(pid, ("",) * 3)[fields.index(name)])
    monkeypatch.setattr(scratch.tmux, "proc_stat", lambda pid: [] if pid not in procs else [
        "Z" if pid == "700" else "S", *["0"] * 18, "9" if pid == "800" else "0"])
    monkeypatch.setattr(scratch.tmux, "server_uid", lambda: "boot:500")
    monkeypatch.setattr(scratch, "_daemons", [float("-inf"), set()])
    assert DAEMON_PANES() == {"%2", "%3", "%6", "%11"}
    procs["15"] = ("codex", "/opt/codex\0app-server\0", f"{here}TMUX_PANE=%8\0")
    assert DAEMON_PANES() == {"%2", "%3", "%6", "%11"}  # read again only after DAEMONS seconds


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="no procfs to read")
def test_a_daemon_outliving_its_tmux_server_has_its_pane_id_distrusted(tmp_path, monkeypatch):
    # A Codex daemon started in %0 of a server that then quit: the next server deals %0 out
    # again, to some other pane, and the daemon's sessions still stamp %0. Two private
    # servers on their own -L sockets, each ended by closing its only pane there: never
    # kill-server, nor a signal to a pid that may be another process's by then.
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    servers, daemon = [], None

    def tmux(name, *args):
        return subprocess.run(["tmux", "-f", "/dev/null", "-L", name, *args], env=env,
                              text=True, capture_output=True, check=False).stdout.split()

    def server(name):
        out = subprocess.run(["tmux", "-f", "/dev/null", "-L", name, "new-session", "-d", "-P",
                              "-F", "#{pane_id} #{pid} #{socket_path}", "sleep 60"], env=env,
                             text=True, capture_output=True, check=True).stdout.strip()
        out = out.split(" ", 2)  # the socket's path may hold a space
        servers.append((name, out[0]))
        return out

    def stop(name, pane):  # its only pane closed through its own socket: the server exits
        servers.remove((name, pane))
        tmux(name, "kill-pane", "-t", pane)

    def distrusted():
        monkeypatch.setattr(scratch, "_daemons", [float("-inf"), set()])
        return DAEMON_PANES()
    tag = uuid.uuid4().hex[:8]
    try:
        old_pane, old_pid, old_socket = server(f"tmuxrc-old-{tag}")
        new_pane, new_pid, _ = server(f"tmuxrc-new-{tag}")
        assert old_pane == new_pane  # the id dealt out again
        shutil.copy("/bin/sh", tmp_path / "codex")  # comm "codex", argv[1] "app-server"
        (tmp_path / "app-server").write_text("read line\n")  # waits on its stdin, no child
        daemon = subprocess.Popen(["./codex", "app-server"], cwd=tmp_path, stdin=subprocess.PIPE,
                                  env={**env, "TMUX": f"{old_socket},{old_pid},0",
                                       "TMUX_PANE": old_pane})
        monkeypatch.setattr(scratch.os, "listdir", lambda _d: [str(daemon.pid)])
        monkeypatch.setattr(scratch.tmux, "server_uid", lambda: f"boot:{new_pid}")
        assert distrusted() == set()  # its server still runs: its %0 is not ours
        stop(f"tmuxrc-old-{tag}", old_pane)
        for _ in range(100):  # exited, reaped or not
            if distrusted():
                break
            time.sleep(0.05)
        assert distrusted() == {new_pane}
    finally:
        if daemon:
            daemon.kill()
            daemon.wait()
        while servers:
            stop(*servers[-1])


def test_a_page_moved_to_a_pane_goes_there_while_that_pane_lives(tmp_path, monkeypatch):
    monkeypatch.setattr(scratch, "BINDINGS", tmp_path / "state" / "bindings.json")
    root = tmp_path / "scratch"
    root.mkdir()
    _folder(root, "plan", 1000, {"pane": "%6", "agent_session": "w"})
    _folder(root, "other", 1000, {"pane": "%6", "agent_session": "w"})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {
        "w": {"session_id": "w", "harness": "claude", "running": {"pid": 1}}})
    at = lambda _e: "%6"  # where its writer runs  # noqa: E731
    states = [{"pane_id": "%6", "session": "s", "tool": "claude", "window_name": "first"},
              {"pane_id": "%8", "session": "s", "tool": "codex", "title": "Billing",
               "birth": "41"}]
    for name, pane, birth in (("..", "%8", "41"), ("nope", "%8", "41"), ("plan", "%8", "40"),
                              ("plan", "%9", "41"), ("plan", "%8", "")):
        with pytest.raises(ValueError):
            scratch.bind(root, name, pane, birth, states)
    assert not scratch.BINDINGS.exists()
    seen = scratch.tag(scratch.items(root))
    scratch.bind(root, "plan", "%8", "41", states)
    assert scratch.tag(scratch.items(root)) != seen  # an open gallery reloads to show it
    assert scratch.maker(root, "plan", states, at)["pane_id"] == "%8"
    assert scratch.maker(root, "other", states, at)["pane_id"] == "%6"  # only the page moved
    items, _ = _resolved(root, states)  # its card says so too
    assert (items["plan"]["pane"], items["plan"]["where"]) == ("%8", "s:Billing")
    # A new pane under the recycled id is another agent: back to the maker.
    states[1]["birth"] = "42"
    assert scratch.maker(root, "plan", states, at)["pane_id"] == "%6"
    # A deleted folder's binding goes at the next move.
    states[1]["birth"] = "41"
    scratch.bind(root, "other", "%8", "41", states)
    shutil.rmtree(root / "other")
    scratch.bind(root, "plan", "%6", "41", [{**states[0], "birth": "41"}])
    assert json.loads(scratch.BINDINGS.read_text()) == {"plan": {"pane": "%6", "birth": "41"}}


def test_a_pane_keeps_its_sessions_pages_after_a_restore(tmp_path, monkeypatch):
    """Its overview links them as long as they exist, not while the screen shows the URL,
    found by the session once the pane id from before a restore names nothing."""
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        "s1": {"session_id": "s1", "running": {"tmux_pane": "%9"}}})
    now = time.time()
    _folder(tmp_path, "status", now - 60, {"pane": "%9"})
    _folder(tmp_path, "older", now - 120, {"pane": "%3", "agent_session": "s1"})  # restored
    _folder(tmp_path, "theirs", now, {"pane": "%4"})
    states = [{"pane_id": p, "session": "s", "window_name": "w"} for p in ("%9", "%4")]
    made = scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"])
    assert [(m["href"], m["pending"]) for m in made] == [("status/", False), ("older/", False)]
    assert made[0]["at"] > made[1]["at"]  # newest first, each with when, for its Links row
    # A page still being made before the restore is In progress while its session works on.
    (tmp_path / "older" / "index.html").unlink()
    states[0]["activity"] = "running"
    made = scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"])
    assert [(m["href"], m["pending"]) for m in made] == [("status/", False), ("older/", True)]
    # Its row leads with the page's thumbnail; one still being made has none of its own yet.
    for name in ("status", "older"):
        (tmp_path / name / "thumb.webp").write_bytes(b"RIFF")
        os.utime(tmp_path / name / "thumb.webp", (now, now))
    made = scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"])
    shot = (tmp_path / "status" / "thumb.webp").stat
    assert [m["thumb"] for m in made] == [f"status/thumb.webp?v={shot().st_mtime}", None]
    os.utime(tmp_path / "status" / "thumb.webp", (now + .5, now + .5))  # shot again: a new URL
    made = scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"])
    assert made[0]["thumb"] == f"status/thumb.webp?v={shot().st_mtime}"
    # Scratch unreadable (a stale mount, say): no pages, not a 500.
    monkeypatch.setattr(scratch.os, "scandir", lambda _p: (_ for _ in ()).throw(OSError(116, "")))
    assert scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"]) == []


def test_a_panes_pages_never_wait_for_the_author_search(tmp_path, monkeypatch):
    """The search takes a minute on a busy daemon, longer than the app waits for Links:
    the pages known answer at once, one the search finds joins at the next ask, and only
    folders that may be the pane's are read."""
    found = threading.Event()
    monkeypatch.setattr(agent_history, "writers", lambda _pattern, due, **_: (
        found.wait(5), {n: {"session_id": "s1"} for n in ("late", "bare") if n in due})[1])
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        "s1": {"session_id": "s1", "running": {"tmux_pane": "%9"}}} if "s1" in ids else {})
    _folder(tmp_path, "mine", time.time() - 60, {"pane": "%9"})
    late = _folder(tmp_path, "late", time.time() - 30, {"pane": "%4"})  # its writer runs in %9
    _folder(tmp_path, "bare", time.time() - 90)  # no meta.json: read, its author searched for
    old = time.time() - 3 * 86400  # its meta.json days older than its page, its first search missed
    os.utime(late / "meta.json", (old, old))
    scratch._missed[("late", late.stat().st_ino, "")] = time.time() - 2 * scratch._RETRY
    _folder(tmp_path, "theirs", time.time() - 60, {"pane": "%4", "agent_session": "s2"})
    read, real = [], scratch.read
    monkeypatch.setattr(scratch, "read", lambda root, f, files=None: read.append(f.name)
                        or real(root, f, files))
    states = [{"pane_id": p, "session": "s", "window_name": "w"} for p in ("%9", "%4")]

    def links() -> list[str]:
        made = scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"])
        return [m["href"] for m in made]
    start = time.monotonic()
    assert links() == ["mine/"]
    assert time.monotonic() - start < 2
    found.set()
    _searched()
    assert links() == ["late/", "mine/", "bare/"]
    assert {c["name"]: c["session"] for c in scratch.makers(tmp_path)}["late"] == "s1"  # saved
    assert "theirs" not in read  # another session's, in another pane


def test_makers_never_keeps_a_claim_read_without_a_meta_json(tmp_path, monkeypatch):
    """One written between its stat and its read is not kept for the folder rebuilt bare."""
    folder = _folder(tmp_path, "page", time.time(), {"agent_session": "s1"})
    real = os.stat
    monkeypatch.setattr(scratch.os, "stat", lambda p, *a, **k: (_ for _ in ()).throw(
        FileNotFoundError(p)) if str(p).endswith("meta.json") else real(p, *a, **k))
    scratch.makers(tmp_path)  # meta.json "written" after the stat found none
    monkeypatch.setattr(scratch.os, "stat", real)
    (folder / "meta.json").unlink()
    assert [c["session"] for c in scratch.makers(tmp_path)] == [None]


def test_a_page_whose_meta_json_is_a_link_loop_is_still_searched_for(tmp_path, monkeypatch):
    """It reads as a page with no meta.json, so Links reads it for its author too."""
    folder = _folder(tmp_path, "loop", time.time() - 60)
    (folder / "meta.json").symlink_to("meta.json")
    (tmp_path / "loose").write_text("")  # no folder: its meta.json fails to stat too
    _folder(tmp_path, ".hidden", time.time(), {"pane": "%9"})  # never a page: not even listed
    monkeypatch.setattr(agent_history, "writers", lambda *_, **__: {"loop": {"session_id": "s1"}})
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        sid: {"session_id": sid, "running": {"tmux_pane": "%9"}} for sid in ids})
    assert [c["name"] for c in scratch.makers(tmp_path)] == ["loop"]
    states = [{"pane_id": "%9", "session": "s", "window_name": "w"}]
    who = (states, [], lambda e: e["running"]["tmux_pane"])
    scratch.made_by(tmp_path, "%9", *who)
    _searched()
    assert [m["href"] for m in scratch.made_by(tmp_path, "%9", *who)] == ["loop/"]


@pytest.mark.parametrize("fails", [False, True])
def test_a_panes_pages_ask_once_where_sessions_run(tmp_path, monkeypatch, fails):
    """A liveness scan can take seconds to fail: resolve asks for none made_by asked for,
    a writer known only in memory included (a pending page's, its author), never one of an
    earlier update, and one found meanwhile joins at the next ask."""
    asked, indexed = [], []

    def get_many(ids):
        asked.append(ids)
        scratch._found[late] = "s9"  # another ask's search ends meanwhile: joins at the next
        return None if fails else {sid: {"session_id": sid, "running": {"tmux_pane": "%9"}}
                                   for sid in ids}
    monkeypatch.setattr(agent_history, "get_many", get_many)
    monkeypatch.setattr(agent_history, "indexed", lambda ids: indexed.extend(ids) or {})
    _folder(tmp_path, "late", time.time() - 20, {"pane": "%4"})
    late = scratch._key(scratch.read(tmp_path, tmp_path / "late"))
    _folder(tmp_path, "mine", time.time() - 60, {"pane": "%9", "agent_session": "s1"})
    _folder(tmp_path, "revised", time.time() - 90, {  # its reviser's while updating
        "pane": "%9", "agent_session": "s0", "updating": "the chart"})
    revised = scratch.read(tmp_path, tmp_path / "revised")
    monkeypatch.setitem(scratch._found, scratch._key(revised), "s2")
    monkeypatch.setitem(scratch._found, (*scratch._key(revised)[:2], revised["since"] - 9), "s3")
    _folder(tmp_path, "rebuilt", time.time() - 30, {"pane": "%4", "updating": "the map"})
    (tmp_path / "rebuilt" / "index.html").unlink()  # pending: its author's, held in memory
    monkeypatch.setitem(scratch._found, scratch._key(scratch.read(tmp_path, tmp_path / "rebuilt")),
                        "s4")
    states = [{"pane_id": "%9", "session": "s", "window_name": "w"}]
    made = scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"])
    hrefs = ["rebuilt/"] * (not fails) + ["mine/", "revised/"]
    assert [m["href"] for m in made] == hrefs
    assert asked == [["s1", "s2", "s4"]]
    assert "s9" not in indexed
    # With the watcher's listing in memory, every folder is taken from it, none read again.
    listing = scratch.items(tmp_path, fresh=True)
    monkeypatch.setattr(scratch, "_active_index", lambda _root: SimpleNamespace(
        try_listing=lambda: listing))
    monkeypatch.setattr(scratch, "makers", None)
    made = scratch.made_by(tmp_path, "%9", states, [], lambda e: e["running"]["tmux_pane"])
    assert [m["href"] for m in made] == ["late/"] * (not fails) + hrefs
    assert asked[1:] == [["s1", "s2", "s4", "s9"]]


def test_freehand_writer_after_a_long_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    source = tmp_path / "session.json"
    source.write_text("{}")
    (tmp_path / "transcript.json").write_text('{"items":[{"text":"/scratch/garden-chart/"}]}')
    at = 1796121000  # 2026-12-01T10:30:00Z, half an hour after the last human message
    index = tmp_path / "index"
    _entry(index, "freehand", "garden", source, "2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z")
    os.utime(source, (at - 3600, at - 3600))
    assert agent_history.writers(scratch._MENTION, {"garden-chart": at}) == {}
    _entry(index, "freehand", "garden", source, "2026-12-01T10:00:00Z", "2026-12-01T10:30:00Z")
    found = agent_history.writers(scratch._MENTION, {"garden-chart": at})
    assert found["garden-chart"]["session_id"] == "garden"
    # its entry not refreshed yet, as a long-running thread's lags: its file says it is active
    _entry(index, "freehand", "garden", source, "2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z")
    os.utime(source, (at, at))
    found = agent_history.writers(scratch._MENTION, {"garden-chart": at})
    assert found["garden-chart"]["session_id"] == "garden"


def test_a_page_taken_on_by_another_session_is_that_sessions(tmp_path, monkeypatch):
    # A coordinator hands a page on: the new session names its own pane in meta.json, keeping
    # the fields there. The writer is searched for afresh, from when meta.json named that pane,
    # and saved with the pane it was found for; a page found before that was saved gets it.
    searched = []
    def writers(_p, due, **_):
        searched.append(dict(due))
        return {n: {"session_id": "s2"} for n in due}
    monkeypatch.setattr(agent_history, "writers", writers)
    folder = _folder(tmp_path, "audit", 1000, {"pane": "%1", "agent_session": "s1"})
    meta = lambda: json.loads((folder / "meta.json").read_text())  # noqa: E731
    assert _resolved(tmp_path)[0]["audit"]["session_id"] == "s1" and not searched
    assert meta()["agent_for_pane"] == "%1"
    (folder / "meta.json").write_text(json.dumps({**meta(), "pane": "%2"}))
    os.utime(folder / "meta.json", (5000, 5000))
    assert _resolved(tmp_path)[0]["audit"]["session_id"] == "s2"
    assert searched == [{"audit": (5000, 5000)}]
    assert meta() | {"agent_session": "s2", "agent_for_pane": "%2"} == meta()
    assert _resolved(tmp_path)[0]["audit"]["session_id"] == "s2" and len(searched) == 1
    (folder / "meta.json").write_text(json.dumps({k: v for k, v in meta().items() if k != "pane"}))
    assert _resolved(tmp_path)[0]["audit"]["session_id"] == "s2" and len(searched) == 1  # no claim


def test_a_page_taken_on_before_its_first_search_is_searched_up_to_that_claim(tmp_path,
                                                                             monkeypatch):
    # Its new session rewrote meta.json before any author was saved: the search spans from
    # when the folder appeared to that claim, so the session that came later is a candidate.
    searched = []
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, **_: searched.append(due) or {})
    folder = _folder(tmp_path, "audit", 1000, {"pane": "%2"})
    os.utime(folder / "meta.json", (5000, 5000))
    _resolved(tmp_path)
    assert searched == [{"audit": (1000, 5000)}]


def test_a_session_running_in_another_pane_is_never_saved_as_the_writer(tmp_path, monkeypatch):
    # A coordinator mentioned the page from %1 before its own writer, in %2, was indexed: no
    # author yet, rather than the coordinator; once the writer is indexed, it is the one.
    roots = [{"session_id": "coord", "harness": "claude", "wrote": True}]
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, pick, **_: {
        n: hit for n in due if (hit := pick(n, list(roots)))})
    where = {"coord": "%1", "own": "%2"}
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        s: {"session_id": s, "running": {"pid": 1}} for s in ids})
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    folder = _folder(tmp_path, "help", time.time(), {"pane": "%2"})
    states = [{"pane_id": p, "tool": "claude", "session": "s"} for p in ("%1", "%2")]
    pane_of = lambda e: where[e["session_id"]]  # noqa: E731
    assert _resolved(tmp_path, states, pane_of=pane_of)[0]["help"]["session_id"] is None
    assert "agent_session" not in json.loads((folder / "meta.json").read_text())
    where["coord"] = None  # running, in no pane found: not an ended writer either
    scratch._missed.clear()
    assert _resolved(tmp_path, states, pane_of=pane_of)[0]["help"]["session_id"] is None
    where["coord"] = "%1"
    roots.insert(0, {"session_id": "own", "harness": "claude", "wrote": True})
    scratch._missed.clear()
    assert _resolved(tmp_path, states, pane_of=pane_of)[0]["help"]["session_id"] == "own"


def test_a_page_made_by_no_agent_is_never_credited_to_a_session_naming_it(tmp_path,
                                                                          monkeypatch):
    # A timer's script says so with "author": every transcript naming its pages only talked
    # of them, a saved one too. An empty pane alone (an agent's sandbox) says nothing.
    monkeypatch.setattr(agent_history, "writers", lambda *_, **__: pytest.fail("no search"))
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        s: {"session_id": s, "running": {"pid": 1}} for s in ids})
    _folder(tmp_path, "digest", time.time(), {"pane": "", "author": "a script",
                                              "agent_session": "coord"})
    _folder(tmp_path, "game", time.time(), {"pane": "", "agent_session": "w"})
    states = [{"pane_id": "%1", "tool": "claude", "session": "s"}]
    items = _resolved(tmp_path, states, pane_of=lambda _e: "%1")[0]
    assert (items["digest"]["session_id"], items["digest"]["pane"]) == (None, None)
    assert (items["game"]["session_id"], items["game"]["pane"]) == ("w", "%1")
    monkeypatch.setitem(scratch._found, scratch._key(scratch.read(tmp_path, tmp_path / "digest")),
                        "coord")  # found before it said so
    assert _resolved(tmp_path, states, pane_of=lambda _e: "%1")[0]["digest"]["session_id"] is None


def test_a_codex_page_is_never_credited_to_a_session_running_elsewhere(tmp_path, monkeypatch):
    # Codex stamped the pane that started its app server (%40), where Claude runs now. Before
    # the Codex writer is found, a coordinator in %1 that named the page is not its writer,
    # nor the Claude in %40; once found, the Codex session is.
    monkeypatch.setattr(scratch, "daemon_panes", lambda: {"%40"})
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    roots = [{"session_id": "coord", "harness": "claude", "wrote": True}]
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, pick, **_: {
        n: hit for n in due if (hit := pick(n, list(roots)))})
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        s: {"session_id": s, "running": {"pid": 1}} for s in ids})
    _folder(tmp_path, "tv", time.time(), {"pane": "%40"})
    states = [{"pane_id": p, "tool": "claude", "session": "s"} for p in ("%1", "%40")]
    states.append({"pane_id": "%275", "tool": "codex", "session": "s"})
    pane_of = {"coord": "%1", "revive": "%275"}.get
    assert _resolved(tmp_path, states, pane_of=lambda e: pane_of(e["session_id"]))[0][
        "tv"]["session_id"] is None
    roots.insert(0, {"session_id": "revive", "harness": "codex", "wrote": True})
    scratch._missed.clear()
    item = _resolved(tmp_path, states, pane_of=lambda e: pane_of(e["session_id"]))[0]["tv"]
    assert (item["session_id"], item["pane"]) == ("revive", "%275")


def test_a_writer_whose_harness_cannot_tell_it_runs_is_still_found(tmp_path, monkeypatch):
    # Freehand has no liveness probe: its writer reads as running_unknown, never "elsewhere".
    found = {"session_id": "f", "harness": "freehand", "wrote": True}
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, pick, **_: {
        n: hit for n in due if (hit := pick(n, [found]))})
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        s: {"session_id": s, "running_unknown": True} for s in ids})
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    _folder(tmp_path, "notes", time.time(), {"pane": "%2"})
    states = [{"pane_id": "%2", "tool": "freehand", "session": "s"}]
    assert _resolved(tmp_path, states)[0]["notes"]["session_id"] == "f"


def test_a_page_naming_no_pane_is_only_ever_its_writers(tmp_path, monkeypatch):
    # No pane to check a session against: one that only linked to the page, though it
    # started later, is never its writer; one whose subagent wrote a file there is.
    history, root = tmp_path / "agent-history", tmp_path / "s"
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(history))
    root.mkdir()
    for sid, text, started, parent in (
            ("lead", "see https://host/scratch/plan/ for it", "2026-01-01T09:30:00Z", None),
            ("w", "", "2026-01-01T09:00:00Z", None),
            ("sub", '{"name":"Write","input":{"file_path":"/x/scratch/plan/index.html"}}',
             "2026-01-01T09:05:00Z", "w")):
        (tmp_path / f"{sid}.jsonl").write_text(text)
        _entry(history / "index", "claude", sid, tmp_path / f"{sid}.jsonl", started,
               "2026-01-01T11:00:00Z", parent)
    _folder(root, "plan", 1767262200)  # no meta.json: no pane named
    assert scratch.maker(root, "plan", []) is None
    assert json.loads((root / "plan" / "meta.json").read_text())["agent_session"] == "w"
    (tmp_path / "sub.jsonl").write_text("")  # the writer's transcript gone: nobody
    _folder(root, "map", 1767262200)
    (tmp_path / "lead.jsonl").write_text("see https://host/scratch/map/ for it")
    scratch.maker(root, "map", [])
    assert not (root / "map" / "meta.json").exists()


def test_a_session_that_only_linked_to_a_page_is_never_its_writer(tmp_path, monkeypatch):
    # Neither a Codex session naming the app server's pane, nor one that has ended, makes a
    # page it only linked to: only writing a file there does.
    monkeypatch.setattr(scratch, "daemon_panes", lambda: {"%6"})
    monkeypatch.setattr(scratch, "made_in", lambda *_: True)
    monkeypatch.setattr(agent_history, "writers", lambda _p, due, pick, **_: {
        n: hit for n in due if (hit := pick(n, [{"session_id": "cx", "harness": "codex"},
                                                {"session_id": "old", "harness": "claude"}]))})
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {s: {"session_id": s} for s in ids})
    _folder(tmp_path, "plan", time.time(), {"pane": "%6"})
    _folder(tmp_path, "notes", time.time(), {"pane": "%2"})
    states = [{"pane_id": p, "tool": "claude", "session": "s"} for p in ("%2", "%6")]
    items = _resolved(tmp_path, states)[0]
    assert (items["plan"]["session_id"], items["notes"]["session_id"]) == (None, None)
