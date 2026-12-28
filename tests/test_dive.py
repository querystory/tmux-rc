"""What a Dive's browser may do (openbus/dive.py): the Gate, and the device it answers to."""

import asyncio
import datetime as dt
import json
import os
from functools import partial

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.websockets import WebSocketDisconnect

from openbus import dive as D
from openbus import scratch_markdown, server

ran = []


@pytest.fixture(autouse=True)
def _finished(monkeypatch):
    monkeypatch.setattr(D, "QUIET_SECONDS", 0)


async def _app(request: Request):
    ran.append((request.method, request.url.path, body := await request.body(), D.driving.get()))
    if request.url.path == "/api/state" and "broken" in request.query_params:
        return JSONResponse("broken", 500)
    if request.url.path == "/api/state" and "asking" in request.query_params:
        return JSONResponse({"panes": [{"pane_id": "%1", "label": "docs", "question": {
            "prompt": "Proceed?", "ask": "Merge?", "fp": "7"}}]})
    return JSONResponse({"took": False} if b'"1"' in body else {"real": True},
                        409 if "%9" in request.url.path else 200)


APP = Starlette(routes=[Route("/{path:path}", _app, methods=["GET", "POST", "DELETE"])])


def through(answer=None, typed="", at="/m/#pane=%251", app=APP):
    """Send requests in at a Dive's own door; `answer` is the user's to every card, None for a
    device that never answers. Returns (send, cards)."""
    ran.clear()
    cards, through.shown = [], []

    async def tell(message):
        if message["type"] == "typed":
            through.shown.append(message["text"])
        if message["type"] == "dive_ask":
            cards.append(message)
            if answer is not None:
                asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
                    dive.told("dive_answer", {"id": message["id"], "ok": answer})))
    dive = D.Dive(tell)
    dive.typed, dive.at, dive.typed_for = typed, at, "42"
    dive.relayed, dive.told_to = "u1", True
    dive.draft, dive.panes = (typed, 0), {
        p: {"pane_id": p, "tool": "claude"} for p in ("%1", "%9")}
    dive.relay = lambda _: typed or dive.draft[0]
    through.dive = dive

    async def send(method, path, **body):
        async with D._door(app, dive) as base, httpx.AsyncClient(base_url=base) as client:
            return await client.request(method, path, timeout=0.5, **body)
    return lambda *a, **k: asyncio.run(send(*a, **k)), cards


def test_a_browser_that_does_not_answer_costs_a_step_and_not_the_call(monkeypatch):
    monkeypatch.setattr(D, "ANSWER_SECONDS", 0.01)

    class Deaf:
        def write(self, _):
            pass

    async def tell(_):
        pass

    async def go():
        dive = D.Dive(tell)
        dive.cdp, dive.ui = D._Cdp(None, Deaf(), None), "ui"
        await dive.told("dive_hand", {"x": 5, "y": 5})  # the user's own tap, too
        return await dive.run([{"do": "scroll"}, {"do": "back"}])
    assert asyncio.run(go()) == {
        "status": "stopped", "steps_done": 0, "requests_done": 0,
        "reason": "the app did not answer in time"}


@pytest.mark.parametrize(("ended", "does"), [
    (None, {"status": "ok", "steps_done": 2, "requests_done": 2}),  # both
    ("the user did not allow it, so it was not done", {"status": "stopped", "steps_done": 1}),
    ("tmux-rc refused it (409)", {"status": "stopped", "steps_done": 1, "requests_done": 1}),
    ("long " * 239, {"status": "stopped", "steps_done": 1}),
    ("", {"status": "stopped", "steps_done": 1}),  # no one has answered yet
    ("tmux-rc is still doing it", {"status": "stopped", "steps_done": 1}),  # they have
    ("the app is still loading", {"status": "stopped", "steps_done": 1})])
def test_a_step_waits_for_what_it_asked_before_the_next(monkeypatch, ended, does):
    monkeypatch.setattr(D, "TAP_SECONDS", 0.05)
    monkeypatch.setattr(D, "READ_SECONDS", 0.05)

    async def go():
        dive = D.Dive(None)

        async def step(_):
            if not dive.held:
                looking = "loading" in (ended or "")  # a look-up, which the send comes after
                (dive.asked if looking else dive.held).append(
                    end := asyncio.get_running_loop().create_future())
                if "409" in (ended or ""):  # and one that went through beside it
                    dive.held.append(beside := asyncio.get_running_loop().create_future())
                    beside.set_result(None)
                if ended == "":
                    dive.cards["a"] = {}, None, end
                elif not looking and "still doing" not in (ended or ""):  # it has ended
                    end.set_result(ended)

        async def nothing(*_):
            if "still doing" in (ended or "") and len(dive.held) == 1:  # and a tap of the user's
                await dive.hand({"by": 1})
                dive.held.append(asked := asyncio.get_running_loop().create_future())
                dive.cards["b"] = {}, None, asked
        dive.scroll = nothing
        dive._do, dive._settle, dive.look, dive._shoot = step, nothing, nothing, nothing
        return await dive.run([{"do": "click"}, {"do": "click"}])
    got = asyncio.run(go())
    why = got.pop("reason", None)
    assert got == {"requests_done": 0, **does}
    assert why == ended or (ended == "" and why.startswith("waiting for the user"))


