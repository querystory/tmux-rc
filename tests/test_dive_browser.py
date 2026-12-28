"""A Dive's real browser, where this machine has one: on the demo fleet's own buttons, and on a
real pane of a throwaway tmux server. Each runs in a process of its own, as both set up a whole
daemon."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from openbus.scratch_sidecars import browser

SHELL = browser()  # here, since conftest hides it from tests
pytestmark = pytest.mark.skipif(not SHELL, reason="no headless browser (Playwright's) here")
ROOT = Path(__file__).parents[1]
START = """
import asyncio, json, logging, re
from openbus import dive as D, server
async def at(d, *words):
    # The ref of the control named so, once it shows.
    for _ in range(50):
        for line in (await d.look()).splitlines():
            if re.match(r"\\d+\\.e\\d+ ", line) and "disabled" not in line and all(
                    w in line for w in words):
                return line.split()[0]
        await asyncio.sleep(0.2)
    raise AssertionError(f"no {words} in {d.screen}")
async def click(d, *words):
    done = await d.run([{"do": "click", "ref": await at(d, *words)}])
    assert done["status"] == "ok", [words, done]
    return done
"""


def run(script, tmp_path, **env):
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("TMUX", "OPENAI"))}
    done = subprocess.run(
        [sys.executable, "-c", START + script], cwd=ROOT, capture_output=True, text=True,
        timeout=100, check=False, env={**keep, "XDG_DATA_HOME": str(tmp_path),
                                       "XDG_STATE_HOME": str(tmp_path),
                                       "TMUXRC_THUMB_BROWSER": SHELL, **env})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.splitlines()[-1])


def test_real_buttons_ask_and_a_moved_row_is_not_clicked(tmp_path):
    got = run("""
from scripts import demo_server
demo_server.install()
out = {"cards": [], "typed": []}
async def main():
    async def tell(m):
        if m["type"] == "dive_ask":
            out["cards"].append([m["request"], m["words"]])
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
                d.told("dive_answer", {"id": m["id"], "ok": False})))
        elif m["type"] == "typed":
            out["typed"].append(m["text"])
    async with server.app.router.lifespan_context(server.app), D.surface(server.app, tell) as d:
        await click(d, "link", "Pull requests")
        await click(d, 'button "Drop the old search box')
        await click(d, 'button "Merge"')
        # The app's own sheet, whose words Dive did not type; and nothing after a Cancel.
        out["refused"] = await d.run([{"do": "click", "ref": await at(d, 'button "Send"')},
                                      {"do": "key", "key": "Escape"}])
        await click(d, "link", "refunds")
        await d.run([{"do": "type", "ref": await at(d, "field", "Message"),
                      "text": "Hold until Friday\\nthen ask"}])
        out["send"] = await click(d, 'button "Send message"')
        out["after"] = d.screen[-1500:]
        await asyncio.sleep(0.5)
        await d._run(d.ui, "location.href = 'http://example.org/'; 1")
        await asyncio.sleep(0.5)
        out["at"] = await d._run(d.ui, "location.pathname")
        # A list that reorders between the look and the click: the row now holds another.
        row = await at(d, "link", "terraform plan review")
        await d._run(d.ui, '''(() => { const a = [...document.querySelectorAll("a")].find((e) =>
            /terraform plan review/.test(e.innerText)); a.innerText = "prod deploy"; })()''')
        out["moved"] = await d.run([{"do": "click", "ref": row}])
logging.disable()
asyncio.run(main())
print(json.dumps(out))
""", tmp_path)
    assert got["cards"], got
    assert all("/compose" in request or "/send" in request for request, _ in got["cards"])
    assert "erge" in got["cards"][0][1], got
    assert "pricing" in got["cards"][0][0] or "compose" in got["cards"][0][0], got
    assert got["moved"]["status"] == "stopped"
    assert "prod deploy" in got["moved"]["reason"]
    assert got["typed"] == ["Hold until Friday\nthen ask"], got
    assert got["refused"]["steps_done"] == 1
    assert "did not allow" in got["refused"]["reason"]
    assert got["at"] == "/m/"


def test_every_kind_of_button_that_acts_waits_for_allow(tmp_path):
    """A button's words are the app's, so each asks, whatever route it posts to; so does the
    download of everything."""
    got = run("""
from scripts import demo_server
demo_server.FLEET["%10"].update(fresh=True, resumable=True)
demo_server.install()
cards = []
async def main():
    async def tell(m):
        if m["type"] == "dive_ask":
            cards.append(m["request"] + " " + m["words"])
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
                d.told("dive_answer", {"id": m["id"], "ok": False})))
        assert m["type"] != "typed", m
    async with server.app.router.lifespan_context(server.app), D.surface(server.app, tell) as d:
        async def press(*words):
            ended = await d.run([{"do": "click", "ref": await at(d, *words)}])
            assert "did not allow" in ended.get("reason", ""), [words, ended]
        await press('button "Merge both"')    # an answer to the agent's question
        await click(d, "link", "preview deploy")
        await press('button "Send it"')       # an offer
        await press('button "ship it"')       # a canned reply
        await click(d, "link", "lint autofix")
        await press('button "', "esume")
        await d._run(d.ui, "fetch('/api/export?part=scratch').then((r) => r.status)")
        cards.append(str(await d._run(d.ui, "fetch('/api/export').then((r) => r.status)")))
logging.disable()
asyncio.run(main())
print(json.dumps(cards))
""", tmp_path)
    assert len(got) == 7, got
    for card, words in zip(got, ("Merge both", "", "ship it", "resume", "/api/export",
                                 "/api/export", "403"), strict=True):
        assert words in card, got


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_opening_a_real_pane_never_resizes_or_focuses_it(tmp_path):
    socket = str(tmp_path / "t.sock")
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}

    def tmux(*args):
        return subprocess.run(["tmux", "-S", socket, *args], capture_output=True, text=True,
                              check=True, env=env).stdout.strip()
    windows = [tmux("new-session", "-d", "-P", "-F", "#{window_id}", "-x", "173", "-y", "41",
                    "-n", "first", "sh")]
    try:
        windows.append(tmux("new-window", "-d", "-P", "-F", "#{window_id}", "-n", "second", "sh"))
        shape = "#{window_name} #{window_width}x#{window_height} #{window_active}"
        before = tmux("list-windows", "-F", shape)
        got = run("""
import os
async def main():
    async def tell(m): pass
    async with server.app.router.lifespan_context(server.app), D.surface(server.app, tell) as d:
        await click(d, "link", "second")
        await asyncio.sleep(1)
        # What the app sends as it opens one, with Desktop follows phone and Fit width on.
        await d._run(d.ui, '''(async () => {
            const pane = "/api/panes/" + location.hash.match(/pane=([^&]+)/)[1];
            await fetch(pane + "/select", { method: "POST" });
            await fetch(pane + "/fit", { method: "POST", body: '{"cols": 60, "force": true}',
                                         headers: { "Content-Type": "application/json" } });
        })()''')
        print(json.dumps({"at": await d._run(d.ui, "location.hash")}), flush=True)
    os._exit(0)
asyncio.run(main())
""", tmp_path, TMUX=f"{socket},0,0", TMUXRC_NO_LLM="1", HOME=str(tmp_path))
        assert "pane=" in got["at"]
        assert tmux("list-windows", "-F", shape) == before
    finally:
        for window in windows:  # the last one closed ends the server
            tmux("kill-window", "-t", window)
