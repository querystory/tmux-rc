import asyncio
import json
import os
import queue
import shutil
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from py_vapid import Vapid
from pydantic import ValidationError

from openbus import push
from openbus.classify import _widget_text, question_rows
from openbus.push import typed_held  # the real one: conftest stubs push.typed_held
from openbus.watcher import Watcher as RealWatcher
from openbus.watcher import _fingerprint, _turn


def box(command):
    """Claude Code's permission box over `command`, as capture_pane returns it."""
    return f"{'─' * 40}\n Bash command\n\n   {command}\n\n Proceed?\n ❯ 1. Yes\n   2. No\n"


@pytest.fixture(autouse=True)
def _screen(monkeypatch):
    """What the pane shows when an answer's guard captures it: by default the screen every
    test state was parsed from. Set `[0]` to advance it from the keyboard."""
    screen = [box("ls")]
    monkeypatch.setattr(push.tmux, "capture_pane", lambda _pane, **_kw: screen[0])
    return screen


class Watcher:
    use_llm = False
    frame_fp = RealWatcher.frame_fp  # the real frame: normalized screen + question rows

    def __init__(self):
        self.states = []
        self.births = {"%1": "123"}
        self.reparsed = []
        self.stale = False
        self.parse_valid = True
        self.input_generations = {}

    def is_stale(self):
        return self.stale

    def booted(self):
        return True

    def nudge(self):  # /api/state's long-poll told of news (a page landed)
        self.nudged = getattr(self, "nudged", 0) + 1

    def pane_birth(self, pane_id):
        return self.births.get(pane_id)

    def pane_parse_valid(self, pane_id):
        return self.parse_valid

    def pane_input_generation(self, pane_id):
        return self.input_generations.get(pane_id, 0)

    def request_reparse(self, pane_id):
        self.reparsed.append(pane_id)

    def invalidate_input_actions(self, pane_id):
        self.input_generations[pane_id] = self.pane_input_generation(pane_id) + 1

    def consume_answer(self, pane_id, _screen, _frame):
        self.invalidate_input_actions(pane_id)

    def note_input(self, pane_id):
        self.invalidate_input_actions(pane_id)
        self.request_reparse(pane_id)


class Sender:
    def __init__(self, available=True):
        self.payloads = []
        self.available = available

    def send(self, payload):
        if not self.available:
            return False
        self.payloads.append(payload)
        return True

    def close(self):
        pass


def held(command="ls", **fields):
    """A held approval menu with its widget rows (read off box(command), as classify reads
    them) and restatement."""
    return {"prompt": "Proceed?", "answer_style": "menu",
            "context": _widget_text("Proceed?", box(command)),
            "options": ["Yes", "No"], "ask": "List the files?", **fields}


def waiting(question=None, screen=box("ls")):
    state = {
        "pane_id": "%1", "label": "Build", "activity": "waiting",
        "waiting_on": "user", "headline": "Approval needed", "birth": "123",
        "frame": Watcher().frame_fp(screen, question),
        "turn": str(question),  # the watcher always names one; here each ask is its own
    }
    if question is not None:
        state["question"] = question
    return state


def manager(tmp_path, watcher, clock):
    sender = Sender()
    value = push.PushManager(
        watcher, push.PushStore(tmp_path / "push.json"), clock=lambda: clock[0], sender=sender,
    )
    return value, sender


def subscription(endpoint="https://web.push.apple.com/Q1/example"):
    return {"endpoint": endpoint, "keys": {
        "p256dh": push._b64(b"\x04" + b"p" * 64),
        "auth": push._b64(b"a" * 16),
    }}


def test_store_is_owner_only_atomic_and_upserts(tmp_path: Path):
    store = push.PushStore(tmp_path / "state" / "push.json")
    private, public = store.keys()
    assert public
    assert Vapid.from_string(private).public_key is not None
    assert store.path.stat().st_mode & 0o777 == 0o600
    subscription = {"endpoint": "https://push.example/one", "keys": {"p256dh": "p", "auth": "a"}}
    store.upsert(subscription)
    store.upsert(subscription)
    assert store.subscriptions() == [subscription]
    assert json.loads(store.path.read_text())["subscriptions"] == [subscription]


def test_store_prunes_malformed_persisted_subscriptions(tmp_path: Path):
    store = push.PushStore(tmp_path / "push.json")
    private, public = store.keys()
    valid = subscription()
    store.path.write_text(json.dumps({
        "private_key": private, "public_key": public,
        "subscriptions": [valid, {"endpoint": "https://127.0.0.1/internal", "keys": {}}],
    }))
    reloaded = push.PushStore(store.path)
    assert reloaded.subscriptions() == [valid]
    assert json.loads(store.path.read_text())["subscriptions"] == [valid]


def test_sender_rejects_work_after_shutdown():
    class Store:
        @staticmethod
        def subscriptions():
            return [{"endpoint": "https://web.push.apple.com/example"}]

    sender = push.PushSender(Store())
    sender.close()
    assert not sender.send({"title": "late"})


def test_sender_does_not_evict_already_accepted_work_when_full():
    class Store:
        @staticmethod
        def subscriptions():
            return [subscription()]

    sender = push.PushSender.__new__(push.PushSender)
    sender.store = Store()
    sender._queue = queue.Queue(maxsize=1)
    sender._state_lock = threading.Lock()
    sender._closed = False
    first = {"title": "first"}
    assert sender.send(first)
    assert not sender.send({"title": "second"})
    assert sender._queue.get_nowait() == first


def test_sender_delivers_to_devices_in_parallel(monkeypatch):
    subscriptions = [
        subscription("https://web.push.apple.com/Q1/one"),
        subscription("https://web.push.apple.com/Q1/two"),
    ]

    class Store:
        @staticmethod
        def subscriptions():
            return subscriptions

        @staticmethod
        def keys():
            return push._new_keys()[0], "unused"

        @staticmethod
        def remove(_endpoint):
            return False

    barrier = threading.Barrier(2)
    delivered = []
    done = threading.Event()

    def webpush(**kwargs):
        barrier.wait(timeout=2)
        delivered.append(kwargs["subscription_info"]["endpoint"])
        if len(delivered) == 2:
            done.set()

    monkeypatch.setattr(push, "webpush", webpush)
    sender = push.PushSender(Store())
    assert sender.send({"title": "parallel"})
    assert done.wait(3)
    sender.close()
    assert sorted(delivered) == sorted(item["endpoint"] for item in subscriptions)


@pytest.mark.parametrize("override", [None, "mailto:operator@example.com"])
def test_sender_vapid_contact_default_and_override(monkeypatch, override):
    monkeypatch.delenv("TMUXRC_PUSH_SUBJECT", raising=False)
    if override is not None:
        monkeypatch.setenv("TMUXRC_PUSH_SUBJECT", override)
    sent = []
    monkeypatch.setattr(push, "webpush", lambda **kwargs: sent.append(kwargs))
    sender = object.__new__(push.PushSender)
    sender._deliver(subscription(), {"title": "Question"}, "test-key")
    assert len(sent) == 1
    assert sent[0]["vapid_claims"]["sub"] == (override or "mailto:tmux-rc@openbus.io")