@pytest.mark.parametrize(("app", "report", "means"), [
    ({"sure": True, "now": "Merge"}, None, ((7, "Merge"), "app")),  # though the report is loading
    ({}, {"sure": True, "now": "Merge"}, ((7, "Merge"), "report")),
    ({}, {"same": [[9, "Merge"]]}, ((9, "Merge"), "report")),
    ({"like": [[8, "Merge all"]]}, {"same": [[9, "Merge"]]}, ((9, "Merge"), "report")),
    ({"same": [[8, "Merge"]]}, {"same": [[9, "Merge"]]}, "2 controls"),
    ({"now": "Close"}, {}, 'now "Close"'), ({}, {}, 'no control "Merge"')])
def test_a_step_finds_its_control_by_number_or_else_by_name_in_the_app_and_a_report(
        app, report, means):
    dive = D.Dive(None)

    async def on(frame, _):
        return {"now": None, "same": [], "like": [], **(app if frame == "app" else report)}
    dive._on = on
    looking = dive._meant({"ref": 7, "name": "Merge"}, ["app", "report"])
    if isinstance(means, str):
        with pytest.raises(D.RefusedError, match=means):
            asyncio.run(looking)
    else:
        assert asyncio.run(looking) == means


ACTS = [  # merge, send, close, delete, and what no one has thought of
    ("POST", "/api/panes/%1/send", {"json": {"keys": "C-c", "literal": False}}),
    ("POST", "/api/panes/%1/compose", {"files": {"text": (None, "Merge PR #7")}}),
    ("POST", "/api/panes/%1/close", {}), ("DELETE", "/api/scratch/report", {}),
    ("POST", "/api/not-yet-written", {"json": {}})]


@pytest.mark.parametrize(("method", "path", "body"), ACTS)
def test_whatever_changes_something_waits_for_allow(method, path, body):
    """No request carries a mark: it is Dive's by the door it came in at."""
    send, cards = through(answer=False)
    assert send(method, path, **body).status_code == 403
    assert not ran
    assert cards[0]["request"] == f"{method} {path}"

    send, cards = through(answer=True)
    assert send(method, path, **body).json() == {"real": True}
    assert len(ran) == len(cards) == 1

    send, _ = through()  # a phone that never answers, or is gone
    with pytest.raises(httpx.ReadTimeout):
        send(method, path, **body)
    assert not ran


def test_a_scratch_pages_write_is_refused_and_never_asked_about():
    send, cards = through(answer=True)
    assert send("POST", "/api/panes/%1/close", headers={"Origin": "null"}).status_code == 403
    assert not ran
    assert not cards


def test_reads_run_as_no_one_looking_and_view_changes_only_seem_to():
    send, cards = through()
    assert send("GET", "/api/state").json() == {"real": True}
    assert ran == [("GET", "/api/state", b"", True)]
    assert send("GET", "/scratch/report/?download=").json() == {"real": True}  # still a page
    ran.pop()
    for path in ("/api/export?part=state", "/scratch/report/?download=1&download="):  # files
        assert send("GET", path).status_code == 204
    for path in ("/api/panes/%1/select", "/api/panes/%1/fit", "/api/push/subscribe"):
        assert send("POST", path).json()["ok"] is True
    assert len(ran) == 1
    assert not cards


def test_only_the_very_words_it_typed_go_without_a_tap():
    def message(text, **more):
        return {"files": {"text": (None, text), "birth": (None, "42"), **more}}
    send, cards = through(answer=False, typed="Merge PR #7")
    assert send("POST", "/api/panes/%1/compose", **message("Merge PR #7")).status_code == 200
    assert b"Merge PR #7" in ran[0][2]  # whole, as sent
    assert not cards
    assert through.shown == ["Merge PR #7"]
    # Once: the same words again, from a button, are the button's, if the user has spoken since.
    assert "done before" in send("POST", "/api/panes/%1/compose", **message("Merge PR #7")).text
    through.dive.heard("User", "again", new=True)
    through.dive.again, through.dive.order = "again", (None, 1)
    assert send("POST", "/api/panes/%1/compose", **message("Merge PR #7")).status_code == 403
    for body in (message("Merge PR #8"), message("typed", birth=(None, "43")),  # since restarted
                 message("typed", secret=(None, "typed")),
                 message("typed", file=("a.sh", b"typed"))):
        send, cards = through(answer=False, typed="typed")
        assert send("POST", "/api/panes/%1/compose", **body).status_code == 403
        assert cards
    # To another agent than the one on screen, they are not what the user saw typed.
    for at in ("/m/#pane=%252", "/m/#pane=%2510", "/m/#scratch=report", ""):
        send, cards = through(answer=False, typed="typed", at=at)
        assert send("POST", "/api/panes/%1/compose", **message("typed")).is_error
        assert bool(cards) == ("pane" not in at)
        assert not ran
    # And a message its agent never got is not shown as sent.
    send, cards = through(typed="a\nb", at="/m/#pane=%259")
    assert send("POST", "/api/panes/%9/compose", **message("a\r\nb")).status_code == 409
    assert not cards
    assert not through.shown


