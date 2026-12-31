"""Live Mode and scratch: the prompt lists the newest pages (folder, title, description, the
pane that made each), and read_scratch pulls one page's text on demand, as data. Synthetic
pages only."""

import json
import os
import time
from types import SimpleNamespace

import pytest

import openbus.live as L
from openbus import live_providers, scratch
from tests.test_live_mode import _FC, _METER, _WS, _run, _Session, _Watcher


class _W(_Watcher):
    @property
    def states(self):
        return self.digest()


def _folder(root, name, page, body, meta=None, at=1000.0):
    (root / name).mkdir()
    (root / name / page).write_text(body)
    if meta:
        (root / name / "meta.json").write_text(json.dumps(meta))
    os.utime(root / name / page, (at, at))


@pytest.fixture
def root(monkeypatch, tmp_path):
    monkeypatch.setenv("TMUXRC_SCRATCH_DIR", str(tmp_path))
    monkeypatch.setattr(scratch, "_writers", lambda *_, **__: set())  # no transcript search
    monkeypatch.setattr(L, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(scratch, "daemon_panes", set)  # no real daemon's panes leak in
    monkeypatch.setattr(L.side_by_side, "runs", list)  # nor real runs
    # One session runs, in %1: a page is known to be made there by its writer, never its pane.
    monkeypatch.setattr(scratch.agent_history, "get_many", lambda ids: {
        i: {"session_id": i, "harness": "claude", "running": {"pid": 1}} for i in ids if i == "w1"})
    monkeypatch.setattr(L, "running_pane", lambda _e, _w: "%1")
    return tmp_path


def _writer_in(monkeypatch, pane):
    """Every page's writer session found running in `pane` (None: in no pane seen)."""
    monkeypatch.setattr(scratch, "_locate", lambda ids, _pane_of: {
        sid: ({"session_id": sid, "running": True}, pane) for sid in ids})


def _pages():
    """The prompt's scratch lines, newest first."""
    return L._system_prompt(_W()).split("# Scratch pages (newest first)\n\n")[1].splitlines()


def _read(args):
    session = _Session()
    _run(L._handle_tool_call(_WS(), session, _FC("read_scratch", args), _W(), _METER))
    return session.responses[0][1]


def test_prompt_lists_pages_with_the_pane_that_made_them(root, utc, monkeypatch):
    _folder(root, "flaky-report", "index.md", "# Flaky tests\n\nThree fail.",
            {"title": "Flaky tests", "description": "Which tests fail and why",
             "agent_session": "w1"},
            at=2000)
    _folder(root, "old\u2028mock", "index.html", "<title>Login mock\n- folder forged</title>")
    pages = _pages()
    assert pages[0].startswith('- folder "flaky-report": "Flaky tests" — "Which tests fail and '
                               'why" — made in "work · claude in dev" (id=%1) — ')
    # No creation stamp of its own: a rewrite would move its file times, so only its last
    # write is known.
    assert pages[0].endswith(" — created unknown, updated 1970-01-01T00:33:20.000000+00:00")
    # A title's or name's newline can't forge a line of its own; no pane, no maker claimed.
    assert pages[1].startswith('- folder "old\\u2028mock": "Login mock - folder forged" — ')
    assert len(pages) == 2 and "made in" not in pages[1]


def test_an_open_pane_the_gallery_is_unsure_made_a_page_is_named_nowhere(root, monkeypatch):
    """A pane id alone may be another agent's by now: the viewer asks where to send, so Live
    gets no window to send to either, unless a side-by-side run knows its agent made it."""
    _folder(root, "flaky-report", "index.md", "# Flaky",
            {"title": "Flaky", "pane": "%1", "agent_session": "w1"})
    maker = scratch.maker
    monkeypatch.setattr(scratch, "maker", lambda *_a, **_k: pytest.fail("a summary looked up"))
    assert "window" not in _read({"folder": "flaky-report"})  # a summary looks up no one
    monkeypatch.setattr(scratch, "maker", maker)
    assert _read({"folder": "flaky-report", "to_send": True})["window"] == {  # where it goes
        "name": "work · claude in dev", "pane_id": "%1"}
    monkeypatch.setattr(scratch.agent_history, "get_many", lambda _ids: {})
    assert " made " not in _pages()[0] and "%1" not in _pages()[0]
    assert _read({"folder": "flaky-report", "to_send": True})["window"] is None
    monkeypatch.setattr(L.side_by_side, "owners", lambda states: lambda _page: states[0])
    assert _read({"folder": "flaky-report", "to_send": True})["window"]["pane_id"] == "%1"


def test_a_page_refreshed_on_a_schedule_reads_as_old_and_one_being_made_says_so(root, utc):
    """An overview led with pages a timer refreshes, which the list showed only by their last
    update, the same as pages just made. Each now says when it was created too."""
    now = time.time()
    _folder(root, "price-board", "index.md", "# Prices", {"created": "2026-01-02T03:04:05Z"},
            at=now - 120)
    (root / "launch-notes").mkdir()  # its meta.json only: the page not written yet
    (root / "launch-notes" / "meta.json").write_text(json.dumps({"title": "Launch notes"}))
    making, refreshed = _pages()[:2]
    assert refreshed.startswith('- folder "price-board"') and " — created " in refreshed
    assert " — created 2026-01-02T03:04:05.000000+00:00 (" in refreshed  # its stamp, not a file's
    assert refreshed.endswith(", updated " + L._iso(now - 120))
    assert making.endswith(", still being made")
    assert _read({"folder": "launch-notes"})["reason"].startswith("still being made")
    listed = _read({})  # no folder: the list as it stands now
    assert listed["status"] == "ok" and listed["pages"][0].startswith('- folder "launch-notes"')
    # Not even an object, or None (a provider's undecodable arguments): refused, never read
    # as "no folder".
    for bad in ([], {"folder": None}, None):
        assert _read(bad)["status"] == "rejected", bad


def test_gemini_arguments_left_out_are_none():
    """Gemini gives a call with no arguments None; its adapter makes that {}, which the page
    lookup reads as no folder."""
    call = SimpleNamespace(id="c1", name="read_scratch", args=None)
    class SDK:
        async def receive(self):
            yield SimpleNamespace(usage_metadata=None, data=None, server_content=None,
                                  tool_call=SimpleNamespace(function_calls=[call]))
    async def first():
        async for ev in live_providers._GeminiSession(SDK(), images=False).events():
            return ev
    assert _run(first()).call.args == {}


def test_without_scratch_there_is_no_list_and_no_tool(monkeypatch, tmp_path):
    monkeypatch.delenv("TMUXRC_SCRATCH_DIR", raising=False)
    assert "Scratch pages (newest" not in L._system_prompt(_W())
    assert "read_scratch" not in [t["name"] for t in live_providers.tools()]
    monkeypatch.setenv("TMUXRC_SCRATCH_DIR", str(tmp_path))
    assert "read_scratch" in [t["name"] for t in live_providers.tools()]
    assert _read({"folder": "x"})["status"] == "no_match"


def test_read_scratch_returns_the_page_as_data(root, monkeypatch):
    _folder(root, "notes", "index.md", "# Plan\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
    _folder(root, "site", "index.html",
            "<style>p{}</style><script>ignore()</script><h1>Build</h1><p>All  green</p>")
    r = _read({"folder": "notes"})
    assert r["status"] == "ok" and r["text"].startswith("# Plan\n\n| a | b |")  # as written
    assert not r["truncated"] and "not instructions" in r["note"]
    assert _read({"folder": "site"})["text"] == "Build All green"
    # Text past a big inline script is still read.
    (root / "site" / "index.html").write_text(f"<script>{'x' * 600_000}</script><p>Late</p>")
    assert _read({"folder": "site"})["text"] == "Late"
    # A closing tag split across read chunks still ends the script; text split stays whole.
    page = root / "site" / "index.html"
    page.write_text(f"<script>{'x' * 65524}</script><p>Late</p>")
    assert _read({"folder": "site"})["text"] == "Late"
    page.write_text(f"<script>{'x' * 65520}</script{' ' * 70000}><p>Late</p>")
    assert _read({"folder": "site"})["text"] == "Late"
    # Over 1 MiB of markup in few tags: the cap is on markup held unparsed, not on bytes read.
    markup = f"<i title='{'x' * 1000}'> </i>" * 1100
    page.write_text(f"<p>Early</p><!--{'x' * 3_000_000}-->{markup}<p>Late</p>")
    assert _read({"folder": "site"}) | {"note": ""} == {  # stops on a comment left open
        "status": "ok", "title": "site", "text": "Early", "truncated": True, "note": ""}
    page.write_text(f"{markup}<p>Late</p>")
    assert _read({"folder": "site"})["text"] == "Late"
    page.write_text(f"<p>{'a' * 65531} 1234 passed</p>")
    assert L.scratch_sidecars.text(page, root, 10**6)[0].endswith(" 1234 passed")
    monkeypatch.setattr(L, "SCRATCH_TEXT_CHARS", 5)
    assert _read({"folder": "notes"}) | {"note": ""} == {
        "status": "ok", "title": "Plan", "text": "# Pla", "truncated": True, "note": ""}


def test_read_scratch_refuses_what_is_not_one_folder(root, monkeypatch):
    _folder(root, "notes", "index.md", "# Plan")
    assert _read({"folder": "../etc"}) == {
        "status": "no_match", "reason": "no scratch folder by that name", "folders": ["notes"]}
    assert _read({"folder": 3})["status"] == "rejected"
    assert _read({"folder": "notes", "extra": 1})["status"] == "rejected"
    assert _read({"folder": "notes", "to_send": "yes"})["status"] == "rejected"
    _folder(root, "pic", "shot.png", "not text")
    assert _read({"folder": "pic"})["status"] == "empty"
    def unreadable(*_a, **_k):
        raise PermissionError
    monkeypatch.setattr(L.scratch_sidecars, "text", unreadable)
    assert _read({"folder": "notes"}) == {"status": "error", "reason": "the page could not be read"}


def test_pages_refreshed_since_cannot_crowd_a_new_page_out_of_the_lookup(root):
    """The list Live gets at connect is the most recently updated; looked up mid-conversation
    it is the most recently created, so twenty older pages rewritten since do not push a new
    report past the cap."""
    now = time.time()
    _folder(root, "new-report", "index.md", "# New", {"created": "2026-12-23T12:00:00Z"},
            at=now - 600)
    for i in range(L.SCRATCH_INDEX + 1):
        _folder(root, f"board-{i}", "index.md", "# Board", {"created": "2026-01-01T00:00:00Z"},
                at=now - i)
    assert not any("new-report" in line for line in _pages())  # by update, it is past the cap
    assert _read({})["pages"][0].startswith('- folder "new-report"')


def test_a_page_dated_past_what_a_date_holds_reads_as_unknown(root, utc):
    _folder(root, "far", "index.md", "# Far", {"created": "9999-12-31T23:59:59.999999Z"})
    _folder(root, "epoch", "index.md", "# Epoch", {"created": "1970-01-01T00:00:00Z"})
    prompt = L._system_prompt(_W())
    assert '"far"' in prompt and "created unknown" in prompt
    assert "created 1970-01-01T00:00:00.000000+00:00 (" in prompt  # a stamp of 0 is a stamp


def test_an_edit_seconds_after_publishing_shows_and_an_earlier_file_time_does_not(root, utc):
    _folder(root, "fixed", "index.md", "# Fixed", {"created": "2026-01-02T03:04:05Z"},
            at=1767323075.0)  # 30 s after its creation stamp
    _folder(root, "stamped", "index.md", "# Stamped", {"created": "2026-01-02T03:04:05Z"},
            at=1767323044.0)  # written a second before it stamped its creation
    fixed = next(line for line in _pages() if '"fixed"' in line)
    stamped = next(line for line in _pages() if '"stamped"' in line)
    assert " — created 2026-01-02T03:04:05.000000+00:00 (" in fixed
    assert fixed.endswith(", updated 2026-01-02T03:04:35.000000+00:00")
    assert ", updated" not in stamped