def test_apple_devices_get_a_declarative_push_that_ios_opens_itself(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(push, "webpush", lambda **kwargs: sent.append(
        (kwargs["subscription_info"]["endpoint"], json.loads(kwargs["data"]))))
    manager = push.PushManager.__new__(push.PushManager)
    manager.store = push.PushStore(tmp_path / "push.json")
    manager.subscribe(subscription(), "https://app.example.org")
    manager.subscribe(subscription("https://fcm.googleapis.com/fcm/send/x"), "https://app.example.org")
    manager.subscribe(subscription("https://web.push.apple.com/Q2/no-origin"))
    payload = {"title": "Question", "body": "Ship it?", "tag": "block:%7", "url": "/m#pane=%257",
               "actions": [{"action": "answer:0", "title": "Yes"}], "nonce": "n"}
    sender = object.__new__(push.PushSender)
    for item in manager.store.subscriptions():
        sender._deliver(item, payload, "test-key")
        sender._deliver(item, {**payload, "chat": "card"}, "test-key")
    declarative = {"web_push": 8030, "notification": {
        "title": "Question", "body": "Ship it?", "tag": "block:%7", "silent": False,
        "navigate": "https://app.example.org/m#pane=%257"}}
    assert sent == [(subscription()["endpoint"], declarative),
                    (subscription()["endpoint"], {**payload, "chat": "card"})] + [
        (endpoint, body) for endpoint in ("https://fcm.googleapis.com/fcm/send/x",
                                          "https://web.push.apple.com/Q2/no-origin")
        for body in (payload, {**payload, "chat": "card"})]


def test_a_quiet_button_refresh_skips_apple_devices(monkeypatch):
    """Safari shows no buttons to refresh, and an iPhone banners every push it gets, so a
    held ask's quiet re-sends (one per reworded read) reached it as the same ask over and
    over. They go only to devices that show buttons."""
    sent = []
    monkeypatch.setattr(push, "webpush", lambda **kwargs: sent.append(
        kwargs["subscription_info"]["endpoint"]))
    sender = object.__new__(push.PushSender)
    payload = {"title": "Question", "body": "Water the ferns?", "tag": "block:%7",
               "url": "/m#pane=%257", "actions": [{"action": "answer:0", "title": "Yes"}]}
    for silent in (False, True, True):
        for item in (subscription(), subscription("https://fcm.googleapis.com/fcm/send/x")):
            sender._deliver({**item, "origin": "https://app.example.org"},
                            {**payload, "silent": silent}, "test-key")
    assert sent == [subscription()["endpoint"]] + ["https://fcm.googleapis.com/fcm/send/x"] * 3


def test_option_mapping_matches_card_semantics():
    question = {"answer_style": "menu", "options": ["Yes", "No"]}
    assert push.option_keys(question, 0) == "1"
    assert push.option_keys(question, 1) == "2"
    assert push.option_keys({"answer_style": "menu", "options": ["Retry", "Abort"]}, 1) == "2"
    months = {"answer_style": "menu", "options": [f"M{i}" for i in range(12)]}
    assert push.option_keys(months, 8) == "9"
    with pytest.raises(ValueError, match="past 9"):
        push.option_keys(months, 9)
    question = {"answer_style": "menu", "options": ["Alpha", "Other", "Beta"], "free_text": 1}
    assert push.renderable_options(question) == [(0, "Alpha"), (2, "Beta")]
    assert push.option_keys(question, 2) == "3"
    question = {"answer_style": "text", "options": ["Ship it"]}
    assert push.option_keys(question, 0) == "Ship it"
    question = {"answer_style": "key", "options": ["Retry", "Fork"], "keys": ["r", "f"]}
    assert push.option_keys(question, 0) == "r"
    assert push.typed(question, "r")
    question = {"answer_style": "key", "options": ["Approve"], "keys": ["C-k"]}
    assert push.option_keys(question, 0) == "C-k"
    assert not push.typed(question, "C-k")
    assert push.typed({"answer_style": "text"}, "C-k")  # a reply is typed, whatever it says
    with pytest.raises(ValueError, match="app"):
        push.option_keys({"answer_style": "cursor", "options": ["row"]}, 0)
    question = {"answer_style": "text", "options": ["  ", "Ship it"]}
    assert push.renderable_options(question) == [(1, "Ship it")]
    with pytest.raises(ValueError, match="available"):
        push.option_keys(question, 0)


def test_answer_schema_accepts_large_valid_option_indices():
    from openbus.server import PushAnswerBody

    assert PushAnswerBody(nonce="n" * 24, option_index=101).option_index == 101


def test_subscription_schema_bounds_and_forbids_extra_key_material():
    from openbus.server import PushSubscriptionBody

    value = subscription()
    value["expirationTime"] = None
    parsed = PushSubscriptionBody(**value)
    assert parsed.endpoint == value["endpoint"] and parsed.expiration_time is None
    value["keys"]["junk"] = "x" * 10_000
    with pytest.raises(ValidationError):
        PushSubscriptionBody(**value)
    value = subscription()
    value["endpoint"] = "x" * 4097
    with pytest.raises(ValidationError):
        PushSubscriptionBody(**value)


def test_contract_includes_nonrendered_options_that_change_menu_mapping():
    pane = waiting({"prompt": "Proceed?", "answer_style": "menu", "options": ["Yes", "No"]})
    before = push.contract(pane, "123")[0]
    pane["question"]["options"].append("Other")
    with_option = push.contract(pane, "123")[0]
    assert with_option != before
    pane["question"]["context"] = "Bash command — rm -rf build"
    assert push.contract(pane, "123")[0] != with_option
    with_option = push.contract(pane, "123")[0]
    pane["question"]["ask"] = "The agent wants to delete build/. Continue?"
    assert push.contract(pane, "123")[0] != with_option
    with_option = push.contract(pane, "123")[0]
    pane["activity"] = "running"
    assert push.contract(pane, "123")[0] != with_option
    with_option = push.contract(pane, "123")[0]
    pane["question"]["items"] = ["1. Prune old images."]
    assert push.contract(pane, "123")[0] != with_option
    with_option = push.contract(pane, "123")[0]
    pane["question"]["subject"] = "Ways to free disk:"
    assert push.contract(pane, "123")[0] != with_option
    key = waiting({"prompt": "Press R.", "answer_style": "key", "options": ["Retry"],
                   "keys": ["r"]})
    before = push.contract(key, "123")[0]
    key["question"]["keys"] = ["R"]
    assert push.contract(key, "123")[0] != before


def test_body_shows_the_rows_a_question_names(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting({"prompt": "Do 1 now?", "answer_style": "text",
                               "options": ["Yes", "No"], "items": ["1. Prune old images."],
                               "subject": "Ways to free disk:"})]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert sender.payloads[0]["body"] == "Do 1 now?\nWays to free disk:\n1. Prune old images."
    assert [a["title"] for a in sender.payloads[0]["actions"]] == ["Yes", "No"]
    # A subject the body cannot fit is left out; the rows still fit, so the buttons stay.
    watcher.states = [waiting({"prompt": "Do 1-3 now?", "answer_style": "text",
                               "options": ["Yes", "No"], "subject": "y" * 60,
                               "items": [f"{n}. " + "x" * 115 for n in range(1, 4)]})]
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert "y" not in sender.payloads[1]["body"] and sender.payloads[1]["nonce"]
    # Rows the body cannot fit would be approved unseen: the notification only opens the app.
    watcher.states = [waiting({"prompt": "Do 1-4 now?", "answer_style": "text",
                               "options": ["Yes", "No"],
                               "items": [f"{n}. " + "x" * 115 for n in range(1, 5)]})]
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert sender.payloads[2]["actions"] == [] and sender.payloads[2]["nonce"] is None
    # Raw model fields are unvalidated: a numeric headline still notifies, as text.
    watcher.states = [{**waiting(), "headline": 42}]
    clock[0] += push.RATE_WINDOW_SECONDS  # past the per-pane cap
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert sender.payloads[3]["body"] == "42"


def test_subscription_only_accepts_known_push_relays(tmp_path):
    watcher = Watcher()
    service, _ = manager(tmp_path, watcher, [100.0])
    value = subscription("https://127.0.0.1/internal")
    with pytest.raises(ValueError, match="invalid"):
        service.subscribe(value)
    value["endpoint"] = "https://web.push.apple.com/Q1/example"
    service.subscribe(value)
    assert service.store.subscriptions() == [value]
    value["keys"]["auth"] = "not-base64!"
    with pytest.raises(ValueError, match="invalid"):
        service.subscribe(value)


def test_subscription_store_is_bounded(tmp_path):
    watcher = Watcher()
    service, _ = manager(tmp_path, watcher, [100.0])
    for index in range(push.MAX_SUBSCRIPTIONS + 3):
        service.subscribe(subscription(f"https://web.push.apple.com/Q1/{index}"))
    saved = service.store.subscriptions()
    assert len(saved) == push.MAX_SUBSCRIPTIONS
    assert saved[0]["endpoint"].endswith("/3")


def test_wait_settles_then_notifies_once_and_can_notify_after_clear(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)

    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    service.evaluate()
    assert len(sender.payloads) == 1
    assert sender.payloads[0]["body"] == "List the files?"
    assert sender.payloads[0]["url"] == "/m#pane=%251&from=push"
    assert [a["title"] for a in sender.payloads[0]["actions"]] == ["Yes", "No"]

    watcher.states = []
    service.evaluate()
    # No widget rows: nothing tells this ask from the next identical one, so no actions.
    watcher.states = [waiting({"prompt": "Proceed?", "answer_style": "menu",
                               "options": ["Yes", "No"]})]
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert len(sender.payloads) == 2
    assert sender.payloads[1]["actions"] == [] and sender.payloads[1]["nonce"] is None
    # Nor for an approval whose restatement failed (retried later): it would be approved
    # blind. A numbered choice that is no approval needs none and keeps its actions.
    for question, titles in ((held(ask=None), []), (held(
            ask=None, prompt="Deploy to?", options=["Staging", "Prod"]), ["Staging", "Prod"])):
        watcher.states = []
        clock[0] += push.RATE_WINDOW_SECONDS
        service.evaluate()
        watcher.states = [waiting(question)]
        service.evaluate()
        clock[0] += push.SETTLE_SECONDS
        service.evaluate()
        assert len(sender.payloads) == 3 + (titles != [])
        assert [a["title"] for a in sender.payloads[-1]["actions"]] == titles


def test_input_generation_updates_are_atomic():
    from openbus.watcher import Watcher as RealWatcher

    watcher = RealWatcher(None, use_llm=False)
    start = watcher.pane_input_generation("%1")  # this run's base, not 0
    def increment():
        for _ in range(500):
            watcher.invalidate_input_actions("%1")

    workers = [threading.Thread(target=increment) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert watcher.pane_input_generation("%1") == start + 4000


def test_stale_watcher_suppresses_until_live_state_resumes(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting()]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    watcher.stale = True
    service.evaluate()
    assert sender.payloads == []
    watcher.stale = False
    service.evaluate()
    assert len(sender.payloads) == 1


def test_failed_pane_parse_suppresses_retained_question(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting()]
    watcher.parse_valid = False
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert sender.payloads == []
    watcher.parse_valid = True
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert len(sender.payloads) == 1


def test_missing_waiting_on_defaults_to_an_actionable_user_wait(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    pane = waiting()
    pane.pop("waiting_on")
    watcher.states = [pane]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert len(sender.payloads) == 1
    assert "compose" not in sender.payloads[0]["url"]


def test_free_text_question_deep_links_to_the_composer(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting({"prompt": "What should I do?", "answer_style": "text"})]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert sender.payloads[0]["url"].endswith("&compose=1")


def test_each_push_a_relay_took_is_logged_for_its_device(monkeypatch):
    """iOS brings a running home-screen app forward without opening a push's address: the
    app reads the pushes its own relay took (/api/push/sent), and none that failed to reach
    it, nor any chat (its tap is the worker's)."""
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from openbus import server

    one, two = (subscription(f"https://web.push.apple.com/Q1/{n}") for n in ("one", "two"))

    class Store:
        @staticmethod
        def subscriptions():
            return [one, two]

        @staticmethod
        def keys():
            return push._new_keys()[0], "unused"

        @staticmethod
        def remove(_endpoint):
            return False

    def webpush(**kwargs):
        if kwargs["subscription_info"] is two:
            raise push.WebPushException("relay down")

    monkeypatch.setattr(push, "webpush", webpush)
    sender = push.PushSender(Store())
    for payload in ({"title": "Q", "tag": "block:%1", "url": "/m#pane=%251&from=push"},
                    {"title": "Chat needs you", "tag": "chat", "url": "/m", "chat": "card"}):
        assert sender.send(payload)
    sender.close()  # drains the queue first
    monkeypatch.setitem(server.app.state._state, "push", SimpleNamespace(sender=sender))
    def ask(endpoint):
        return TestClient(server.app).post("/api/push/sent", json={"endpoint": endpoint}).json()
    answer = ask(one["endpoint"])
    took = [(d["tag"], d["url"]) for d in answer["sent"]]
    assert took == [("block:%1", "/m#pane=%251&from=push")]
    assert abs(answer["now"] - answer["sent"][0]["at"]) < 60_000  # one clock, in ms
    assert ask(two["endpoint"])["sent"] == []  # its relay never took it


def test_cursor_question_never_focuses_the_text_composer(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting({"prompt": "Choose a row", "answer_style": "cursor",
                               "options": []})]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert "compose" not in sender.payloads[0]["url"]


def test_a_wait_is_not_marked_notified_before_any_device_is_subscribed(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting()]
    sender = Sender(available=False)
    service = push.PushManager(
        watcher, push.PushStore(tmp_path / "push.json"),
        clock=lambda: clock[0], sender=sender,
    )
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert sender.payloads == []

    sender.available = True
    service.evaluate()
    assert len(sender.payloads) == 1


def test_expired_rate_buckets_are_pruned(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    service, _ = manager(tmp_path, watcher, clock)
    service._rates[("%old", "1")].append(clock[0])
    clock[0] += push.RATE_WINDOW_SECONDS
    service.evaluate()
    assert service._rates == {}


def test_action_nonce_is_one_shot_and_bound_to_live_contract(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)
    sent = []
    def send(pane, keys, **kwargs):
        kwargs.pop("guard")()
        sent.append((pane, keys, kwargs))

    monkeypatch.setattr(push.tmux, "send_keys", send)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    nonce = sender.payloads[0]["nonce"]

    assert service.answer(nonce, 0) == ("%1", "1")
    # No Enter: the menu commits on "1", so an Enter would answer whatever comes next.
    assert sent == [("%1", "1", {
        "enter": False, "literal": True, "expected_pid": "123",
    })]
    assert watcher.reparsed == ["%1"]
    with pytest.raises(ValueError, match="already used"):
        service.answer(nonce, 0)


def test_key_notice_action_sends_its_own_key_without_enter(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting({"prompt": "Close it there and press R to continue here.",
                               "answer_style": "key", "options": ["Retry", "Fork"],
                               "keys": ["r", "f"]})]
    service, sender = manager(tmp_path, watcher, clock)
    sent = []
    def send(pane, keys, **kwargs):
        kwargs.pop("guard")()
        sent.append((pane, keys, kwargs))

    monkeypatch.setattr(push.tmux, "send_keys", send)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert service.answer(sender.payloads[0]["nonce"], 1) == ("%1", "f")
    assert sent == [("%1", "f", {"enter": False, "literal": True, "expected_pid": "123"})]


def test_key_notice_chord_only_opens_the_app(tmp_path):
    """A chord approves a command the notification never names, so it offers no action;
    a one-letter key beside it still does, however many chords come first."""
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting({"prompt": "worker needs approval for Bash",
                               "answer_style": "key",
                               "options": ["Approve", "Manage", "Retry"],
                               "keys": ["C-k", "M-j", "r"]})]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    assert [a["action"] for a in sender.payloads[0]["actions"]] == ["answer:2"]


def test_action_refuses_a_screen_advanced_from_the_keyboard(tmp_path, monkeypatch, _screen):
    """Keyboard input never reaches the input generation: until the new frame's parse is
    published, only a fresh capture shows the notification's question is gone."""
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)
    sent = []
    def send(_pane, keys, **kwargs):
        kwargs["guard"]()
        sent.append(keys)

    monkeypatch.setattr(push.tmux, "send_keys", send)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    _screen[0] = box("rm -rf build")
    with pytest.raises(ValueError, match="changed"):
        service.answer(sender.payloads[0]["nonce"], 0)
    assert sent == []
    assert watcher.reparsed == ["%1"]  # refused, but the card still gets a fresh read


def test_nonce_takes_its_generation_from_the_question_s_snapshot(tmp_path, monkeypatch):
    """Input landing after the question was parsed but before its reparse is published
    must not mint a nonce that vouches for the stale question."""
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]  # parsed at input generation 0
    service, sender = manager(tmp_path, watcher, clock)
    monkeypatch.setattr(push.tmux, "send_keys", lambda *_a, **kw: kw["guard"]())
    watcher.invalidate_input_actions("%1")
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    with pytest.raises(ValueError, match="newer input"):
        service.answer(sender.payloads[0]["nonce"], 0)


def test_action_rejects_stale_watcher_state_and_consumes_nonce(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    nonce = sender.payloads[0]["nonce"]
    watcher.stale = True

    with pytest.raises(ValueError, match="temporarily unavailable"):
        service.answer(nonce, 0)
    with pytest.raises(ValueError, match="already used"):
        service.answer(nonce, 0)


def test_action_rejects_a_retained_question_after_parse_failure(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    nonce = sender.payloads[0]["nonce"]
    watcher.parse_valid = False

    with pytest.raises(ValueError, match="temporarily unavailable"):
        service.answer(nonce, 0)
    with pytest.raises(ValueError, match="already used"):
        service.answer(nonce, 0)


def test_other_pane_input_invalidates_an_outstanding_action(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    nonce = sender.payloads[0]["nonce"]
    watcher.note_input("%1")

    with pytest.raises(ValueError, match="newer input"):
        service.answer(nonce, 0)
    with pytest.raises(ValueError, match="already used"):
        service.answer(nonce, 0)


def test_concurrent_valid_nonces_cannot_both_submit(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    nonce = sender.payloads[0]["nonce"]
    duplicate = "duplicate-notification-nonce"
    service._nonces[duplicate] = dict(service._nonces[nonce])
    send_lock = threading.Lock()
    sent = []

    def send(_pane, keys, **kwargs):
        with send_lock:
            kwargs["guard"]()
            sent.append(keys)

    monkeypatch.setattr(push.tmux, "send_keys", send)
    results = []

    def answer(value):
        try:
            results.append(service.answer(value, 0))
        except ValueError as error:
            results.append(str(error))

    workers = [threading.Thread(target=answer, args=(value,))
               for value in (nonce, duplicate)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert sent == ["1"]
    assert len([result for result in results if result == ("%1", "1")]) == 1
    assert any("newer input" in str(result) for result in results)


def test_action_rejects_a_reordered_question_and_consumes_nonce(tmp_path, monkeypatch):
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting({"prompt": "Choose", "answer_style": "text",
                               "options": ["Alpha", "Beta"]})]
    service, sender = manager(tmp_path, watcher, clock)
    monkeypatch.setattr(push.tmux, "pane_pid", lambda _pane: "123")
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()
    nonce = sender.payloads[0]["nonce"]
    watcher.states[0]["question"]["options"].reverse()

    with pytest.raises(ValueError, match="changed"):
        service.answer(nonce, 0)
    with pytest.raises(ValueError, match="already used"):
        service.answer(nonce, 0)


def _send_app(monkeypatch, watcher):
    """/send and /api/state over `watcher`'s pane %1: (tap(token), token(), sent keys)."""
    from fastapi.testclient import TestClient

    from openbus import server
    from openbus.tmux import Pane

    watcher.state_version, watcher.booted = lambda: 1, lambda: True
    watcher.tmux_running = True  # read by /api/state once the start-tmux PR lands
    watcher.note_deck_poll = lambda: None
    monkeypatch.setattr(server.tmux, "list_panes", lambda: [
        Pane("work", "0", "Build", "0", "%1", "node", "t", "/x")])
    monkeypatch.setattr(server.tmux, "prefix_key", lambda: "C-b")
    sent = []
    def send(_pane, keys, **kwargs):
        assert kwargs["expected_pid"] == "123"  # bound to the incarnation the token names
        kwargs["guard"]()
        sent.append(keys)

    monkeypatch.setattr(server.tmux, "send_keys", send)
    monkeypatch.setitem(server.app.state._state, "watcher", watcher)
    client = TestClient(server.app)
    def tap(token, keys="1"):
        body = {"keys": keys, "enter": False, "literal": len(keys) == 1, "question": token}
        return client.post("/api/panes/%1/send", json=body)
    def token():
        return client.get("/api/state").json()["panes"][0]["question"]["fp"]
    return tap, token, sent


def test_send_refuses_a_menu_answer_tapped_on_a_different_question(monkeypatch, _screen):
    """A digit names a row, not an ask: the "1" tapped on prompt A must not approve the
    prompt B that replaced it. /send checks the token the card was rendered with."""
    watcher = Watcher()
    a = waiting(held("mkdir s1"), box("mkdir s1"))
    stale = f"{push.contract(a, '123')[0]}:0:{a['frame']}"
    # B is held now, parsed at input generation 0.
    watcher.states = [waiting(held("sleep 10s"), box("sleep 10s"))]
    _screen[0] = box("sleep 10s")
    tap, token, sent = _send_app(monkeypatch, watcher)

    response = tap(stale)
    assert response.status_code == 409
    assert "changed" in response.json()["detail"]
    assert sent == []
    # Advanced from the keyboard to C, its parse not yet published, so B's card would
    # approve C. The normalized screen cannot tell them apart (durations are normalized
    # out so a timer can't break it); the frame's verbatim widget rows can.
    _screen[0] = box("sleep 20s")
    assert _fingerprint(box("sleep 10s")) == _fingerprint(box("sleep 20s"))
    assert tap(token()).status_code == 409
    assert sent == []
    _screen[0] = box("sleep 10s")
    assert tap(token()).status_code == 200
    assert sent == ["1"]
    # Until a reparse reads the pane again the screen still shows the same question, but
    # the answer consumed its generation: neither a double tap nor a refetched card can
    # land a second digit on whatever the first one opened.
    assert tap(token()).status_code == 409
    assert sent == ["1"]


def test_a_chord_answers_with_the_token_beside_the_painted_frame(monkeypatch, _screen):
    """A chord approves a command its card never names, so it carries the token /live gave
    beside the frame the phone painted: a live view stalled on one command while the next
    ask's parse lands must not approve that next command with its fresh card's token."""
    from openbus import server

    def notice(command):
        return (f" ┃ worker needs approval for Bash\n ┃ ● Bash({command})\n"
                " ┃ ctrl+k approve · alt+j manage\n")

    question = {"prompt": "worker needs approval for Bash", "answer_style": "key",
                "options": ["Approve", "Manage"], "keys": ["C-k", "M-j"]}
    watcher = Watcher()
    watcher.states = [waiting(question, notice("git log -5"))]
    _screen[0] = notice("git log -5")
    tap, token, sent = _send_app(monkeypatch, watcher)
    # The frame and the screen a parse reads come from one capture (tmux.capture_live).
    monkeypatch.setattr(server.tmux, "capture_live", lambda _pane, *, marked: (
        "colored", 0, "80", _screen[0]))
    def shown():
        return server._live("%1")[3]
    painted = shown()
    assert painted == token()
    # The next command is up, its parse not yet landed: no token goes beside its frame.
    _screen[0] = notice("rm -rf build")
    assert shown() is None
    # Parsed now, but the phone still paints git log: its token is refused, nothing sent.
    watcher.states = [waiting(question, notice("rm -rf build"))]
    response = tap(painted, "C-k")
    assert response.status_code == 409
    assert "changed" in response.json()["detail"]
    assert sent == []
    # The frame showing rm -rf build brings its own token, and that one approves.
    assert shown() == token() != painted
    assert tap(token(), "C-k").status_code == 200
    assert sent == ["C-k"]


def test_only_a_menu_question_carries_an_answer_token(monkeypatch, _screen):
    """No other answer sends one, and a token that changed on each reparse would re-enable
    an answered text card's buttons (app.js pendingAnswers) before its reply has landed."""
    watcher = Watcher()
    watcher.states = [waiting(held(answer_style="text"))]
    _, token, _ = _send_app(monkeypatch, watcher)
    with pytest.raises(KeyError):
        token()


def test_a_typed_question_holds_the_whole_screen():
    """Reply buttons are no dialog: an approval opening below them must change the frame,
    so a typed question (the default style) keeps the whole normalized screen."""
    typed = {"prompt": "Which bed?", "options": ["Roses", "Herbs"]}
    for question in (typed, {**typed, "answer_style": "text"}):
        assert question_rows(question, f"{'─' * 40}\nWhich bed?\n\nRoses\nHerbs\n") == ""


def test_a_prompt_ending_a_paragraph_frames_its_dialog():
    """The model quotes the question out of the paragraph it ends: the dialog's rows hold,
    so a timer ticking above its edge leaves the frame alone. With no edge, where the
    paragraph starts is unknown, so the context before the question still counts."""
    def screen(timer, done="Pruning", edge="─" * 40):
        return (f"✻ Baking… ({timer})\n{edge}\n {done} is done. What should I do?\n\n"
                " ❯ 1. Water the beds\n   2. Rest\n")

    question = {"prompt": "What should I do?", "answer_style": "menu",
                "options": ["Water the beds", "Rest"]}
    assert question_rows(question, screen("1m 12s")) == question_rows(question, screen("1m 13s"))
    assert question_rows(question, screen("1m", edge="")) != question_rows(
        question, screen("1m", "Weeding", edge=""))


def test_send_compares_a_menu_without_widget_rows_losslessly_too(monkeypatch, _screen):
    """A menu with no widget edge has no context, so its frame takes the viewport down to
    its last option verbatim: the command in the conversation above still counts."""
    def plain(command):
        return f"● Bash({command})\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n"

    question = {"prompt": "Do you want to proceed?", "answer_style": "menu",
                "options": ["Yes", "No"]}
    assert question_rows(question, plain("sleep 10s")).startswith("● Bash(sleep 10s)")
    watcher = Watcher()
    watcher.states = [waiting(question, plain("sleep 10s"))]
    _screen[0] = plain("sleep 20s")  # advanced from the keyboard, not yet reparsed
    tap, token, sent = _send_app(monkeypatch, watcher)
    assert _fingerprint(plain("sleep 10s")) == _fingerprint(plain("sleep 20s"))
    assert tap(token()).status_code == 409
    assert sent == []
    _screen[0] = plain("sleep 10s")
    assert tap(token()).status_code == 200
    assert sent == ["1"]


def test_send_ignores_output_streaming_above_the_menu_s_edge(monkeypatch, _screen):
    """Claude keeps working behind its own dialog ("Switch model?" mid-turn): new tool rows
    land above the ▔ edge after the parse, so a frame over the whole screen refused every
    tap until the turn ended. Only the dialog's own rows identify it."""
    def screen(above):
        return (f"● {above}\n✽ Hashing… (18s · ↓ 1.0k tokens)\n{'▔' * 40}\n Switch model?\n\n"
                " ❯ 1. Yes, switch to Opus 5.5\n   2. No, go back\n")

    question = {"prompt": "Switch model?", "answer_style": "menu",
                "options": ["Yes, switch to Opus 5.5", "No, go back"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("Searching related issues"))]
    _screen[0] = screen("Reading related issue 4640")  # streamed on; reparse not landed
    tap, token, sent = _send_app(monkeypatch, watcher)
    # A frame the screen no longer shows (a new menu drawn below) holds the whole screen.
    _screen[0] = screen("Searching related issues") + " Switch model?\n"
    assert tap(token()).status_code == 409
    _screen[0] = screen("Reading related issue 4640")
    assert tap(token()).status_code == 200
    assert sent == ["1"]


def test_send_refuses_a_digit_once_the_next_ask_user_question_is_up(monkeypatch, _screen):
    """AskUserQuestion rules off its last row, which reads the same in every picker: a
    digit tapped on the old card must not answer the question that replaced it."""
    def ask(question, a, b):
        return (f"{'─' * 9}\n {question}\n❯ 1. {a}\n  2. {b}\n{'─' * 9}\n"
                "  3. Chat about this\n\nEnter to select · Esc to cancel\n")

    question = {"prompt": "Keep the cache?", "answer_style": "menu", "options": ["Yes", "No"]}
    watcher = Watcher()
    watcher.states = [waiting(question, ask("Keep the cache?", "Yes", "No"))]
    _screen[0] = ask("Delete the backups?", "Delete", "Keep")  # answered at the desk
    tap, token, sent = _send_app(monkeypatch, watcher)
    assert tap(token()).status_code == 409
    assert sent == []


def test_send_binds_option_rows_and_the_snapshot_s_own_birth(monkeypatch, _screen):
    """Options that differ only in a duration are a different menu; a snapshot published
    for a pane id since recycled is a different pane."""
    def menu(a, b):
        return f"{'─' * 40}\n Pick a delay\n\n Wait how long?\n ❯ 1. Wait {a}\n   2. Wait {b}\n"

    question = {"prompt": "Wait how long?", "answer_style": "menu", "options": ["Wait 10s",
                "Wait 20s"], "context": _widget_text("Wait how long?", menu("10s", "20s"))}
    watcher = Watcher()
    watcher.states = [waiting(question, menu("10s", "20s"))]
    _screen[0] = menu("30s", "40s")  # advanced from the keyboard, not yet reparsed
    tap, token, sent = _send_app(monkeypatch, watcher)
    assert _fingerprint(menu("10s", "20s")) == _fingerprint(menu("30s", "40s"))
    assert tap(token()).status_code == 409
    _screen[0] = menu("10s", "20s")
    watcher.states = [{**waiting(question, menu("10s", "20s")), "birth": "99"}]  # old pane
    assert tap(token()).status_code == 409
    assert sent == []
    watcher.states = [waiting(question, menu("10s", "20s"))]
    assert tap(token()).status_code == 200
    assert sent == ["1"]


def test_an_input_attempt_reparses_only_after_its_delivery():
    """Bump, deliver, reparse, all in one synchronous call: run whole in a worker thread,
    so cancelling the request cannot reparse while the delivery is still typing."""
    from types import SimpleNamespace

    from openbus import server

    order = []
    def bump(_p):  # under the send lock, so no other sender claims in between
        order.append("bump" if push.tmux._pane_lock("%1")._is_owned() else "unlocked bump")
    watcher = SimpleNamespace(invalidate_input_actions=bump,
                              request_reparse=lambda _p: order.append("reparse"))
    def deliver(error=None):
        order.append("deliver")
        if error:
            raise error

    assert server._input_attempt("%1", deliver, watcher=watcher) is None
    # Bumped again after delivery, before the lock is released: a parse that read the
    # generation mid-send saw the old screen, and must not publish it as current for an
    # identical successor prompt.
    assert order == ["bump", "deliver", "bump", "reparse"]
    order.clear()
    with pytest.raises(RuntimeError):
        server._input_attempt("%1", deliver, RuntimeError("send-keys failed"), watcher=watcher)
    assert order == ["bump", "deliver", "bump", "reparse"]  # a failed delivery too


def test_a_typed_message_is_checked_under_the_send_lock_its_keys_go_in_under(monkeypatch):
    """No other send to the pane can take its lock from the check for choices until the keys
    are in. A hold, or a caller that stopped meanwhile, sends nothing and invalidates no
    answer buttons."""
    import asyncio
    import threading
    from types import SimpleNamespace

    from openbus import server

    lock, order, waiter, result = push.tmux._pane_lock("%1"), [], [], {}
    def free_elsewhere() -> bool:  # whether another thread could take the lock now
        free = []
        t = threading.Thread(target=lambda: free.append(
            lock.acquire(blocking=False) and (lock.release() or True)))
        t.start()
        t.join()
        return free[0]
    def check(_w, pane_id):
        order.append("unlocked check" if free_elsewhere() else "check")
        waiter.append(threading.Thread(target=lambda: push.tmux.before_send(
            pane_id, lambda: order.append("other send"))))
        waiter[-1].start()
        if result.get("stop"):
            result["stop"].set()
        return result.get("held")
    watcher = SimpleNamespace(invalidate_input_actions=lambda _p: order.append("bump"),
                              request_reparse=lambda _p: None)
    monkeypatch.setattr(push, "typed_held", check)
    def attempt(**kw):
        order.clear()
        try:
            server._input_attempt("%1", lambda: order.append("keys"), watcher=watcher,
                                  typed=True, **kw)
        finally:
            waiter[-1].join()
    attempt()
    assert order == ["check", "bump", "keys", "bump", "other send"]
    result["held"] = push.PICKS
    with pytest.raises(push.Held, match="choices"):
        attempt()
    assert order == ["check", "other send"]
    result.update(held=None, stop=threading.Event())
    with pytest.raises(asyncio.CancelledError):
        attempt(stop=result["stop"])
    assert order == ["check", "other send"]
    order.clear()  # stopped while it waited for the lock: not even checked
    with pytest.raises(asyncio.CancelledError):
        server._input_attempt("%1", lambda: order.append("keys"), watcher=watcher, typed=True,
                              stop=result["stop"])
    assert order == []


def test_chat_card_notifies_without_answer_actions(tmp_path: Path):
    """A chat proposal is approved in the app, never from the notification: no nonce, no
    actions, and the chat flag tells sw.js to bring the chat back rather than navigate."""
    value, sender = manager(tmp_path, Watcher(), [0.0])
    assert value.chat("p1", "Send to window 3: " + "x" * 500)
    (payload,) = sender.payloads
    assert payload["title"] == "Chat needs you" and payload["chat"] == "p1"  # its card
    assert payload["body"].startswith("Send to window 3: ") and len(payload["body"]) == 400
    assert payload["actions"] == [] and "nonce" not in payload


def test_a_pane_gone_at_the_claim_refuses_it_as_changed(tmp_path, monkeypatch):
    """The claim's own capture failing (the pane closed, tmux timed out) is a refusal like
    any other, a 409 at /send, not a 500 after nothing was sent."""
    clock = [100.0]
    watcher = Watcher()
    watcher.states = [waiting(held())]
    service, sender = manager(tmp_path, watcher, clock)
    monkeypatch.setattr(push.tmux, "send_keys", lambda *_a, **kw: kw["guard"]())
    service.evaluate()
    clock[0] += push.SETTLE_SECONDS
    service.evaluate()

    def gone(*_a, **_kw):
        raise subprocess.CalledProcessError(1, "tmux")
    monkeypatch.setattr(push.tmux, "capture_pane", gone)
    with pytest.raises(ValueError, match="pane has changed"):
        service.answer(sender.payloads[0]["nonce"], 0)


def test_a_change_in_recent_scratch_wakes_every_open_app_once(tmp_path):
    watcher, listed = Watcher(), [{"href": "old/", "updating": ""}]
    service, _sender = manager(tmp_path, watcher, [100.0])
    service.scratch, service.recent = tmp_path, lambda: listed
    service.reread()  # the first scan: a version for the apps to compare with, no wake
    first = service.recent_rev
    service.reread()
    assert service.recent_rev == first
    assert not hasattr(watcher, "nudged")  # unchanged: no wake
    listed[0]["updating"] = "adding costs"  # marked updating, or edited, or its agent stopped
    service.reread()
    assert service.recent_rev not in ("", first)
    assert watcher.nudged == 1


def test_a_recent_read_held_up_delays_no_alert(tmp_path):
    held, started, ran = threading.Event(), threading.Event(), []

    def recent():  # held up on a folder's lock, say
        started.set()
        held.wait(10)
        return []
    service, _sender = manager(tmp_path, Watcher(), [100.0])
    service.scratch, service.recent = tmp_path, recent
    service.evaluate = lambda: ran.append("evaluate")
    service.landed = lambda: ran.append("landed")

    async def run():
        service.start()
        try:
            await asyncio.sleep(2.5)
            assert started.is_set()  # Recent is held...
            assert ran.count("evaluate") >= 2  # ...and alerts and the Ready scan still ran
            assert "landed" in ran
        finally:
            held.set()
            await service.stop()
    asyncio.run(run())


def test_a_page_being_made_notifies_once_as_it_lands(tmp_path, monkeypatch):
    clock, watcher, root = [100.0], Watcher(), tmp_path / "scratch"
    (root / "wip").mkdir(parents=True)
    (root / "wip" / "meta.json").write_text('{"title": "Mock", "pane": "%1"}')
    (root / "once").mkdir()  # published in one go: never promised, never notified
    service, sender = manager(tmp_path, watcher, clock)
    service.scratch, shot = root, []
    service.shoot = shot.append  # its thumbnail, for the gallery's spinner to turn into
    service.store.upsert(subscription())
    monkeypatch.setattr(push.scratch, "made_in", lambda *_: True)
    watcher.states = [{**waiting(), "activity": "running", "tool": "claude", "session": "dev",
                       "window_name": "ui"}]

    def scan(write, mtime):
        for name, file in write:
            (root / name / file).write_text("page")
            os.utime(root / name, (mtime, mtime))
        clock[0] += 1
        service.landed()

    service.landed()
    scan([("wip", "app.css")], 150)  # an asset ahead of its index: not the page yet
    sender.available = False  # a full queue: tried again at the next scan
    scan([("wip", "index.html"), ("once", "index.html")], 200)
    assert sender.payloads == []
    sender.available = True
    scan([], 0)
    scan([], 0)
    assert [(p["title"], p["body"], p["tag"], p["url"]) for p in sender.payloads] == [(
        "Ready: Mock", "claude finished it in dev:Build", "scratch:wip",  # its heading, not tmux's
        "/m#view=scratch&open=%2Fscratch%2Fwip%2F")]
    assert [i["name"] for i in shot] == ["wip"]
    # Every open app is told the same, once, waking its long-poll (/api/state's news)
    told = [{k: v for k, v in n.items() if k not in ("at", "created")} for n in service.news]
    assert told == sender.payloads
    assert watcher.nudged == 1
    # The turn ends and the pane waits on the user: its plain Needs-you is the same news...
    watcher.states = [waiting()]
    for _ in range(2):
        service.evaluate()
        clock[0] += push.SETTLE_SECONDS
    assert len(sender.payloads) == 1
    # ...but any question still gets through, free text or with answers, under its own tag.
    for question in ({"prompt": "Which name?"}, held()):
        watcher.states = [waiting(question)]
        for _ in range(2):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS
    assert [p["tag"] for p in sender.payloads[1:]] == ["block:%1"] * 2
    # A page landing while that question's buttons are out keeps out of their way.
    # Its assets were already landing as the scan first saw it (a restart mid-build).
    (root / "two").mkdir()
    (root / "two" / "meta.json").write_text('{"title": "Two", "pane": "%1"}')
    (root / "two" / "app.css").write_text("")
    service._mtimes = None
    scan([], 0)
    scan([("two", "index.html")], 300)
    assert sender.payloads[-1]["tag"] == "scratch:two"
    # Another pane given the same id after a tmux restart keeps its own Needs-you.
    service._ready = {("%1", "an earlier pane"): clock[0]}
    watcher.states = []
    service.evaluate()
    watcher.states = [waiting()]
    for _ in range(2):
        service.evaluate()
        clock[0] += push.SETTLE_SECONDS
    assert sender.payloads[-1]["tag"] == "block:%1" and sender.payloads[-1]["actions"] == []


def test_every_folder_seen_whole_after_a_change_is_settled(tmp_path):
    """Published copies follow every finished change, not only the ones that were news: one
    there at startup, and a revision whose mark came and went between two scans."""
    root = tmp_path / "scratch"
    (root / "page").mkdir(parents=True)
    (root / "page" / "index.html").write_text("v1")
    service, _sender = manager(tmp_path, Watcher(), [100.0])
    service.scratch, settled = root, []
    service.settled = lambda item: settled.append(item["name"])
    service.landed()
    meta = root / "page" / "meta.json"
    meta.write_text('{"updating": "v2"}')
    service.landed()  # being revised: not yet
    (root / "page" / "index.html").write_text("v2")
    meta.write_text("{}")
    os.utime(meta, ns=(1, 1))
    service.landed()
    service.landed()  # nothing changed since
    assert settled == ["page", "page"]
    meta.write_text('{"publish": "https://pages.example/page/"}')
    service.landed()
    (root / "page" / "index.html").write_text("v3")  # rewritten in place: only its mtime says
    os.utime(root / "page" / "index.html", (5e9, 5e9))
    service.landed()
    (root / "page" / "old").mkdir()  # and a file deleted below its top
    (root / "page" / "old" / "a.js").write_text("")
    service.landed()
    (root / "page" / "old" / "a.js").unlink()
    service.landed()
    meta.write_text('{"publish": "https://pages.example/page/", "publish_failed": "full"}')
    os.utime(meta, ns=(1, 1))
    service.landed()
    service.landed()  # failed: offered again each scan, scratch_publish.ready backs off
    assert settled == ["page"] * 8


def test_a_page_being_updated_notifies_once_its_mark_is_gone(tmp_path, monkeypatch):
    """An agent revising a published page marks meta.json `updating`, then removes the mark:
    that sends "Updated", under the page's own tag, whichever pane did the revising."""
    root = tmp_path / "scratch"
    (root / "page").mkdir(parents=True)
    (root / "page" / "report.html").write_text("page")
    meta = root / "page" / "meta.json"
    meta.write_text('{"title": "Mock", "pane": "%1"}')
    os.utime(root / "page" / "report.html", (0, 0))  # published long ago
    service, sender = manager(tmp_path, Watcher(), [100.0])
    service.scratch, shot = root, []
    service.shoot = shot.append
    service.store.upsert(subscription())
    service.landed()  # published, not updating: nothing to say
    meta.write_text('{"updating": "new chart"}')
    os.utime(meta, ns=(1, 1))
    service.landed()
    (root / "page" / "report.html").unlink()  # rewritten from scratch: pending a moment
    os.utime(root / "page", ns=(1, 1))
    service.landed()
    (root / "page" / "report.html").write_text("page")
    meta.write_text('{"title": "Mo')  # caught half-written: not yet the mark gone
    os.utime(meta, ns=(2, 2))
    service.landed()
    assert sender.payloads == []
    meta.write_text("{}")  # the mark was all it said
    service.landed()
    service.landed()
    assert [(p["title"], p["tag"], p["url"]) for p in sender.payloads] == [(
        "Updated: page", "scratch:page", "/m#view=scratch&open=%2Fscratch%2Fpage%2Freport.html")]
    assert [i["name"] for i in shot] == ["page"]
    # A PDF rewritten in a revision reads as pending for a minute, its mark already gone:
    # nothing on disk changes when that minute ends, and the scan still sees it.
    (root / "page" / "report.html").unlink()  # first seen mid-rewrite, pending
    (root / "page" / "report.pdf").write_text("pdf")
    meta.write_text('{"title": "Mock", "updating": "v3"}')
    os.utime(meta, ns=(2, 2))
    service.landed()
    meta.write_text('{"title": "Mock"}')
    os.utime(meta, ns=(3, 3))
    service.landed()
    os.utime(root / "page" / "report.pdf", (100, 100))  # the minute has passed
    service.landed()
    assert [p["title"] for p in sender.payloads] == ["Updated: page", "Updated: Mock"]
    # A folder replaced under its name mid-revision: the old one's wait goes with it.
    meta.write_text('{"title": "Mock", "updating": "v4"}')
    service.landed()
    (root / "new").mkdir()  # made beside it, so never its inode
    (root / "new" / "report.html").write_text("page")
    shutil.rmtree(root / "page")
    (root / "new").rename(root / "page")
    service.landed()
    assert service._waiting == {} and len(sender.payloads) == 2
    # A mark that comes and goes with the page untouched (a script tagging every folder its
    # glob matched) is no update: only meta.json changed.
    meta = root / "page" / "meta.json"
    meta.write_text('{"title": "Mock", "updating": "v5"}')
    service.landed()
    meta.write_text('{"title": "Mo')  # half-written: the mark is not gone yet
    service.landed()
    (root / "page" / "report.html").write_text("page v6")  # rewritten after all, and the
    meta.write_text('{"title": "Mock"}')  # mark gone, both before the next scan
    service.landed()
    assert len(sender.payloads) == 3  # a mark caught half-written still waits for its page
    meta.write_text('{"title": "Mock", "updating": "v7"}')
    os.utime(meta, (200, 200))  # in the very tick its page was last written:
    os.utime(root / "page" / "report.html", (200, 200))  # no sign of a write since
    service.landed()
    meta.write_text('{"title": "Mock"}')
    service.landed()
    service.landed()
    assert service._waiting == {} and len(sender.payloads) == 3


def test_a_page_made_between_two_scans_still_notifies(tmp_path, monkeypatch):
    """A meta.json and its page landing inside one scan were never seen pending, but were
    promised all the same: one Ready, under its own tag, so it buzzes beside the pane's
    Needs-you instead of silently replacing it. Folders there at startup, stale ones and
    pages published without a meta.json stay quiet, as does a later rewrite or a restart."""
    clock, watcher, root = [100.0], Watcher(), tmp_path / "scratch"
    (root / "old").mkdir(parents=True)  # landed before startup
    (root / "old" / "meta.json").write_text('{"title": "Old", "pane": "%1"}')
    (root / "old" / "index.html").write_text("page")
    service, sender = manager(tmp_path, watcher, clock)
    service.scratch, shot = root, []
    service.shoot = shot.append
    service.store.upsert(subscription())
    watcher.states = [waiting()]
    for _ in range(2):
        service.evaluate()
        clock[0] += push.SETTLE_SECONDS
    service.landed()
    made = datetime.now(UTC).isoformat()
    for name, meta in (("fast", '{"title": "Fast", "pane": "%1", "created": "'),
                       ("loose", None), ("described", '{"description": "Generated."}'),
                       ("stale", '{"title": "Stale", "created": "2020-01-01T00:00:00Z"}')):
        (root / name).mkdir()
        if meta:
            (root / name / "meta.json").write_text(meta)
        (root / name / "index.html").write_text("page")
    service.landed()  # fast's meta.json caught half-written: read again once it is whole
    (root / "fast" / "meta.json").write_text(
        f'{{"title": "Fast", "pane": "%1", "created": "{made}"}}')
    sender.available = False  # a full queue: tried again, though no longer fresh by then
    service.landed()
    monkeypatch.setattr(push, "LANDED_FRESH_SECONDS", 0)
    sender.available = True
    service.landed()
    service.landed()
    monkeypatch.setattr(push, "LANDED_FRESH_SECONDS", 60.0)
    (root / "fast" / "meta.json").write_text(
        f'{{"title": "Fast", "created": "{made}", "description": "Later."}}')
    service.landed()
    service._mtimes, service._done = None, set()  # a restart
    service.landed()
    (root / "fast" / "meta.json").write_text(
        f'{{"title": "Fast", "created": "{made}", "description": "Again."}}')
    service.landed()
    assert [(p["title"], p["tag"]) for p in sender.payloads] == [
        (sender.payloads[0]["title"], "block:%1"),
        ("Ready: Fast", "scratch:fast")]
    assert [i["name"] for i in shot] == ["fast"]


def test_a_meta_json_caught_half_written_is_read_again(tmp_path, monkeypatch):
    """Finishing meta.json in place leaves its folder's mtime alone: the scan retries, with
    an asset already there (a loose file then, not a page in progress) or not."""
    root = tmp_path / "scratch"
    (root / "wip").mkdir(parents=True)
    (root / "wip" / "app.css").write_text("")
    (root / "wip" / "meta.json").write_text('{"title": "Mo')
    service, sender = manager(tmp_path, Watcher(), [100.0])
    service.scratch, service.shoot = root, lambda _item: None
    service.store.upsert(subscription())
    service.landed()
    (root / "wip" / "meta.json").write_text('{"title": "Mock", "pane": "%1"}')
    service.landed()
    service.landed()
    (root / "wip" / "index.html").write_text("page")
    service.landed()
    assert [p["title"] for p in sender.payloads] == ["Ready: Mock"]
    (root / "gone").mkdir()  # removed while pending: forgotten
    (root / "gone" / "meta.json").write_text('{"title": "Gone"}')
    service.landed()
    assert {name for name, _ in service._waiting} == {"gone"}
    shutil.rmtree(root / "gone")
    service.landed()
    assert service._waiting == {}


    assert service._waiting == {}


def test_a_turn_already_told_about_never_buzzes_again(tmp_path, monkeypatch):
    """An ask notifies once per turn of its pane, not once per reading of it: a restart, a
    new parser (CARD_VERSION) or a resize reads the same turn again, often in other words,
    and the phone must not buzz for it. Only the conversation moving on is news."""
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)

    def settle(question, turn, activity="waiting"):
        watcher.states = [{**waiting(question), "turn": turn, "activity": activity}]
        for _ in range(2):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS

    settle(held(), "t0")
    watcher.states = [{**waiting(held()), "turn": "t1"}]  # a new turn, the same words:
    service.evaluate()  # it settles afresh
    assert len(sender.payloads) == 1
    settle(held(), "t1")  # the same ask under a new turn: news only after the cooldown
    assert len(sender.payloads) == 1
    clock[0] += push.ASK_COOLDOWN_SECONDS
    settle(held(), "t1")
    settle(held(ask="Show the files?"), "t1")  # re-read in-run, reworded: its buttons anew
    assert [p["silent"] for p in sender.payloads] == [False, False, True]
    for reworded in (held(), held(ask="Show the files?")):  # a restart, or a version bump
        service, sender = manager(tmp_path, watcher, clock)
        settle(reworded, "t1")
        assert sender.payloads == []
    settle(held(), "t9")  # the conversation moved on
    assert len(sender.payloads) == 1
    # A turn that ended asking nothing, read again after a restart as an ask: no news.
    settle(None, "t3", activity="idle")
    service, sender = manager(tmp_path, watcher, clock)
    settle(held(), "t3")
    assert sender.payloads == []
    # Any number of idle panes keeps it so; a pane gone is forgotten.
    idle = [{**waiting(None), "pane_id": f"%{n}", "activity": "idle", "turn": "i"}
            for n in range(2, 300)]
    watcher.states = [*idle, {**waiting(held()), "turn": "t3"}]
    for _ in range(2):
        service.evaluate()
        clock[0] += push.SETTLE_SECONDS
    assert sender.payloads == []
    watcher.states = idle[:1]
    service.evaluate()
    assert json.loads(service.store.path.read_text())["turns"] == {"%2:123": "i"}


def test_two_panes_showing_one_agent_notify_once(tmp_path, monkeypatch):
    """A viewer pane (`scientists attach`) shows another pane's agent and reads its
    transcript's turn: the one question buzzes once, whichever pane settles first."""
    clock, watcher = [100.0], Watcher()
    watcher.births["%2"] = "456"
    service, sender = manager(tmp_path, watcher, clock)
    watcher.states = [{**waiting(held()), "turn": "s.jsonl:t1"},
                      {**waiting(held()), "pane_id": "%2", "birth": "456", "turn": "s.jsonl:t1"}]
    for _ in range(3):
        service.evaluate()
        clock[0] += push.SETTLE_SECONDS
    assert len(sender.payloads) == 1


def test_a_reworded_prompt_the_body_does_not_show_buzzes_once(tmp_path):
    """Each re-read may render a long question's prompt anew (a link spelled out, a first
    line scrolled away) while the restatement the push shows stays put: the same push.
    One with choices still goes again, since an answer is minted against those exact rows."""
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)

    def settle(question, turn):
        watcher.states = [{**waiting(question), "turn": turn}]
        for _ in range(2):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS

    def text(prompt, ask="Which shelf gets the new atlas?"):
        return {"prompt": prompt, "answer_style": "text", "ask": ask}

    settle(text("I sorted the maps. Which shelf gets the new atlas?"), "t0")
    settle(text("I sorted the [maps](https://example.org/maps). Which shelf?"), "t1")
    settle(text("Which shelf gets the new atlas?"), "t2")
    assert [p["body"] for p in sender.payloads] == ["Which shelf gets the new atlas?"]
    settle(text("Which shelf?", ask="Which shelf gets the old globe?"), "t3")
    assert len(sender.payloads) == 2
    clock[0] += push.RATE_WINDOW_SECONDS  # past the rate cap
    settle(held(prompt="Proceed now?"), "t4")
    settle(held(prompt="Proceed, then?"), "t5")
    assert [len(p["actions"]) for p in sender.payloads[2:]] == [2, 2]
    clock[0] += push.RATE_WINDOW_SECONDS  # two asks the phone cuts off at the same word
    for tail in ("atlas", "globe"):
        settle(text("Which shelf?", ask="Which shelf? " + "x" * push.PUSH_BODY_MAX + tail), tail)
    assert len(sender.payloads) == 5
    # a picker shows no buttons, yet its rows count
    for rows in (["north", "south"], ["east", "west"]):
        settle({"prompt": "Pick a wing", "answer_style": "cursor", "options": rows}, rows[0])
    assert [p["body"] for p in sender.payloads[5:]] == ["Pick a wing", "Pick a wing"]
    clock[0] += push.RATE_WINDOW_SECONDS  # rows with no buttons, under a reworded prompt
    for turn, prompt in (("m0", "Proceed?"), ("m1", "Proceed now?")):
        settle(held(prompt=prompt, context=None), turn)
    assert len(sender.payloads) == 8
    for command in ("ls", "rm"):  # unrestated approvals of two commands: two asks
        settle(held(command, ask=None), command)
    assert [p["actions"] for p in sender.payloads[8:]] == [[], []]


def test_a_reworded_ask_under_the_same_prompt_buzzes_once_with_live_buttons(
        tmp_path, monkeypatch, _screen):
    """The model rewords a held question's ask and labels on almost every read while its
    prompt stays put: while the pane holds it unanswered, each change re-sends quietly
    buttons that answer the ask as it reads now, past the rate cap, cooldown and told turn.
    Asked again after an answer, a stretch of work or another push, it buzzes."""
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)
    monkeypatch.setattr(push.tmux, "send_keys", lambda *a, **k: k["guard"]())

    def settle(ask, turn, prompt="Shall I water the ferns?", scans=2, screen=box("ls"),
               question=None):
        question = question or {"prompt": prompt, "answer_style": "text", "ask": ask,
                                "options": ["Yes", f"No, not {ask}"]}
        watcher.states = [{**waiting(question, screen), "turn": turn,
                           "screen": Watcher().frame_fp(screen)}]
        for _ in range(scans):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS

    for plant in ("moss", "ivy", "ferns"):  # three buzzes: the rate cap is reached
        settle(plant, plant, prompt=f"Shall I water the {plant}?")
    settle("the ferns", "t1")  # reworded: new turn
    settle("all ferns", "t1")  # reworded: same turn
    settle("the ferns", "t1")  # and back
    settle("a fern", "t1", scans=1)  # a reading too brief to settle voids its buttons,
    settle("the ferns", "t1")  # so they go again once it settles back
    settle("the ferns", "t2", screen=box("du"))  # output scrolls by: nothing new
    settle("", "t2", scans=1, screen=box("du"), question=held("du"))  # a brief misread of
    settle("some ferns", "t2", screen=box("du"))  # the same screen, then new words
    _screen[0] = box("du")
    assert service.answer(sender.payloads[-1]["nonce"], 1) == ("%1", "No, not some ferns")
    service.evaluate()  # sees the answer
    clock[0] += push.RATE_WINDOW_SECONDS
    settle("ferns again", "t2b")  # asked again once answered
    watcher.states = [{**watcher.states[0], "activity": "working"}]
    service.evaluate()
    settle("ferns once more", "t3")  # and after a stretch of work
    clock[0] += push.RATE_WINDOW_SECONDS
    watcher.states = [{**waiting(), "turn": "t4"}]  # a push without buttons replaces it
    for _ in range(2):
        service.evaluate()
        clock[0] += push.SETTLE_SECONDS
    settle("ferns at last", "t5")
    clock[0] += push.ASK_COOLDOWN_SECONDS
    settle("ferns at last", "t5")  # unchanged on its turn: nothing to refresh
    # answered at the keys before the transcript caught up
    settle("moss", "t5", prompt="Shall I water the moss?", scans=1, screen=box("cd"))
    settle("ferns anew", "t7")  # the same words, other choices: a new question
    assert [p["silent"] for p in sender.payloads] == [False] * 3 + [True] * 5 + [False] * 5


def test_an_ask_that_repeats_the_prompt_coming_and_going_is_one_push(
        tmp_path, monkeypatch, _screen):
    """The model restates a plain question as its own prompt on one read and leaves the
    ask out on the next, while a background agent's output keeps the screen moving. The
    phone shows the same words either way: one push, whose buttons still answer."""
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)
    monkeypatch.setattr(push.tmux, "send_keys", lambda *a, **k: k["guard"]())
    prompt = "Shall I water the ferns?"
    for read, command in enumerate(("ls", "du", "df", "ps", "id", "pwd")):
        question = {"prompt": prompt, "answer_style": "text", "options": ["Yes", "No"],
                    **({"ask": prompt} if read % 2 else {})}
        watcher.states = [{**waiting(question, box(command)), "turn": "t1",
                           "screen": Watcher().frame_fp(box(command))}]
        for _ in range(2):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS
    assert [p["body"] for p in sender.payloads] == [prompt]
    _screen[0] = box("ls")  # the screen its buttons were read off
    assert service.answer(sender.payloads[0]["nonce"], 0) == ("%1", "Yes")


def test_another_command_between_two_alike_ends_the_button_hold(tmp_path):
    """The normalized screen cannot tell "sleep 10s" from "sleep 20s"; the command can. One
    answered at the keyboard in between makes the next "sleep 10s" a new ask."""
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)
    for command, turn, scans, ask in (("sleep 10s", "t0", 2, "Wait?"), ("sleep 20s", "t0", 1,
                                      "Wait?"), ("sleep 10s", "t1", 2, "Wait ten seconds?")):
        watcher.states = [{**waiting(held(command, ask=ask), box(command)), "turn": turn,
                           "screen": Watcher().frame_fp(box(command))}]
        for _ in range(scans):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS
    assert [p["silent"] for p in sender.payloads] == [False, False]


