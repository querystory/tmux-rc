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
server.scratch._writers = lambda *_, **__: set()  # no author search, to land mid-check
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
whose = server.scratch.resolve
server.scratch.resolve = lambda listed, *who: (
    whose(listed, *who), [i.update(who="Juniper", state="stopped") for i in listed])[0]
print(int(act("archive", "viewed").json() == {"done": ["viewed"]}))
print(int('data-name="viewed"' not in c.get("/scratch/").text
          and 'data-name="viewed"' in c.get("/scratch/?archived").text))
# the app's search still finds it, at the archive's link, by its maker, says none that stopped is in
# progress, and waits for no drawing
drawing, server._redraw = server._redraw, None
print(int({"viewed": ".archive/viewed/", "sub": "sub/", "wip": "wip/"}.items() <= {
    p["href"].split("/")[-2]: p["href"] for p in c.get("/api/scratch").json()
    if "Juniper" in p["words"] and not p["pending"]}.items()))
server.scratch.resolve = whose
# and finds the rest when the archive is no folder
shelf = root / ".archive"
shelf.rename(root / ".kept")
shelf.write_text("")
print(c.get("/api/scratch").status_code)
server._redraw = drawing
shelf.unlink()
(root / ".kept").rename(shelf)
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
              and c.get("/api/scratch/rev/version").json()["update"]["what"] == "the intro"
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
              and c.get("/api/scratch/rev/version").json()["updated"] == 2.1e9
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
          and {**pub(), "version": 0, "updated": 0}  # its newest file
          == {"version": 0, "updated": 0, "update": None, "publishing": True,
              "publish_failed": "denied",
              "publish": "https://pub.example/sub/"}))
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
# A thumbnail asked for by its version is kept for good by the browser alone, still
# sandboxed; its bare name or another version is not
(root / "sub" / "thumb.webp").write_bytes(b"RIFF")
v = os.stat(root / "sub" / "thumb.webp").st_mtime
kept = lambda u: c.get(u).headers["cache-control"] == "private, max-age=31536000, immutable"
print(int(kept(f"/scratch/sub/thumb.webp?v={v}") and not kept("/scratch/sub/thumb.webp")
          and not kept("/scratch/sub/thumb.webp?v=1") and f"sub/thumb.webp?v={v}" in
          c.get("/scratch/").text
          and c.get(f"/scratch/sub/thumb.webp?v={v}").headers["content-security-policy"] == csp))
# Watched, the gallery is drawn once per change in what it shows, never by a visit: a page's
# date alone is drawn and reloads an open copy. Drawn ahead, it asks for thumbnails alone;
# a visit asks for descriptions (the model), as before.
server.app.state.scratch_index = SimpleNamespace(root=root, active=True, listing=lambda **k:
                                                 server.scratch.listing(root, **k))
drawn, draw, asks = [], server.scratch.page, []
server.scratch.page = lambda *a, **k: drawn.append(1) or draw(*a, **k)
server.app.state.watcher.use_llm = True
server.scratch_sidecars.queue = lambda _r, _w, _l, describe=True, then=None: asks.append(describe)
server._gallery.pop("key")
server._redraw()
n, was = len(drawn), tag()
server._redraw()
(root / "sub" / "meta.json").write_text('{"created": "2020-01-02T00:00:00Z"}')
quiet = len(drawn) == n and 'data-t="1577923200"' not in c.get("/scratch/").text
server._redraw()
print(int(quiet and len(drawn) == n + 1 and 'data-t="1577923200"' in c.get("/scratch/").text
          and c.get(f"/scratch/?seen={was}").status_code == 200 and asks[:2] == [False, True]))
# Opened from a pane's Links it is drawn for that pane, under the kept one's tag: an open
# copy reloads only on a change
n, own = len(drawn), c.get("/scratch/?pane=%251").text
print(int(len(drawn) == n + 1 and f"seen={tag()}&" in own
          and c.get(f"/scratch/?seen={tag()}").status_code == 204))
"""


RESUME = """
import sys
from types import SimpleNamespace
from fastapi.testclient import TestClient
from openbus import server
watcher = server.app.state.watcher = SimpleNamespace(states=[])
server.app.state.history = server.History(server.Path(sys.argv[1]))
running, showing, opened = {}, {}, []
server.agent_history.get_many = lambda ids: {i: running[i] for i in ids if i in running}
server.agent_history.indexed = lambda _ids: {}
server.live.running_pane = lambda entry, _watcher, _account=None: (
    None if entry["running"] == "elsewhere" else entry["running"])
