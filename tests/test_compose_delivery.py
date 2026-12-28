"""A complete draft must stay together even when another client types concurrently."""

import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import server, tmux
from tests.test_send_paste import typed


@pytest.fixture
def client(monkeypatch, tmp_path):
    pane = SimpleNamespace(id="%1", pid="1234", secret=False)
    monkeypatch.setattr(tmux, "find_pane", lambda target: pane)
    monkeypatch.setattr(server, "_audit", lambda *a, **kw: None)
    monkeypatch.setattr(server, "IMG_DIR", tmp_path)
    monkeypatch.setattr(
        server.app.state, "watcher", SimpleNamespace(request_reparse=lambda p: None, states=[]),
        raising=False,
    )
    return TestClient(server.app)


@pytest.fixture
def events(monkeypatch):
    """What reaches the pane, in order."""
    seen = []
    monkeypatch.setattr(tmux, "_run", typed(seen.append))
    return seen


def test_a_message_to_a_picker_is_held_until_sent_anyway(client, monkeypatch, events, tmp_path):
    """Its Enter would pick the highlighted row: nothing goes, its staged file is dropped,
    and the phone is told why, until the user sends it anyway. A password still answers
    its own prompt."""
    monkeypatch.setattr(server.push, "typed_held", lambda watcher, pane_id: "It shows choices.")
    held = client.post("/api/panes/%1/compose", files=[
        ("text", (None, "no, leave it")), ("file", ("notes.txt", b"x", "text/plain"))])
    assert held.status_code == 409
    assert held.json()["detail"] == {"message": "It shows choices.", "held": True, "birth": "1234"}
    assert events == []
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    sent = client.post("/api/panes/%1/compose", files=[
        ("text", (None, "no, leave it")), ("anyway", (None, "1"))])
    assert sent.is_success
    assert events == ["no, leave it", "Enter"]
    monkeypatch.setattr(tmux, "send_secret", lambda pane, secret: events.append(secret))
    assert client.post("/api/panes/%1/compose", files=[("secret", (None, "hunter2"))]).is_success
    assert events[-1] == "hunter2"


def test_compose_preserves_text_image_order_and_sends_one_enter(client, monkeypatch, events):
    monkeypatch.setattr(server, "_deliver_image", lambda *a: events.append("IMAGE"))
    response = client.post("/api/panes/alias/compose", files=[
        ("text", (None, "before")), ("file", ("test.png", b"image", "image/png")),
        ("text", (None, "after")),
    ])
    assert response.status_code == 200
    assert events == ["before", "IMAGE", "after", "Enter"]


def test_compose_text_is_a_bracketed_paste(client, monkeypatch):
    """The composer's draft is the paste that Codex must see end (tests/test_send_paste)."""
    calls = []
    monkeypatch.setattr(tmux, "_run", lambda args, stdin=None: calls.append(args) or "")
    assert client.post("/api/panes/%1/compose", files=[("text", (None, "draft"))]).is_success
    assert [c[:3] for c in calls if c[0] == "paste-buffer"] == [["paste-buffer", "-r", "-p"]]


@pytest.mark.parametrize(("filename", "mime", "ext"), [
    ("../../x.C", "application/pdf", ".C"),  # the client's extension (case kept), never its path
    ("report", "application/pdf", ".pdf"),  # no extension: the mime's
    ("a.b/c..", "application/octet-stream", ".bin"),  # no plain word: the mime's again
])
def test_any_file_stages_under_a_generated_name(client, monkeypatch, events, tmp_path,
                                                 filename, mime, ext):
    """A non-image lands in the message as a path the agent opens, in the staging dir
    under a name of our own (mode 0600), typed between the text segments around it."""
    monkeypatch.setattr(server, "_deliver_image", lambda pane, data, path, pid:
                        events.append((data, path)))
    response = client.post("/api/panes/%1/compose", files=[
        ("text", (None, "read this")), ("file", (filename, b"%PDF-1.4 x", mime)),
    ])
    assert response.status_code == 200
    staged, = tmp_path.iterdir()
    assert staged.name.startswith("file-") and staged.suffix == ext
    assert staged.stat().st_mode & 0o777 == 0o600 and staged.read_bytes() == b"%PDF-1.4 x"
    assert events == ["read this", (b"", str(staged)), "Enter"]  # no copy of the bytes rides along


