"""Helpers several Python test files share (the browser tests' are the .mjs files beside this).
The fixtures among them are in conftest.py."""
import asyncio
import base64
import errno
import json
import os
import shutil
import socket
import subprocess
import time

import httpx
import pytest
from fastapi import FastAPI

from openbus import peers


def until(ready, why=lambda: "timed out", within=5):
    """What `ready()` answers, once that is truthy. After `within` seconds the test fails,
    saying `why()`."""
    deadline = time.monotonic() + within
    while not (got := ready()):
        assert time.monotonic() < deadline, why()
        time.sleep(0.02)
    return got


def git(cwd, *args, **env):
    """What git prints for `args` in `cwd`, with `env` added; conftest gives every git an
    identity and none of the dev's configuration."""
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True, env={**os.environ, **env}).stdout.strip()


def node(*args, timeout=60, **more):
    """What node prints for `args`. A failure fails the test with everything it said."""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    done = subprocess.run(["node", *map(str, args)], capture_output=True, text=True,
                          timeout=timeout, check=False, **more)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def jsonl(path, rows):
    """Write `rows` one JSON object to a line, in the folder it goes in."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def executable(path, text):
    """Write a script anyone may run, and the folder it goes in."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def close_panes(name):
    """Close every pane on a test's own socket (conftest's fresh_socket); the last one takes
    the server with it. (No kill-server, even here: see AGENTS.md.)"""
    def tmux(*args):
        return subprocess.run(["tmux", "-L", name, *args], capture_output=True, text=True,
                              check=False, timeout=10).stdout.split()
    for pane in tmux("list-panes", "-a", "-F", "#{pane_id}"):
        tmux("kill-pane", "-t", pane)


def listens(file):
    """Whether a server may still be there: only no socket, or one nobody serves, says not."""
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(0)  # a server too busy to answer is there
        return client.connect_ex(str(file)) not in (errno.ENOENT, errno.ECONNREFUSED)


def admit(middleware, headers, **scope):
    """What a middleware does with one request: whether it reached the app behind it, and what
    was sent back. Reading the body on the way fails the test."""
    calls, sent = [], []

    async def app(scope, receive, send):
        calls.append("dispatched")

    async def receive():
        raise AssertionError("Admission must not consume request bodies")

    async def send(message):
        sent.append(message)

    headers = [(key.encode(), value.encode()) for key, value in headers]
    asyncio.run(middleware(app)({**scope, "headers": headers}, receive, send))
    return calls, sent


def fleet_with(handler, url="http://lab.test:18030"):
    """A fleet of one machine, lab, whose every request `handler` answers."""
    fleet = peers.Fleet(peers.parse(f"lab={url}"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return fleet


def follow(fleet, seen):
    """Follow the fleet's machines until `seen(lab)`, for up to a second."""
    async def go():
        task = asyncio.create_task(fleet.run())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if seen(fleet.peers["lab"]):
                break
        task.cancel()
    asyncio.run(go())


def proxy_app(fleet):
    """A hub's app that forwards to the fleet, with no routes of its own yet."""
    app = FastAPI()
    app.state.fleet = fleet
    app.add_middleware(peers.PeerProxy)
    return app


def codex_signed_in(home, user, workspace, at=None):
    """An invented Codex login in `home`: an auth.json whose id_token names `user` and
    `workspace` (unsigned; only its claims are read), written at `at` if given."""
    claims = {"https://api.openai.com/auth": {"chatgpt_user_id": user}}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    home.mkdir(parents=True, exist_ok=True)
    auth = home / "auth.json"
    auth.write_text(json.dumps({"tokens": {"id_token": f"e30.{body}.sig",
                                           "account_id": workspace}}))
    if at is not None:
        os.utime(auth, (at, at))