@pytest.mark.parametrize(("then", "read", "goes"), [
    ([", but only", " the first"], 1, "refused"),  # half an order was all the step had
    ([", but only", " the first"], 3, "sent"),  # it had it all: only the pause is waited for
    (["and"] * 30, 1, "asked"),  # they never stop, or a radio does not
    ([], 1, "sent")])
@pytest.mark.parametrize("by_hand", [False, True])
def test_nothing_goes_while_the_user_is_still_saying_what_they_want(
        monkeypatch, then, read, goes, by_hand):
    monkeypatch.setattr(D, "QUIET_SECONDS", 0.05)
    monkeypatch.setattr(D, "TALK_SECONDS", 0.2)
    _, cards = through(answer=True, typed="merge both")
    dive, ended = through.dive, []
    dive.rec.event = lambda kind, /, **fields: ended.append(fields)

    async def go():
        dive.heard("User", "merge both", new=True)
        dive.order, dive.by_hand = (None, read), by_hand
        dive.draft = "merge both", read
        async with D._door(APP, dive) as base, httpx.AsyncClient(base_url=base) as client:
            sending = asyncio.ensure_future(client.post("/api/panes/%1/compose", files={
                "text": (None, "merge both"), "birth": (None, "42")}))
            for words in then:
                await asyncio.sleep(0.01)
                assert by_hand or goes == "asked" or not ran
                dive.heard("User", words, new=False)
            return (await sending).status_code
    assert asyncio.run(go()) == (403 if goes == "refused" and not by_hand else 200)
    assert bool(cards) == (goes == "asked" and not by_hand)
    assert bool(ran) == (goes != "refused" or by_hand)
    if not ran:  # and the backend is told all of it, and may do it over
        assert ended[-1]["result"].endswith(': "merge both, but only the first"')
        assert not dive.settled


def test_an_agent_gets_the_users_words_and_never_the_models():
    message = {"files": {"text": (None, "typed"), "birth": (None, "42")}}
    for tool, words, cards_shown in (("claude", "typed", 0), ("shell", "long " * 400, 1),
                                     ("claude", "/compact", 1)):
        message["files"]["text"] = (None, words)
        send, cards = through(answer=True, typed=words)
        through.dive.relayed, through.dive.told_to = None, False
        through.dive.draft = words, 0
        through.dive.panes = {"%1": {"pane_id": "%1", "tool": tool}}
        assert send("POST", "/api/panes/%1/compose", **message).is_success == bool(cards_shown)
        assert len(cards) == cards_shown
        assert bool(ran) == bool(cards_shown)
        assert through.shown == [words] * cards_shown  # what went is shown, card or not
        # The same again is no way round it; nor does a shell take their words without a tap.
        if not cards_shown:
            assert send("POST", "/api/panes/%1/compose", **message).is_error
            assert not cards
        elif tool == "shell":  # or what may yet be one
            for kind in ({"tool": "shell"}, {"tool": "unknown"}, {}):
                send, cards = through(answer=False, typed=words)
                through.dive.panes = {"%1": {"pane_id": "%1", **kind}}
                through.dive.heard("User", "tell docs", new=True)
                through.dive.upto = 9  # as it was typed, and then they went on
                through.dive.heard("User", ", and shorter", new=False)
                through.dive.draft = words, through.dive.said_at
                through.dive.order = None, through.dive.said_at
                assert send("POST", "/api/panes/%1/compose", **message).is_error
                assert cards
                # Asked for, if not sent: "tell docs" picks no one for what comes next.
                assert through.dive.passed == (0, 9)
    # Nor is a button's message, allowed, shown as one Dive typed, though it reads the same.
    send, cards = through(answer=True)
    through.dive.draft = words, 0
    assert send("POST", "/api/panes/%1/compose", **message).is_success
    assert cards
    assert not through.shown
    # Theirs, to an agent they have not picked: they are asked.
    message["files"]["text"] = (None, "typed")
    send, cards = through(answer=False, typed="typed")
    through.dive.told_to = False
    assert send("POST", "/api/panes/%1/compose", **message).status_code == 403
    assert cards
    # Captions come late: words of theirs that are not in what was typed yet stop it.
    send, _ = through(typed="typed")
    through.dive.relay = lambda _: "typed and more"
    through.dive.draft = "typed", 0
    assert "type it anew" in send("POST", "/api/panes/%1/compose", **message).text
    assert not ran