def test_a_file_sent_ahead_in_slices_arrives_whole(client, monkeypatch, tmp_path):
    """A file sent ahead in slices arrives whole, joined to the draft's part that names it."""
    events = []
    monkeypatch.setattr(tmux, "_run", typed(events.append))
    monkeypatch.setattr(server, "_deliver_image", lambda pane, data, path, pid: events.append(path))
    upload = "ab" * 16
    for part in (b"one-", b"two-"):
        assert client.post(f"/api/panes/%1/uploads/{upload}", content=part).is_success
    assert client.post("/api/panes/%1/compose", files=[
        ("upload", (None, upload)), ("file", ("bundle.zip", b"end", "application/zip")),
    ]).is_success
    staged, = tmp_path.iterdir()  # the slices are gone, joined into the one staged file
    assert staged.read_bytes() == b"one-two-end" and events == [str(staged), "Enter"]
    assert client.post("/api/panes/%1/uploads/x", content=b"").status_code == 400
    monkeypatch.setattr(server, "UPLOAD_MAX_BYTES", 3)
    assert client.post(f"/api/panes/%1/uploads/{upload}", content=b"ok").is_success
    assert client.post(f"/api/panes/%1/uploads/{upload}", content=b"four").status_code == 413
    assert not list(tmp_path.glob("part-*"))  # the accepted slice went with it


def test_a_send_from_the_scratch_viewer_names_its_page(client, monkeypatch, events, tmp_path):
    (tmp_path / "bugs").mkdir()
    (tmp_path / "bugs" / "index.html").write_text("<title>Bugs</title>")
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
    send = lambda page: client.post("/api/panes/%1/compose", files=[  # noqa: E731
        ("scratch", (None, page)), ("text", (None, "add a column"))])
    assert send("bugs").status_code == 200
    assert events == ["Re scratch bugs: add a column", "Enter"]
    (tmp_path / "bugs" / "nested").mkdir()
    (tmp_path / "bugs" / "nested" / "index.html").write_text("x")
    (tmp_path / "x; touch y #").mkdir()
    (tmp_path / "x; touch y #" / "index.html").write_text("x")
    for outside in ("..", "", "bugs/nested", str(tmp_path / "bugs"), "../" + tmp_path.name,
                    "x; touch y #"):
        assert send(outside).status_code == 400
    assert len(events) == 2


def test_the_scratch_viewer_attaches_the_page_as_drawn(client, monkeypatch, events, tmp_path):
    (tmp_path / "bugs").mkdir()
    (tmp_path / "bugs" / "index.html").write_text("<title>Bugs</title>")
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
    drawn = []
    monkeypatch.setattr(server.scratch_sidecars, "capture",
                        lambda *a, dark: drawn.append((*a[2:], dark)) or (b"png", 6000, 9000))
    monkeypatch.setattr(server, "_deliver_image", lambda *a: events.append(a[1]))
    assert client.post("/api/panes/%1/compose", files=[("scratch", (None, "bugs")), (
        "shot", (None, "390x9999@3 dark")), ("text", (None, "add a column"))]).status_code == 200
    assert drawn == [("bugs", "", (390, 2000), 3, True)]
    assert events == ["Re scratch bugs: add a column", b"png",
                      " (screenshot cut at 6000 of 9000 px) ", "Enter"]


def test_composer_identity_failure_returns_conflict(client, monkeypatch):
    monkeypatch.setattr(tmux, "pane_pid", lambda p: "replacement")
    events = []
    monkeypatch.setattr(tmux, "_run", lambda args: events.append(args))
    response = client.post("/api/panes/%1/compose", files=[("text", (None, "draft"))])
    assert response.status_code == 409
    assert events == []


def test_composer_bound_to_the_confirmed_incarnation(client, monkeypatch):
    """A send names the pane incarnation it was meant for (the scratch viewer's maker): a
    pane recycled since then (another process at that id) gets nothing."""
    monkeypatch.setattr(tmux, "pane_pid", lambda p: "1234")
    events = []
    monkeypatch.setattr(tmux, "_run", lambda args: events.append(args))
    monkeypatch.setattr(tmux, "send_secret", lambda *a: events.append(a))
    for sent in ("text", "secret"):
        response = client.post("/api/panes/%1/compose", files=[
            (sent, (None, "merge #1")), ("birth", (None, "999"))])
        assert response.status_code == 409
    assert events == []


