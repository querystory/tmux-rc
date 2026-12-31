"""The /scratch/ gallery (openbus/scratch.py): what it lists, in what order, and who it
says made each folder."""

import json
import os
import re
import shutil
import threading
import time
from html import unescape
from pathlib import Path
from types import SimpleNamespace

import pytest

from openbus import agent_history, scratch, scratch_publish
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


def _landed(root, name, arrived=True):
    """The card of folder `name` as push.landed reads it, `arrived` a folder new to it."""
    scratch.witness(item := scratch.named(root, name), arrived)
    return item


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

    def writers(pattern, due):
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
                    "agent_pane": None, "generated": ["agent_session", "agent_pane"]}
    (tmp_path / "gone" / "index.html").write_text("rewritten")
    items, _ = _resolved(tmp_path)
    assert items["gone"]["where"] == "Billing"
    assert calls == [{"gone": 1000, "nobody": 2000}]  # found is stored, a miss waits to retry
    later = time.time() + scratch._RETRY + 1
    monkeypatch.setattr(scratch.time, "time", lambda: later)
    _resolved(tmp_path)
    assert calls == [{"gone": 1000, "nobody": 2000}]  # nor ever again: a day old, never found


def test_the_session_in_the_named_pane_is_recorded_not_guessed(tmp_path, monkeypatch):
    # A session that only read the folder mentions its path as its writer does: the writer
    # is the session running in the pane meta.json names once the page lands, recorded
    # over a guess made before, final through a revision from another pane, and the one
    # the page's message box sends to after it.
    sessions = {"999999901": ("s-writer", "0"), "999999902": ("s-worker", "0"),
                "999999904": ("s-newer", "999999999999")}  # no such pids; s-newer started later
    sessions["999999905"] = ("s-stranger", "0")  # runs in %11 now, never wrote a page
    sessions["999999906"] = ("s-gravity", "0")  # an Antigravity session in %12
    monkeypatch.setattr(scratch.expunge, "identify", lambda birth, _screen: SimpleNamespace(
        session_id=sessions[birth][0], start=sessions[birth][1],
        harness="antigravity" if birth == "999999906" else "claude"))
    greps = []
    monkeypatch.setattr(scratch, "written", lambda s: greps.append(s.session_id) or (
        set() if s.session_id == "s-stranger" else {"tide-chart", "wip", "stray", "wip2",
                                                    "rep", "late", "old", "grav",
                                                    "aged", "away", "half", "rev",
                                                    "pdf", "back", "pdf2", "pdf3",
                                                    "pdf4", "pdf5", "back2", "wip5",
                                                    "midrev", "wip6", "wip7", "wip8",
                                                    "gap", "gap2"}))
    states = [{"pane_id": f"%{n}", "tool": "codex" if n == 9 else "claude",
               "birth": f"99999990{n - 6}"} for n in (7, 8, 9, 10, 11, 12)]
    folder = _folder(tmp_path, "tide-chart", time.time(), {"pane": " %7 "})

    def recorded(meta=None, name="tide-chart", arrived=True):  # arrived: seen to appear
        if meta:
            old = json.loads((tmp_path / name / "meta.json").read_text())
            (tmp_path / name / "meta.json").write_text(json.dumps({**old, **meta}))
        scratch.record([_landed(tmp_path, name, arrived)], states)
        return scratch.named(tmp_path, name)["session_id"]

    assert scratch.record([_landed(tmp_path, "tide-chart")], None) == {"tide-chart"}
    assert recorded() == "s-writer"  # " %7 " is %7, as the gallery reads it
    assert json.loads((folder / "meta.json").read_text())["agent_pane"] == "%7"
    assert recorded({"pane": "%8", "updating": "new chart"}) is None  # a reviser's update
    assert recorded({"updating": ""}) == "s-writer"  # and after: still the author's
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {
        "s-writer": {"session_id": "s-writer", "harness": "claude", "running": {"pid": 1}}})
    revisers = [*states, {"pane_id": "%3", "tool": "claude", "session": "s"}]
    assert scratch.maker(tmp_path, "tide-chart", revisers, lambda _e: "%3")["pane_id"] == "%3"
    monkeypatch.setattr(agent_history, "writers", lambda *_: pytest.fail("recorded"))
    items, _ = _resolved(tmp_path)  # its pane gone: the recorded session, never a search
    assert items["tide-chart"]["session_id"] == "s-writer"
    # In progress, nothing is recorded: the page is whoever's pane meta.json names as it
    # lands, a worker's over its orchestrator's, never a Codex pane's.
    (tmp_path / "wip").mkdir()
    (tmp_path / "wip" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    assert recorded(name="wip") is None
    assert recorded({"pane": "%8"}, "wip") is None
    (tmp_path / "wip" / "index.html").write_text("<title>w</title>")
    assert recorded(name="wip") == "s-worker"
    _folder(tmp_path, "cdx", time.time(), {"pane": "%9"})
    assert recorded(name="cdx") is None  # Codex: left to the transcript search
    # A session that started well after the page was created is revising it: never its
    # writer, nor is one in a pane whose id another session runs under now.
    _folder(tmp_path, "late", time.time(), {"pane": "%10"})
    assert recorded(name="late") is None
    _folder(tmp_path, "stray", time.time(), {"pane": "%11"})
    assert recorded(name="stray") is None
    # Rewritten while its pane was read: nothing saved, tried again on the next scan; a
    # pane not in the panes yet is too.
    _folder(tmp_path, "wip2", time.time(), {"pane": "%8"})
    item = _landed(tmp_path, "wip2")
    (tmp_path / "wip2" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    assert scratch.record([item], states) == {"wip2"}
    assert scratch.named(tmp_path, "wip2")["session_id"] is None
    _folder(tmp_path, "wip3", time.time(), {"pane": "%13"})
    assert scratch.record([_landed(tmp_path, "wip3")], states) == {"wip3"}
    # A producer regenerating a page from another pane (stamp, then finished), with or
    # without an index, keeps its writer.
    (tmp_path / "rep").mkdir()
    (tmp_path / "rep" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    (tmp_path / "rep" / "report.html").write_text("<title>r</title>")
    for name, page in (("tide-chart", "index.html"), ("rep", "report.html")):
        assert recorded(name=name) == "s-writer"
        scratch_publish.stamp(tmp_path / name / "meta.json", {"pane": "%8", "updating": "x"})
        (tmp_path / name / page).write_text("<title>again</title>")
        scratch_publish.finished(tmp_path / name / "meta.json")
        assert recorded(name=name) == "s-writer"
    # An author saved before (a search's, without agent_pane) is kept through a revision
    # from a pane whose session started right after; only Claude sessions are recorded.
    _folder(tmp_path, "old", time.time(), {"pane": "%8", "agent_session": "s-author"})
    assert recorded(name="old") == "s-author"
    _folder(tmp_path, "grav", time.time(), {"pane": "%12"})
    assert recorded(name="grav") is None
    # Its writer's pane closed before the page was seen landed: a reviser's pane named
    # after it never takes the page, even with a session that had started in time.
    _folder(tmp_path, "orphan", time.time(), {"pane": "%13"})
    assert recorded(name="orphan") is None
    assert recorded({"pane": "%7"}, "orphan") is None
    # A page created long ago and revised since tmux-rc last saw it: nothing says which
    # pane it landed from; one from another tmux server is not this pane's either.
    _folder(tmp_path, "aged", time.time() - 3600, {"pane": "%7"})
    (tmp_path / "aged" / "index.html").write_text("<title>again</title>")
    assert recorded(name="aged", arrived=False) is None
    _folder(tmp_path, "away", time.time(), {"pane": "%7", "server": "elsewhere:1:2"})
    assert recorded(name="away") is None
    # meta.json half-written as its page lands, or still to come: read again, its pane
    # then recorded.
    _folder(tmp_path, "half", time.time(), '{"pane": "%')
    assert scratch.record([_landed(tmp_path, "half")], states) == {"half"}
    (tmp_path / "half" / "meta.json").unlink()
    assert scratch.record([_landed(tmp_path, "half")], states) == {"half"}
    (tmp_path / "half" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    assert recorded(name="half") == "s-writer"
    # A page whose pane is never named is retried only for its window, then the search's.
    _folder(tmp_path, "bare", time.time())
    assert scratch.record([_landed(tmp_path, "bare")], states) == {"bare"}
    scratch._first["bare", scratch.named(tmp_path, "bare")["inode"]] = (None, time.time() - 700)
    assert scratch.record([_landed(tmp_path, "bare")], states) == set()
    # An unattributed page revised with its index removed meanwhile is no first page.
    _folder(tmp_path, "rev", time.time(), {"pane": "%7"})
    _landed(tmp_path, "rev", arrived=False)
    (tmp_path / "rev" / "index.html").unlink()
    (tmp_path / "rev" / "meta.json").write_text(json.dumps({"pane": "%8", "updating": "x"}))
    _landed(tmp_path, "rev", arrived=False)
    (tmp_path / "rev" / "index.html").write_text("<title>again</title>")
    assert recorded({"updating": ""}, "rev", arrived=False) is None
    # A lone PDF lands by time alone, with no write for a scan to see: still recorded.
    (tmp_path / "pdf").mkdir()
    (tmp_path / "pdf" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    (tmp_path / "pdf" / "doc.pdf").write_bytes(b"%PDF")
    assert scratch.record([_landed(tmp_path, "pdf")], states) == {"pdf"}
    os.utime(tmp_path / "pdf" / "doc.pdf", (time.time() - 120, time.time() - 120))
    scratch.record([scratch.named(tmp_path, "pdf")], states)
    assert scratch.named(tmp_path, "pdf")["session_id"] == "s-writer"
    # A lone PDF seen finished, then replaced by a reviser (pending for a minute again), or
    # first seen finished under a reviser's mark, is the search's.
    (tmp_path / "pdf2").mkdir()
    (tmp_path / "pdf2" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    (tmp_path / "pdf2" / "doc.pdf").write_bytes(b"%PDF")
    os.utime(tmp_path / "pdf2" / "doc.pdf", (time.time() - 120, time.time() - 120))
    _landed(tmp_path, "pdf2", arrived=False)
    (tmp_path / "pdf2" / "meta.json").write_text(json.dumps({"pane": "%8"}))
    (tmp_path / "pdf2" / "doc.pdf").write_bytes(b"%PDF again")
    _landed(tmp_path, "pdf2", arrived=False)
    os.utime(tmp_path / "pdf2" / "doc.pdf", (time.time() - 120, time.time() - 120))
    assert recorded(name="pdf2", arrived=False) is None
    (tmp_path / "pdf3").mkdir()
    (tmp_path / "pdf3" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    (tmp_path / "pdf3" / "doc.pdf").write_bytes(b"%PDF")
    _landed(tmp_path, "pdf3")
    os.utime(tmp_path / "pdf3" / "doc.pdf", (time.time() - 120, time.time() - 120))
    (tmp_path / "pdf3" / "meta.json").write_text(json.dumps({"pane": "%8", "updating": "x"}))
    _landed(tmp_path, "pdf3", arrived=False)
    assert recorded({"updating": ""}, "pdf3", arrived=False) is None
    # Seen being made, then replaced under a reviser's mark (pending again), or landed
    # with no pane and then marked: the search's, however the mark clears.
    (tmp_path / "pdf4").mkdir()
    (tmp_path / "pdf4" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    (tmp_path / "pdf4" / "doc.pdf").write_bytes(b"%PDF")
    _landed(tmp_path, "pdf4")
    (tmp_path / "pdf4" / "meta.json").write_text(json.dumps({"pane": "%8", "updating": "x"}))
    (tmp_path / "pdf4" / "doc.pdf").write_bytes(b"%PDF again")
    _landed(tmp_path, "pdf4", arrived=False)
    (tmp_path / "pdf4" / "meta.json").write_text(json.dumps({"pane": "%8"}))
    os.utime(tmp_path / "pdf4" / "doc.pdf", (time.time() - 120, time.time() - 120))
    assert recorded(name="pdf4", arrived=False) is None
    _folder(tmp_path, "pdf5", time.time(), {})
    _landed(tmp_path, "pdf5")
    (tmp_path / "pdf5" / "meta.json").write_text(json.dumps({"pane": "%8", "updating": "x"}))
    _landed(tmp_path, "pdf5", arrived=False)
    assert recorded({"updating": ""}, "pdf5", arrived=False) is None
    # A producer's first page in an orchestrator's pending folder, under its own mark
    # (stamp, then finished): its writer's.
    (tmp_path / "wip5").mkdir()
    (tmp_path / "wip5" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    _landed(tmp_path, "wip5")
    scratch_publish.stamp(tmp_path / "wip5" / "meta.json", {"pane": "%8", "updating": "first"})
    _landed(tmp_path, "wip5", arrived=False)
    (tmp_path / "wip5" / "index.html").write_text("<title>first</title>")
    _landed(tmp_path, "wip5", arrived=False)  # two scans between its page and finished
    _landed(tmp_path, "wip5", arrived=False)
    meta5 = (tmp_path / "wip5" / "meta.json").read_text()
    (tmp_path / "wip5" / "meta.json").write_text('{"pane": "%')  # finished() mid-write
    _landed(tmp_path, "wip5", arrived=False)
    (tmp_path / "wip5" / "meta.json").write_text(meta5)
    _landed(tmp_path, "wip5", arrived=False)  # its mark read again before finished
    scratch_publish.finished(tmp_path / "wip5" / "meta.json")
    assert recorded(name="wip5", arrived=False) == "s-worker"
    # A handoff's page replaced under another pane's mark before it settled: a reviser's.
    (tmp_path / "wip6").mkdir()
    (tmp_path / "wip6" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    _landed(tmp_path, "wip6")
    (tmp_path / "wip6" / "meta.json").write_text(json.dumps({"pane": "%8", "updating": "a"}))
    (tmp_path / "wip6" / "doc.pdf").write_bytes(b"%PDF")
    _landed(tmp_path, "wip6", arrived=False)
    (tmp_path / "wip6" / "meta.json").write_text(json.dumps({"pane": "%7", "updating": "b"}))
    _landed(tmp_path, "wip6", arrived=False)
    (tmp_path / "wip6" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    os.utime(tmp_path / "wip6" / "doc.pdf", (time.time() - 120, time.time() - 120))
    assert recorded(name="wip6", arrived=False) is None
    # Or replaced, and its mark cleared, between two scans.
    (tmp_path / "wip8").mkdir()
    (tmp_path / "wip8" / "meta.json").write_text(json.dumps({"pane": "%9"}))
    _landed(tmp_path, "wip8")
    (tmp_path / "wip8" / "meta.json").write_text(json.dumps({"pane": "%8", "updating": "a"}))
    (tmp_path / "wip8" / "doc.pdf").write_bytes(b"%PDF")
    _landed(tmp_path, "wip8", arrived=False)
    (tmp_path / "wip8" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    os.utime(tmp_path / "wip8" / "doc.pdf", (time.time() - 120, time.time() - 120))
    assert recorded(name="wip8", arrived=False) is None
    # Or with its page removed while the other pane's mark is up.
    (tmp_path / "wip7").mkdir()
    (tmp_path / "wip7" / "meta.json").write_text(json.dumps({"pane": "%9"}))
    _landed(tmp_path, "wip7")
    (tmp_path / "wip7" / "meta.json").write_text(json.dumps({"pane": "%8", "updating": "a"}))
    (tmp_path / "wip7" / "doc.pdf").write_bytes(b"%PDF")
    _landed(tmp_path, "wip7", arrived=False)
    (tmp_path / "wip7" / "doc.pdf").unlink()
    (tmp_path / "wip7" / "meta.json").write_text(json.dumps({"pane": "%7", "updating": "b"}))
    _landed(tmp_path, "wip7", arrived=False)
    (tmp_path / "wip7" / "doc.pdf").write_bytes(b"%PDF again")
    (tmp_path / "wip7" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    os.utime(tmp_path / "wip7" / "doc.pdf", (time.time() - 120, time.time() - 120))
    assert recorded(name="wip7", arrived=False) is None
    # A page first seen with meta.json mid-write, then its index removed under a reviser's
    # mark: no placeholder, so not the reviser's when the new index lands.
    _folder(tmp_path, "gap", time.time(), '{"pane": "%')
    _landed(tmp_path, "gap", arrived=False)
    (tmp_path / "gap" / "index.html").unlink()
    (tmp_path / "gap" / "meta.json").write_text(json.dumps({"pane": "%7", "updating": "x"}))
    _landed(tmp_path, "gap", arrived=False)
    (tmp_path / "gap" / "index.html").write_text("<title>new</title>")
    assert recorded({"updating": ""}, "gap", arrived=False) is None
    _folder(tmp_path, "gap2", time.time(), '{"pane": "%')  # the same with a lone PDF
    (tmp_path / "gap2" / "index.html").rename(tmp_path / "gap2" / "doc.pdf")
    _landed(tmp_path, "gap2", arrived=False)
    (tmp_path / "gap2" / "doc.pdf").unlink()
    (tmp_path / "gap2" / "meta.json").write_text(json.dumps({"pane": "%7", "updating": "x"}))
    _landed(tmp_path, "gap2", arrived=False)
    (tmp_path / "gap2" / "doc.pdf").write_bytes(b"%PDF")
    (tmp_path / "gap2" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    _landed(tmp_path, "gap2", arrived=False)  # pending for a minute
    os.utime(tmp_path / "gap2" / "doc.pdf", (time.time() - 120, time.time() - 120))
    assert recorded(name="gap2", arrived=False) is None
    # A folder first seen with its page already under a mark: nothing says who made it.
    _folder(tmp_path, "midrev", time.time(), {"pane": "%8", "updating": "x"})
    _landed(tmp_path, "midrev")
    assert recorded({"updating": ""}, "midrev", arrived=False) is None
    # A folder restored from the archive is an old page, however new to tmux-rc.
    (tmp_path / ".archive").mkdir()
    _folder(tmp_path / ".archive", "back", time.time(), {"pane": "%7"})
    assert scratch.act(tmp_path, "unarchive", ["back"]) == ["back"]
    assert recorded(name="back") is None
    (tmp_path / ".archive" / "back2").mkdir()  # a lone PDF, rewritten just before
    (tmp_path / ".archive" / "back2" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    (tmp_path / ".archive" / "back2" / "doc.pdf").write_bytes(b"%PDF")
    assert scratch.act(tmp_path, "unarchive", ["back2"]) == ["back2"]
    _landed(tmp_path, "back2")  # pending for a minute
    os.utime(tmp_path / "back2" / "doc.pdf", (time.time() - 120, time.time() - 120))
    assert recorded(name="back2", arrived=False) is None
    # One transcript read per session for all its folders.
    greps.clear()
    for name in ("one", "two"):
        _folder(tmp_path, name, time.time(), {"pane": "%7"})
    scratch.record([_landed(tmp_path, n) for n in ("one", "two")], states)
    assert greps == ["s-writer"]


def test_a_session_started_after_its_pane_was_named_is_not_the_writer(tmp_path, monkeypatch):
    # The writer's pane, or its id after a tmux restart, runs another session moments later,
    # which reads the page: well inside the allowance for a handoff, yet never its writer.
    monkeypatch.setattr(scratch.expunge, "identify", lambda *_: SimpleNamespace(
        session_id="s-next", start="0", harness="claude"))
    monkeypatch.setattr(scratch, "written", lambda _s: {"tide-chart", "map", "next", "pdf"})
    states, now = [{"pane_id": "%7", "tool": "claude", "birth": "1"}], time.time()
    monkeypatch.setattr(scratch.tmux, "started_at", lambda _start: now - 30)
    for name, named, writer in (("tide-chart", now - 60, None), ("map", now - 20, "s-next")):
        _folder(tmp_path, name, named, {"pane": "%7"})
        scratch.record([_landed(tmp_path, name)], states)
        assert scratch.named(tmp_path, name)["session_id"] == writer
    # A placeholder its pane's next session takes over before its page lands is that one's,
    # an asset staged in it or not.
    (tmp_path / "next").mkdir()
    (tmp_path / "next" / "map.png").write_bytes(b"png")
    (tmp_path / "next" / "meta.json").write_text(json.dumps({"pane": "%7"}))
    os.utime(tmp_path / "next" / "meta.json", (now - 60, now - 60))
    _landed(tmp_path, "next")
    (tmp_path / "next" / "meta.json").write_text(json.dumps({"pane": "%7", "title": "Next"}))
    _landed(tmp_path, "next", arrived=False)
    (tmp_path / "next" / "index.html").write_text("<title>Next</title>")
    scratch.record([_landed(tmp_path, "next", arrived=False)], states)
    assert scratch.named(tmp_path, "next")["session_id"] == "s-next"
    # Not so a page still to land (a PDF settling) whose title alone is rewritten meanwhile.
    _folder(tmp_path, "pdf", now - 60, {"pane": "%7"})
    scratch.witness({**scratch.named(tmp_path, "pdf"), "pending": True}, arrived=True)
    (tmp_path / "pdf" / "meta.json").write_text(json.dumps({"pane": "%7", "title": "PDF"}))
    scratch.record([_landed(tmp_path, "pdf", arrived=False)], states)
    assert scratch.named(tmp_path, "pdf")["session_id"] is None


def test_a_recorded_writer_outlasts_a_page_pending_again(tmp_path):
    # A PDF just replaced, or an index removed for a moment, reads as a page still to land,
    # its writer recorded or a search's.
    recorded = {"pane": "%7", "agent_session": "s-writer", "agent_pane": "%7",
                "generated": ["agent_session", "agent_pane"]}
    searched = {**recorded, "agent_pane": None}
    for name, file, meta in (("pdf", "doc.pdf", searched), ("gone", None, recorded)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "meta.json").write_text(json.dumps(meta))
        if file:
            (tmp_path / name / file).write_bytes(b"%PDF")
        assert scratch.named(tmp_path, name)["pending"]
        scratch_publish.stamp(tmp_path / name / "meta.json", {"pane": "%8"})
        assert json.loads((tmp_path / name / "meta.json").read_text()) == {**meta, "pane": "%8"}
    # A search's guess an older tmux-rc saved into a placeholder goes to its worker.
    (tmp_path / "bare").mkdir()
    (tmp_path / "bare" / "map.png").write_bytes(b"png")
    (tmp_path / "bare" / "meta.json").write_text(json.dumps(
        {"pane": "%7", "agent_session": "s-guess", "generated": ["agent_session"]}))
    scratch_publish.stamp(tmp_path / "bare" / "meta.json", {"pane": "%8"})
    assert json.loads((tmp_path / "bare" / "meta.json").read_text()) == {"pane": "%8"}


def test_a_session_wrote_a_folder_only_if_its_transcript_names_it(tmp_path):
    session = scratch.expunge.Session("claude", "w1", tmp_path, tmp_path / "index", 1, "0")
    assert scratch.written(session) == set()  # no transcript yet
    (tmp_path / "projects" / "p" / "w1").mkdir(parents=True)  # its subagents' dir
    (tmp_path / "projects" / "p" / "w1.jsonl").write_text(
        '{"cmd": "cat > $TMUXRC_SCRATCH_DIR/tide-chart/meta.json"}\n')
    assert scratch.written(session) == {"tide-chart"}
    (tmp_path / "projects" / "p" / "w1" / "subagents").mkdir()  # a worker built this one
    (tmp_path / "projects" / "p" / "w1" / "subagents" / "agent-a.jsonl").write_text(
        '{"cmd": "cat > $TMUXRC_SCRATCH_DIR/tide/meta.json"}\n')
    assert scratch.written(session) == {"tide-chart", "tide"}
    with (tmp_path / "projects" / "p" / "w1.jsonl").open("a") as f:
        f.write('{"cmd": "cat > ${TMUXRC_SCRATCH_DIR}/map/index.html"}\n')
    assert scratch.written(session) == {"tide-chart", "tide", "map"}


def test_a_failed_transcript_read_is_tried_again(tmp_path, monkeypatch):
    monkeypatch.setattr(scratch.expunge, "identify", lambda *_: SimpleNamespace(
        session_id="w", start="0", harness="claude"))
    monkeypatch.setattr(scratch.expunge, "transcripts", lambda _s: [tmp_path / "w.jsonl"])
    (tmp_path / "w.jsonl").write_text("idle")
    answers = [None, {("w.jsonl", "map")}]  # a grep timed out, then answered
    monkeypatch.setattr(agent_history, "mentions", lambda *_, **_kw: answers.pop(0))
    root = tmp_path / "scratch"
    root.mkdir()
    _folder(root, "map", time.time(), {"pane": "%7"})
    states = [{"pane_id": "%7", "tool": "claude", "birth": "1"}]
    assert scratch.record([_landed(root, "map")], states) == {"map"}
    assert scratch.record([_landed(root, "map")], states) == set()
    assert scratch.named(root, "map")["session_id"] == "w"


def test_an_unreadable_transcript_is_no_answer(tmp_path):
    (tmp_path / "w.jsonl").write_text('{"cmd": "cat > $TMUXRC_SCRATCH_DIR/map/meta.json"}')
    (tmp_path / "w.jsonl").chmod(0)
    try:
        if os.access(tmp_path / "w.jsonl", os.R_OK):
            pytest.skip("root reads every file")
        assert agent_history.mentions(scratch._MENTION, [str(tmp_path / "w.jsonl")],
                                      strict=True) is None
        assert agent_history.mentions(scratch._MENTION, [str(tmp_path / "w.jsonl")]) == set()
    finally:
        (tmp_path / "w.jsonl").chmod(0o600)


def test_a_handed_off_codex_page_goes_to_its_worker_once_it_lands(tmp_path, monkeypatch):
    # In progress, the search finds the orchestrator; the worker lands the page in the same
    # folder, and the page's message box then asks again and reaches the worker.
    writer = ["orch"]
    monkeypatch.setattr(agent_history, "writers", lambda _p, due: {
        n: {"session_id": writer[0]} for n in due})
    monkeypatch.setattr(agent_history, "get_many", lambda ids: {
        sid: {"session_id": sid, "harness": "codex", "running": {"thread": sid}} for sid in ids})
    (tmp_path / "plan").mkdir()
    (tmp_path / "plan" / "meta.json").write_text(json.dumps({"pane": "%6"}))
    states = [{"pane_id": p, "tool": "codex", "session": "s"} for p in ("%6", "%44", "%45")]
    where = {"orch": "%44", "worker": "%45"}
    pane_of = lambda e: where[e["session_id"]]  # noqa: E731
    assert scratch.maker(tmp_path, "plan", states, pane_of)["pane_id"] == "%44"
    writer[0] = "worker"
    (tmp_path / "plan" / "index.html").write_text("<title>plan</title>")
    assert scratch.maker(tmp_path, "plan", states, pane_of)["pane_id"] == "%45"


def test_a_search_leaves_a_new_page_to_its_pane_first(tmp_path, monkeypatch):
    # The viewer asks before the recorder has read the pane: the search's answer routes
    # in memory but is saved only once the page is past the recorder's window.
    monkeypatch.setattr(agent_history, "writers", lambda _p, due: {
        n: {"session_id": "reader"} for n in due})
    _folder(tmp_path, "map", time.time(), {"pane": "%7"})
    _resolved(tmp_path)
    assert "agent_session" not in json.loads((tmp_path / "map" / "meta.json").read_text())
    _folder(tmp_path, "old", time.time() - 3600, {"pane": "%7"})
    _resolved(tmp_path)
    assert json.loads((tmp_path / "old" / "meta.json").read_text())["agent_session"] == "reader"


def test_stamp_ignores_a_malformed_generated(tmp_path):
    _folder(tmp_path, "digest", time.time(), {"agent_session": "a", "generated": True})
    scratch_publish.stamp(tmp_path / "digest" / "meta.json", {"pane": "%8"})
    assert json.loads((tmp_path / "digest" / "meta.json").read_text()) == {
        "agent_session": "a", "pane": "%8"}


def test_the_gallery_never_waits_for_the_author_search(tmp_path, monkeypatch):
    asked, answer, searches = threading.Event(), threading.Event(), []

    def writers(_pattern, due):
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
        old = time.time() - 3600  # past the recorder's window: a search's answer is saved
        _folder(tmp_path, "late", old)  # landed meanwhile: searched for after
        _folder(tmp_path, "later", old)  # and this one, in the same next search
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
    now, searches = time.time() - 3600, []  # past the recorder's window
    monkeypatch.setattr(agent_history, "writers", lambda _p, due: searches.append(due) or {
        n: {"session_id": "old" if at < now - 50 else "new"} for n, at in due.items()})
    archived, live = tmp_path / ".archive", tmp_path
    archived.mkdir()
    _folder(archived, "tides", now - 100)
    _folder(live, "tides", now)
    queued = {scratch._key(i): i for root in (archived, live) for i in scratch.items(root)}
    monkeypatch.setattr(scratch, "_queued", queued)  # both came while a search ran
    scratch._work()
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
                        lambda _p, due: {n: found[n] for n in due if n in found})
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
    assert {n: (i["pane"], i["sure"]) for n, i in items.items()} == {
        "kept": ("%7", True), "revised": ("%7", True), "imported": (None, False)}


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


def _entry(index, harness, sid, source, started, last, parent=None):
    path = index / harness / (f"{parent}/{sid}.md" if parent else f"{sid}.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = {"harness": harness, "session_id": sid, "parent_session": parent,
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


def test_writers_finds_the_session_that_named_the_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    index = tmp_path / "index"
    for name, text in {"a": "wrote $TMUXRC_SCRATCH_DIR/mock/index.html", "b": "/scratch/mockup/ "
                       "/scratch/mock+draft/x /scratch/design%20v2/",
                       "sub": '{"path":"/x/scratch/report/index.html"}',
                       "late": "/scratch/mock/ again", "long": "/scratch/mock/ passed on"}.items():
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
           "2026-01-01T10:40:00Z", parent="mid")
    _entry(index, "claude", "long", tmp_path / "long.jsonl", "2025-12-01T10:00:00Z",
           "2026-01-03T11:00:00Z")  # open all along: it only passed the link on
    _entry(index, "claude", "late", tmp_path / "late.jsonl", "2026-01-02T10:00:00Z",
           "2026-01-02T11:00:00Z")
    # a resumed, segmented Codex thread
    (day / "rollout-2026-01-01T09-00-00-t1_1.jsonl").write_text("/scratch/resumed/")
    (day / "rollout-2026-01-01T09-30-00-t1.jsonl").write_text("later turns")
    _entry(index, "codex", "t1", day / "rollout-2026-01-01T09-30-00-t1.jsonl",
           "2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z")
    at = 1767262200  # 2026-01-01T10:10:00Z
    found = agent_history.writers(scratch._MENTION, {"mock": at, "report": at + 1500,
                                                     "mockup": at, "missing": at,
                                                     "resumed": at, "mock+draft": at,
                                                     "design v2": at})
    # "mock" is not "mockup"; a subagent's work, nested or not, is its root's; the later one that
    # only mentions it is not its writer
    assert {n: e["session_id"] for n, e in found.items()} == {"mock": "a", "mockup": "b",
                                                              "report": "a", "resumed": "t1",
                                                              "mock+draft": "b", "design v2": "b"}


def test_an_empty_gallery_says_how_agents_publish_there(tmp_path):
    page = scratch.page(tmp_path, [], [], STYLE, docs="/docs/x/")
    assert '<section id="empty">' in page and '<input hidden type="search"' in page
    assert page.count('href="/docs/x/"') == 2  # the header's About, and the empty state's
    # the snippet shown is the one documented, word for word
    doc = (WEB_DIR.parent / "docs/scratch.md").read_text()
    block = doc.split("## The agent snippet\n\n", 1)[1].split("\n\n", 1)[0]
    shown = re.search(r"<pre>(.*?)</pre>", page, re.DOTALL).group(1)
    assert unescape(shown) == " ".join(line.strip() for line in block.splitlines())  # unwrapped
    _folder(tmp_path, "one", 1000)
    assert '<section id="empty" hidden>' in scratch.page(tmp_path, [], [], STYLE)


def test_the_tag_changes_with_what_the_open_gallery_shows(tmp_path, monkeypatch):
    """The open gallery reloads when its tag changes: a folder coming, its page or
    thumbnail landing, a folder archived. Nothing else, or it would reload for nothing."""
    monkeypatch.setattr(scratch, "_writers", lambda _todo, **_: set())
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
    monkeypatch.setattr(agent_history, "writers", lambda _p, due: {n: {"session_id": "t"}
                                                                  for n in due})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {"t": {
        "session_id": "t", "harness": "codex", "running": {"thread": "t"}}})
    _folder(tmp_path, "wip", time.time() - 60, {"updating": "more", "pane": "%6"})
    writer = [{"pane_id": "%44", "tool": "codex", "activity": "running", "birth": "1"}]
    _resolved(tmp_path)  # its search, answered
    page = scratch.page(tmp_path, writer, [], STYLE, pane_of=lambda _e: "%44")  # %6 closed
    monkeypatch.setattr(agent_history, "writers", lambda *_: pytest.fail("no search"))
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
    monkeypatch.setattr(agent_history, "writers", lambda _p, d: due.append(d) or {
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
    assert due == [{"page": meta.stat().st_mtime}]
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


def test_the_maker_is_its_meta_pane_only_while_that_pane_is_open(tmp_path, monkeypatch):
    _folder(tmp_path, "mine", 1000, {"pane": "%7"})
    _folder(tmp_path, "none", 1000)
    live = [{"pane_id": "%7", "session": "s"}]
    assert scratch.maker(tmp_path, "mine", live) == live[0]
    assert scratch.maker(tmp_path, "mine", []) is None  # closed
    assert scratch.maker(tmp_path, "mine", [{"pane_id": "%7", "birth": str(os.getpid())}]) is None
    assert [scratch.maker(tmp_path, n, live) for n in ("none", "gone", "..")] == [None] * 3


def test_a_codex_page_goes_to_its_writer_never_to_the_pane_codex_stamped(tmp_path, monkeypatch):
    # Every Codex session stamps the app-server daemon's pane (%6) into meta.json: the
    # viewer sends to the writer the transcript finds, and to nobody while none is found.
    found = {}
    monkeypatch.setattr(agent_history, "writers",
                        lambda _p, due: {n: found[n] for n in due if n in found})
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
    monkeypatch.setattr(agent_history, "writers", lambda _p, due: searched.append(set(due))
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
    assert (items["notes"]["pane"], items["notes"]["sure"]) == ("%5", True)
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
    assert scratch.maker(tmp_path, "mock", states) == states[0]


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
             "14": ("codex", "/opt/codex\0app-server\0", "HOME=/h\0")}  # outside tmux
    fields = ("comm", "cmdline", "environ")
    monkeypatch.setattr(scratch.os, "listdir", lambda _d: [*procs, "self"])
    monkeypatch.setattr(scratch.tmux, "proc_read",
                        lambda pid, name: procs[pid][fields.index(name)])
    monkeypatch.setattr(scratch.tmux, "server_uid", lambda: "boot:500")
    monkeypatch.setattr(scratch, "_daemons", [float("-inf"), set()])
    assert DAEMON_PANES() == {"%3"}
    procs["15"] = ("codex", "/opt/codex\0app-server\0", f"{here}TMUX_PANE=%8\0")
    assert DAEMON_PANES() == {"%3"}  # read again only after DAEMONS seconds


def test_a_page_moved_to_a_pane_goes_there_while_that_pane_lives(tmp_path, monkeypatch):
    monkeypatch.setattr(scratch, "BINDINGS", tmp_path / "state" / "bindings.json")
    root = tmp_path / "scratch"
    root.mkdir()
    _folder(root, "plan", 1000, {"pane": "%6"})
    _folder(root, "other", 1000, {"pane": "%6"})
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
    assert scratch.maker(root, "plan", states)["pane_id"] == "%8"
    assert scratch.maker(root, "other", states)["pane_id"] == "%6"  # only the page moved
    items, _ = _resolved(root, states)  # its card says so too
    assert (items["plan"]["pane"], items["plan"]["where"]) == ("%8", "s:Billing")
    # A new pane under the recycled id is another agent: back to the maker.
    states[1]["birth"] = "42"
    assert scratch.maker(root, "plan", states)["pane_id"] == "%6"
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


def test_freehand_writer_after_a_long_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    source = tmp_path / "session.json"
    source.write_text("{}")
    (tmp_path / "transcript.json").write_text('{"items":[{"text":"/scratch/garden-chart/"}]}')
    at = 1796121000  # 2026-12-01T10:30:00Z, half an hour after the last human message
    index = tmp_path / "index"
    _entry(index, "freehand", "garden", source, "2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z")
    assert agent_history.writers(scratch._MENTION, {"garden-chart": at}) == {}
    _entry(index, "freehand", "garden", source, "2026-12-01T10:00:00Z", "2026-12-01T10:30:00Z")
    found = agent_history.writers(scratch._MENTION, {"garden-chart": at})
    assert found["garden-chart"]["session_id"] == "garden"
