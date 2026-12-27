"""/scratch/ serves TMUXRC_SCRATCH_DIR read-only, and nothing at all unless it is set.
The mount is decided at import, so each case runs in a fresh interpreter."""

import json
import os
import subprocess
import sys

PROBE = """
import io
import os
import sys
from fastapi.testclient import TestClient
from types import SimpleNamespace
from openbus import server
server.scratch._writers = lambda _todo, **_: set()  # no author search, to land mid-check
server.app.state.watcher = SimpleNamespace(states=[], pane_birth=lambda _: None,
                                           booted=lambda: True)
scanned = []  # never this machine's accounts, and scanned only for a pending folder's page
server.accounts.report = lambda *_: scanned.append(1) or {"profiles": []}
server.scratch_sidecars.browser = lambda: None  # nor its browser
server.agent_history.reconcile = lambda: None  # nor its agent-history index
server.app.state.history = server.History(server.Path(sys.argv[1]))
c = TestClient(server.app, follow_redirects=False)
for path in ("/scratch/mock.html", "/scratch/%2e%2e/secret.txt", "/scratch/link.txt",
             "/scratch/sub/", "/scratch", "/scratch/notes.md", "/scratch/sub/.env",
             "/scratch/.git/config", "/scratch/.git/", "/scratch/wip/"):
    print(c.get(path).status_code)
wip = c.get("/scratch/wip/")  # a 202 passes `curl -f`: it says so, and its title is not the page's
print(int(wip.headers.get("x-scratch-pending") == "1" and "Retry-After" in wip.headers
          and "<title>In progress · A new page</title>" in wip.text))
# Scratch's own tab icon, on every page the daemon renders there (the placeholder's spins)
print(int(all('<link rel="icon" href="/scratch.svg">' in c.get(p).text
              for p in ("/scratch/", "/scratch/notes.md", "/scratch/wip/"))
          and c.get("/scratch.svg").status_code == 200 and "pathLength" in wip.text))
scanned.clear()
c.get("/scratch/nope/")
print(int(scanned == []))
csp = c.get("/scratch/mock.html").headers.get("content-security-policy", "")
print(int(csp.startswith("sandbox") and "allow-same-origin" not in csp
          and "form-action 'none'" in csp and "connect-src 'none'" in csp))
print(int(all(c.get(p).headers.get("content-security-policy") == csp
              for p in ("/docs/mocks/x.html", "/docs//mocks/x.html", "/scratch/",
                        "/scratch/notes.md", "/scratch/notes.md?raw"))))
print(int(all(c.get(p).headers.get("content-security-policy") == "frame-ancestors 'self'"
              for p in ("/api/version", "/m/"))))
print(int(c.get("/scratch?opt=E7").headers.get("location") == "/scratch/?opt=E7"))
print(int(c.get("/scratch/sub").headers.get("location") == "/scratch/sub/"))
# Visits: a browser opening the folder's page and nothing else (not the gallery, an asset, a
# 404, nor the plain GETs above, as an agent checks its page is served)
seen = lambda: [k for k, _ in server.app.state.history.visits("scratch")]
print(int(seen() == []))
for path in ("/scratch/", "/scratch/mock.html", "/scratch/nope/"):
    c.get(path, headers={"Sec-Fetch-Dest": "document"})
c.get("/scratch/sub/", headers={"Sec-Fetch-Dest": "document"})  # sent to the viewer, which:
for path in ("/scratch/sub/", "/scratch/viewed/"):
    c.get(path, headers={"Sec-Fetch-Dest": "iframe"})
c.get("/scratch/wip/", headers={"Sec-Fetch-Dest": "iframe"})  # its placeholder
print(int(sorted(seen()) == ["sub", "viewed", "wip"]))
# A tab opening a page of a folder gets it in the app's viewer, query and all; the viewer's
# Open in browser (?bare), a Markdown page's source (?raw), a save (?download), the gallery,
# a loose file, a frame and an agent's plain GET get the page itself.
doc = {"Sec-Fetch-Dest": "document"}
print(int(c.get("/scratch/sub/x%20v2.html?a=1", headers=doc).headers.get("location")
          == "/m?scratch=sub%2Fx%2520v2.html%3Fa%3D1"
          and all(c.get(p, headers=doc).status_code == 200 for p in (
              "/scratch/sub/?bare=", "/scratch/sub/?download=1", "/scratch/",
              "/scratch/mock.html", "/scratch/notes.md?raw"))
          and c.get("/scratch/sub/").status_code == 200))
if not server._scratch_dir:
    sys.exit()
# Archive: gone from the gallery, still served at its old link and at the archive's; a
# name that is a path is refused whole; Delete empties the archive, then the link 404s.
act = lambda action, *names: c.post("/api/scratch", json={"action": action, "names": names})
root = server.Path(server._scratch_dir)
tag = lambda: server.re.search(r"seen=(-?[0-9]+)&", c.get("/scratch/").text)[1]  # as it asks
before = tag()
print(int(act("archive", "viewed").json() == {"done": ["viewed"]}))
print(int('data-name="viewed"' not in c.get("/scratch/").text
          and 'data-name="viewed"' in c.get("/scratch/?archived").text))
print(c.get("/scratch/viewed/").status_code, c.get("/scratch/.archive/viewed/").status_code)
# its name taken again (a page in progress): each link is wholly one folder's
(root / "viewed").mkdir()
(root / "viewed" / "meta.json").write_text('{"title": "Again"}')
print(c.get("/scratch/viewed/").status_code, c.get("/scratch/.archive/viewed/").status_code)
(root / "viewed" / "meta.json").unlink()
(root / "viewed").rmdir()
# a page still in progress, archived: its placeholder answers at both links
act("archive", "wip")
print(c.get("/scratch/wip/").status_code, c.get("/scratch/.archive/wip/").status_code)
act("unarchive", "wip")
print(act("archive", "sub", "../sub").status_code, int(act("delete", "sub").json()["done"] == []))
# The open gallery's check: an image only when its tag is out of date (no fetch, sandboxed)
old, now = c.get(f"/scratch/?seen={before}"), c.get(f"/scratch/?seen={tag()}")
print(int(old.headers["content-type"] == "image/gif" and now.status_code == 204))
print(int(act("delete", "viewed").json() == {"done": ["viewed"]}),
      c.get("/scratch/viewed/").status_code)
# Publish and Unpublish: refused until publishing is set up, which the gallery then offers;
# only a folder with its page, and its card links the copy (scratch_publish's tests copy it)
os.environ["TMUXRC_SCRATCH_PUBLISH"] = ""
print(act("publish", "sub").status_code, int('class="publishing"' in c.get("/scratch/").text))
os.environ.update(TMUXRC_SCRATCH_PUBLISH="gs://b/p", TMUXRC_SCRATCH_PUBLISH_URL="https://pub.example")
server.scratch_publish.later = lambda job, name, tell: None
server.app.state.push = SimpleNamespace(sender=SimpleNamespace(send=None))
g = act("publish", "sub").json() == {"done": ["sub"]} and c.get("/scratch/").text
print(int('class="publishing"' in g and 'href="https://pub.example/sub/" target="_blank"' in g),
      act("publish", "wip").status_code,
      int(act("unpublish", "sub").json() == {"done": ["sub"]}
          and "pub.example" not in c.get("/scratch/").text))
# The placeholder asks by image whether to reload: a 1px-wide answer while it is unchanged,
# 2px once it changed or its page landed (never a navigation on a failed ask: client side).
if server._scratch_dir:
    from PIL import Image
    width = lambda q: Image.open(io.BytesIO(c.get(f"/scratch/wip/?seen={q}").content)).width
    mine = server.re.search(r'const SEEN = "([^"]+)"', c.get("/scratch/wip/").text)[1]
    before = width("stale"), width(mine)
    (server.Path(server._scratch_dir) / "wip" / "index.html").write_text("landed")
    print(*before, width(mine))
    # An updating folder's Markdown page wears the bar and asks the same way: unchanged, then
    # its files change (a revision lands), then the mark goes (the update is done).
    rev = server.Path(server._scratch_dir) / "rev"
    scanned.clear()
    page = c.get("/scratch/rev/").text  # asked every few seconds: no accounts scanned
    print(int("<title>Updating · Rev</title>" in page and "Updating: the intro · reloads" in page
              and scanned == []))
    width = lambda q: Image.open(io.BytesIO(c.get(f"/scratch/rev?seen={q}").content)).width
    mine = server.re.search(r'const SEEN = "([^"]+)"', page)[1]
    before = width(mine)
    os.utime(rev / "index.md", (2e9, 2e9))
    landed, mine = width(mine), server.re.search(r'const SEEN = "([^"]+)"',
                                                 c.get("/scratch/rev/").text)[1]
    # archived, it wears the bar at both its links and asks at its archived folder's
    act("archive", "rev")
    print(*(int("Updating: the intro" in c.get(f"/scratch/{at}rev/").text)
            for at in ("", ".archive/")),
          Image.open(io.BytesIO(c.get(f"/scratch/.archive/rev/?seen={mine}").content)).width)
    act("unarchive", "rev")
    (rev / "meta.json").write_text('{"title": "Re')  # mid-write: no answer, so no reload
    print(width(mine))
    (rev / "meta.json").write_text('{"title": "Rev"}')
    print(before, landed, width(mine), int("Updating" not in c.get("/scratch/rev/").text))
    # The viewer's check: its folder's version, new once a file changes, not its thumbnail;
    # archived, at the archive's and its old link; one in progress or not a folder, no answer
    v = lambda q="": c.get(f"/api/scratch/rev/version{q}").json()["version"]
    was = v()
    (rev / "thumb.webp").write_bytes(b"")
    same = v() == was
    os.utime(rev / "index.md", (2.1e9, 2.1e9))
    act("archive", "rev")
    (rev.parent / "next").mkdir()
    (rev.parent / "next" / "meta.json").write_text('{"title": "Next"}')
    print(int(same and v("?archived=1") not in (was, None) and v() == v("?archived=1")
              and c.get("/api/scratch/next/version").status_code
              == c.get("/api/scratch/..%2F/version").status_code == 404))
# Where the host publishes, beside it the folder's published copy and why its last copy
# failed, for the viewer's Publish; never an archived folder's, as the gallery's
pub = lambda q="sub/version": c.get(f"/api/scratch/{q}").json()
os.environ["TMUXRC_SCRATCH_PUBLISH"] = ""
bare = "publishing" not in pub()
os.environ["TMUXRC_SCRATCH_PUBLISH"] = "gs://b/p"
(rev.parent / "sub" / "meta.json").write_text(
    '{"title": "S", "publish": "https://pub.example/sub/", "publish_failed": "denied"}')
print(int(bare and all("publishing" not in pub(f"rev/version{q}") for q in ("?archived=1", ""))
          and {**pub(), "version": 0}
          == {"version": 0, "publishing": True, "publish": "https://pub.example/sub/",
              "publish_failed": "denied"}))
# A pane's pages: a starting daemon (no panes yet) has no answer, a 503, never "none made";
# once booted, a pane it doesn't show gets a plain answer, cached as any
ask = lambda: c.get("/api/panes/%251/scratch").status_code
server.app.state.watcher.booted = lambda: False
starting = ask()
server.app.state.watcher.booted = lambda: True
server.app.state.watcher.states = [{"pane_id": "%1"}]
(rev.parent / "mine").mkdir()
(rev.parent / "mine" / "index.html").write_text("mine")
(rev.parent / "mine" / "meta.json").write_text('{"title": "Mine", "pane": "%1"}')
links = [p["href"] for p in c.get("/api/panes/%251/scratch").json()]
print(starting, ask(), int(links == ["mine/"]), c.get("/api/panes/%259/scratch").status_code)
# A thumbnail asked for by its version (the gallery's, the app's) is kept for good by the
# browser alone, still sandboxed; its bare name, an old version or a missing one is not
(root / "sub" / "thumb.webp").write_bytes(b"RIFF")
(root / "sub" / "img").mkdir()
os.link(root / "sub" / "thumb.webp", root / "sub" / "img" / "thumb.webp")  # one inode: one v
v = os.stat(root / "sub" / "thumb.webp").st_ctime_ns
kept = lambda u: c.get(u).headers["cache-control"] == "private, max-age=31536000, immutable"
server._redraw()
print(int(kept(f"/scratch/sub/thumb.webp?v={v}") and not kept("/scratch/sub/thumb.webp")
          and c.get(f"/scratch/sub/thumb.webp?v={v}").content == b"RIFF"
          and not kept("/scratch/sub/thumb.webp?v=1") and not kept("/scratch/nope/thumb.webp?v=1")
          and not kept(f"/scratch/sub/img/thumb.webp?v={v}")  # a page's own image
          and f"sub/thumb.webp?v={v}" in c.get("/scratch/").text
          and c.get(f"/scratch/sub/thumb.webp?v={v}").headers["content-security-policy"] == csp))
# Unwatched, an open gallery's check reads the folder: a page landing since is a change
was = tag()
(root / "landed").mkdir()
(root / "landed" / "index.html").write_text("<title>Landed</title>")
print(int(c.get(f"/scratch/?seen={was}").status_code == 200))
# Its tag goes into its script alone: a card saying the placeholder keeps its words
(root / "said").mkdir()
(root / "said" / "index.html").write_text("<title>seen=LISTING_TAG</title>")
g = c.get("/scratch/").text
print(int(">seen=LISTING_TAG</a>" in g and "seen=LISTING_TAG&" not in g))
# The gallery is drawn once per change in what it shows, never by a visit but the first
# while scratch is watched (here an index that reads the disk)
server.app.state.scratch_index = SimpleNamespace(root=root, active=True, listing=lambda **k:
                                                 server.scratch.listing(root, **k))
drawn, draw = [], server.scratch.page
server.scratch.page = lambda *a, **k: drawn.append(1) or draw(*a, **k)
server.scratch.REDRAW = 1e12  # no timed redraw mid-check
server._redraw()
n = len(drawn)
c.get("/scratch/")
server._redraw()
quiet = len(drawn) - n
# Its date alone, which the listing's tag never reads, is drawn and reloads an open copy, as
# is an account's badge found while drawing
was, dated = tag(), lambda: 'data-t="1577923200"' in c.get("/scratch/").text
(root / "sub" / "meta.json").write_text('{"created": "2020-01-02T00:00:00Z"}')
with server._drawing:  # a draw under way: a visit gets the page last drawn, at once
    stale = not dated()
server._redraw()
print(quiet, int(stale and dated() and c.get(f"/scratch/?seen={was}").status_code == 200),
      len(drawn) - n)
was = tag()
server.accounts.report = lambda *_: {"profiles": [{"name": "Work", "color": "blue",
                                                   "panes": ["%1"], "dir": "/w"}]}
server._gallery.pop("key")  # read as it is drawn: else within the REDRAW window
server._redraw()
print(int(c.get(f"/scratch/?seen={was}").status_code == 200
          and ">Work</span>" in c.get("/scratch/").text))
# A page drawn before the panes were found (a visit as the daemon starts) is drawn again once
# they are, though nothing it lists changed: its card links its pane and open copies reload.
# Panes found while it draws are read in, as they are asked for after whether they were.
w, linked = server.app.state.watcher, lambda: "#pane=%251" in c.get("/scratch/").text
w.booted, w.states = lambda: False, []
server._redraw()
was = tag()
w.booted, w.states = lambda: True, [{"pane_id": "%1"}]
server._redraw()
told = linked() and c.get(f"/scratch/?seen={was}").status_code == 200
w.states = []
w.booted = lambda: bool(setattr(w, "states", [{"pane_id": "%1"}])) or True
server._gallery.clear()
server._redraw()
print(int(told and linked()))
w.booted = lambda: True
# A thumbnail that could not be made changes no file, but its card stops promising one
sc, tried = server.scratch_sidecars, server.threading.Event()
sc.browser, sc.shoot = lambda: "/a/shell", lambda *_a, **_k: tried.wait(30) and False
(root / "shy").mkdir()
(root / "shy" / "index.html").write_text("shy")
server._redraw()
promised = "Making a preview" in c.get("/scratch/").text
worker = sc._worker
tried.set()
worker.join()
server._redraw()
print(int(promised and "Making a preview" not in c.get("/scratch/").text))
# A card moved to another pane while the gallery draws: it is drawn again, once
server.scratch.BINDINGS = root.parent / "moved.json"
draws, page = [], server.scratch.page
def moving(*a, **k):
    if not draws:
        server.scratch.save(server.scratch.BINDINGS, {"sub": {"pane": "%1", "birth": None}})
    draws.append(1)
    return page(*a, **k)
server.scratch.page = moving
server._gallery.clear()
for _ in range(3):
    server._redraw()
print(len(draws))
# Unwatched, a visit reads the folder once, though it lists no page
kept, reads = server.app.state.scratch_index, []
server.app.state.scratch_index = SimpleNamespace(root=root, active=False,
                                                 listing=lambda **_k: reads.append(1) or [])
c.get("/scratch/")
print(len(reads))
server.app.state.scratch_index = kept
# Drawn ahead of a visit, it asks for thumbnails alone: a description (the model) is asked for
# by the visit, as before
asks = []
server.app.state.watcher.use_llm = True
server.scratch_sidecars.queue = lambda _r, _w, _l, describe=True, then=None: asks.append(describe)
server._gallery.clear()
server._redraw()
warm = list(asks)
c.get("/scratch/")
print(int(warm == [False] and asks == [False, True]))
"""


