from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from jeepney import HeaderFields

from openbus import desktop, push

BLOCK = {"title": "api: deploy", "body": "Run the migration?", "tag": "block:%7"}


@pytest.fixture
def host(monkeypatch):
    """A fake tmux, Ghostty and notification server. `click` is the activation token the
    user's click carries (None: dismissed); `environ` is each client process's
    GHOSTTY_SURFACE_ID, if any."""
    state = {"click": None, "notified": [], "tmux": [], "presented": [], "environ": {},
             # pane %7 is in window @2, which sessions $1 (api) and $2 (view) both hold
             "clients": "101\t$1\t@1\t/dev/pts/1\n102\t$2\t@2\t/dev/pts/2\n"
                        "103\t$3\t@3\t/dev/pts/3\n104\t$2\t@2",  # 104: a control client
             "pane_ttys": ["/dev/pts/9"],
             "windows": "$1\t@1\n$1\t@2\n$2\t@2\n$3\t@3", "pid": "77"}

    def run(*args):
        if args[0] == "display-message":
            return "@2"
        if args[0] == "list-clients":
            return state["clients"]
        if args[0] == "list-windows":
            return state["windows"]
        state["tmux"].append(args)
        return ""

    def notify(title, body):
        state["notified"].append((title, body))
        return state["click"]

    monkeypatch.setattr(desktop.tmux, "run", run)
    monkeypatch.setattr(desktop.tmux, "rows", lambda *_: [[tty] for tty in state["pane_ttys"]])
    monkeypatch.setattr(desktop.tmux, "pane_pid", lambda _pane: state["pid"])
    monkeypatch.setattr(desktop, "notify", notify)
    monkeypatch.setattr(desktop, "present", lambda *args: state["presented"].append(args))
    monkeypatch.setattr(desktop, "_ghostty_surface", lambda pid: state["environ"].get(pid))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    return state


def test_only_blocks_reach_the_desktop(host):
    started = []
    sender = desktop.DesktopSender(start=started.append)
    assert not sender.send({"title": "Chat needs you", "tag": "chat"})
    assert not sender.send({"title": "Ready: report", "tag": "scratch:report"})
    assert sender.send(BLOCK)
    assert not sender.send(BLOCK | {"silent": True})  # a phone's buttons: no second banner
    assert len(started) == 1


def test_unread_banners_are_bounded(host):
    started = []
    sender = desktop.DesktopSender(start=started.append)
    assert [sender.send(BLOCK) for _ in range(desktop.WAITS_MAX + 1)][-2:] == [True, False]
    started.pop()()  # one dismissed
    assert sender.send(BLOCK)


def test_a_thread_that_cannot_start_gives_its_slot_back(host):
    def refuse(_work):
        raise RuntimeError
    sender = desktop.DesktopSender(start=refuse)
    assert not any(sender.send(BLOCK) for _ in range(desktop.WAITS_MAX + 1))
    sender.start = lambda work: None
    assert sender.send(BLOCK)


def test_a_click_never_opens_a_pane_that_reused_the_id(host, monkeypatch):
    host["environ"] = {"102": "0x20"}
    monkeypatch.setattr(desktop, "notify", lambda *_: host.update(pid="78") or "token-1")
    desktop.DesktopSender().show("%7", BLOCK)
    assert not host["tmux"]
    assert not host["presented"]


def test_no_session_bus_takes_nothing(host, monkeypatch):
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS")
    assert not desktop.DesktopSender(start=lambda _work: None).send(BLOCK)


def test_block_notifies_with_its_title_and_question(host):
    desktop.DesktopSender().show("%7", BLOCK)
    assert host["notified"] == [("api: deploy", "Run the migration?")]
    assert not host["tmux"]
    assert not host["presented"]  # dismissed, not clicked


def test_click_brings_forward_the_surface_already_on_the_window(host):
    host["environ"] = {"101": "0x10", "102": "0x20"}
    host["click"] = "token-1"
    desktop.DesktopSender().show("%7", BLOCK)
    assert host["presented"] == [("0x20", "token-1")]  # view's surface, which shows @2
    assert host["tmux"] == [("select-window", "-t", "$2:@2"), ("select-pane", "-t", "%7")]


def test_click_falls_back_to_a_surface_on_the_session(host):
    host["environ"] = {"101": "0x10"}  # only api's client is in Ghostty, showing @1
    host["click"] = ""
    desktop.DesktopSender().show("%7", BLOCK)
    assert host["presented"] == [("0x10", "")]
    assert host["tmux"][0] == ("select-window", "-t", "$1:@2")


