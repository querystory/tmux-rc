"""The scratch gallery's sidecars (openbus/scratch_sidecars.py): when a thumbnail is due,
what a description may overwrite, and that a shot never runs in the user's browser
profile."""

import contextlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
from PIL import Image

from openbus import llm, scratch
from openbus import scratch_sidecars as S
from openbus.server import WEB_DIR


def _page(root, name="p", at=1000, page="<title>T</title><p>Hello</p>"):
    folder = root / name
    folder.mkdir()
    (folder / "index.html").write_text(page)
    os.utime(folder / "index.html", (at, at))
    return folder


def test_sidecars_neither_date_the_folder_nor_stand_in_for_its_page(tmp_path):
    folder = _page(tmp_path)
    (folder / "meta.json").write_text('{"description": "Said"}')
    (folder / ".thumb.webp.tmp").write_text("half written")
    (folder / ".git").mkdir()
    (folder / ".git" / "HEAD").write_text("ref")
    Image.new("RGB", (4, 4)).save(folder / "thumb.webp")
    os.utime(folder / "thumb.webp", (900, 900))
    [item] = scratch.items(tmp_path)
    assert item["updated"] == item["created"] == 1000 and item["page"].name == "index.html"
    assert item["thumb"] == 900 and S.stale(item)  # older than the page
    os.utime(folder / "thumb.webp", (2000, 2000))
    assert not S.stale(scratch.items(tmp_path)[0])
    (folder / "thumb.webp").unlink()
    (folder / "thumb.webp").symlink_to(tmp_path / "elsewhere.webp")
    assert S.stale(scratch.items(tmp_path)[0])  # a thumbnail out of scratch is none
    _page(tmp_path, ".staging")  # hidden at the root too
    (folder / "img").mkdir()  # a page's own asset that happens to share a sidecar's name
    (folder / "img" / "thumb.webp").write_text("asset")
    os.utime(folder / "img" / "thumb.webp", (3000, 3000))
    assert scratch.items(tmp_path)[0]["updated"] == 3000
    meta_only = tmp_path / "m"
    meta_only.mkdir()
    (meta_only / "meta.json").write_text("{}")
    assert [i["name"] for i in scratch.items(tmp_path)] == ["p"]


def test_only_pages_a_browser_can_draw_get_a_thumbnail(tmp_path):
    folder = tmp_path / "pdf"
    folder.mkdir()
    (folder / "report.pdf").write_text("%PDF")
    assert not S.stale(scratch.items(tmp_path)[0])


@pytest.fixture
def model(monkeypatch):
    asked = []
    monkeypatch.setattr(llm, "one_sentence", lambda prompt: asked.append(prompt) or "A chart.")
    return asked


def test_a_description_is_written_once_and_marked(tmp_path, model):
    folder = _page(tmp_path, page="<title>T</title><script>secret()</script><p>Hello</p>")
    (folder / "meta.json").write_text('{"pane": "%3", "created": 5}')
    assert S.describe(folder / "meta.json", folder / "index.html", "T", tmp_path) == "A chart."
    assert "Hello" in model[0] and "secret" not in model[0]
    assert json.loads((folder / "meta.json").read_text()) == {
        "pane": "%3", "created": 5, "description": "A chart.", "generated": ["description"]}
    assert scratch.items(tmp_path)[0]["description"] == "A chart."


@pytest.mark.parametrize("meta", ['{"description": "Agent wrote this"}', "{broken", "[1]"])
def test_never_over_what_the_agent_wrote(tmp_path, model, meta):
    folder = _page(tmp_path)
    (folder / "meta.json").write_text(meta)
    assert S.describe(folder / "meta.json", folder / "index.html", "T", tmp_path) is None
    assert (folder / "meta.json").read_text() == meta


def test_never_through_a_symlinked_meta(tmp_path, model):
    folder, outside = _page(tmp_path), tmp_path / "outside.json"
    outside.write_text("{}")
    (folder / "meta.json").symlink_to(outside)
    assert S.describe(folder / "meta.json", folder / "index.html", "T", tmp_path) is None
    assert outside.read_text() == "{}"


