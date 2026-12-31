"""The demo fleet behind README screenshots must stay fictional and complete.

A cheap guard, not a proof: it catches the ways real data has leaked into screenshots
before (home paths, real project names, accounts) and anything shaped like a credential.
"""
import json
import os
import re
import subprocess
import sys
from unittest.mock import patch

from openbus import pull_requests, quick_read, scratch_sidecars
from openbus.history import History
from openbus.plan_usage import PlanUsage
from scripts import demo_fleet as demo
from tests.test_public_data import IDENTITY

# A stranger's fleet: not even this project's own names or a home path.
PRIVATE = re.compile(rf"/home/|querystory|tmux-rc|{IDENTITY}", re.IGNORECASE)


def _website() -> dict:
    """The website demo's quick read of its showcase run."""
    with patch.object(demo, "WEBSITE", new=True):
        return demo.quick_read()


def _everything() -> str:
    fleet = demo.fleet()
    return json.dumps([fleet, demo.events_log(), [demo.capture(p) for p in fleet],
                       demo.restore_snapshot(), demo.SCRATCH, demo.SCRATCH_WRITERS,
                       demo.SCRATCH_PUBLISHED, demo.SHOWCASE_SCRATCH, demo.PAGES, demo.DIGEST,
                       demo.side_by_side_runs(), demo.showcase_run(), demo.quick_read(),
                       demo.pull_requests(pull_requests.STATES),
                       demo.PULL_DIFF, demo.PULL_TEST_DIFF, _website(),
                       demo.history_sessions(3650)], default=sorted)


def test_fleet_contains_nothing_private():
    assert not PRIVATE.findall(_everything())


def test_links_point_only_at_example_org():
    urls = re.findall(r"https?://[^\s\"\\]+", _everything())
    assert urls
    assert all(u.startswith(("https://github.com/example-org/", "https://example-org.github.io/"))
               for u in urls)


def test_fleet_covers_every_state_the_ui_draws():
    fleet = demo.fleet()
    assert len({p["pane_id"] for p in fleet}) == len(fleet)
    acts = {(p["activity"], p.get("waiting_on")) for p in fleet}
    assert {("running", None), ("idle", None), ("compacting", None), ("quota_blocked", None),
            ("waiting", "user"), ("waiting", "external")} <= acts
    assert 1 <= sum(p.get("waiting_on") == "user" for p in fleet) <= 2  # a calm fleet
    assert {p["tool"] for p in fleet} >= {"claude", "codex", "opencode", "omp", "gemini", "shell"}


def test_history_fills_the_chart(tmp_path):
    tmp_path.chmod(0o700)
    history = demo.seed_history(History(tmp_path / "h.sqlite3"))
    day = history.query("24h", now=demo.NOW)["samples"]
    assert all(s["source"] == "daemon" for s in day)
    assert day[-1]["n"][1] == sum(p["activity"] == "running" for p in demo.fleet())
    slept = demo.NOW - sum(demo.GAPS[0]) // 2 * demo.STEP  # a night the laptop slept
    assert history.query("1h", now=slept)["samples"][-1]["source"] == "gap"


def test_only_the_suites_demos_get_blank_thumbnails(tmp_path, monkeypatch):
    """A render that fails leaves no thumbnail, so a published shot's check still sees it."""
    monkeypatch.delenv("TMUXRC_DEMO_THUMBS", raising=False)  # as for a published shot
    for thumbs in ("unset", "blank"):
        (root := tmp_path / thumbs).mkdir()
        demo.seed_scratch(root)
        assert {(f / "thumb.webp").exists() for f in root.iterdir()} == {thumbs == "blank"}
        monkeypatch.setenv("TMUXRC_DEMO_THUMBS", "blank")