def test_other_rows_under_a_generic_prompt_end_the_button_hold(tmp_path):
    """"Do 1 now?" means what its row and heading say. Another row 1 is another question,
    and so is a new screen whose heading differs from the held one, read or not. On one
    screen a heading omitted or quoted at another length is still the held ask, and the
    hold keeps the heading it knew."""
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)
    for row, subject, ask, turn, screen in (
            ("Paint the fence", None, "Do 1?", "t0", "front"),
            ("Mow the lawn", "Front", "Do 1?", "t1", "front"),
            ("Mow the lawn", None, "1 now?", "t1", "front"),
            ("Mow the lawn", "Front garden", "Do 1 now?", "t1", "front"),
            ("Mow the lawn", "Back", "Do 1 now?", "t2", "back"),
            (None, None, None, "t3", None),  # past the rate cap
            ("Mow the lawn", None, "Do 1 now?", "t3", "side"),
            ("Mow the lawn", "Side", "1 now?", "t3", "side"),
            ("Mow the lawn", None, "Do 1?", "t3", "side"),  # keeps the heading it knew
            ("Mow the lawn", "Side", "1?", "t3", "side, scrolled")):
        if row is None:
            clock[0] += push.RATE_WINDOW_SECONDS
            continue
        question = {"prompt": "Do 1 now?", "answer_style": "text", "ask": ask,
                    "items": ["1. " + row], "subject": subject, "options": ["Yes", "No"]}
        watcher.states = [{**waiting(question, box(row + screen)), "turn": turn,
                           "screen": Watcher().frame_fp(box(row + screen))}]
        for _ in range(2):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS
    assert [p["silent"] for p in sender.payloads] == [False, False, True, True, False,
                                                      False, True, True, True]