def test_plain_send_identity_failure_is_not_reported_as_success(client, monkeypatch):
    def changed(*a, **kw):
        raise tmux.PaneChangedError("Pane changed")

    monkeypatch.setattr(tmux, "send_keys", changed)
    response = client.post("/api/panes/%1/send", json={"keys": "draft"})
    assert response.status_code == 409


RULE = "─" * 12
BOX = f"● Planted.\n{RULE}\n❯ {{}}\n{RULE}\n  auto mode on"


MENU = "Which bed?\n❯ 1. North\n  2. South"
CODEX_BOX = f"{RULE}\n› {{}}\n{RULE}\n  a name · Ready"


@pytest.mark.parametrize(("harness", "box", "before", "after", "sent"), [
    ("claude", BOX, "", "/rename Garden beds", ["/rename Garden beds", "Enter"]),
    ("codex", CODEX_BOX, "", "/rename Garden\n  beds", ["/rename Garden beds", "Enter"]),  # wrapped
    ("claude", BOX, "half a thought", "", []),  # would go out with the draft
    ("claude", MENU, "", "", []),  # the Enter would answer it
    *((harness, box, f"\n  {pasted}\n  water the beds", "", [])  # in a draft
      for harness, box in (("claude", BOX), ("codex", CODEX_BOX)) for pasted in (RULE, "❯")),
    ("claude", BOX, "water the beds\n  ❯", "", []),  # a prompt pasted last
    ("claude", BOX, "", None, ["/rename Garden beds"]),  # a menu opened as it was typed: no Enter
    ("claude", BOX, "", "/rename Garden\n  beds too", ["/rename Garden beds"]),  # typed over
    ("claude", BOX, "", "/rename Gardenbeds", ["/rename Garden beds"]),
])
def test_a_title_goes_out_alone_in_its_own_sessions_empty_box(
        client, monkeypatch, harness, box, before, after, sent):
    calls, asked = [], []
    session = SimpleNamespace(harness=harness, session_id="s1", root=None, pid=5)
    monkeypatch.setattr(tmux, "proc_stat", lambda p: ["S", "1", "7", "1", "1", "7"])
    monkeypatch.setattr(server, "_pane_session", lambda *a: (asked.append(a), session, None))
    monkeypatch.setattr(server.expunge, "codex_names", lambda root: {"s1": "Garden beds"})
    monkeypatch.setattr(tmux, "pane_pid", lambda p: "1234")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda p: False)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: f"{tmux.VISIBLE_SCREEN}\n" + (
        box.format(before) if not calls else MENU if after is None else box.format(after)))
    monkeypatch.setattr(tmux, "_run", typed(calls.append))
    response = client.post("/api/panes/%1/send", json={
        "keys": "/rename Garden beds", "birth": "1234", "session": "s1"})
    assert (response.status_code, calls) == (200 if "Enter" in sent else 409, sent)
    assert asked == [("%1", "1234", "s1")]  # it, not the session on screen now, was reported on


@pytest.mark.parametrize("asks", [False, True])  # stopped by ^Z, or a text question came
def test_an_agent_stopped_or_asking_as_the_title_is_typed_gets_no_enter(
        client, monkeypatch, asks):
    calls = []
    session = SimpleNamespace(harness="claude", session_id="s1", root=None, pid=5)
    monkeypatch.setattr(server, "_pane_session", lambda *a: (None, session, None))
    monkeypatch.setattr(server, "_card", lambda _: ASKS if calls and asks else {"activity": "idle"})
    monkeypatch.setattr(tmux, "proc_stat", lambda p: [*"S1711", "8" if calls and not asks else "7"])
    monkeypatch.setattr(tmux, "pane_pid", lambda p: "1234")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda p: False)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: BOX.format(*calls or [""]))
    monkeypatch.setattr(tmux, "_run", typed(calls.append))
    response = client.post("/api/panes/%1/send", json={
        "keys": "/rename Garden beds", "birth": "1234", "session": "s1"})
    assert (response.status_code, calls) == (409, ["/rename Garden beds"])
    assert isinstance(response.json()["detail"], str)  # typed: not held for a retry