def test_plan_usage_reads_like_a_typical_day(tmp_path):
    tmp_path.chmod(0o700)
    report = demo.seed_usage(PlanUsage(History(tmp_path / "h.sqlite3"))).report(demo.NOW)
    assert not PRIVATE.findall(json.dumps(report))
    by = {(a["provider"], a.get("family"), w["window"]): w for a in report for w in a["windows"]}
    agy = {("antigravity", f, w) for f in ("Gemini", "Claude & GPT") for w in ("5h", "7d")}
    assert set(by) == {("claude", None, "5h"), ("claude", None, "7d"), ("claude", None, "7d Fable"),
                       ("codex", None, "7d"), *agy}  # weekly-only Codex; agy's two families
    assert 90 <= by["claude", None, "7d"]["projected"] < 100  # amber, not out before the reset
    assert by["codex", None, "7d"]["limit_at"]  # red: out before the reset, which still shows
    assert [a["dirs"] for a in report] == [["~/.gemini/antigravity-cli"]] * 2 + [["~/.claude"],
                                           ["~/.codex"]]  # one account each, agy's two families
    assert by["antigravity", "Gemini", "5h"]["pct"] == 100  # the blocked agy pane's spent pool


def test_the_two_account_state_is_fictional_and_splits_the_sessions(tmp_path):
    tmp_path.chmod(0o700)
    report = demo.seed_usage(PlanUsage(History(tmp_path / "h.sqlite3")), two=True).report(demo.NOW)
    profiles = demo.accounts(two=True)
    assert not PRIVATE.findall(json.dumps([report, profiles]))
    dirs = sorted(p["dir"] for p in profiles["profiles"])
    assert sorted({d for a in report for d in a["dirs"]}) == dirs
    personal, work = (next(p for p in profiles["profiles"] if p["dir"] == d)
                      for d in ("~/.claude-personal", "~/.claude"))
    assert personal["panes"] and work["panes"] and not set(personal["panes"]) & set(work["panes"])
    assert demo.accounts()["sessions"] == {}  # one account each: no session defaults asked
    # The add-account shots: a stub sign-in screen, and Demo signing in a little later.
    assert not PRIVATE.findall(demo.capture(demo.sign_in_pane()))
    for since, signed_in in ((0, False), (99, True)):
        listed = demo.accounts(two=True, signing_in=since)["profiles"]
        assert [p["signed_in"] for p in listed if p["name"] == "Demo"] == [signed_in]


def test_restore_offer_shows_every_default_and_a_refusal(tmp_path, monkeypatch):
    """Through the real offer, as the demo server serves it: agents ticked, a long-idle one
    and a shell not, one already running refused."""
    from openbus import restore
    for name, seam in demo.restore_seams().items():
        monkeypatch.setattr(restore, name, seam)
    offer = restore.offer(demo.seed_restore(History(tmp_path / "h.sqlite3")))
    panes = {p["title"]: (p["default"], p["blocked"])
             for w in offer["windows"].values() for p in w["panes"]}
    assert panes.pop("Tokenizer v2 benchmarks") == (False, None)
    assert panes.pop(None) == (False, None)
    assert panes.pop("Eval harness flakes") == (False, "it's already running")
    assert set(panes.values()) == {(True, None)}