def test_the_same_ask_under_a_churning_turn_buzzes_once(tmp_path):
    """A turn moves with every line the agent writes, and on a pane with no transcript
    with every capture, the user's own answer included. Neither is a new ask."""
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)

    def settle(question, turn):
        watcher.states = [{**waiting(question), "turn": turn}]
        for _ in range(2):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS

    for turn in ("t0", "t1", "t2"):  # the agent keeps writing under the same ask
        settle(held(), turn)
    assert len(sender.payloads) == 1
    settle(held("rm"), "t3")  # a different ask is news at once
    assert len(sender.payloads) == 2
    settle(held(), "t3b")  # and the first one back is still within its cooldown
    assert len(sender.payloads) == 2
    watcher.invalidate_input_actions("%1")  # answered from the app: its echo is no news
    settle(held("cat"), "t4")
    assert len(sender.payloads) == 2
    clock[0] += push.ANSWERED_QUIET_SECONDS
    clock[0] += push.ANSWERED_QUIET_SECONDS
    # Answered from the app after the scan sampled the pane, just before its push went out.
    watcher.is_snoozed = lambda pane, _now: watcher.invalidate_input_actions(pane)
    settle(held("cat"), "t5")
    assert len(sender.payloads) == 2
    del watcher.is_snoozed
    service.evaluate()  # the next scan sees that answer and starts its quiet window
    clock[0] += push.ANSWERED_QUIET_SECONDS
    settle(held("cat"), "t5")  # still asking once the answer has had its time: news
    assert len(sender.payloads) == 3
    # A plain wait whose turn a "Ready" covered stays told after both quiet windows end.
    clock[0] += push.RATE_WINDOW_SECONDS  # past the rate cap
    settle(None, "t6")
    assert len(sender.payloads) == 4
    service._ready[("%1", "123")] = clock[0]  # a page landed: its "Ready" went out
    settle(None, "t7")
    clock[0] += push.ASK_COOLDOWN_SECONDS + push.READY_QUIET_SECONDS
    settle(None, "t7")
    assert len(sender.payloads) == 4