ASKS = {"activity": "waiting", "waiting_on": "user"}


@pytest.mark.parametrize(("group", "names", "card", "why"), [
    ("7", {"s2": "Garden beds"}, {}, "Another Codex session"),
    ("8", {}, {}, "Its input box has uns"),  # stopped by ^Z: the old box is above a shell prompt
    # A text question, its box empty; one being confirmed; a pane not read since a restart.
    *(("7", {}, card, "It is asking somethin") for card in (
        ASKS, {"activity": "running", "unconfirmed": "Which bed?"}, {"activity": "unknown"})),
])
def test_a_title_another_session_has_or_a_stopped_or_asking_agent_is_refused(
        client, monkeypatch, group, names, card, why):
    monkeypatch.setattr(server, "_card", lambda _: card)
    session = SimpleNamespace(harness="codex", session_id="s1", root=None, pid=5)
    monkeypatch.setattr(tmux, "proc_stat", lambda p: ["S", "1", "7", "1", "1", group])
    monkeypatch.setattr(server, "_pane_session", lambda *a: (None, session, None))
    monkeypatch.setattr(server.expunge, "codex_names", lambda root: names)
    monkeypatch.setattr(tmux, "pane_pid", lambda p: "1234")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda p: False)
    monkeypatch.setattr(tmux, "capture_pane", lambda *a, **k: CODEX_BOX.format(""))
    monkeypatch.setattr(tmux, "_run", lambda *a: pytest.fail("typed into the pane"))
    response = client.post("/api/panes/%1/send", json={
        "keys": "/rename Garden beds", "birth": "1234", "session": "s1"})
    detail = response.json()["detail"]
    held = isinstance(detail, dict) and detail.pop("held") == "question"  # the phone retries
    message = detail["message"] if held else detail
    assert (response.status_code, message[:21], held) == (409, why, why.startswith("It is"))


def test_concurrent_sender_cannot_split_a_composer(monkeypatch):
    events = []
    image_started, release_image, contender_started = (threading.Event() for _ in range(3))
    monkeypatch.setattr(tmux, "_run", typed(events.append))

    def image(*args):
        image_started.set()
        assert release_image.wait(3)
        events.append("IMAGE")

    monkeypatch.setattr(server, "_deliver_image", image)
    errors = []

    def compose():
        try:
            server._deliver_composer("%1", "1234", ["before", (b"png", "/tmp/x"), "after"])
        except Exception as error:  # noqa: BLE001 - assert thread failures on the main thread
            errors.append(error)

    def contender():
        contender_started.set()
        tmux.send_keys("%1", "other")

    first = threading.Thread(target=compose)
    second = threading.Thread(target=contender)
    first.start()
    try:
        assert image_started.wait(3)
        second.start()
        assert contender_started.wait(3)
        assert events == ["before"]
    finally:
        release_image.set()
        first.join(3)
        if second.ident is not None:
            second.join(3)
    assert not errors
    assert not first.is_alive() and not second.is_alive()
    assert events == ["before", "IMAGE", "after", "Enter", "other", "Enter"]


@pytest.mark.parametrize("error", [
    RuntimeError("clipboard failed"), tmux.PasswordPromptError(tmux.AT_PASSWORD)])
def test_a_failed_draft_says_whether_any_of_it_was_typed(client, monkeypatch, events, error):
    """By what reached the pane, not by the error: a password refusal can follow a segment,
    as when the text just typed reads as a prompt. No Enter goes either way."""
    def fail(*args):
        raise error

    monkeypatch.setattr(server, "_deliver_image", fail)
    image = ("file", ("test.png", b"image", "image/png"))
    partial = client.post("/api/panes/%1/compose", files=[("text", (None, "before")), image])
    assert partial.status_code == 409 and partial.json()["detail"]["typed"] is True
    assert events == ["before"]
    del error.typed
    if isinstance(error, tmux.PaneChangedError):
        refused = client.post("/api/panes/%1/compose", files=[("text", (None, "")), image])
        assert refused.json()["detail"] == {"message": tmux.AT_PASSWORD, "typed": False}
    else:  # the first segment's own failure can't tell
        with pytest.raises(RuntimeError):
            client.post("/api/panes/%1/compose", files=[image])
    assert events == ["before"]