def test_an_answer_is_to_the_question_open_once_the_user_is_quiet(monkeypatch):
    send, cards = through(answer=True)
    pane = {"pane_id": "%1", "question": {"fp": "7"}}
    through.dive.panes = {"%1": pane}
    waited = through.dive.unsaid

    async def moved(*order):
        said = await waited(*order)
        pane["question"] = {"fp": "8"}
        return said
    monkeypatch.setattr(through.dive, "unsaid", moved)
    sent = send("POST", "/api/panes/%1/send", json={"keys": "1", "question": "7"})
    assert sent.status_code == 409
    assert not cards
    assert not ran


def test_an_order_handed_over_twice_is_sent_once_and_one_whose_dive_has_ended_never(monkeypatch):
    _, cards = through()
    dive = through.dive

    async def go():
        async with D._door(APP, dive) as base, httpx.AsyncClient(base_url=base) as client:
            async def sends(words, by, typed=True):
                dive.order = by
                if typed:
                    dive.typed, dive.draft = words, (words, by[1])
                return (await client.post("/api/panes/%1/compose", files={
                    "text": (None, words), "birth": (None, "42")})).status_code
            dive.heard("User", "rerun the tests", new=True, at=100)
            first, second = ("1", 100), ("2", 200)
            assert await sends("rerun the tests", first) == 200
            assert await sends("Rerun the tests.", second) == 403
            assert await sends("and be quick", first) == 200  # one order may take two messages
            dive.heard("User", "and lint", new=True, at=300)
            assert await sends("and lint", ("3", 300)) == 200
            # Nor does a draft from before they went on, unless it is typed again.
            assert await sends("lint", ("3", 250)) == 403
            assert await sends("lint", ("3", 300), typed=False) == 403
            assert await sends("lint", ("3", 300)) == 200
            # An older order's, allowed after a newer one went, leaves the newer one's mark.
            old = asyncio.ensure_future(sends("old", ("3", 300), typed=False))
            while not cards:
                assert not old.done()
                await asyncio.sleep(0.01)
            dive.heard("User", "and docs", new=True, at=350)
            assert await sends("and docs", ("4", 350)) == 200
            await dive.told("dive_answer", {"id": cards.pop()["id"], "ok": True})
            assert await old == 200
            assert await sends("docs too", ("5", 350)) == 403
            monkeypatch.setattr(D, "QUIET_SECONDS", 0.2)
            dive.heard("User", "and stop", new=True, at=400)
            ran.clear()
            with pytest.raises(TimeoutError):  # as when its browser is closed
                await asyncio.wait_for(sends("and stop", ("4", 400)), 0.05)
            await asyncio.sleep(0.3)
    asyncio.run(go())
    assert not ran
    assert not cards


def test_one_order_makes_a_thing_once_and_may_read_or_press_a_key_again():
    send, _ = through(answer=True)
    for path, body, twice in (("/api/windows", {"session": "work"}, 403),
                              ("/api/side-by-side/r1/0", {}, 200),
                              ("/api/side-by-side/r1/commit", {}, 403),
                              ("/api/panes/%1/handoff/preview", {"paste": False}, 403),
                              ("/api/launchers/models", {"agent": "codex"}, 200),
                              ("/api/panes/%1/send", {"keys": "Down", "literal": False}, 200)):
        assert [send("POST", path, json=body).status_code for _ in "12"] == [200, twice]


def test_an_answer_for_another_agent_than_the_one_open_is_never_even_asked():
    """Two agents ask alike, and a list shows both answers: the wrong one reads as right."""
    for answer in ({"json": {"keys": "Yes, merge"}}, {"files": {"text": (None, "Yes, merge")}}):
        send, cards = through(answer=True, at="/m/#pane=%252")
        got = send("POST", "/api/panes/%1/send", **answer)
        assert (got.status_code, got.json()) == (409, {"detail": "Open %1 first"})
        assert not ran
        assert not cards
    for at in ("/m/#pane=%251", "/m", "/m/#prs"):  # its own page, or a list with none open
        send, cards = through(answer=True, at=at)
        assert send("POST", "/api/panes/%1/send", json={"keys": "Yes, merge"}).status_code == 200
        assert cards


def test_a_step_leaves_its_picture_even_when_the_new_page_cannot_be_listed_yet():
    dive, shot = D.Dive(None), []

    async def loading():
        raise D.StepError("still loading")

    async def nothing(*_):
        shot.append(1)
    dive._do = dive._settle = lambda *_: asyncio.sleep(0)
    dive.look, dive._shoot = loading, nothing
    assert asyncio.run(dive.run([{"do": "click"}]))["status"] == "ok"
    assert shot == [1]


@pytest.mark.parametrize(("typed", "by_hand", "late"), [
    ("go", False, False), ("", False, False), ("", True, False), ("", False, True)])
def test_nothing_starts_once_the_user_has_hung_up(typed, by_hand, late):
    send, cards = through(answer=True, typed=typed)
    dive = through.dive
    dive.by_hand, dive.hung_up, allowed = by_hand, not late, dive.allowed

    async def allow(*a):  # late: just after the Allow
        dive.hung_up = await allowed(*a)
        return dive.hung_up
    dive.allowed = allow
    assert send("POST", "/api/panes/%1/compose", files={
        "text": (None, "go"), "birth": (None, "42")}).status_code == 403
    assert bool(cards) == late
    assert not ran