server.agent_history.get = lambda sid, account=None: {  # s4's harness can't say if it runs
    "session_id": sid, "resume_argv": ["claude"], "cwd": "/", "running_unknown": sid == "s4",
    "running": "elsewhere" if sid == "s5" else showing.get(account)}  # s5: in a plain terminal
async def resume(sid, _watcher, _rec, still):  # Live Mode's: opens a window, or says why not
    if sid != "s1":
        return {"status": "rejected", "reason": "session directory is gone"}
    if why := still():  # asked under its lock, once any launch ahead of it is done
        return {"status": "rejected", "reason": why}
    watcher.states = [{"pane_id": "%40", "birth": "77", "tool": "claude", "session": "s"}]
    running[sid] = {"session_id": sid, "running": "%40"}
    opened.append(sid)
    return {"status": "opened", "pane_id": "%40"}
server.live.resume = resume
c = TestClient(server.app)
to = lambda name: c.get(f"/api/scratch/{name}/pane").json()
print(to("made")["session"], to("anon")["session"], to("old")["session"],  # old: archived
      to("unsure")["session"], to("outside")["session"])
tap = lambda name, s="s1": c.post(f"/api/scratch/{name}/resume?session={s}")
# The page is given to another conversation while its Resume queues: nothing opens, though the
# gallery's index has yet to see the rewrite.
meta = server.Path(server._scratch_dir, "made", "meta.json")
kept = meta.read_text()
root = server.Path(server._scratch_dir)
stale = SimpleNamespace(lookup={"made": (server.scratch.named(root, "made"),)}.get)
server.scratch.register_index([str(root)], stale)
server.live.resume = lambda *a, **k: (
    meta.write_text('{"agent_session": "s9"}'), resume(*a, **k))[1]
print(tap("made").json()["detail"].replace(" ", "-"), len(opened))
server.scratch.unregister_index([str(root)], stale)
meta.write_text(kept)
server.live.resume = resume
print(tap("made").json()["waking"])  # at once: GET .../pane then says where it is
r = to("made")
print(r["pane"], r["birth"], r["session"])
print(tap("made").json()["waking"], len(opened))  # a second tap
for name, s in (("lost", "s2"), ("anon", ""), ("lost", "s1"), ("old", "s3")):  # s1: not
    # the one it names now; old: archived, a stale Resume button's tap
    print(tap(name, s).json()["detail"].replace(" ", "-"))
# Resume's own pane, where agent-history's scan can't see it running, is still the page's,
# as long as the account it was opened on says it shows this conversation (not after /new).
running.clear()
server.live._resumed["s1"] = ("%40", "77", {}, "/acct")
server.tmux.pane_pid, server.tmux.pane_dead = {"%40": "77"}.get, lambda _pane: False
print(to("made")["pane"], to("made")["session"])  # nor is Resume offered: it would find that pane
showing["/acct"] = "%40"
print(to("made")["pane"])
# The watcher's snapshot is of an earlier occupant of that id: not Resume's pane yet.
watcher.states = [{"pane_id": "%40", "birth": "9", "tool": "claude", "session": "s"}]
print(to("made")["pane"])
async def starting():
    import asyncio
    here = {"pane_id": "%40", "birth": "77", "tool": "claude", "session": "s"}
    other = {"pane_id": "%41", "birth": "5", "tool": "claude", "session": "t"}
    find, looked, woke = server.scratch_maker, asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    # A launch, by Live Mode say, begins while a page is being looked up: its new pane is held
    # back till its agent is at its prompt.
    def lookup(*args):
        if not looked.is_set():
            server.live.starting["s1"] = woke
            watcher.states = [here, other]
            loop.call_soon_threadsafe(looked.set)
        return find(*args)
    server.scratch_maker = lookup
    page = asyncio.create_task(server.scratch_pane("made"))
    await looked.wait()
    held = not (await asyncio.wait({page}, timeout=0.5))[0]
    server.live._settled("s1", woke)
    print(held, (await page)["pane"])
    # Held no longer than one request may be: the viewer asks again.
    server.live.starting["s1"] = woke = asyncio.Event()
    hold, server.LIVE_HOLD_SECONDS = server.LIVE_HOLD_SECONDS, 0.05
    held = await server.scratch_pane("made")
    server.LIVE_HOLD_SECONDS = hold
    # Its page's own fields come with it, and a viewer opening asks without waiting at all.
    print(held["waking"], held["pane"], held["about"] is not None,
          (await asyncio.wait_for(server.scratch_pane("made", wait=False), 1))["waking"])
    # Its agent reaches its prompt during the lookup, which read the panes too early: again.
    watcher.states = []
    def settled(*args):
        to = find(*args)
        if "s1" in server.live.starting:
            watcher.states = [here, other]
            server.live._settled("s1", woke)
        return to
    server.scratch_maker = settled
    print((await asyncio.wait_for(server.scratch_pane("made"), 5))["pane"])
    # A launch both begins and settles during the lookup: again, too.
    watcher.states = []
    def restarted(*args):
        to = find(*args)
        if not watcher.states:
            server.live.launches["s1"] += 1
            watcher.states = [here, other]
        return to
    server.scratch_maker = restarted
    print((await asyncio.wait_for(server.scratch_pane("made"), 5))["pane"])
    # A reviser only the transcripts name is held back while it starts, too.
    (root / "revised").mkdir()
    (root / "revised" / "index.html").write_text("page")
    (root / "revised" / "meta.json").write_text('{"updating": "the intro"}')
    server.scratch._found[server.scratch._key(server.scratch.named(root, "revised"))] = "s1"
    server.scratch_maker, running["s1"] = find, {"session_id": "s1", "running": "%40"}
    print((await server.scratch_pane("revised"))["pane"])
    server.live.starting["s1"] = woke = asyncio.Event()
    print((await server.scratch_pane("revised", wait=False))["waking"])
    # Another device moves it once the starting pane was found: answered at once, with its pick.
    def picked(*args):
        to = find(*args)
        if not server.scratch.bound(watcher.states):
            server.scratch.bind(server.Path(server._scratch_dir), "made", "%41", "5",
                                watcher.states)
        return to
    server.scratch_maker = picked
    print((await asyncio.wait_for(server.scratch_pane("made"), 5))["pane"])