def _probe(env, tmp_path, probe=PROBE):
    env = {**os.environ, "AGENT_HISTORY_DIR": "/nonexistent",  # no real transcripts
           "XDG_STATE_HOME": str(tmp_path / "state"), **env}  # nor the dev's state
    out = subprocess.run([sys.executable, "-c", probe, str(tmp_path / "state" / "h.db")],
                         stdout=subprocess.PIPE, text=True, check=True, env=env,
                         timeout=60).stdout
    return [int(code) for code in out.split()]


def test_scratch_serves_only_inside_the_configured_dir(tmp_path):
    scratch = tmp_path / "scratch"
    (scratch / "sub").mkdir(parents=True)
    (scratch / "mock.html").write_text("mock")
    (scratch / "sub" / "index.html").write_text("site")
    (scratch / "viewed").mkdir()
    (scratch / "viewed" / "index.html").write_text("site")
    (scratch / "notes.md").write_text("# Notes")
    (scratch / "sub" / ".env").write_text("TOKEN=x")
    (scratch / ".git").mkdir()
    (scratch / ".git" / "config").write_text("[core]")
    (scratch / ".git" / "index.html").write_text("hidden")
    (scratch / "wip").mkdir()
    (scratch / "wip" / "meta.json").write_text('{"title": "A new page"}')
    (scratch / "rev").mkdir()
    (scratch / "rev" / "index.md").write_text("# Rev")
    (scratch / "rev" / "meta.json").write_text('{"title": "Rev", "updating": "the intro"}')
    (tmp_path / "secret.txt").write_text("outside")
    (scratch / "link.txt").symlink_to(tmp_path / "secret.txt")
    # file, traversal and a symlink out both refused, directory index, bare prefix
    # redirected to the slash form, a Markdown page, the page (rendered or raw Markdown,
    # and a committed mock) sandboxed so its
    # scripts can't drive /api/* (nor frame it, or /m), and a nested directory's slash
    # redirect path-only (an absolute one would be http:// behind the tunnel), the
    # bare-prefix one keeping its query; and only the folder's page (or the placeholder of
    # one in progress, answering 202) counted as a visit.
    # Hidden files and directories (an .env, a .git) are refused, as the gallery skips them.
    # The placeholder marks itself apart from the page, and a plain 404 scans no accounts.
    assert _probe({"TMUXRC_SCRATCH_DIR": str(scratch), "TMUXRC_SCRATCH_PUBLISH": ""}, tmp_path) == [
        200, 404, 404, 200, 307, 200, 404, 404, 404, 202, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
        1, 1, 1, 200, 200, 202, 200, 202, 202, 400, 1, 1, 1, 404, 400, 0, 1, 400, 1, 2, 1, 2,
        1, 1, 1, 1, 1, 1, 2, 2, 1, 1, 1, 503, 200, 1, 200, 1, 1, 1, 0, 1, 1, 1, 1,
        1, 2, 1, 1]