@pytest.mark.parametrize("screens", ["xaabb", "xaabcdefghi"])  # the second never holds still
def test_a_dive_is_ready_once_the_app_has_started_and_been_read(screens):
    dive, reads, says = D.Dive(None), [], iter(screens)
    started = iter([False, True, False, *[True] * 8])

    async def run(*_):
        return next(started)

    async def look():
        reads.append(next(says))
        return reads[-1]
    dive.ui, dive._run, dive.look = "ui", run, look
    asyncio.run(asyncio.wait_for(dive.drawn(), 5))
    assert "".join(reads) == screens  # a reload between two reads starts it over


def test_an_allow_that_comes_late_reaches_the_model_and_the_voice(monkeypatch):
    monkeypatch.setattr(D, "TAP_SECONDS", 0.05)
    said, notes, screens, events = [], [], [], []

    class Kept(D.Recorder):
        def event(self, kind, /, **fields):
            events.append((kind, fields))

    async def tell(_):
        pass

    async def nothing(*_):
        return ""

    async def looked(_):
        screens.append(dive.standing())

    async def say(news, *, quiet=False):
        (notes if quiet or news.startswith("Waiting") else said).append(news)
    dive = D.Dive(tell)
    dive.rec, dive.looked, dive.say = Kept(), looked, say
    dive.name = lambda pane: pane["label"]
    dive._settle, dive.look, dive._shoot = nothing, nothing, nothing

    async def go():
        async with D._door(APP, dive) as base, httpx.AsyncClient(base_url=base) as client:
            await client.get("/api/state?asking")
            await client.get("/api/state?broken")  # a failed poll leaves what it has
            sent = await client.post("/api/panes/%1/send", json={"keys": "1", "question": "6"})
            assert (sent.status_code, sent.json()["detail"]) == (409, "docs no longer asks that")
            dive.past.clear()
            sending = []

            async def step(_):
                sending.append(asyncio.ensure_future(
                    client.post("/api/panes/%1/send", json={"keys": keys, "question": "7"})))
                while not dive.cards:
                    assert not sending[-1].done(), sending[-1].result().text
                    await asyncio.sleep(0.01)
            dive._do = step
            # Nothing else to do: the step waits, and says how it was answered, not that it waits.
            keys, before = "2", len(events)
            running = asyncio.ensure_future(dive.run([{"do": "click"}]))
            await asyncio.wait({running}, timeout=0.5)
            assert notes == ['Waiting for the user to tap Allow, for docs: "2"']
            assert not running.done()
            await dive.told("dive_answer", {"id": next(iter(dive.cards)), "ok": True})
            await dive._announce({end for *_, end in dive.cards.values()})  # one that ran late
            assert len(notes) == 1
            assert (await running)["status"] == "ok"
            assert notes[1:] == ['The user tapped Allow, for docs: "2"']
            assert not said
            del events[before:]
            dive.past.clear()
            dive.wanted.set()  # the user asks for something else, so the step goes on without
            for keys, ok in (("Yes, merge", True), ("Yes, merge", False), ("1", True)):
                dive.heard("User", " merge ", new=False)
                dive.heard("User", "it", new=False)
                dive.order = dive.stopped = None, dive.said_at
                got = await dive.run([{"do": "click", "name": keys, "again": "Merge it!"}])
                assert next(iter(dive.cards.values()))[0]["asks"] == "Merge?"
                assert "waiting for the user" in got["reason"]
                assert dive.standing().endswith(
                    f'Waiting for the user to tap Allow, for docs: "{keys}"')
                await dive.told("dive_shown", {"id": next(iter(dive.cards))})
                await dive.told("dive_answer", {"id": next(iter(dive.cards)), "ok": ok})
                assert (await sending[-1]).status_code == (200 if ok else 403)
                await asyncio.sleep(0.05)
                if keys != "1":  # done or cancelled, that is that until the user asks again
                    again = partial(client.post, "/api/panes/%1/send",
                                    json={"keys": keys, "question": "7"})
                    assert "cancelled before" in (await again()).text or ok
                    assert events[-1][1]["result"].endswith("the user has not spoken since")
                    dive.heard("User", "Okay.", new=True)
                    dive.order = None, dive.said_at
                    for dive.again in ("", "merge it", "Oka"):  # their words, and from since
                        assert (await again()).status_code == 403
                        assert events[-1][1]["result"].endswith('They said: "Okay."')
                    dive.past.pop()
                    shown = dive.past.copy()
                    dive.past.clear()  # out of the prompt, it still stands
                    assert (await again()).status_code == 403
                    assert not dive.cards
                    dive.past.extend(shown)
    asyncio.run(go())
    no = "the user tapped Cancel, so nothing went to docs"
    idle = "docs did not react to it: its question is still open"
    assert said == ['Done: send for docs: "Yes, merge"',
                    f'Not done ({no}): send for docs: "Yes, merge"',
                    f'Not done ({idle}): send for docs: "1"']
    # In order, each after the words that asked for it.
    assert screens[-1] == "\n".join(f"User u{n}: merge it\n{line}"
                                    for n, line in zip((1, 3, 5), said, strict=True))
    kept = [fields for kind, fields in events if kind == "request"
            and "to" in fields and " before, and " not in fields["result"]]
    assert [(r["by"], r["to"], r["words"], r["result"]) for r in kept] == [
        ("dive", "docs", "1", "nothing was sent: docs no longer asks that"),
        ("dive", "docs", "Yes, merge", "done"),
        ("dive", "docs", "Yes, merge", no),
        ("dive", "docs", "1", idle)]
    of = dict(reversed(events))
    assert of["step"]["step"] == {"do": "click", "name": "Yes, merge", "again": "Merge it!"}
    assert (of["card"]["to"], of["card"]["asks"]) == ("docs", "Merge?")
    assert of["card_shown"]["id"] == of["card"]["id"]
    assert of["card_end"]["ok"] is True
    # At a password prompt, whatever is sent may be one.
    dive.saw(b'{"panes": [{"pane_id": "%1", "secret": true}, {"pane_id": "%2"}]}')
    dive.saw(b'{"ids": ["%1"], "panes": []}')  # nothing changed but that one is gone
    assert dive.panes == {"%1": {"pane_id": "%1", "secret": True}}
    assert dive.loggable("%1", "hunter2") == "(not kept)"
    # And no card is up:
    assert 'User u1: merge it\nAllowed, not over yet, for docs: "Yes, merge"' in screens


