"""A Dive's real browser, where this machine has one: on the demo fleet's own buttons, and on a
real pane of a throwaway tmux server. Each runs in a process of its own, as both set up a whole
daemon."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from openbus import dive as D
from openbus.scratch_sidecars import browser

SHELL = browser()  # here, since conftest hides it from tests
pytestmark = pytest.mark.skipif(not SHELL, reason="no headless browser (Playwright's) here")
ROOT = Path(__file__).parents[1]
START = """
import asyncio, base64, json, logging, os, re
if os.environ.get("DEMO"):  # first, as its scratch pages are mounted with the server
    from scripts import demo_server
from openbus import dive as D, server
async def at(d, *words):
    # The ref of the control named so, once it shows.
    for _ in range(50):
        for line in (await d.look()).splitlines():
            if re.match(r"\\d+ ", line) and all(
                    w in line for w in words) and ("disabled" in line) == ("disabled" in words):
                return int(line.split()[0])
        await asyncio.sleep(0.2)
    raise AssertionError(f"{d.screen} has no {words}")
async def click(d, *words):
    done = await d.run([{"do": "click", "ref": await at(d, *words)}])
    assert done["status"] == "ok", [words, done]
    return done
async def tap(d, element):  # the user's finger on the picture
    spot = await d._run(d.ui, f"{element}.getBoundingClientRect().toJSON()")
    await d.told("dive_hand", {"x": spot["x"] + spot["width"] / 2,
                               "y": spot["y"] + spot["height"] / 2})
    await asyncio.sleep(0.5)