__import__("asyncio").run(starting())
"""


def test_resume_reopens_the_makers_conversation_and_the_page_follows_it(tmp_path):
    # The maker's pane has closed: Resume reopens the conversation meta.json records,
    # and once it is at its prompt the page goes to the pane it is in now, found as the
    # gallery finds any session's. One that can't come back says why; a page with none
    # recorded has none.
    scratch = tmp_path / "scratch"
    for name, session in (("made", "s1"), ("lost", "s2"), ("anon", None),
                          (".archive/old", "s3"), ("unsure", "s4"), ("outside", "s5")):
        (scratch / name).mkdir(parents=True)
        (scratch / name / "index.html").write_text("page")
        (scratch / name / "meta.json").write_text(json.dumps(
            {"pane": "%7", **({"agent_session": session} if session else {})}))
    env = {"TMUXRC_SCRATCH_DIR": str(scratch), "XDG_STATE_HOME": str(tmp_path / "state")}
    assert _probe(env, tmp_path, RESUME, str) == [
        "s1", "None", "None", "None", "None",
        "this-page-has-changed-since-it-was-opened:-open-it-again", "0",
        "True", "%40", "77", "None", "True", "1",
        "session-directory-is-gone", "no-conversation-was-recorded-for-this-page",
        "this-page-has-changed-since-it-was-opened:-open-it-again",
        "no-conversation-was-recorded-for-this-page", "None", "None", "%40", "None",
        "True", "%40", "True", "None", "True", "True", "%40", "%40", "%40", "True", "%41"]
    # Single-pane mode shows no new window: Resume is neither offered nor run.
    single = RESUME.partition('print(tap("made")')[0] + 'print(tap("made").status_code)'
    assert _probe({**env, "TMUXRC_TARGET": "%1"}, tmp_path, single, str) == [
        "None", "None", "None", "None", "None", "409"]


def _probe(env, tmp_path, probe=PROBE, read=int):
    env = {**os.environ, "AGENT_HISTORY_DIR": "/nonexistent",  # no real transcripts
           "XDG_STATE_HOME": str(tmp_path / "state"), **env}  # nor the dev's saved gallery
    out = subprocess.run([sys.executable, "-c", probe, str(tmp_path / "state" / "h.db")],
                         stdout=subprocess.PIPE, text=True, check=True, env=env,
                         timeout=60).stdout
    return [read(code) for code in out.split()]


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
        1, 1, 1, 1, 200, 200, 200, 202, 200, 202, 202, 400, 1, 1, 1, 404, 400, 0, 1, 400, 1, 2, 1,
        2, 1, 1, 1, 1, 1, 1, 2, 2, 1, 1, 1, 503, 200, 1, 200, 1, 1, 1]


RESTART = """
import os
from fastapi.testclient import TestClient
from types import SimpleNamespace
from openbus import server
server.app.state.watcher = SimpleNamespace(states=[], pane_birth=lambda _: None,
                                           booted=lambda: True)