def test_an_answer_button_never_drops_the_rest_of_what_they_said():
    send, cards = through(answer=True)
    dive = through.dive
    dive.who = lambda *_: ("docs", "Merge both?", False)
    dive.heard("User", "so " * 300, new=True)  # the newest words are kept, and what to do
    dive.heard("User", "Just the first, but not today", new=True)
    dive.order, dive.doing = ("d1", dive.said_at), "Just the first"
    press = partial(send, "POST", "/api/panes/%1/send", json={"keys": "Just the first"})
    assert press().status_code == 403  # there is more, which can go as a message
    assert not cards
    ended = dive.held[-1].result()

    async def held(_):
        dive.held.append(asyncio.get_running_loop().create_future())
        dive.held[-1].set_result(ended)

    async def nothing(*_):
        pass
    dive._do, dive._settle, dive.look, dive._shoot = held, nothing, nothing, nothing
    why = asyncio.run(dive.run([{"do": "click"}]))["reason"]  # as the model gets it
    assert "but not today" in why
    assert why.endswith("press this again")
    assert press().status_code == 200  # and if not, they see what they said beside it
    assert cards[0]["said"].startswith("… ")
    assert cards[0]["said"].endswith("Just the first, but not today")


def test_only_an_agent_they_named_is_written_to_without_asking():
    dive = D.Dive(None)
    dive.at, dive.name = "/m/#pane=%251", lambda pane: pane["label"]

    def picks(label, told, *lines, tool="claude"):
        """Whether a step for the last line goes with no tap, needs one, or is stopped to ask."""
        dive.panes = {"%1": {"pane_id": "%1", "label": label, "tool": tool}}
        for who, words in lines:
            dive.past.append([who, words])
            if who == "User":
                dive.spoken.append(dive.past[-1])
        try:
            dive._pick(f"u{len(dive.spoken)}", told)
        except D.RefusedError:
            return "ask"
        return "go" if dive.told_to else "tap"
    wish = "User", "I want the changelog titles shorter, can you change that?"
    bot = "changelog bot · docs"
    assert picks(bot, "changelog titles", wish) == "ask"  # what it was guessed from
    assert picks(bot, "change that") == "ask"  # nor for a second try
    assert picks(bot, "Yes, do", ("Voice", "Shall I tell the changelog bot?"),
                 ("User", "Yes, do that.")) == "go"
    assert picks(bot, "tell it", ("", "Done: it went"), ("User", "Also tell it why")) == "ask"
    assert picks(bot, "Yes", ("Voice", "Shall I pass it on?"), ("User", "Yes.")) == "tap"
    # A question that names it is an offer only once the step was stopped to make one.
    for passing, first, then in (("The changelog bot read it. Anything else?", "tap", "tap"),
                                 ("Is the bot fine?", "ask", "tap")):
        dive.past.append(["", "Done: it went"])
        dive.passed = dive.passed[1], len(dive.speech())
        dive.offered = "", 0
        assert picks(bot, "shorten", ("Voice", passing), (
            "User", "Could you shorten it?")) == first
        assert picks(bot, "shorten it", ("User", "I mean shorten it")) == then
    assert picks("lint autofix ci", "tell Lint-Autofix", (
        "User", "Tell Lint-Autofix to go on")) == "go"
    assert picks("move it to the end", "", ("User", "Put it to the end")) == "ask"
    assert picks("zsh", "", tool="shell") == "tap"