def test_scratch_is_off_unless_configured(tmp_path):
    # Empty rather than absent: the daemon loads .env without overriding, so an operator
    # who enabled scratch there would otherwise switch it back on under this test.
    assert _probe({"TMUXRC_SCRATCH_DIR": ""}, tmp_path)[:3] == [404, 404, 404]


RESTART = """
import os
import sys
from fastapi.testclient import TestClient
from types import SimpleNamespace
from openbus import server
server.app.state.watcher = SimpleNamespace(states=[], pane_birth=lambda _: None,
                                           booted=lambda: True)
server.accounts.report = lambda *_: {"profiles": []}
server.scratch_sidecars.queue = lambda *_a, **_k: None
server.tmux.rows = lambda *_: [["%1", "77"]]  # tmux's panes and the boot, never this machine's
c = TestClient(server.app)
server.tmux.boot_id = lambda **_: os.environ.get("BOOT_ID", "this boot")
if os.environ.get("BREAK_DRAW"):  # a saved page refused and the draw failing: no page, never it
    server.scratch.page = lambda *_a, **_k: 1 / 0
    sys.exit(print(c.get("/scratch/").status_code))
tag = lambda: server.re.search(r"seen=(-?[0-9]+)&", c.get("/scratch/").text)[1]
was, first = tag(), c.get("/scratch/").text
server._redraw()  # the keeper's first draw
print(int("Saved" in first), int("Fresh" in c.get("/scratch/").text),
      int(c.get(f"/scratch/?seen={was}").status_code == 200))  # a pixel: reload
"""