"""


def run(script, tmp_path, **env):
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("TMUX", "OPENAI"))}
    done = subprocess.run(
        [sys.executable, "-c", START + script], cwd=ROOT, capture_output=True, text=True,
        timeout=240, check=False, env={**keep, "XDG_DATA_HOME": str(tmp_path),
                                       "XDG_STATE_HOME": str(tmp_path),
                                       "TMUXRC_THUMB_BROWSER": SHELL, **env})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.splitlines()[-1])


def test_the_apps_own_buttons_ask_and_only_typed_words_go(tmp_path):
    """A button's words are the app's, so each asks, whatever route it posts to; and the
    download of everything is only for the user's own app."""
    got = run("""
demo_server.FLEET["%10"].update(fresh=True, resumable=True)
demo_server.install()
out = {"cards": [], "typed": []}
async def main():
    async def tell(m):
        if m["type"] == "dive_ask":
            out["cards"].append(m["request"] + " " + m["words"])
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
                d.told("dive_answer", {"id": m["id"], "ok": False})))
        elif m["type"] == "typed":
            out["typed"].append(m["text"])
        elif m["type"] == "dive_at" and out.pop("rename", None):
            await d._run(d.ui, 'document.getElementById("dash-nav").ariaLabel = "Delete all"')
    async with server.app.router.lifespan_context(server.app), D.surface(server.app, tell) as d:
        async def refused(*words):  # and nothing after a Cancel
            d.heard("User", "do it", new=True)
            d.spoke, d.order, d.draft = 0, (None, d.said_at), (d.draft[0], d.said_at)
            d.stopped = d.order  # it has been shown their words
            ended = await d.run([{"do": "click", "ref": await at(d, *words), "again": "do it"},
                                 {"do": "key", "key": "Escape"}])
            assert "tapped Cancel" in ended.get("reason", ""), [words, ended]
            assert ended["steps_done"] == 1
        await click(d, 'link "refunds')
        await refused('button "Merge both"')  # an answer to the agent's question
        await click(d, "link", "preview deploy")
        await refused('button "Send it"')     # an offer
        await refused('button "ship it"')     # a canned reply
        await click(d, "link", "lint autofix")
        await refused('button "', "esume")
        # With one agent open, a row of the list beside it still holds another's answer.
        row = await at(d, 'button "ship it" in the row of "preview deploy')
        out["elsewhere"] = await d.run([{"do": "click", "ref": row}])
        # Home again by the logo, a new page, no agent is open: the list's answers ask.
        await click(d, "link", "tmux-rc sessions")
        row = await at(d, 'button "ship it" in the row of "preview deploy')
        d.heard("User", "ship it", new=True)
        d.spoke, d.order = 0, (None, d.said_at)
        d.stopped = d.order
        home = await d.run([{"do": "click", "ref": row, "again": "Ship it."}])
        assert "tapped Cancel" in home["reason"]
        again = await d.run([{"do": "click", "ref": row}])
        assert "cancelled before" in again["reason"], again  # not asked for since
        # A button's message is not the box's, even one Dive has typed there word for word.
        await click(d, "link", "refunds")
        for _ in range(2):
            await click(d, 'button "Merge"')
            await refused('button "Send"')
            await d.run([{"do": "key", "key": "Escape"},
                         {"do": "type", "ref": await at(d, "field", "Message"),
                          "text": out["cards"][-1].partition("compose ")[2]}])
        # Nor by the user's own finger on the picture.
        await at(d, 'button "Merge"')
        await tap(d, '''[...document.querySelectorAll("button")].find((b) =>
            b.innerText.trim() === "Merge" && b.checkVisibility() && !b.closest("dialog"))''')
        await at(d, 'button "Send"')
        await tap(d, "document.getElementById('send-go')")
        await asyncio.sleep(1)
        await d.run([{"do": "key", "key": "Escape"}])
        assert out["cards"][-1] == out["cards"][-2]
        await click(d, "link", "Pull requests")
        await click(d, 'button "Drop the old search box')
        await click(d, 'button "Merge"')
        await refused('button "Send"')        # the app's own sheet
        await d.run([{"do": "key", "key": "Escape"}])
        await click(d, "link", "tmux-rc sessions")  # which loads the app afresh
        await click(d, 'button "Settings')
        await d._run(d.ui, "document.getElementById('export-open').scrollIntoView()")
        export = await d.run([{"do": "click", "ref": await at(d, "Export all: only from",
                                                                 "disabled")}])
        assert "greyed out" in export["reason"], export
        assert await d._run(d.ui, "fetch('/api/export').then((r) => r.status)") == 204
        await tap(d, "document.getElementById('export-open')")
        assert not await d._run(d.ui, "document.getElementById('export-dialog').open")
        await d.run([{"do": "key", "key": "Escape"}])
        await click(d, "link", "Scratch")
        await click(d, "Prompt A/B sweep")
        await at(d, "Download")
        # In a page with a scale of its own: a box half off its edge is pressed where it shows,
        # not on its neighbour, a list at the far edge scrolls, and nothing is pressed once a
        # menu of the app's covers it, though not the middle of the page.
        _, page = await d._frames()
        await d._on(page["id"], '''meant(0, document.body.insertAdjacentHTML("beforeend",
            "<input type=checkbox aria-label=Agreed style='position: fixed; left: -40px; "
            + "bottom: 9px; width: 120px; height: 40px'><input type=checkbox aria-label=Other "
            + "style='position: fixed; left: 32px; bottom: 9px; width: 30px; height: 40px'>"
            + "<div style='position: fixed; right: 0; top: 300px; width: 60px; height: 90px; "
            + "overflow: auto'><a href=/m>Far</a><p style='height: 900px'></div>"))''')
        await click(d, 'checkbox "Agreed"')
        assert 'checkbox "Other" [' not in await d.look()
        await d.run([{"do": "scroll", "ref": await at(d, 'scroll area from "Far"')}])
        await asyncio.sleep(0.5)
        assert ' 0% down' not in next(
            x for x in (await d.look()).splitlines() if 'scroll area from "Far"' in x)
        row = await at(d, 'checkbox "Agreed" [checked')
        await d._run(d.ui, '''(() => { const menu = document.createElement("div");
            menu.style = "position: fixed; inset: auto auto 0 0; z-index: 99; padding: 150px 60px";
            document.elementFromPoint(700, 600).parentElement.append(menu);
            setTimeout(() => menu.remove(), 3000); })()''')
        assert "covered or gone" in (await d.run([{"do": "click", "ref": row}]))["reason"]
        assert 'checkbox "Agreed" [checked' in await d.look()
        await asyncio.sleep(3)
        await tap(d, "document.getElementById('viewer-get')")
        assert "own tmux-rc" in await d._run(
            d.ui, "document.getElementById('viewer-notice').innerText")
        # From one report to another the app's own address stays: what Back returns to is seen too.
        _, page = await d._frames()
        await d._on(page["id"], '''meant(0, document.body.insertAdjacentHTML("afterbegin",
            "<a href=/scratch/digest-daily/>Next</a>"))''')
        await click(d, 'link "Next"')
        shoot, showed = d._shoot, []
        async def shot():
            showed.append(((await d._frames())[1] or {}).get("url", "").removeprefix(d.base))
            await shoot()
        d._shoot = shot
        await d.run([{"do": "back"}, {"do": "key", "key": "ArrowDown"}])
        d._shoot = shoot
        assert [url.partition("?")[0] for url in showed] == ["/scratch/ab-sweep-interim/"] * 2
        await d._run(d.ui, "location.href = '/m'; 1")
        asked = len(out["cards"])
        await click(d, "link", "refunds")
        send = {"do": "click", "ref": await at(d, 'button "Send message"',
                                               "disabled")}  # until it is typed
        box = await at(d, "field", "Message")
        d.name = lambda pane: pane.get("label")
        for words in ("tell refunds", "hold until  Friday", "then ask"):
            d.heard("User", words, new=True)
        d.spoke, d.order = 0, (None, d.said_at)
        told = await d.run([{"do": "type", "ref": box, "text": "Hold; ask on Friday"}, send])
        assert "gets the user's own words" in told["reason"], told
        for told, picks in (("via voice", False), ("#413", False), ("then ask", True)):
            got = await d.run([{"do": "click", "ref": box}, {
                "do": "type", "told": told, "sees": ["#413"], "said": f"u{len(d.spoken)}"}])
            assert picks or "quote those words as `told`" in got["reason"], got["reason"]
            assert d.told_to == picks, told  # in the message's own quote, not an older line
        for bad in ({"ref": [], "text": "x"}, {"ref": box, "said": "u1", "text": "x"},
                    {"ref": box, "said": "u1"}):
            assert (await d.run([{"do": "type", **bad}]))["status"] == "stopped"
        told = await d.run([{"do": "click", "ref": box}, {  # typed where it just clicked
            "do": "type", "told": "Hold until friday.",
            "said": f"u{len(d.spoken) - 1}", "sees": ["#413", "do it now"]},
            # On a button, their words are no matter.
            {**send, "said": "u1", "ref": await at(d, 'button "Send message"')}])
        assert told == {"status": "ok", "steps_done": 3, "requests_done": 1}, told
        # What picked an agent for one message picks it for no other, be it in the same breath
        # and there for context, and the user the one who sent the first.
        assert len(out["cards"]) == asked, out
        d.heard("User", "tell refunds to see openbus/", new=True)
        again = {"do": "click", "ref": box, "said": f"u{len(d.spoken)}", "told": "tell refunds"}
        await d.run([again])
        for words in ("dive.py", ", and", " could it be shorter"):
            d.heard("User", words, new=False)
        await tap(d, '''document.querySelector('#reply-form [aria-label="Send message"]')''')
        await asyncio.sleep(0.5)
        assert len(out["typed"]) == 2, out
        d.spoke, d.order = 0, (None, d.said_at)
        held = await d.run([again, {"do": "click", "name": "Send message"}])
        assert "has not said to tell refunds" in held["reason"], held["reason"]
        d.offered = d.offered[0], 0  # they were asked, and spoke
        held = await d.run([again, {"do": "click", "name": "Send message"}])
        assert "tapped Cancel" in held["reason"], held["reason"]
        assert "openbus/dive.py, and could it be shorter" in out["cards"].pop()
        d.told_to = True  # what picked an agent for a draft picks none for the next
        await d.run([{"do": "type", "ref": box, "text": "/help"}])
        assert not d.told_to
        # Words that follow it are a line of their own, to pass on alone; the rest of one is not.
        await d.run([{**again, "told": "tell refunds"}])
        d.heard("User", " then rest", new=False)
        assert [words for _, words in d.spoken[-2:]] == [
            " could it be shorter", " then rest"]
        await d.run([{"do": "type", "ref": box, "text": ""}])
        # A Send that sends nothing, as when the app finds why not, is told.
        await d._run(d.ui, '''document.getElementById("reply-form").addEventListener("submit",
            (e) => { document.title += " sent"; e.preventDefault(); e.stopImmediatePropagation(); },
            { capture: true }); 1''')
        await d.run([{"do": "type", "ref": await at(d, "field", "Message"), "text": "hi",
                      "enter": "false"}])
        assert " sent" not in await d._run(d.ui, "document.title")  # "false" presses no Enter
        out["unsent"] = await click(d, "Send message")
        await d._run(d.ui, "location.href = 'http://example.org/'; 1")
        await asyncio.sleep(0.5)
        out["at"] = await d._run(d.ui, "location.pathname")
        # Steps leave a picture of the whole page. A close-up is sharp, and in no live picture,
        # which goes on as it was.
        size = '''(async (jpeg, x = 0, y = 0) => { const i = await createImageBitmap(new Blob([
            Uint8Array.from(atob(jpeg), (c) => c.charCodeAt(0))]));
            const c = new OffscreenCanvas(i.width, i.height).getContext("2d"); c.drawImage(i, 0, 0);
            const [r, g, b] = c.getImageData(x * i.width, y * i.height, 1, 1).data;
            return [i.width, i.height, r > 200 && b < 60 ? "red" : b > 200 && r < 60 ? "blue" : ""];
        })'''
        await d._run(d.ui, '''(() => { const m = Object.assign(document.createElement("div"),
            { id: "mark" }); document.body.append(m);  // drawn at 1.25: from 200, 300, 60 wide
            m.style = "position: fixed; z-index: 9999; background: #f00; left: 160px; " +
                "top: 240px; width: 48px; height: 48px";
            addEventListener("keydown", () => { m.style.background = "#00f"; }, { once: true });
        })()''')
        d.shots.clear()
        await d.run([{"do": "key", "key": "ArrowDown"}])
        page = base64.b64encode(d.shots.pop()).decode()
        assert await d._run(d.peer, f'{size}("{page}", {230 / D.WIDTH}, {330 / D.HEIGHT})') == [
            D.WIDTH, D.HEIGHT, "blue"]
        await asyncio.sleep(0.5)  # the live picture has the mark by now
        shown = set()
        d.cdp.heard = lambda *a: (d._heard(*a), shown.add(d.jpeg))
        await d.run([{"do": "zoom", "area": [40, 40, 720, 613]}])  # the page's shape
        d.shots.clear()
        assert (await d.run([{"do": "zoom", "area": [150, 250, 550, 600]}]))["status"] == "ok"
        near = base64.b64encode(d.shots.pop()).decode()
        wide, high, mark = await d._run(d.peer, f'{size}("{near}", {120 / 480}, {120 / 430})')
        assert min(wide, high) > 1000
        assert mark == "blue"
        assert (await d._run(d.peer, f'{size}("{near}", 0.6, {120 / 430})'))[2] == ""
        await asyncio.sleep(0.5)
        for live in shown:
            assert await d._run(d.peer, f'{size}("{live}", {230 / D.WIDTH}, {330 / D.HEIGHT})'
                                ) == [D.WIDTH, D.HEIGHT, "blue"]
        await d._run(d.ui, 'document.getElementById("mark").style.background = "#f00"')
        await asyncio.sleep(1)  # and goes on
        assert (await d._run(d.peer, f'{size}("{d.jpeg}", {230 / D.WIDTH}, {330 / D.HEIGHT})')
                )[2] == "red"
        await d._run(d.ui, 'document.getElementById("mark").style.top = "970px"')
        await d.run([{"do": "zoom", "area": [20, 40, 1400, 1280]}])  # all of it, the end too
        d.shots, near = [], base64.b64encode(d.shots[-1]).decode()
        assert (await d._run(d.peer, f'{size}("{near}", {230 / 1440}, {1240 / 1365})'))[2] == "red"
        # A page whose styles failed is not ready.
        await d._run(d.ui, 'document.documentElement.classList.add("unstyled")')
        ready = asyncio.ensure_future(d.drawn())
        assert not (await asyncio.wait([ready], timeout=1.5))[0]
        await d._run(d.ui, 'document.documentElement.classList.remove("unstyled")')
        await asyncio.wait_for(ready, 5)
        for area in (None, [1, 2, 3], [40, 20, 10, 50], ["a", 1, 2, 3], [0, 0, 1e3, 10**400],
                     {0: 1, 1: 1, 2: 9, 3: 9}, [False, 0, True, 9]):
            assert "four numbers" in (await d.run([{"do": "zoom", "area": area}]))["reason"]
        assert not d.shots
        await d._run(d.ui, 'document.getElementById("mark").remove()')
        # What a password or sign-in field holds is in no outline and no log.
        kept = []
        d.rec.event = lambda kind, /, **fields: kept.append([kind, fields])
        await d._run(d.ui, '''document.body.insertAdjacentHTML("beforeend", `<div id="signs"
            style="position: fixed; inset: 0 auto auto 0; z-index: 99"><input type="password"
            aria-label="Pass"><input data-private aria-label="Code">
            <input aria-label="Plain"></div>`)''')
        for field, text in (("Pass", "hunter2"), ("Code", "hunter2"), ("Plain", "zz")):
            await d.run([{"do": "type", "ref": await at(d, f'field "{field}"'), "text": text}])
        assert "hunter2" not in json.dumps(kept) + d.screen
        assert [(e["step"]["text"], e["result"]) for kind, e in kept if kind == "step"] == [
            ("(not kept)", "ok"), ("(not kept)", "ok"), ("zz", "ok")]
        assert await d._run(d.ui, '''getComputedStyle(document.querySelector("[data-private]"))
            .webkitTextSecurity''') == "disc"
        await d._run(d.ui, 'document.getElementById("signs").remove()')
        # A list that reorders between the look and the click: the row now holds another.
        row = await at(d, "link", "terraform plan review")
        async with d.lock, d.looking:  # its own look, each second, does not see this first
            await d._run(d.ui, '''(() => { const a = [...document.querySelectorAll("a")].find(
                (e) => /terraform plan review/.test(e.innerText)); a.innerText = "prod deploy";
            })()''')
        out["moved"] = await d.run([{"do": "click", "ref": row}])
        # A backend goes by its own old steps: a number since redrawn, or none, still finds the
        # one control of that name, and an answer that two rows give is not guessed at.
        name = re.search('link "(refunds[^"]*)"', d.screen)[1]
        for step in ({"ref": row}, {"ref": 1}, {}):
            await click(d, "link", "Dashboard")
            out["named"] = await d.run([{"do": "click", "name": name, **step}])
            assert out["named"]["status"] == "ok", out["named"]
        for _ in range(40):  # back never leaves the app
            if (gone := await d.run([{"do": "back"}]))["status"] == "stopped":
                break
        assert "nothing to go back to" in gone["reason"]
        assert "Dashboard" in d.screen
        d.shots.clear()  # each page a call opens is seen, though the next step leaves it
        await d.run([{"do": "click", "name": "Dashboard"}, {"do": "click", "name": name}])
        await d.run([{"do": "back"}, {"do": "click", "name": name}])
        assert [len(d.shots), d.shots[2] == d.shots[3]] == [4, False]
        await d._run(d.ui, '''document.querySelectorAll("#sb-scroll a[href*=pane]").forEach(
            (a, i) => { if (i < 2) a.ariaLabel = "twin"; }); 1''')
        await d.look()
        out["twins"] = await d.run([{"do": "click", "name": "twin"}])
        # Typing in the sidebar's search leaves the app exactly as tall as its window, and a
        # match under the fold is scrolled to by the click itself.
        # Its list ends above the window's own edge, and just under that is below too.
        fold = "[innerHeight, document.getElementById('app').getBoundingClientRect().height]"
        await d.cdp.call("Emulation.setDeviceMetricsOverride", d.ui, width=D.WIDTH, height=500,
                         deviceScaleFactor=1, mobile=False)
        await d.run([{"do": "type", "ref": await at(d, "field", "Find a session"),
                      "text": "lint"}])
        out["fold"] = await d._run(d.ui, fold)
        await at(d, 'link "lint autofix')
        out["below"] = next(x for x in d.screen.splitlines() if 'link "lint autofix' in x)
        await click(d, 'link "lint autofix')
        out["opened"] = await d._run(d.ui, "location.hash")
        for ref in (["1"], []):
            bad = await d.run([{"do": "click", "name": "Dashboard", "ref": ref}])
            assert "number on the screen" in bad["reason"]  # and the call goes on
        for bad, why in (({"do": "key", "key": []}, "keys are"),
                         ({"do": "scroll", "to": {}}, "scroll to one of")):
            assert why in (await d.run([bad]))["reason"]
        # Scrolling says which of the areas, by what each holds.
        out["scroll"] = await d.run([{"do": "scroll", "to": "down"}])
        # A name also on what the outline had no room for is still one name.
        await d._run(d.ui, '''(() => { const more = document.createElement("div"); more.id = "more";
            more.style = "position: fixed; right: 0; top: 2000px; width: 99px";
            more.innerHTML = "<button>more</button>".repeat(220) + "<button>Graph</button>";
            document.body.append(more); })()''')
        await click(d, "link", "Dashboard")
        assert (await d.run([{"do": "click", "name": "Graph"}]))["status"] == "ok"
        assert 'button "Graph"' not in d.screen
        # Of two dialogs, the one opened last is in front, wherever it is in the page.
        await d._run(d.ui, '''(() => { for (const id of ["front", "behind"]) {
            const box = document.createElement("dialog"); box.id = id;
            box.innerHTML = `<button>${id}</button><div style="height: 5000px"></div>`;
            document.body.append(box); }
            for (const id of ["behind", "front"]) document.getElementById(id).showModal(); })()''')
        await at(d, 'button "front"')
        assert (await d.run([{"do": "scroll"}]))["status"] == "ok"
        await asyncio.sleep(0.5)
        out["front"] = await d._run(d.ui, '''["front", "behind"].map((id) => {
            const box = document.getElementById(id), top = box.scrollTop; box.remove();
            return top > 0; })''')
        # A row that is redrawn as the field typed in is left, or as the phone is told of the press.
        await d._run(d.ui, '''document.getElementById("search").addEventListener("blur", () => {
            document.getElementById("dash-nav").ariaLabel = "Delete all"; }, { once: true })''')
        out["left"] = (await d.run([
            {"do": "type", "ref": await at(d, "field", "Find a session"), "text": "x"},
            {"do": "click", "ref": await at(d, 'link "Dashboard"')}]))["reason"]
        await d._run(d.ui, 'document.getElementById("dash-nav").ariaLabel = "Dashboard"')
        row = await at(d, 'link "Dashboard"')
        out["rename"] = True
        out["changed"] = (await d.run([{"do": "click", "ref": row}]))["reason"]
logging.disable()
asyncio.run(main())
print(json.dumps(out))
""", tmp_path, DEMO="1")
    asked = ("%48/send Merge both", "%5/send ! make test", "ship it", "resume", "ship it",
             *["%48/compose merge"] * 3, "erge")
    for card, words in zip(got["cards"], asked, strict=True):
        assert words in card, got
    assert got["elsewhere"]["requests_done"] == 0
    assert "answers %5" in got["elsewhere"]["reason"], got["elsewhere"]
    assert got["typed"][:1] == [
        'From the user (via voice): "hold until Friday\nthen ask" [the assistant sees: #413]'], got
    assert got["at"] == "/m"
    assert got["unsent"] == {"status": "ok", "steps_done": 1, "requests_done": 0}
    assert got["moved"]["status"] == "stopped"
    assert "prod deploy" in got["moved"]["reason"]
    assert 'link "prod deploy"' in got["moved"]["screen"]  # to choose from
    assert "2 controls" in got["twins"]["reason"]
    assert got["fold"] == [500, 500]
    assert "(below)" in got["below"]
    assert "pane=%2510" in got["opened"]
    assert got["front"] == [True, False]
    assert "just changed" in got["left"]
    assert "just changed" in got["changed"]
    assert "more than one area" in got["scroll"]["reason"]
    assert 'scroll area from "Dashboard" to "' in got["scroll"]["screen"]