def test_a_screen_s_turn_is_the_same_under_any_card_version_or_width(monkeypatch):
    """With no agent transcript the screen is the turn: a new parser or a reflow leaves it
    be, and a menu's own rows tell "sleep 10s" from "sleep 20s"."""
    before = _turn(None, box("ls"))
    monkeypatch.setattr("openbus.watcher.CARD_VERSION", -1)
    assert _turn(None, box("ls")) == before != _turn(None, box("rm"))
    assert _turn(None, box("ls").replace("─" * 40, "─" * 20)) == before
    assert _turn(None, box("sleep 10s")) != _turn(None, box("sleep 20s"))
    assert _turn(None, box("ls a b")) != _turn(None, box("ls ab"))
    assert _turn("t1", box("ls")) == "t1"  # the transcript, when there is one


@pytest.fixture
def program(monkeypatch):
    """The program the pane runs, as tmux names it: a shell unless a test says. A model
    reads the screen: with none, nothing is held."""
    running = ["bash"]
    monkeypatch.setattr(Watcher, "use_llm", True)
    monkeypatch.setattr(push.tmux, "find_pane", lambda _pane: push.tmux.Pane(
        "lab", "1", "x", "0", "%1", running[0], "", pid=""))
    return running


@pytest.mark.usefixtures("program")
@pytest.mark.parametrize(("style", "is_held"), [
    ("menu", True), ("cursor", True), ("key", True), ("text", False)])