def test_nothing_is_read_or_written_once_a_folder_points_out_of_scratch(tmp_path, model):
    root, outside = tmp_path / "scratch", _page(tmp_path, "outside")
    root.mkdir()
    (root / "p").symlink_to(outside)  # swapped after it was listed
    meta = root / "p" / "meta.json"
    assert S.describe(meta, root / "p" / "index.html", "T", root) is None and not model
    with pytest.raises(PermissionError):
        scratch.replace(meta, root, lambda tmp: tmp.write_text("{}"))
    assert not (outside / "meta.json").exists()


def test_the_renderer_is_served_scratch_and_nothing_else(tmp_path):
    root = tmp_path / "scratch"
    _page(root.parent, "scratch", page="<p>page</p>")
    (tmp_path / "secret.txt").write_text("outside")
    (root / "link.txt").symlink_to(tmp_path / "secret.txt")
    for name in ("leak", "leak2"):
        (root / name).mkdir()
    (root / "leak" / "index.html").symlink_to(tmp_path / "secret.txt")
    (root / "leak2" / "index.htm").symlink_to(tmp_path / "secret.txt")
    with S.serving(root, WEB_DIR) as base:
        assert base.endswith("/scratch")  # a page's /scratch/... links resolve as served
        with urlopen(f"{base}/index.html") as page:
            assert page.read() == b"<p>page</p>"
            assert page.headers["Content-Security-Policy"] == scratch.SANDBOX
        (root / "md").mkdir()
        (root / "md" / "index.md").write_text("# Index")
        with urlopen(f"{base}/md/index.html?raw") as raw:  # the daemon's alias for its index.md
            assert raw.read() == b"# Index"
        with urlopen(f"{base}/md") as page:  # slashless: redirected, so its relative links resolve
            assert page.url == f"{base}/md/" and b"<h1" in page.read()
        (root / "notes.md").write_text("# Notes")
        with urlopen(f"{base}/notes.md?raw") as raw:  # the file itself, as the daemon serves it
            assert raw.read() == b"# Notes" and raw.headers["Content-Type"].startswith("text/plain")
        host = base.removesuffix("/scratch")
        (root / ".private").mkdir()
        (root / ".private" / "note.html").write_text("hidden")
        for url in (host + "/index.html", host + "/api/digest", base + "/link.txt",
                    base + "/.private/note.html", base + "/%2eprivate/note.html",
                    base + "/../secret.txt", base + "/%2e%2e/secret.txt", base + "/leak/",
                    base + "/leak2/"):
            with pytest.raises(HTTPError):
                urlopen(url)


def test_a_shot_runs_the_bundled_shell_in_a_throwaway_profile(tmp_path, monkeypatch):
    shell = tmp_path / "ms-playwright/chromium_headless_shell-9/chrome-linux/chrome-headless-shell"
    shell.parent.mkdir(parents=True)
    Image.new("RGB", (1280, 800), "red").save(red := tmp_path / "red.png")
    shell.write_text(f"""#!/bin/sh
printf '%s\\n' "$0" "$@" > {shlex.quote(str(tmp_path / "argv"))}
echo "$DBUS_SESSION_BUS_ADDRESS" > {shlex.quote(str(tmp_path / "bus"))}
for a; do case $a in
  --user-data-dir=*) l=$(ls -A "${{a#*=}}") && [ -z "$l" ] || exit 3 ;;  # fresh and empty
  --screenshot=*) cp {shlex.quote(str(red))} "${{a#*=}}" ;;
esac; done
""")
    shell.chmod(0o755)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "ms-playwright"))
    monkeypatch.delenv("TMUXRC_THUMB_BROWSER", raising=False)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/inherited")
    monkeypatch.setattr(S, "urlopen", lambda url, timeout: open(os.devnull))  # noqa: SIM115
    out = tmp_path / "thumb.webp"
    assert S.shoot("http://127.0.0.1:1/scratch/p/", out, tmp_path, 1234)
    argv = (tmp_path / "argv").read_text().splitlines()
    assert argv[0] == str(shell) and "--headless" in argv
    assert (tmp_path / "bus").read_text() == "disabled:\n"  # off the session bus
    assert "--proxy-bypass-list=<-loopback>;127.0.0.1:1" in argv  # nothing else reachable
    profile = next(a for a in argv if a.startswith("--user-data-dir="))[16:]
    assert Path(profile).parent == Path(tempfile.gettempdir()) and not Path(profile).exists()
    # nothing of the home dir, the temp root aside (which may sit in it: TMPDIR=~/.cache/tmp)
    assert not any(str(Path.home()) in a.replace(tempfile.gettempdir(), "") for a in argv)
    with Image.open(out) as im:
        assert (im.format, im.size) == ("WEBP", S.THUMB)
    assert out.stat().st_mtime == 1234  # the version it shows, not when it was saved


