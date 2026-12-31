# ruff: noqa: E402 - the environment below is set, in a /tmp cleared first, before openbus loads
"""Serve the real tmux-rc app against the fictional fleet in scripts/demo_fleet.py.

    uv run python -m scripts.demo_server [port]

This is openbus.server's own FastAPI app — its routes, static mount, middleware and
History.query — with three things swapped out: the watcher (a fixed fleet instead of
tmux), the history database (a seeded temp file instead of ~/.local/state, plan limits
included, so no real account is read or polled), and every mutation (answered
{"ok": true} without running a handler, but for those on the demo's own temp copies: Scratch's
Archive and Delete, and a PR's hold). tmux itself is unplugged
at the subprocess seam, so nothing served from here can read or touch a real pane.
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from . import demo_runs

# This run's files (history, scratch): the dir its harness named (scripts/demo_browser.mjs)
# or one named by this pid, made once the gone runs are cleared (scripts/demo_runs.py), as
# a full temp root may have room for nothing else.
named = os.environ.get("TMUXRC_DEMO_RUN")
demo_runs.prune(*demo_runs.roots() | ({Path(named).parent} if named else set()))
if named:  # private and new, as mkdtemp's: never one
    (RUN := Path(named)).mkdir(mode=0o700, parents=True)  # planted in a shared root; its root
    # made if missing, as Node's tmpdir() names TMPDIR whether or not it exists
else:
    RUN = Path(tempfile.mkdtemp(prefix=f"tmux-rc-demo-{os.getpid()}-"))
demo_runs.prune(RUN.parent)  # where tempfile put it, if it passed the named roots over
atexit.register(shutil.rmtree, RUN, ignore_errors=True)

# Before openbus.server loads .env: an existing variable wins over the file, so an empty
# one keeps a checkout's real telemetry endpoint from receiving demo traffic and its own
# launcher menu (labels, icons) out of the shots — empty means the shipped
# defaults — and its single-pane target from hiding New session's installers. The tab
# titles name an invented host, not this machine. Notes are never the real folder, only
# invented ones TMUXRC_DEMO_NOTES names. The agent-history root points nowhere
# so New session's directory suggestions never carry real paths, and the state dir (pins,
# accounts, bindings, the saved gallery) is this run's, never the live daemon's. Scratch's mount is
# decided at import, so its dir must exist now (install() fills it).
os.environ.update(OTEL_EXPORTER_OTLP_ENDPOINT="", TMUXRC_LAUNCHERS="", TMUXRC_TARGET="",
                  TMUXRC_HOST_NAME="kestrel", AGENT_HISTORY_DIR="/nonexistent-demo-agent-history",
                  TMUXRC_MENTIONS_DIR=os.environ.get("TMUXRC_DEMO_NOTES", ""),
                  TMUXRC_SCRATCH_DIR=tempfile.mkdtemp(prefix="scratch-", dir=RUN),
                  XDG_STATE_HOME=str(RUN / "state"))

import uvicorn
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount, Route

from openbus import accounts, expunge, live, live_providers, restore, server, tmux

try:  # absent on a base that predates plan limits: screenshots_diff runs these scripts there
    from openbus.plan_usage import PlanUsage
except ImportError:
    PlanUsage = None
try:  # likewise for the worktree scan on its own
    from openbus.worktrees import Worktrees
except ImportError:
    Worktrees = None

from . import demo_fleet as demo

# The shipped launchers and a gcloud one, which a blocked agy pane is offered (demo_fleet.AGY),
# on both sides of a screenshot diff.
os.environ["TMUXRC_LAUNCHERS"] = json.dumps([*server._DEFAULT_LAUNCHERS, {  # noqa: SLF001
    "label": "Antigravity (gcloud)", "command": "AGY_ADC_AUTH=true agy", "icon": "antigravity"}])


def _no_tmux(args, *_a, **_kw):
    raise subprocess.CalledProcessError(1, ["tmux", *args], stderr="demo: no tmux")


FLEET = {p["pane_id"]: p for p in demo.fleet()}
# The add-account shots: once one opens the sign-in window, its pane joins the fleet and the
# new account signs in a few seconds later (demo_fleet.accounts).
SIGN_IN = demo.sign_in_pane()
_signing_in: dict[str, float] = {}
# The two-account screenshot state (scripts/screenshots.mjs); unset, one account each.
TWO_ACCOUNTS = os.environ.get("TMUXRC_DEMO_ACCOUNTS") == "2"


def _capture(pane_id, **_):
    if pane_id == SIGN_IN["pane_id"]:
        return demo.capture(SIGN_IN)
    if pane_id not in FLEET:
        _no_tmux(["capture-pane", "-t", pane_id])
    return demo.capture(FLEET[pane_id])


# scripts/state_bench.mjs: the fleet changes every TICK seconds, as live; unset, it never does.
TICK = float(os.environ.get("TMUXRC_DEMO_TICK") or 0)


class DemoWatcher:
    """The slice of openbus.watcher.Watcher the HTTP routes read, over a frozen fleet."""

    def __init__(self):
        self.events_log = demo.events_log()
        self.snapshots = {}
        self.tmux_running = True
        self._version = 1
        self._started = time.monotonic()

    @property
    def states(self):
        # Each tick moves every pane's timers, as the live daemon's do, and one pane's events:
        # tick k adds one to pane k - 1 (mod the fleet), so pane i has had (n + L - i - 1) // L.
        n, size = self._ticks(), len(FLEET)
        return [{**p, "updated_at": p["updated_at"] + n * TICK,
                 "idle_seconds": p["idle_seconds"] + n * TICK,
                 "events_seq": p["events_seq"] + (n + size - i - 1) // size} if TICK else p
                for i, p in enumerate(FLEET.values())] + ([SIGN_IN] if _signing_in else [])

    def _ticks(self): return int((time.monotonic() - self._started) / TICK) if TICK else 0
    def state_version(self): return self._version + self._ticks()
    def pane_birth(self, _pane_id): return None
    def is_stale(self): return False
    def booted(self): return True
    def session_prs(self, pane_id, sid): return [{"session": sid, "pane_id": pane_id}]
    def snapshot_text(self, *_): return None
    def note_live_poll(self, *_): pass
    def note_deck_poll(self): pass
    def nudge(self): pass
    def request_reparse(self, _pane_id): pass
    def label_for(self, pane_id): return pane_id
    def tool_for(self, _pane_id): return None

    async def wait_for_state_change(self, since, timeout):  # noqa: ASYNC109 - mirrors Watcher
        elapsed = time.monotonic() - self._started  # one reading: a tick may land meanwhile
        if not TICK:
            await asyncio.sleep(timeout)
        elif self._version + int(elapsed / TICK) <= since:
            await asyncio.sleep(min(timeout, TICK - elapsed % TICK))
        return self.state_version()


class DemoHistory(demo.History):
    def query(self, *args, **kwargs):
        now = kwargs.get("now")  # a `before` pages back from NOW
        now = demo.NOW if now is None else min(now, demo.NOW)
        return super().query(*args, **{**kwargs, "now": now})

    def chart(self, *args, **kwargs):
        return json.dumps(self.query(*args, **kwargs)).encode()

    def pane_runs(self, since, now=None, server=""):  # noqa: ARG002 - the fleet's clock and server, never this host's
        return super().pane_runs(since, demo.NOW, "demo")


def _expunge_demo(root: Path):
    """server._pane_session over a fictional Claude session in a temp config dir, so
    Expunge's confirmation has files to count. The POST itself never runs (read_only)."""
    sid = "5f3a9c1e-7b2d-4e8a-9c6f-0d1e2f3a4b5c"
    project = root / "projects" / "-src-example-org-storefront"
    for path in (project / f"{sid}.jsonl", project / sid / "subagents" / "agent-1.jsonl",
                 root / "file-history" / sid / "a1b2c3@v1",
                 root / "session-env" / sid / "hook-0.sh",
                 root / "history.jsonl"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    session = expunge.Session("claude", sid, root, root.parent / "agent-history", 0, "")
    return lambda pane_id, *_a: (SimpleNamespace(id=pane_id), session, expunge.targets(session))


@asynccontextmanager
async def lifespan(app):
    with tempfile.TemporaryDirectory(dir=RUN) as tmp:
        server._pane_session = _expunge_demo(Path(tmp) / "claude")  # noqa: SLF001
        app.state.history = demo.seed_history(DemoHistory(Path(tmp) / "history.sqlite3"))
        app.state.watcher, app.state.push = DemoWatcher(), None
        if PlanUsage:
            app.state.usage = demo.seed_usage(PlanUsage(app.state.history), TWO_ACCOUNTS)
            app.state.usage.report = partial(app.state.usage.report, demo.NOW)
        if Worktrees:
            app.state.worktrees = Worktrees()
            app.state.worktrees.rows = demo.worktrees()
        app.state.pr_lines = SimpleNamespace(
            read=lambda prs, _rows: {"pending": False, "prs": demo.pr_lines(prs)},
            diff=lambda *asked: demo.pull_diff(asked[-1]))
        demo.seed_restore(app.state.history)
        if hasattr(server, "merge_nudge"):  # its batch, with one PR held out of it
            app.state.nudge = server.merge_nudge.Nudge(
                Path(tmp) / "merge-nudge.json", lambda _m: True, lambda: None, lambda: demo.NOW)
            app.state.nudge.hold(*demo.PULL_HELD, None)
            app.state.nudge.check(server.get_prs())
        yield


def _since_sign_in() -> float | None:
    return time.time() - _signing_in["at"] if _signing_in else None


async def _usage_sessions(request):
    q = request.query_params
    return JSONResponse(demo.usage_sessions(q["provider"], int(q["since"]), int(q["until"])))


def install() -> None:
    """Swap the live seams for the demo ones. Separate from main() so a test can use it."""
    tmux._run = _no_tmux  # noqa: SLF001 - the one seam every tmux call goes through
    # The fleet's own accounts, never a scan of this machine's config dirs.
    accounts.report = lambda *_: {**demo.accounts(TWO_ACCOUNTS, _since_sign_in()),
                                  "shared": accounts.SHARED}
    accounts.find = lambda config, provider=None: next(
        (p for p in accounts.report()["profiles"] if p["dir"] == config
         and provider in (None, p["provider"])), None)
    tmux.capture_pane = _capture
    # The agents New session offers to install (TMUXRC_DEMO_MISSING, comma-separated), never
    # what this machine has.
    known = getattr(server, "AGENTS", {})  # a base before the agent registry has none
    gone = {c for name in os.environ.get("TMUXRC_DEMO_MISSING", "").split(",")
            for c in known.get(name, {}).get("commands", ())}
    found = server._unavailable  # noqa: SLF001
    server._unavailable = lambda command, *a, **k: (  # noqa: SLF001
        f"{command} is not installed" if command.split()[0] in gone else found(command, *a, **k))
    tmux.capture_live = lambda pane_id: (_capture(pane_id), 0, "120")  # no history to page back
    for name, seam in demo.restore_seams().items():
        setattr(restore, name, seam)
    # The fleet's memory and stopped sessions, never this host's.
    server.stale.memory = lambda: demo.MEMORY
    server.stale.stopped = lambda: demo.STOPPED
    server.stale.read = lambda sid, n, _path=None: demo.stale_read(sid, n, FLEET.values())
    inodes = {}  # of the fleet's pages as seeded: one archived or deleted since is no error
    # The fleet's one run; its repositories are invented.
    asked = {}  # run -> what Compare these was asked for, and got
    def seen(e: dict) -> dict:
        return e | {"server": tmux.server_uid(),
                    "made": {n: inodes[n] for n in e.get("made", ())}}
    server.side_by_side.runs = lambda: [
        r | {"entries": [seen(e) for e in r["entries"]], **deepcopy(asked.get(r["id"], {}))}
        for r in demo.side_by_side_runs()]
    if hasattr(server, "quick_read"):  # its model and its agent are the fleet's too
        server.quick_read.unset, server.quick_read.cents = lambda: None, lambda: 1
        def quick(run_id: str, states: list, _nudge) -> None:
            found = [server.side_by_side.produced(e, states)
                     for e in server.side_by_side.get(run_id)["entries"]]
            asked.setdefault(run_id, {})["read"] = demo.quick_read() | {
                "seen": [server.side_by_side.made_of(*f) for f in found]}
        def review(run_id: str, launcher: dict, model: str | None, _config, *,
                   transcripts: bool, usual: object) -> dict:  # noqa: ARG001
            asked.setdefault(run_id, {})["review"] = seen(
                demo.review(launcher, model, transcripts=transcripts))
            return asked[run_id]
        server.quick_read.read, server.side_by_side.review = quick, review
    server.side_by_side.facts = lambda _run, n: demo.side_by_side_facts(n)
    server.side_by_side.source = lambda _cwd: {"repo": "/work/shop-api", "base": "7be41c09d2",
                                               "from": "main", "uncommitted": 2, "inside": "",
                                               "submodules": False,
                                               "ignored": [".env", "dist/"]}
    server.side_by_side.stamp = lambda: "demo"
    server.side_by_side.starts_on = lambda _repo: {"claude": "~/.claude", "codex": "~/.codex"}
    server.side_by_side.models = lambda *_: ["example/large-2", "example/small-2"]
    server.side_by_side.observe = lambda _states: None
    server.side_by_side.repos = lambda _dirs: ["/work/shop-api", "/work/docs-site"]
    server.report.build = lambda _s, _files, worked: (  # no transcript, index or GitHub is read
        demo.REPORT if worked[0]["pane_id"] == "%8" else demo.NO_PR_REPORT)
    if hasattr(demo, "history_sessions") and hasattr(server, "history_graph"):  # not this index
        server.history_graph.sessions = demo.history_sessions
        server.history_graph.agent_history = SimpleNamespace(reconcile=lambda _home=None: None)
        server.history_graph.accounts = SimpleNamespace(codex_homes=list)
    if hasattr(server, "explain"):  # no model is asked, so none needs setting up
        server.explain.build = lambda _f: demo.EXPLAIN
        os.environ.pop("TMUXRC_NO_LLM", None)
    tmux.find_pane = lambda _target: None  # no tmux to ask which agent is in front: the session's
    if hasattr(server, "pull_requests"):  # no export, clone or index is read
        server.app.state.pr_board = SimpleNamespace(
            read=lambda *_: None, diff=lambda *asked: demo.pull_diff(asked[-1]),
            found=lambda repo, n: {"local": True, "repo": repo, "number": n, "at": "demo"},
            clones=SimpleNamespace(shot=lambda _repo, _n, *shot: demo.pull_shot(*shot)))
        words = server.pull_requests.STATES
        server.pull_requests.report = lambda _read, _states, of=None: demo.pull_requests(words, of)
    # A fixed model menu, so the chat button shows on every machine whatever keys it holds;
    # the socket itself is dropped (the screenshot browser stubs it), so no provider is called.
    server.DOCS_MOUNTED = True  # the Docs link shows as on a real deploy, built or not
    if hasattr(demo, "seed_scratch") and hasattr(server, "scratch"):  # the fleet's previews
        demo.seed_scratch(made := Path(os.environ["TMUXRC_SCRATCH_DIR"]))
        inodes |= {p.name: p.stat().st_ino for p in made.iterdir()}
        server.scratch.agent_history = SimpleNamespace(
            writers=lambda _pattern, due, **_: {n: demo.SCRATCH_WRITERS[n] for n in due
                                           if n in demo.SCRATCH_WRITERS},
            get_many=lambda ids: {e["session_id"]: e for e in demo.SCRATCH_WRITERS.values()
                                  if e["session_id"] in ids}, reconcile=lambda: None,
            roots=lambda _ids: {})  # none of them a subagent's
        server.scratch_sidecars.browser = lambda: None  # thumbnails are seeded, never shot
        # a stopped page's maker, as Resume's eligibility reads it: resumable, in a dir that
        # exists (the demo's own scratch), so the viewer offers Resume (live.refusal)
        stopped = {e["session_id"]: e | {"cwd": str(made)} for e in
                   demo.SCRATCH_WRITERS.values() if e.get("resume_argv")}
        index_get = server.agent_history.get
        server.agent_history.get = lambda sid, *a, **k: stopped.get(sid) or index_get(sid, *a, **k)
        live.running_pane = lambda entry, *_, **__: entry.get("running", {}).get("tmux_pane")
    live.enabled = lambda: True
    live.offered = lambda: [live_providers.LiveModel("Demo chat", "demo", "anthropic")]
    live_providers.models = list
    server.app.router.routes[:] = [r for r in server.app.router.routes
                                   if getattr(r, "path", "") not in (  # this host's own data
                                       "/api/live-mode", "/api/export", "/api/export/parts")]
    server.app.router.lifespan_context = lifespan
    if hasattr(demo, "usage_sessions"):  # ahead of the real route, which reads transcripts
        server.app.router.routes.insert(0, Route("/api/usage/sessions", _usage_sessions))
    # make mock-live: a mock's folder at /mock/, ahead of the "/" catch-all, so its harness
    # is same-origin with /m and can patch the running app (scripts/mock.mjs).
    if mock := os.environ.get("TMUXRC_MOCK_DIR"):
        server.app.router.routes.insert(0, Mount("/mock", StaticFiles(directory=mock, html=True)))

    @server.app.middleware("http")
    async def read_only(request, call_next):
        if request.url.path == "/api/accounts/login/window" and _signing_in:  # its window: a stub
            return JSONResponse({"pane_id": SIGN_IN["pane_id"], "pid": "1", "dir": "~/.claude-demo",
                                 "codex": False, "device": False, "session": SIGN_IN["session"],
                                 "url": "", "code": "", "others": []})
        # Scratch's Archive and Delete, and a PR's hold, really run: on the demo's own temp copies.
        # Models, source, an entry's facts and Explain only read (all stubbed above), so a POST
        # asks them.
        path = request.url.path
        if request.method in ("GET", "HEAD") or path in (
                "/api/scratch", "/api/prs/hold", "/api/launchers/models", "/api/prs/explain",
                "/api/side-by-side/source", "/api/parse-paste") or (
                path.startswith("/api/side-by-side/")
                and (path[-1].isdigit() or path.endswith(("/read", "/review")))):
            return await call_next(request)
        if request.url.path == "/api/accounts" and request.method == "POST":  # the add flow
            return JSONResponse({"dir": (await request.json())["dir"], "existed": False})
        if request.url.path == "/api/accounts" and request.method == "PUT":  # Remove: undo it
            if (body := await request.json()).get("still"):
                demo.ANIMATED.discard(body["dir"])
            else:
                _signing_in.clear()
        if request.url.path == "/api/accounts/login":
            _signing_in.setdefault("at", time.time())
            return JSONResponse({"ok": True, "pane_id": SIGN_IN["pane_id"], "pid": "1"})
        if request.url.path.startswith("/api/panes/") and request.url.path.endswith("/snooze"):
            pane_id = request.url.path.removeprefix("/api/panes/").removesuffix("/snooze")
            pane = FLEET.get(pane_id)
            if pane is None:
                return JSONResponse({"detail": "pane not found"}, status_code=404)
            if request.method == "POST":
                body = await request.json()
                pane["snooze"] = {"until": body.get("until")}
                server.app.state.watcher._version += 1  # noqa: SLF001
                return JSONResponse({"ok": True, "snooze": pane["snooze"]})
            if request.method == "DELETE":
                pane.pop("snooze", None)
                server.app.state.watcher._version += 1  # noqa: SLF001
                return JSONResponse({"ok": True})
        return JSONResponse({"ok": True})


def main() -> None:
    install()
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18039
    os.environ["TMUXRC_PORT"] = str(port)  # browser policy must trust the demo's chosen port
    uvicorn.run(server.app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