def test_a_typed_message_is_held_at_choices_only(style, is_held):
    """A menu, cursor list or key notice takes a pick, and the Enter after typed text makes
    one; a question answered in words takes the message."""
    w = Watcher()
    w.states = [waiting({**held(), "answer_style": style})]
    assert typed_held(w, "%1") == (push.PICKS if is_held else None)
    assert w.reparsed == []  # the read matched the screen: no new read
    w.use_llm = False
    assert typed_held(w, "%1") is None


def test_claude_code_takes_a_message_at_its_box(program):
    """It keeps its box open and queues the text, so nothing is held, by its process."""
    w = Watcher()
    w.states = [waiting(held())]
    program[0] = "claude"
    assert typed_held(w, "%1") is None


@pytest.mark.usefixtures("program")
def test_a_screen_read_before_it_changed_is_read_again(_screen, monkeypatch):
    """A box may have opened since the last read: the pane is read now and that read
    decides. With no read in time, it is held: the last read predates the screen."""
    monkeypatch.setattr(push, "FRESH_READ_SECONDS", 0.5)
    w = Watcher()
    w.states = [{**waiting(), "activity": "running", "parsed_at": 0}]
    _screen[0] = box("rm -r build")
    assert typed_held(w, "%1") == push.UNREAD  # no read in time, though the last showed none
    assert w.reparsed == ["%1"]

    shown = box("rm -r build")

    def reread(pane_id):  # the read lands, and shows the box
        w.states = [{**waiting(held("rm -r build"), shown), "parsed_at": 2e9}]
    w.request_reparse = reread
    w.states = [{**waiting(), "activity": "running", "parsed_at": 0}]
    assert typed_held(w, "%1") == push.PICKS
    def unconfirmed(pane_id):  # read, but its recapture moved on: not shown, held unread
        w.states = [{**waiting(None, shown), "unconfirmed": held("rm -r build"), "parsed_at": 2e9}]
    w.request_reparse = unconfirmed
    w.states = [{**waiting(), "activity": "running", "parsed_at": 0}]
    assert typed_held(w, "%1") == push.UNREAD
    w.states = [waiting(held())]  # choices read off a screen since answered: read again
    _screen[0] = "$ "
    w.request_reparse = lambda _p: setattr(w, "states", [{**waiting(None, "$ "), "parsed_at": 2e9}])
    assert typed_held(w, "%1") is None