def test_a_browser_that_hangs_or_cannot_start_draws_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(S, "browser", lambda: "/no/such/shell")
    monkeypatch.setattr(S, "urlopen", lambda url, timeout: open(os.devnull))  # noqa: SIM115
    fail = lambda error: lambda *a, **k: (_ for _ in ()).throw(error)  # noqa: E731
    monkeypatch.setattr(S.subprocess, "Popen", fail(OSError("cannot start")))
    assert S.render("http://127.0.0.1:1/scratch/p/") is None
    assert S.whole("http://127.0.0.1:1/scratch/p/", (390, 844), 2, dark=False) is None
    shell = tmp_path / "shell"  # starts, then dies at once (a missing library, say)
    shell.write_text(f"""#!/bin/sh
echo "$DBUS_SESSION_BUS_ADDRESS" > {shlex.quote(str(tmp_path / "bus"))}
echo 'FATAL: No usable sandbox!' >&2; exit 1
""")
    shell.chmod(0o755)
    monkeypatch.undo()  # the real Popen, with only the shell and the preflight stubbed
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/inherited")
    monkeypatch.setattr(S, "browser", lambda: str(shell))
    monkeypatch.setattr(S, "urlopen", lambda url, timeout: open(os.devnull))  # noqa: SIM115
    started = time.monotonic()
    assert S.whole("http://127.0.0.1:1/scratch/p/", (390, 844), 2, dark=False) is None
    assert time.monotonic() - started < 5  # not the whole 20s
    assert (tmp_path / "bus").read_text() == "disabled:\n"  # attachments too, off the bus
    assert S.render("http://127.0.0.1:1/scratch/p/") is None
    assert "No usable sandbox" in caplog.text  # says why, not just "No preview"


def _fake_shell(tmp_path, helper):
    """A "browser" that starts a helper process, notes its own pid, and hangs."""
    shell = tmp_path / "shell"
    shell.write_text(f"""#!{sys.executable}
import os, time
r, w = os.pipe()
if os.fork() == 0:
    os.close(w)
    {helper}
    os._exit(0)
open({str(tmp_path / "pid")!r}, "w").write(str(os.getpid()))
time.sleep(300)
""")
    shell.chmod(0o755)
    return shell


def _running(group: int) -> bool:
    """Whether a process in `group` has not exited. On Linux a zombie counts as exited:
    where PID 1 never reaps orphans, they would otherwise linger forever."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    stats = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):  # exited while we looked
            stats.append(stat.read_bytes().rsplit(b")", 1)[1].split())  # state, ppid, pgrp...
    return not stats or any(s[2] == b"%d" % group and s[0] != b"Z" for s in stats)


def _gone(group: int) -> bool:
    """Whether every process in `group` has exited, waiting up to 5s."""
    for _ in range(100):
        if not _running(group):
            return True
        time.sleep(0.05)
    os.killpg(group, signal.SIGKILL)  # only what this test started
    return False


def test_a_shell_that_hangs_is_killed_with_every_helper(tmp_path, monkeypatch):
    # A helper that never notices the shell is gone: only killing the group ends it.
    monkeypatch.setattr(S, "browser", lambda: str(_fake_shell(tmp_path, "time.sleep(300)")))
    monkeypatch.setattr(S, "urlopen", lambda url, timeout: open(os.devnull))  # noqa: SIM115
    assert S.render("http://127.0.0.1:1/scratch/p/", timeout=1) is None
    assert _gone(int((tmp_path / "pid").read_text()))


@pytest.mark.skipif(not S._orphanless(), reason="setpriv (Linux) is what ties the shell to us")
def test_a_shell_dies_with_the_process_that_started_it(tmp_path):
    # Chrome's helpers quit once the shell's end of their channel closes, as this one does.
    shell = _fake_shell(tmp_path, "os.read(r, 1)")
    parent = subprocess.Popen([sys.executable, "-c", f"""