def test_a_demo_run_starts_without_tmux_on_its_port_and_leaves_no_temp_dir(tmp_path):
    # One child, as each costs a whole import of the server and a seeded fleet: it clears
    # the runs a kill left, trusts browsers on the port it was given, answers the compare
    # sheet from the demo's own accounts, keeps its state in its run, and removes its run.
    gone = subprocess.Popen(["true"])
    gone.wait()
    killed, *kept = (tmp_path / f"tmux-rc-demo-{pid}-x"  # a live one's, or none at all
                     for pid in (gone.pid, os.getpid(), "9" * 20, "scratch"))
    for run in (killed, *kept):
        (run / "scratch-x").mkdir(parents=True)
    asked = subprocess.run([sys.executable, "-c", """
import asyncio, json, runpy, sys, time, uvicorn
from openbus.browser_security import BrowserOriginMiddleware
uvicorn.run = lambda app, **kw: print(('http', '127.0.0.1', kw['port'])
                                      in BrowserOriginMiddleware(app).origins)
sys.argv = ['demo_server', '19234']
demo = runpy.run_module('scripts.demo_server', run_name='__main__')  # as `make demo` starts it
from openbus import accounts, scratch, server
print(json.dumps(server.side_by_side_source(server.SourceBody(cwd="/work/shop-api"))))
# and keeps its state (accounts, bindings, pins) in its run, never the caller's
read = []
scratch.pinned = lambda root, pins: read.append(pins) or []
next(r.endpoint for r in server.app.routes if getattr(r, "path", "") == "/api/pins"
     and "GET" in r.methods)()
print(all(p.is_relative_to(demo["RUN"]) for p in (accounts.store_path(), scratch.BINDINGS, *read))
      and len(read) == 1)
w = demo["DemoWatcher"]()
ticks = [[p["events_seq"] for p in w.states], w.state_version()]
w._started = time.monotonic() - 4.4  # its first tick is 0.1s off: a held poll answers with it
then = asyncio.run(w.wait_for_state_change(ticks[1], 10))
print(json.dumps([*ticks, [p["events_seq"] for p in w.states], then]))
"""], check=True, timeout=60, capture_output=True, text=True,
                           env={**os.environ, "TMPDIR": str(tmp_path), "TMUXRC_DEMO_TICK": "4.5"})
    trusted, sheet, own_state, ticked = asked.stdout.splitlines()[-4:]
    assert trusted == "True"
    assert own_state == "True"
    # The bench's fleet (state_bench.mjs) starts as the fixture, then each tick moves one pane.
    before, version, after, then = json.loads(ticked)
    assert before == [p["events_seq"] for p in demo.fleet()]
    assert then == version + 1
    assert [b - a for a, b in zip(before, after, strict=True)] == [1] + [0] * (len(before) - 1)
    assert set(json.loads(sheet)["accounts"]) == {"claude", "codex"}
    assert set(tmp_path.iterdir()) == set(kept)


def test_the_demos_gallery_finds_its_writers_panes_sharing_one_look(tmp_path):
    """Through the real route: once the first load's background search has found the writers,
    each later load matches them to their panes through the demo's running_pane, its lookups
    sharing one dict of Codex homes and the next load a new one."""
    loaded = subprocess.run([sys.executable, "-c", """
import threading
from fastapi.testclient import TestClient
from scripts import demo_server
demo_server.install()
from openbus import live, scratch, server
looks, stub = [], live.running_pane
def spy(entry, watcher, **kw):
    looks[-1].append(kw["homes"])
    return stub(entry, watcher, **kw)
live.running_pane = spy
with TestClient(server.app, raise_server_exceptions=False) as c:
    looks.append([])
    codes = [c.get("/scratch/").status_code]
    for t in threading.enumerate():
        if t.name == scratch.SEARCHER:
            t.join(30)
    for _ in range(2):
        looks.append([])
        page = c.get("/scratch/")
        codes.append(page.status_code if 'data-name="ab-sweep-interim" data-pane="%14"' in page.text
                     else "unlinked")
print(*codes, *(len(a) for a in looks[1:]), *(len({id(h) for h in a}) for a in looks[1:]),
      looks[1][0] is not looks[2][0])
"""], check=True, timeout=60, capture_output=True, text=True,
                            env={**os.environ, "TMPDIR": str(tmp_path),
                                 "TMUXRC_ALLOWED_HOSTS": "testserver"})
    *codes, calls1, calls2, dicts1, dicts2, fresh = loaded.stdout.split()[-8:]
    assert codes == ["200", "200", "200"]  # the later two with the writer's card on its pane
    assert int(calls1) > 1 and int(calls2) > 1  # several writers found, each looked up
    assert (dicts1, dicts2, fresh) == ("1", "1", "True")


def test_the_showcase_read_quotes_its_pages(tmp_path):
    """Every quote in it is on its agent's page, as the real quick read would require."""
    texts = []
    for name, _, _, title, _ in (line.split("|") for line in demo.SHOWCASE_SCRATCH.split("\n")[1:]):
        (tmp_path / name).mkdir()
        index, body = demo.PAGES[name]
        (tmp_path / name / index).write_text(body)
        words, _ = scratch_sidecars.text(tmp_path / name / index, tmp_path, 20_000, markup=False)
        texts.append(f"PAGE: {title}\n{words}")
    quotes = [(n, a["quote"]) for f in _website()["findings"]
              for n, a in enumerate(f["answers"]) if a]
    assert quotes
    assert all(quick_read._bears(texts[n], q) for n, q in quotes)