def test_a_card_says_what_the_request_carries():
    send, cards = through(answer=False, at="/m")
    send("POST", "/api/panes/%3/send", json={"keys": "Merge both", "enter": True, "question": "9f"})
    assert (cards[0]["to"], cards[0]["words"], cards[0]["plain"]) == ("%3", "Merge both", True)
    for body, words in (({"json": {"keys": "C-c", "literal": False}}, "the key C-c"),
                        ({"files": {"secret": (None, "hunter2")}}, "a password"),
                        ({"json": {"text": "x" * 510}}, "x" * 500 + "… (10 more characters)"),
                        ({"json": {"text": "None", "birth": None}}, "None"),
                        ({"json": {"url": "s3cret"}}, "a sign-in code")):
        send, cards = through(answer=False, at="/m")
        assert send("POST", "/api/panes/%3/send", **body).status_code == 403
        assert cards[0]["words"] == words
    send, cards = through(answer=False, at="/m")
    send("POST", "/api/sessions?machine=&machine=lab&code=s3cret", json={"cwd": "/x" * 300})
    send("POST", "/api/sessions?machine=lab&machine=&code=s3cret", json={"cwd": "/x"})
    assert cards[0]["words"].startswith("on machine: lab\ncwd: /x")
    assert cards[1]["words"] == "cwd: /x"
    assert "s3cret" not in str(cards)
    send("POST", "/api/panes/%3/close", json={"keys": "Close"})
    assert not cards[2]["plain"]  # so the card says what it does
    send, cards = through(answer=True, at="/m")
    part = b'--a\r\nContent-Disposition: form-data; name="text"\r\n'
    for kind, content in (("x", b"--"), ("form-data; boundary=a", part + b"\r\nhi"),  # cut short
                          ("form-data; boundary=a", part + b"hi\r\n--a--\r\n")):
        assert send("POST", "/api/panes/%3/compose", content=content,
                    headers={"content-type": f"multipart/{kind}"}).status_code == 400
    assert not cards


def test_it_opens_no_socket_of_its_own():
    async def main():
        sent = []

        async def send(message):
            sent.append(message)
        await D.Gate(APP, None)({"type": "websocket", "path": "/api/live-mode"}, None, send)
        return sent
    assert asyncio.run(main())[0]["code"] == 1008


class Phone:
    def __init__(self):
        self.inbox, self.got = asyncio.Queue(), []

    async def send_json(self, message):
        await asyncio.sleep(0)
        self.got.append(message)

    async def close(self, code, reason):
        self.closed = (code, reason)

    async def receive(self):
        message = await self.inbox.get()
        if message is None:
            return {"type": "websocket.disconnect"}
        return {"type": "websocket.receive", **(
            {"bytes": message} if isinstance(message, bytes) else {"text": json.dumps(message)})}


def test_an_end_counts_as_it_is_heard_behind_a_tap_or_from_a_page_just_closed():
    async def gone(_):
        raise WebSocketDisconnect(1006)

    async def main(closed):
        phone = Phone()
        line = D.Line(phone, "mine")
        line.dive, line.begun = D.Dive(line.send_json), True
        listening = asyncio.ensure_future(line.listen())
        phone.inbox.put_nowait({"action": "dive_hand"})
        await asyncio.sleep(0.01)
        assert not line.dive.hung_up
        if closed:  # as a picture that can't go tells first
            phone.send_json = gone
            await line.send_json({"type": "dive_frame"})
        phone.inbox.put_nowait({"action": "audio"})
        await asyncio.sleep(0)
        phone.inbox.put_nowait({"action": "stop"})
        await asyncio.sleep(0.01)
        assert line.dive.hung_up  # though the session has yet to read the tap
        assert [(await line.receive_json())["action"] for _ in range(3)] == [
            "dive_hand", "audio", "stop"]
        listening.cancel()
    asyncio.run(asyncio.wait_for(main(closed=False), 5))
    asyncio.run(asyncio.wait_for(main(closed=True), 5))