@pytest.mark.usefixtures("program")
def test_a_working_agent_s_moving_screen_never_holds_a_message(_screen):
    """A busy agent's output keeps moving, so no read ever matches the screen it is
    compared with: one fresh read with no choices lets the message go."""
    w = Watcher()
    reads = []

    def moved_on(pane_id):  # each read is off a screen that has printed more since
        reads.append(pane_id)
        _screen[0] = f"compiled {40 + len(reads)} files"
        w.states = [{**waiting(None, f"compiled {39 + len(reads)} files"),
                     "activity": "running", "parsed_at": 2e9}]
    w.request_reparse = moved_on
    w.states = [{**waiting(), "activity": "running", "parsed_at": 0}]
    _screen[0] = "compiled 40 files"
    assert typed_held(w, "%1") is None
    assert len(reads) == 1
    assert w.frame_fp(_screen[0]) != w.states[0]["frame"]  # the read really is behind


@pytest.mark.usefixtures("program")
def test_a_tmux_timeout_holds(_screen, monkeypatch):
    w = Watcher()
    w.states = [waiting(held())]
    def timeout(*_a, **_kw):
        raise subprocess.CalledProcessError(1, "tmux")
    monkeypatch.setattr(push.tmux, "capture_pane", timeout)
    assert typed_held(w, "%1") == push.UNREAD  # nothing checked: held
    monkeypatch.setattr(push.tmux, "find_pane", timeout)
    assert typed_held(w, "%1") == push.UNREAD
    w.use_llm = False  # with no model, no lookup to fail
    assert typed_held(w, "%1") is None


# ── a hub's pushes for its peers' panes (peers.py, docs/design/multi-machine.md) ──────────


def hub_with_peer(tmp_path, peer_send=lambda _request: httpx.Response(200, json={"ok": True})):
    """A hub with no panes of its own and one peer, lab, whose state the test sets: what
    Fleet.run would have read from lab's /api/state. Answers go to `peer_send`."""
    from openbus import peers

    fleet = peers.Fleet(peers.parse("lab=http://lab.test:18030"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(peer_send))
    clock, watcher = [100.0], Watcher()
    service, sender = manager(tmp_path, watcher, clock)
    service.fleet = fleet
    lab = fleet.peers["lab"]

    def show(*panes, **state):
        lab.state = None if panes == (None,) else {"version": 1, "booted": True,
                                                   "stale": False, "panes": list(panes),
                                                   **state}

    def settle():
        for _ in range(2):
            service.evaluate()
            clock[0] += push.SETTLE_SECONDS
    return service, sender, show, settle


def peer_ask(**fields):
    """lab's pane %3 holding a menu, as lab's /api/state publishes it: with its token."""
    pane = {**waiting(held(**fields)), "pane_id": "%3", "session": "main"}
    pane["question"] = {**pane["question"], "fp": "digest:4:frame"}
    return pane


def test_a_peer_pane_that_needs_you_pushes_once_from_the_hub(tmp_path):
    service, sender, show, settle = hub_with_peer(tmp_path)
    show(peer_ask())
    settle()
    settle()  # the next long-poll answer, the same ask: no repeat
    assert len(sender.payloads) == 1
    payload = sender.payloads[0]
    assert payload["tag"] == "block:lab:%3"
    assert payload["url"] == "/m#pane=lab%3A%253&from=push"  # opens lab's pane on the hub
    assert payload["body"] == "List the files?"
    assert [a["title"] for a in payload["actions"]] == ["Yes", "No"]
    # The same turn after lab drops out and comes back is still old news, and the hub
    # keeps lab's told turns while it is away.
    show(None)
    settle()
    show(peer_ask())
    settle()
    assert len(sender.payloads) == 1
    assert "lab:%3:123" in json.loads(service.store.path.read_text())["turns"]


def test_an_unreachable_stale_or_unparsed_peer_pushes_nothing(tmp_path):
    service, sender, show, settle = hub_with_peer(tmp_path)
    for state in ({"stale": True}, {"booted": False}):
        show(peer_ask(), **state)
        settle()
    show(peer_ask())
    service.fleet.peers["lab"].error = "timed out"  # inside the grace: panes kept, not judged
    settle()
    service.fleet.peers["lab"].error = None
    show(None)
    settle()
    show({**peer_ask(), "parse_ok": False})  # a question kept over lab's failed reparse
    settle()
    assert sender.payloads == []


def test_a_stale_hub_watcher_still_pushes_a_peer_pane(tmp_path):
    service, sender, show, settle = hub_with_peer(tmp_path)
    service.watcher.stale = True  # the hub's own tmux read failed; lab is followed apart
    show(peer_ask())
    settle()
    assert [p["tag"] for p in sender.payloads] == ["block:lab:%3"]


def test_a_peer_answer_goes_to_the_peer_with_its_own_token(tmp_path):
    """The hub adds no guard of its own: it sends the digit and the token lab published,
    and lab's /send claims it against lab's pane, generation and screen."""
    seen = []

    def lab(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})
    service, sender, show, settle = hub_with_peer(tmp_path, lab)
    show(peer_ask())
    settle()
    nonce = sender.payloads[0]["nonce"]
    reply = service.reply(nonce, 0, [("x-tunnel-user", "the-owner")])
    assert asyncio.run(reply) == ("lab:%3", "1")
    assert str(seen[0].url) == "http://lab.test:18030/api/panes/%253/send"
    assert json.loads(seen[0].content) == {"keys": "1", "enter": False, "literal": True,
                                           "question": "digest:4:frame"}
    assert seen[0].headers["x-tunnel-user"] == "the-owner"  # lab's audit names them
    with pytest.raises(ValueError, match="already used"):
        asyncio.run(service.reply(nonce, 0))
    with pytest.raises(ValueError, match="answered by its own machine"):  # never typed here
        service._type({"token": "t"}, 0)


