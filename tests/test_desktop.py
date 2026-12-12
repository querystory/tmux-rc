import pytest

from openbus import desktop, push

BLOCK = {"title": "api: deploy", "body": "Run the migration?", "tag": "block:%7"}


@pytest.fixture
def host(monkeypatch):
    """A fake tmux, Ghostty and notification server. `click` is the activation token the
    user's click carries (None: dismissed); `environ` is each client process's
    GHOSTTY_SURFACE_ID, if any."""
    state = {"click": None, "notified": [], "tmux": [], "presented": [], "environ": {},
             # pane %7 is in window @2, which sessions "api" and "view" both hold
             "clients": "101\tapi\t@1\n102\tview\t@2\n103\tother\t@3",
             "windows": "api\t@1\napi\t@2\nview\t@2\nother\t@3"}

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
    assert len(started) == 1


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
    assert host["tmux"] == [("select-window", "-t", "=view:@2"), ("select-pane", "-t", "%7")]


def test_click_falls_back_to_a_surface_on_the_session(host):
    host["environ"] = {"101": "0x10"}  # only api's client is in Ghostty, showing @1
    host["click"] = ""
    desktop.DesktopSender().show("%7", BLOCK)
    assert host["presented"] == [("0x10", "")]
    assert host["tmux"][0] == ("select-window", "-t", "=api:@2")


def test_click_with_no_ghostty_surface_on_the_pane_changes_nothing(host):
    host["environ"] = {"103": "0x30"}  # Ghostty shows only an unrelated session
    host["click"] = ""
    desktop.DesktopSender().show("%7", BLOCK)
    assert not host["tmux"]
    assert not host["presented"]


def test_fanout_offers_every_sender_and_counts_any():
    taken = []

    class Sender:
        def __init__(self, takes):
            self.takes = takes

        def send(self, payload):
            taken.append((self, payload))
            return self.takes

        def close(self):
            pass

    phone, laptop = Sender(takes=True), Sender(takes=False)
    assert push.Fanout(phone, laptop).send(BLOCK)
    assert [sender for sender, _ in taken] == [phone, laptop]
    assert not push.Fanout(Sender(takes=False), Sender(takes=False)).send(BLOCK)