def test_a_restart_serves_the_gallery_saved_until_it_is_drawn(tmp_path):
    # The first visit after a restart gets the page last drawn at once, not drawn on it; the
    # keeper's first draw replaces it and the open copy's check sees a change. Once a pane it
    # links is gone (its id may be another's) or with scratch elsewhere, none of it shows.
    page = tmp_path / "scratch" / "page"
    page.mkdir(parents=True)
    (page / "index.html").write_text("<title>Saved</title>")
    env = {"TMUXRC_SCRATCH_DIR": str(page.parent), "TMUXRC_SCRATCH_PUBLISH": ""}
    assert _probe(env, tmp_path, RESTART) == [1, 0, 0]  # nothing saved: drawn on the visit
    (page / "index.html").write_text("<title>Fresh</title>")
    assert _probe(env, tmp_path, RESTART) == [1, 1, 1]  # Saved: not drawn on the visit
    saved = tmp_path / "state" / "tmux-rc" / "gallery.json"  # the user's alone
    assert saved.stat().st_mode & 0o077 == saved.parent.stat().st_mode & 0o077 == 0
    # %1 now another pane (tmux restarted, say), or the same row in another boot or with no
    # boot id to tell; else served
    no_boot = {**env, "BOOT_ID": "nobootid"}
    for at, linked, boot, now, want in (
            (env, {"%1": "78"}, "this boot", "Saved", [1, 0, 0]),
            (env, {"%1": "77"}, "an earlier boot", "Saved", [1, 0, 0]),
            (no_boot, {"%1": "77"}, "nobootid", "Saved", [1, 0, 0]),
            (env, {"%1": "77"}, "this boot", "Fresh", [1, 1, 1])):
        s = {k: [*v[:2], linked, boot] for k, v in json.loads(saved.read_text()).items()}
        saved.write_text(json.dumps(s))
        (page / "index.html").write_text(f"<title>{now}</title>")
        if want[1] == 0:
            assert _probe({**at, "BREAK_DRAW": "1"}, tmp_path, RESTART) == [503]
        assert _probe(at, tmp_path, RESTART) == want
    (tmp_path / "other").mkdir()
    assert _probe({**env, "TMUXRC_SCRATCH_DIR": str(tmp_path / "other")}, tmp_path,
                  RESTART) == [0, 0, 0]