@pytest.mark.parametrize("endpoint", ["image", "compose"])
def test_staging_failure_is_audited(client, monkeypatch, endpoint):
    from fastapi import HTTPException

    audits = []
    monkeypatch.setattr(server, "_audit", lambda *a, **kw: audits.append(kw))

    def refused(*args):
        raise HTTPException(500, "unsafe staging directory")

    monkeypatch.setattr(server, "_stage_file", refused)
    response = client.post(f"/api/panes/%1/{endpoint}",
                           files=[("file", ("test.png", b"image", "image/png"))])
    assert response.status_code == 500
    assert len(audits) == 1
    assert audits[0]["outcome"].startswith("error:")


def test_unknown_composer_pane_is_audited(client, monkeypatch):
    audits = []
    monkeypatch.setattr(server, "_audit", lambda *a, **kw: audits.append(kw))
    monkeypatch.setattr(tmux, "find_pane", lambda p: None)
    response = client.post("/api/panes/%404/compose", files=[("text", (None, "draft"))])
    assert response.status_code == 404
    assert len(audits) == 1
    assert "pane not found" in audits[0]["outcome"]


def test_standalone_image_rejects_recycled_pane_after_upload(client, monkeypatch):
    events = []
    monkeypatch.setattr(tmux, "pane_pid", lambda p: "replacement")
    monkeypatch.setattr(tmux, "_run", lambda args: events.append(args))
    response = client.post("/api/panes/%1/image",
                           files=[("file", ("test.png", b"image", "image/png"))])
    assert response.status_code == 409
    assert events == []


def test_composer_image_keeps_original_identity(monkeypatch):
    events = []
    pids = iter(["1234", "1234", "replacement"])
    monkeypatch.setattr(tmux, "pane_pid", lambda p: next(pids))
    monkeypatch.setattr(tmux, "_run", lambda args: events.append(args))
    with pytest.raises(tmux.PaneChangedError):
        server._deliver_composer("%1", "1234", [(b"image", "/tmp/test.png")])
    assert events == []


def test_chat_forwarding_uses_the_endpoints_delivery(client, monkeypatch):
    """The endpoint and Live Chat's send_image_to_pane share server.attach_image, so both
    stage and deliver the same way and bind to the pid they were given."""
    import asyncio

    calls = []
    monkeypatch.setattr(server, "_deliver_image", lambda *a: calls.append(a) or "path")
    path, mode = asyncio.run(server.attach_image("%1", "1234", b"image", "image/png"))
    assert mode == "path" and calls == [("%1", b"image", path, "1234")]
    response = client.post("/api/panes/%1/image",
                           files=[("file", ("test.png", b"image", "image/png"))])
    assert response.json()["mode"] == "path" and calls[1][3] == "1234"


def test_captioned_image_is_one_draft_under_one_lock(monkeypatch, events):
    """What the chat tool sends: image, caption and Enter share one pane transaction."""
    import asyncio

    monkeypatch.setattr(server, "_stage_file", lambda data, mime: "/tmp/x")
    monkeypatch.setattr(server, "_deliver_image", lambda *a: events.append("IMAGE") or "path")
    monkeypatch.setattr(tmux, "pane_pid", lambda p: "1234")
    _, mode = asyncio.run(server.attach_image("%1", "1234", b"i", "image/png", "caption"))
    assert mode == "path" and events == ["IMAGE", "caption", "Enter"]


def test_caption_is_not_typed_into_a_pane_recycled_after_the_image(monkeypatch, events):
    pid = ["1234"]
    monkeypatch.setattr(tmux, "pane_pid", lambda p: pid[0])

    def image(*args):
        pid[0] = "replacement"  # the approved process exits right after the paste

    monkeypatch.setattr(server, "_deliver_image", image)
    with pytest.raises(tmux.PaneChangedError):
        server._deliver_composer("%1", "1234", [(b"i", "/tmp/x"), "caption"])
    assert events == []