def test_click_with_no_ghostty_surface_on_the_pane_changes_nothing(host):
    host["environ"] = {"103": "0x30"}  # Ghostty shows only an unrelated session
    host["click"] = ""
    desktop.DesktopSender().show("%7", BLOCK)
    assert not host["tmux"]
    assert not host["presented"]


def test_click_passes_over_a_client_running_inside_a_pane(host):
    """A viewer's client inherits the surface of the terminal that started the tmux server."""
    host["environ"] = {"101": "0x10", "102": "0x99"}
    host["pane_ttys"].append("/dev/pts/2")  # view's client runs in a pane
    host["click"] = ""
    desktop.DesktopSender().show("%7", BLOCK)
    assert host["presented"] == [("0x10", "")]


@pytest.fixture
def bus(monkeypatch):
    """A session bus whose notification server answers id 5; `signals` are what it then
    sends, as (seconds later, member, *body)."""
    state = SimpleNamespace(calls=[], signals=[], can=["actions", "body-markup"], clock=0.0)

    def call(message, **_):
        member = message.header.fields[HeaderFields.member]
        state.calls.append((member, message.body))
        return {"GetCapabilities": (state.can,), "Notify": (5,)}.get(member, ())

    def receive(_queue, timeout):
        after, member, *body = state.signals.pop(0)
        if timeout > 0 and after > timeout:  # past it, jeepney still hands over a queued one
            raise TimeoutError
        state.clock += after
        return SimpleNamespace(body=body, header=SimpleNamespace(
            fields={HeaderFields.member: member}))

    monkeypatch.setattr(desktop, "unwrap_msg", lambda body: body)
    monkeypatch.setattr(desktop, "Proxy",
                        lambda *_, **__: SimpleNamespace(AddMatch=lambda _rule: None))
    monkeypatch.setattr(desktop.time, "monotonic", lambda: state.clock)
    monkeypatch.setattr(desktop, "open_dbus_connection", lambda **_: nullcontext(SimpleNamespace(
        send_and_get_reply=call, filter=lambda _rule, **_: nullcontext(deque()),
        recv_until_filtered=receive)))
    return state


def test_a_click_answers_its_token_and_the_body_is_never_markup(bus):
    bus.signals = [(1, "NotificationClosed", 4, 2), (1, "ActivationToken", 5, "token-1"),
                   (0, "ActionInvoked", 5, "default")]
    assert desktop.notify("api", 'Run <a href="http://example.com">a</a> && b?') == "token-1"
    assert bus.calls[-1][1][4] == 'Run &lt;a href="http://example.com"&gt;a&lt;/a&gt; &amp;&amp; b?'
    bus.can, bus.signals = ["actions"], [(1, "NotificationClosed", 5, 2)]
    assert desktop.notify("api", "a && b") is None
    assert bus.calls[-1][1][4] == "a && b"  # a server without markup shows it as sent


def test_other_apps_notifications_do_not_extend_the_wait(bus):
    bus.signals = [(desktop.WAIT_SECONDS * 0.6, "NotificationClosed", 4, 2)] * 2
    with pytest.raises(TimeoutError):
        desktop.notify("api", "Go?")
    bus.clock, bus.signals = 0.0, [(desktop.WAIT_SECONDS, "NotificationClosed", 4, 2),
                                   (1, "ActionInvoked", 5, "default")]
    with pytest.raises(TimeoutError):  # a click queued past the hour only clears it
        desktop.notify("api", "Go?")


@pytest.mark.parametrize(("subscribed", "phone", "laptop", "sent", "banner"), [
    (True, True, False, True, True),
    (False, False, True, True, True),  # a desktop alone counts as sent
    (False, False, False, False, True),
    (True, False, True, False, False),  # the phone's queue is full: later, for both
])
def test_fanout_misses_no_phone_and_shows_no_banner_twice(subscribed, phone, laptop, sent, banner):
    shown = []
    phones = SimpleNamespace(send=lambda _: phone, delivered=lambda endpoint: [endpoint],
                             store=SimpleNamespace(subscriptions=lambda: subscribed))
    both = push.Fanout(phones, SimpleNamespace(send=lambda p: shown.append(p) or laptop))
    assert both.send(BLOCK) == sent
    assert bool(shown) == banner
    assert both.delivered("e") == ["e"]  # /api/push/sent