@pytest.mark.parametrize("kinds", [("captions", "audio"), ("audio", "captions")])
def test_a_dropped_phone_comes_back_to_the_same_dive_and_its_waiting_card(monkeypatch, kinds):
    took = Phone.send_json
    monkeypatch.setattr(Phone, "send_json", took)  # put back, however this ends

    async def main():
        first, second, other = Phone(), Phone(), Phone()
        line = D.Line.current = D.Line(first, "mine")
        line.dive = D.Dive(line.send_json)
        line.heard.put_nowait({"action": "dive_hand"})  # on the picture before: not acted on
        line.dive.cards["a"] = {"type": "dive_ask", "id": "a"}, None, None
        listening = asyncio.ensure_future(line.listen())
        first.inbox.put_nowait(None)
        await asyncio.sleep(0.01)
        assert not listening.done()  # the call goes on without it
        await line.send_json({"type": "lost"})
        assert not await D.Line.rejoined(other, "someone else")
        back = asyncio.ensure_future(D.Line.rejoined(second, "mine"))
        await asyncio.sleep(0)  # what changes while it is caught up comes after, in order
        await line.send_json({"type": "dive_asked", "id": "a"})
        second.inbox.put_nowait(["not a message"])
        second.inbox.put_nowait(b"")  # a binary frame
        second.inbox.put_nowait({"action": "stop"})
        assert await asyncio.wait_for(line.receive_json(), 1) == {"action": "stop"}
        await asyncio.sleep(0.01)
        assert [m["type"] for m in second.got] == ["status", "dive_back", "dive_frame",
                                                   "dive_ask", "dive_asked"]
        assert second.got[0]["status"] == "connecting"  # as it still is
        # What is stuck on its way to a page that is gone, or in what it missed, holds up nothing.
        # Nor is what fails on it as the next takes over lost.
        async def cut(_):
            await line.changed.wait()
            raise WebSocketDisconnect(1006)
        second.send_json, Phone.send_json = cut, lambda *_: asyncio.Event().wait()
        going = [asyncio.ensure_future(line.send_json({"type": t})) for t in kinds]
        await asyncio.sleep(0)
        stuck = asyncio.ensure_future(D.Line.rejoined(Phone(), "mine"))
        await asyncio.sleep(0)
        Phone.send_json, second = took, Phone()
        assert await asyncio.wait_for(back, 1)
        back = asyncio.ensure_future(D.Line.rejoined(second, "mine"))
        await asyncio.wait_for(asyncio.gather(stuck, *going), 1)
        got = [m["type"] for m in second.got]
        assert "captions" in got
        assert ("audio" in got) == (kinds[0] != "audio")  # the sound cut off is stale
        # What it has not been told yet, an error above all, goes before the close.
        await line.telling.acquire()
        error = asyncio.ensure_future(line.send_json({"type": "error"}))
        await asyncio.sleep(0)
        asyncio.get_running_loop().call_later(0.01, line.telling.release)
        await line.end("Another Dive started")
        assert error.done()
        assert second.got[-1] == {"type": "error"}
        assert second.closed == (1008, "Another Dive started")  # or it would try to rejoin
        assert await asyncio.wait_for(back, 1)
        with pytest.raises(WebSocketDisconnect):
            await line.receive_json()
        assert not await D.Line.rejoined(second, "mine")
        await listening
    asyncio.run(main())


def test_a_call_cut_off_is_told_though_the_screen_is_still(monkeypatch):
    monkeypatch.setattr(D, "VIEW_SECONDS", 0.01)

    async def nothing(_):
        pass

    async def cut(*_):
        return "failed"
    dive = D.Dive(nothing)
    dive._run, dive.peer = cut, "peer"
    with pytest.raises(D.live_providers.Unreachable, match="cut off"):  # whose words are shown
        asyncio.run(asyncio.wait_for(dive._show(), 1))


def test_no_browser_greys_it_out_with_the_reason(monkeypatch):
    monkeypatch.setattr(D, "browser", lambda: None)
    assert "playwright install" in D.unavailable()


def test_a_scratch_page_says_how_old_it_is(tmp_path):
    made = 1_700_000_000
    for name in ("beans/index.html", "peas/index.md", ".archive/figs/index.html"):
        (page := tmp_path / name).parent.mkdir(parents=True)
        page.write_text("<title>Beans</title>")
        os.utime(page, (made, made))
    (tmp_path / "beans/notes.txt").write_text("written since")
    files = scratch_markdown.Files(directory=tmp_path, html=True, web=server.WEB_DIR,
                                   pending=lambda _: "in progress")
    send, _ = through(app=Starlette(routes=[Mount("/scratch", files)]))
    pages = ("beans/", "beans/index.html", "peas/", "peas/index.html", "figs/", ".archive/figs/")
    loads, dated = {"Sec-Fetch-Dest": "iframe"}, through.dive.dated
    for page in pages:
        assert send("GET", f"/scratch/{page}", headers=loads).status_code == 200
        assert float(dated[f"/scratch/{page}"]) == made
    page, at = tmp_path / "beans/index.html", "/scratch/beans/index.html"
    unchanged = {**loads, "If-Modified-Since": "Tue, 14 Nov 2023 22:13:20 GMT"}
    assert send("GET", at, headers=unchanged).status_code == 304
    page.write_text("newer, and not what is on screen")
    for asks, status in (({"Range": "bytes=0-3"}, 206), ({"Range": "bytes=99-"}, 416), ({}, 200)):
        assert send("GET", at, headers=asks).status_code == status
    assert float(dated[at]) == made
    page.unlink()  # and none for what is there no more
    assert send("GET", "/scratch/beans/", headers=loads).status_code == 202  # its placeholder
    (tmp_path / "404.html").write_text("Gone")
    assert send("GET", at, headers=loads).status_code == 404
    assert not dated["/scratch/beans/"]
    assert not dated[at]
    dive = D.Dive(None, "America/New_York")
    assert dive.day(made) == "Tuesday, November 14, 2023, 5:13 PM"
    dive.zone = "Nowhere/None"
    assert dive.day(made).startswith(
        f"{dt.datetime.fromtimestamp(made).astimezone():%A, %B %-d, %Y}")