server.accounts.report = lambda *_: {"profiles": []}
server.scratch_sidecars.queue = lambda *_a, **_k: None
server.tmux.server_uid = lambda **_: os.environ["TMUX_UID"]  # never this machine's tmux
c = TestClient(server.app)
seen = lambda: server.re.search(r"seen=(-?[0-9]+)&", c.get("/scratch/").text)[1]
was, first = seen(), c.get("/scratch/").text
server._redraw()  # the keeper's first draw
print(int("Saved" in first), int("Fresh" in c.get("/scratch/").text),
      int(c.get(f"/scratch/?seen={was}").status_code == 200))  # a pixel: reload
"""


def test_a_restart_serves_the_gallery_saved_until_it_is_drawn(tmp_path):
    # The first visit after a restart gets the page last drawn at once; the keeper's first
    # draw replaces it and an open copy reloads. Under another tmux server (its pane ids
    # name other panes) or with scratch elsewhere, it is drawn on the visit instead.
    page = tmp_path / "scratch" / "page"
    page.mkdir(parents=True)
    env = {"TMUXRC_SCRATCH_DIR": str(page.parent), "TMUXRC_SCRATCH_PUBLISH": "",
           "TMUX_UID": "boot:1"}
    for title, at, want in (("Saved", env, [1, 0, 0]),  # nothing saved: drawn on the visit
                            ("Fresh", env, [1, 1, 1]),  # "Saved" served, then drawn
                            ("Again", {**env, "TMUX_UID": "boot:2"}, [0, 0, 0]),
                            ("Other", {**env, "TMUXRC_SCRATCH_DIR": str(page)}, [0, 0, 0])):
        (page / "index.html").write_text(f"<title>{title}</title>")
        assert _probe(at, tmp_path, RESTART) == want


def test_scratch_is_off_unless_configured(tmp_path):
    # Empty rather than absent: the daemon loads .env without overriding, so an operator
    # who enabled scratch there would otherwise switch it back on under this test.
    assert _probe({"TMUXRC_SCRATCH_DIR": ""}, tmp_path)[:3] == [404, 404, 404]



NOTES = """
from fastapi.testclient import TestClient
from openbus import server
c = TestClient(server.app, follow_redirects=False)
page = c.get("/notes/")
add = lambda text: c.post("/api/notes/inbox", json={"text": text})
saved = add("@claude which beds\\nget sun")
print(int(c.get("/api/version").json()["notes"] is not False), page.status_code,
      int("<h1" in page.text and "Garden" in page.text),
      int(page.headers.get("content-security-policy") == server.scratch.SANDBOX),
      c.get("/notes/.private/config").status_code, c.get("/notes/%2e%2e/secret.txt").status_code,
      c.get("/notes/hidden.md").status_code + c.get("/notes/%2e%2e/notes/index.md").status_code,
      int(c.get("/notes/%2e%2e/x").headers.get("content-security-policy")
          == server.scratch.SANDBOX),
      add("   ").status_code,
      saved.status_code, int(saved.json().get("file") == "inbox.md"))
root = server.Path(server._notes_dir or ".")
if server._notes_dir and not root.is_dir():  # a folder that appears is served at once
    root.unlink(missing_ok=True)  # a file where it should be, or nothing
    root.mkdir()
    (root / "index.md").write_text("# Garden")
print(c.get("/notes/").status_code)
"""


def test_notes_are_read_only_but_for_the_inbox_and_absent_unless_set(tmp_path):
    notes = tmp_path / "notes"
    (notes / ".private").mkdir(parents=True)
    (notes / ".private" / "config").write_text("[core]")
    (notes / "hidden.md").symlink_to(notes / ".private" / "config")
    (notes / "index.md").write_text("# Garden")
    (notes / "404.html").write_text("<script>/* runs only sandboxed */</script>")
    (tmp_path / "secret.txt").write_text("outside")

    def probe(folder, **env):
        return _probe({"TMUXRC_MENTIONS_DIR": folder, "TMUXRC_NOTES_INBOX": "",
                       "TMUXRC_TARGET": "", **env}, tmp_path, NOTES)

    assert probe(str(notes)) == [1, 200, 1, 1, 404, 404, 808, 1, 400, 200, 1, 200]
    assert (notes / "inbox.md").read_text() == "@claude which beds get sun\n"
    # off, in single-pane mode, and served once a folder not there yet appears
    off, single = probe(""), probe(str(notes), TMUXRC_TARGET="work:0")
    assert off[:3] == single[:3] == [0, 404, 0] and off[9] == single[9] == 405  # no route
    for later in (probe(str(tmp_path / "secret.txt")), probe(str(tmp_path / "later"))):
        assert later[:2] == [1, 404] and later[-1] == 200