import os
from openbus import scratch_sidecars as S
S.browser, S.urlopen = lambda: {str(shell)!r}, lambda url, timeout: open(os.devnull)
S.render("http://127.0.0.1:1/scratch/p/", timeout=300)
"""], env={**os.environ, "TMPDIR": str(tmp_path)})  # its abandoned profile: in the fixture
    pid = tmp_path / "pid"
    try:
        for _ in range(200):
            if pid.is_file() and pid.read_text():
                break
            time.sleep(0.05)
        parent.kill()  # mid-shot, with no chance to clean up
    finally:
        parent.wait()
    assert _gone(int(pid.read_text()))


def test_no_bundled_shell_means_no_shot(tmp_path, monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))  # however Chrome is on PATH
    monkeypatch.delenv("TMUXRC_THUMB_BROWSER", raising=False)
    monkeypatch.setattr(S.subprocess, "Popen", lambda *a, **k: pytest.fail("ran a browser"))
    assert S.browser() is None and not S.shoot("http://127.0.0.1:1/", tmp_path / "t.webp", tmp_path)


def test_each_folder_version_is_worked_once(tmp_path, monkeypatch):
    done = []
    # each made its sidecar: then the folder's copy is synced again
    monkeypatch.setattr(S, "shoot", lambda url, *_a, **_k: not done.append(("shot", url)))
    monkeypatch.setattr(S, "describe", lambda _m, _p, title, *_: not done.append(("said", title)))
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "browser", lambda: "/bundled/shell")
    _page(tmp_path)
    shots = []
    for _ in range(2):
        S.queue(tmp_path, WEB_DIR, listed := scratch.items(tmp_path),
                then=lambda i: done.append(("then", i["name"])))  # after: a copy's re-sync
        shots.append(listed[0]["shot"])
        while (worker := S._worker) is not None:
            worker.join()
    assert shots == ["pending", "failed"]  # what the card says meanwhile; the shot made none
    assert [what for what, _ in done] == ["shot", "said", "then"] and done[0][1].endswith("/p/")
    folder = tmp_path / "p"  # replaced by a copy with the same mtimes: a new folder all the same
    folder.rename(tmp_path / "old")
    _page(tmp_path)
    (tmp_path / "old" / "index.html").unlink()
    (tmp_path / "old").rmdir()
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))
    while (worker := S._worker) is not None:
        worker.join()
    assert len(done) == 5
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path), describe=False)
    assert S._worker is None  # nothing new to do


def test_a_thumbnail_asked_for_alone_still_leaves_the_description_to_ask(tmp_path, monkeypatch):
    done = []
    monkeypatch.setattr(S, "shoot", lambda *_a, **_k: done.append("shot"))
    monkeypatch.setattr(S, "describe", lambda *_: done.append("said"))
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "browser", lambda: "/bundled/shell")
    _page(tmp_path)
    for describe in (False, True):  # the gallery drawn before its first visit, then the visit
        S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path), describe=describe,
                then=lambda _i: done.append("then"))
        while (worker := S._worker) is not None:
            worker.join()
    assert done == ["shot", "said"]  # neither wrote anything: its copy is not synced again


def test_a_description_made_without_a_browser_leaves_the_shot_to_ask(tmp_path, monkeypatch):
    done, shell = [], [None]
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "browser", lambda: shell[0])
    monkeypatch.setattr(S, "shoot", lambda *_a, **_k: done.append("shot"))
    monkeypatch.setattr(S, "describe", lambda *_: done.append("said"))
    _page(tmp_path)
    for shell[0] in (None, "/bundled/shell"):  # then a browser is installed
        S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))
        while (worker := S._worker) is not None:
            worker.join()
    assert done == ["said", "shot"]


def test_a_shot_queued_across_an_archive_and_undo_is_taken_once(tmp_path, monkeypatch):
    shots, gate = [], __import__("threading").Event()
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "browser", lambda: "/bundled/shell")
    monkeypatch.setattr(S, "shoot", lambda url, *_a, **_k: gate.wait(30) and shots.append(url))
    monkeypatch.setattr(S, "describe", lambda *_: None)
    _page(tmp_path, "a")
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))  # a's shot holds the worker
    _page(tmp_path, "b")
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))  # b's waits behind it
    for action in ("archive", "unarchive"):
        S.forget(scratch.act(tmp_path, action, ["b"]))
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))  # b again, as the gallery asks
    gate.set()
    while (worker := S._worker) is not None:
        worker.join()
    assert sorted(u.rstrip("/").rpartition("/")[2] for u in shots) == ["a", "b"]


def test_a_worker_that_cannot_serve_lets_the_next_listing_start_another(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "shoot", lambda *_: None)
    monkeypatch.setattr(S, "describe", lambda *a: said.append(a[2]))
    monkeypatch.setattr(S.threading, "excepthook", lambda _: None)  # the bind error, expected
    real = S.serving
    monkeypatch.setattr(S, "serving", lambda *_: 1 / 0)  # the port could not be bound, say
    _page(tmp_path)
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))
    if worker := S._worker:  # unless it is already gone
        worker.join()
    assert S._worker is None and not said
    monkeypatch.setattr(S, "serving", real)
    S.queue(tmp_path, WEB_DIR, [])  # the folder is still waiting: the next listing serves it
    while (worker := S._worker) is not None:
        worker.join()
    assert said == ["T"]


def test_a_failed_shot_still_gets_a_description(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "browser", lambda: "/bundled/shell")
    monkeypatch.setattr(S, "shoot", lambda *_: said.append("shot") or 1 / 0)
    monkeypatch.setattr(S, "describe", lambda *a: said.append(a[2]) or "Said.")
    _page(tmp_path)
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))
    while (worker := S._worker) is not None:
        worker.join()
    assert said == ["shot", "T"]


def test_a_description_missed_while_the_model_is_out_is_asked_again(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(S, "browser", lambda: "/bundled/shell")
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "shoot", lambda *_: calls.append("shot"))
    monkeypatch.setattr(S, "describe", lambda *_: calls.append("said"))
    monkeypatch.setattr(llm, "backing_off", lambda: True)
    _page(tmp_path)
    for _ in range(2):
        S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))
        while (worker := S._worker) is not None:
            worker.join()
    assert calls == ["shot", "said", "said"]  # the failed shot is not redone with it


def test_a_capture_draws_the_viewed_page_and_nothing_outside_its_folder(tmp_path, monkeypatch):
    _page(tmp_path, "p")
    urls = []
    monkeypatch.setattr(S, "whole", lambda url, size, scale, **k: urls.append(url) or scale)
    for view in ("", "b.html?x=1", "../q/", "a/%2e%2e/../q/", "//../q/", "..\\q/", "/\\../q/",
                 "x://..%2f..%2fq/", "%2e%2e%5cq/", "a%2fb/../../q/", ".private/n.html",
                 "%2eprivate/n.html", "a/.hidden"):
        S.capture(tmp_path, WEB_DIR, "p", view, (390, 844), 2, dark=False)
    assert [u.split("/scratch/")[1] for u in urls] == ["p/", "p/b.html?x=1"]
    assert not S.capture(tmp_path, WEB_DIR, "../p", "", (390, 844), 2, dark=False)
    assert S.capture(tmp_path, WEB_DIR, "p", "", (390, 844), 2, dark=False) == 2  # sharp on a phone


BROWSER = S.browser()  # read at collection, before conftest keeps it from every test


@pytest.fixture
def real_browser(monkeypatch):
    monkeypatch.setenv("TMUXRC_THUMB_BROWSER", BROWSER)


@pytest.mark.skipif(not BROWSER, reason="no bundled headless shell here")
@pytest.mark.usefixtures("real_browser")
def test_a_whole_page_is_drawn_at_its_width_and_ratio_and_cut_when_tall(tmp_path):
    _page(tmp_path, "tall", page="".join(f"<p>row {i}</p>" for i in range(400)))
    png, drawn, height = S.capture(tmp_path, WEB_DIR, "tall", "", (390, 700), 2, dark=True)
    assert drawn == S.MAX_HEIGHT < height
    with Image.open(io.BytesIO(png)) as im:
        assert im.size[1] == S.MAX_PIXELS and im.size[0] == round(780 * S.MAX_PIXELS / 12000)


GREEN = "<body style='margin:0;background:#0a0'>"


@pytest.mark.skipif(not BROWSER, reason="no bundled headless shell here")
@pytest.mark.usefixtures("real_browser")
@pytest.mark.parametrize("page", [  # what a sandboxed frame draws below the fold; a footer
    # under a section as tall as the window, which a taller window would push out of the shot
    (f"<div style='height:2000px'></div><iframe sandbox srcdoc=\"{GREEN}\" "
     "style='border:0;display:block;height:300px'>"),
    "<div style='height:100vh'></div><div style='height:300px;background:#0a0'></div>",
    ("<div style='height:2300px;overflow:hidden'><div style='height:100vh'></div>"  # same height
     "<div style='height:300px;background:#0a0'></div></div>"),
    ("<div style='height:2300px;overflow:hidden'><div style='height:300px;background:#0a0;"
     "transform:translateY(100vh)'></div></div>")])
def test_the_foot_of_a_page_is_in_its_shot(tmp_path, page):
    _page(tmp_path, "foot", page=f"<body style='margin:0'>{page}")
    png, *_ = S.capture(tmp_path, WEB_DIR, "foot", "", (390, 844), 1, dark=False)
    with Image.open(io.BytesIO(png)) as im:
        assert (0, 170, 0) in {px for _, px in im.convert("RGB").getcolors()}


def test_a_folder_archived_before_its_shot_is_shot_once_restored(tmp_path, monkeypatch):
    shots = []
    monkeypatch.setattr(S, "browser", lambda: "/bundled/shell")
    monkeypatch.setattr(S, "_tried", set())
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "describe", lambda *_: "Said.")
    _page(tmp_path)
    listed = scratch.items(tmp_path)
    S.forget(scratch.act(tmp_path, "archive", ["p"]))  # listed, not yet shot (as the server does)
    monkeypatch.setattr(S, "shoot", lambda url, out, root, at, inode=0: shots.append(out.exists()))
    S.queue(tmp_path, WEB_DIR, listed)
    while (worker := S._worker) is not None:
        worker.join()
    S.forget(scratch.act(tmp_path, "unarchive", ["p"]))  # the same inode and times: same version
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))
    while (worker := S._worker) is not None:
        worker.join()
    assert len(shots) == 2  # asked again, not taken as done
    # a job already running when its folder moves (and comes back) counts for nothing
    monkeypatch.setattr(S, "_done", set())
    monkeypatch.setattr(S, "shoot", lambda *_: S.forget(["p"]) or shots.append("moved"))
    (tmp_path / "p" / "index.html").write_text("<title>T2</title>")
    S.queue(tmp_path, WEB_DIR, scratch.items(tmp_path))
    while (worker := S._worker) is not None:
        worker.join()
    assert not S._done and not S._tried


def test_a_description_never_lands_in_a_folder_that_took_its_name(tmp_path):
    _page(tmp_path)
    old = scratch.items(tmp_path)[0]
    (tmp_path / "p").rename(tmp_path / "gone")  # its name taken by another folder meanwhile
    _page(tmp_path)
    meta = tmp_path / "p" / "meta.json"
    assert not scratch.annotate(meta, tmp_path, "description", "Stale.", old["inode"])
    assert not meta.exists()