def test_a_browser_that_never_shows_the_app_is_a_failed_start(monkeypatch):
    async def stuck(*_):
        await asyncio.Event().wait()

    async def go():
        async with D.surface(None, None):
            pytest.fail("a Dive with no app")
    monkeypatch.setattr(D, "browser", lambda: SHELL)
    monkeypatch.setattr(D, "LOAD_SECONDS", 0.5)
    monkeypatch.setattr(D.Dive, "_page", stuck)
    with pytest.raises(D.live_providers.Unreachable, match="could not load"):
        asyncio.run(asyncio.wait_for(go(), 10))


def test_no_phone_is_told_it_listens_before_sound_and_picture_connect(tmp_path):
    """The provider's yes with no way through is not a call: not to this phone, nor to the same
    page coming back meanwhile, which hears why it ended."""
    got = run("""
import threading
import httpx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
D._PEER = D._PEER.replace("10000", "3000")
async def post(*_, json, **__):  # an answer from a far end no candidate leads to
    made = D.Line.current.dive
    sdp = await made._run(made.peer, f'''(async () => {{ const far = new RTCPeerConnection();
        await far.setRemoteDescription({{ type: "offer", sdp: {dumps(json["transport"]["sdp"])} }});
        return (await far.createAnswer()).sdp; }})()''')
    posted.set()
    return httpx.Response(201, json={"transport": {"sdp": sdp}, "session": {"id": "x"}})
dumps, posted, told = json.dumps, threading.Event(), []
httpx.AsyncClient.post = post
url = "/api/live-mode?mode=dive&session=a&model=GPT-Live%201.2"
logging.disable()
with TestClient(server.app) as app, app.websocket_connect(url + "&fresh=1") as first:
    told.append(first.receive_json())
    assert posted.wait(60)
    with app.websocket_connect(url) as second:
        try:
            while True:
                told.append(second.receive_json())
        except WebSocketDisconnect:
            pass
print(json.dumps([m for m in told if m["type"] in ("status", "error")]), flush=True)
os._exit(0)
""", tmp_path, TMUX=f"{tmp_path}/none.sock,0,0", HOME=str(tmp_path), TMUXRC_NO_LLM="1",
              TMUXRC_LIVE_MODE="1", TMUXRC_ALLOWED_HOSTS="testserver",
              OPENAI_API_KEY="test-not-a-key")
    assert {m["status"] for m in got if m["type"] == "status"} == {"connecting"}, got
    assert "did not connect" in got[-1]["message"]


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