@pytest.mark.parametrize(("answer", "error"), [
    (httpx.Response(409, json={"detail": "the pending question has changed"}),
     "question has changed"),
    (httpx.Response(200, json={"ok": True, "took": False}), "did not take")])  # digit ignored
def test_a_peer_s_refusal_reaches_the_tap(tmp_path, answer, error):
    service, sender, show, settle = hub_with_peer(tmp_path, lambda _r: answer)
    show(peer_ask())
    settle()
    with pytest.raises(ValueError, match=error):
        asyncio.run(service.reply(sender.payloads[0]["nonce"], 0))


def test_a_peer_question_without_a_token_opens_the_app_only(tmp_path):
    """lab issues a token for menus alone, so a text question there has nothing for lab to
    claim: its notification carries no answer actions."""
    _, sender, show, settle = hub_with_peer(tmp_path)
    pane = {**waiting(held(answer_style="text")), "pane_id": "%3"}
    show(pane)
    settle()
    assert len(sender.payloads) == 1
    assert sender.payloads[0]["actions"] == [] and sender.payloads[0]["nonce"] is None


def test_state_marks_a_question_kept_over_a_failed_parse(monkeypatch, _screen):
    """What a hub skips, as this machine's own push does: it cannot ask our watcher."""
    watcher = Watcher()
    watcher.states = [waiting(held())]
    _send_app(monkeypatch, watcher)
    from fastapi.testclient import TestClient

    from openbus import server
    client = TestClient(server.app)
    def state():
        return client.get("/api/state").json()
    assert "parse_ok" not in state()["panes"][0]
    watcher.parse_valid = False
    assert state()["panes"][0]["parse_ok"] is False


def test_send_accepts_a_menu_answer_after_a_width_reflow(monkeypatch, _screen):
    """Opening a pane fits its width (267->265 or 50->265), redrawing a menu's full-width
    rule and soft wraps. The same menu at another width must still take its answer token,
    while any changed command, duration, or word boundary is still refused with 409."""
    narrow = (
        f"Command\n{'─' * 50}\n\n"
        "Reason: Syncing files to the shared bucket.\n"
        "Requesting permission for:\n   sleep 10s\n\n"
        "Run this command?\n"
        "> 1. Yes, run command\n"
        "  2. Yes, and always allow in this\nconversation\n"
        "  3. No, cancel\n"
    )
    wide = (
        f"Command\n{'─' * 120}\n\n"
        "Reason: Syncing files to the shared bucket.\n"
        "Requesting permission for:\n   sleep 10s\n\n"
        "Run this command?\n"
        "> 1. Yes, run command\n"
        "  2. Yes, and always allow in this conversation\n"
        "  3. No, cancel\n"
    )
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "Yes, and always allow in this conversation",
                            "No, cancel"]}
    watcher = Watcher()
    watcher.states = [waiting(question, narrow)]
    tap, token, sent = _send_app(monkeypatch, watcher)
    # A different duration or word boundary is still refused.
    _screen[0] = wide.replace("sleep 10s", "sleep 20s")
    assert tap(token()).status_code == 409
    _screen[0] = wide.replace("sleep 10s", "sleep10s")
    assert tap(token()).status_code == 409
    assert sent == []
    # The same menu reflowed at a new width is accepted without waiting on a reparse.
    _screen[0] = wide
    assert tap(token()).status_code == 200
    assert sent == ["1"]


def test_send_accepts_a_menu_under_a_block_edge_after_a_width_reflow(monkeypatch, _screen):
    """Claude draws some dialogs under a full-width `▔` edge: refitting the pane redraws it
    at the new width, which must not refuse the card's answer token."""
    def screen(width, command="sleep 10s"):
        return (f"\u25cf Bash({command})\n{'\u2594' * width}\n Switch model?\n\n"
                " \u276f 1. Yes, switch\n   2. No, go back\n")
    question = {"prompt": "Switch model?", "answer_style": "menu",
                "options": ["Yes, switch", "No, go back"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen(40))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    _screen[0] = screen(90).replace("Switch model?", "Switch effort?")
    assert tap(token()).status_code == 409
    _screen[0] = screen(90)
    assert tap(token()).status_code == 200
    assert sent == ["1"]


def test_send_refuses_a_menu_whose_command_lost_a_literal_edge_glyph(monkeypatch, _screen):
    """A box's gutters are dropped from the answer key, but a command's own trailing glyph
    is not one: `rm -- draft│` and `rm -- draft` target different files."""
    def screen(cmd):
        return (f"{'─' * 50}\nRequesting permission for:\n   {cmd}\n\n"
                "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n")
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "No, cancel"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("rm -- draft\u2502"))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    _screen[0] = screen("rm -- draft")
    assert tap(token()).status_code == 409
    assert sent == []


def test_send_refuses_an_unboxed_menu_whose_last_option_lost_a_literal_bar(monkeypatch, _screen):
    """With no box open, the last row's closing `│` is the option's own text."""
    def screen(last):
        return f"Which file goes?\n\n\u2502 1. notes.txt\n\u2502 2. {last}"
    question = {"prompt": "Which file goes?", "answer_style": "menu",
                "options": ["notes.txt", "draft \u2502"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("draft \u2502"))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    _screen[0] = screen("draft")
    assert tap(token()).status_code == 409
    assert sent == []


def test_send_refuses_a_boxed_menu_whose_last_option_lost_a_literal_bar(monkeypatch, _screen):
    """The option's own closing `│` is not its box's border."""
    def screen(last, width=30):
        rows = ["Which file goes?", "\u276f 1. notes.txt", f"  2. {last}"]
        edge = "\u2500" * (width - 2)
        return "\n".join([f"\u256d{edge}\u256e",
                          *(f"\u2502 {r.ljust(width - 4)} \u2502" for r in rows),
                          f"\u2570{edge}\u256f"])
    question = {"prompt": "Which file goes?", "answer_style": "menu",
                "options": ["notes.txt", "draft \u2502"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("draft \u2502"))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    for width in (28, 30, 40):
        _screen[0] = screen("draft", width)
        assert tap(token()).status_code == 409
    assert sent == []
    _screen[0] = screen("draft \u2502")
    assert tap(token()).status_code == 200


@pytest.mark.parametrize("options", [{"1": "Build"}, 3, [], None])
def test_a_menu_with_malformed_options_still_has_a_frame(options):
    question = {"prompt": "Build it?", "answer_style": "menu", "options": options}
    assert Watcher().frame_fp("Build it?\n1. Build", question)


def test_send_refuses_a_menu_whose_file_write_lost_a_leading_bar(monkeypatch, _screen):
    """An unboxed menu's leading `│` can be the payload of the file it writes, not a
    gutter: approving `│ branch` must not write `branch`."""
    def screen(line):
        return (f"{'─' * 50}\nRequesting permission for:\n   cat > diagram.txt <<'EOF'\n"
                f"   {line}\n   EOF\n\nRun this command?\n> 1. Yes, run command\n"
                "  2. No, cancel\n")
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "No, cancel"]}
    for old in ("\u2502 branch", "\u2502 branch \u2502"):
        watcher = Watcher()
        watcher.states = [waiting(question, screen(old))]
        tap, token, sent = _send_app(monkeypatch, watcher)
        _screen[0] = screen("branch")
        assert tap(token()).status_code == 409
        assert sent == []


def test_send_refuses_a_menu_whose_framed_file_write_swapped_a_gutter(monkeypatch, _screen):
    """A heredoc can write a whole box: approving `│ tree │` must not write `┃ tree ┃`."""
    def screen(bar):
        return (f"{'─' * 50}\nRequesting permission for:\ncat > diagram.txt <<'EOF'\n"
                f"\u256d{'─' * 8}\u256e\n{bar} tree {bar}\n\u2570{'─' * 8}\u256f\nEOF\n\n"
                "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n")
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "No, cancel"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("\u2502"))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    _screen[0] = screen("\u2503")
    assert tap(token()).status_code == 409
    assert sent == []


def test_send_refuses_a_menu_whose_framed_file_write_merged_two_rows(monkeypatch, _screen):
    """A heredoc's own box is payload, not the dialog's: approving `│ a │` over `│ b │`
    must not write the one row `│ a b │`."""
    def screen(*rows):
        body = "\n".join(rows)
        return (f"{'─' * 50}\nRequesting permission for:\ncat > diagram.txt <<'EOF'\n"
                f"\u256d{'─' * 8}\u256e\n{body}\n\u2570{'─' * 8}\u256f\nEOF\n\n"
                "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n")
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "No, cancel"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("\u2502 a \u2502", "\u2502 b \u2502"))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    _screen[0] = screen("\u2502 a b \u2502")
    assert tap(token()).status_code == 409
    assert sent == []


def test_send_refuses_a_menu_whose_mixed_gutter_file_write_moved_a_glyph(monkeypatch, _screen):
    """A framed payload drawing both `│` and `┃`: swapping their sides, or which row has
    which, is a different file write."""
    def screen(*rows):
        body = "\n".join(rows)
        return (f"{'─' * 50}\nRequesting permission for:\ncat > diagram.txt <<'EOF'\n"
                f"\u256d{'─' * 8}\u256e\n{body}\n\u2570{'─' * 8}\u256f\nEOF\n\n"
                "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n")
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "No, cancel"]}
    light, heavy = "\u2502", "\u2503"
    for before, after in [((f"{light} tree {heavy}",), (f"{heavy} tree {light}",)),
                          ((f"{heavy} tree {heavy}",), (f"{heavy} tree {light}",)),
                          ((f"{light} a {light}", f"{heavy} b {heavy}"),
                           (f"{heavy} a {heavy}", f"{light} b {light}"))]:
        watcher = Watcher()
        watcher.states = [waiting(question, screen(*before))]
        tap, token, sent = _send_app(monkeypatch, watcher)
        _screen[0] = screen(*after)
        assert tap(token()).status_code == 409
        assert sent == []


def test_send_refuses_a_menu_whose_file_write_swapped_a_block_glyph(monkeypatch, _screen):
    """A glyph-only payload row is content, not a rule: approving a write of `███` must not
    write `░░░`."""
    def screen(glyph):
        return (f"{'─' * 50}\nRequesting permission for:\n   cat > bar.txt <<'EOF'\n"
                f"   {glyph * 8}\n   EOF\n\nRun this command?\n> 1. Yes, run command\n"
                "  2. No, cancel\n")
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "No, cancel"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("\u2588"))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    _screen[0] = screen("\u2591")
    assert tap(token()).status_code == 409
    assert sent == []


def test_send_refuses_a_menu_whose_file_write_lost_vertical_glyphs(monkeypatch, _screen):
    """Only a horizontal run is a rule a reflow redraws: approving a write of `││┃┃` must
    not write `│┃`."""
    def screen(row):
        return (f"{'─' * 50}\nRequesting permission for:\n   cat > bar.txt <<'EOF'\n"
                f"   {row}\n   EOF\n\nRun this command?\n> 1. Yes, run command\n"
                "  2. No, cancel\n")
    question = {"prompt": "Run this command?", "answer_style": "menu",
                "options": ["Yes, run command", "No, cancel"]}
    watcher = Watcher()
    watcher.states = [waiting(question, screen("\u2502\u2502\u2503\u2503"))]
    tap, token, sent = _send_app(monkeypatch, watcher)
    _screen[0] = screen("\u2502\u2503")
    assert tap(token()).status_code == 409
    assert sent == []
