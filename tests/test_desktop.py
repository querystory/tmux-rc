import subprocess

import pytest

from openbus import desktop, push

BLOCK = {"title": "api: deploy", "body": "Run the migration?", "tag": "block:%7"}


@pytest.fixture
def host(monkeypatch):
    """A fake tmux (its clients, and the commands sent to it) and a fake notify-send whose
    answer is what the user did with the notification."""
    state = {"clients": "", "tmux": [], "notified": [], "answer": ""}

    def run(*args):
        if args[0] == "list-clients":
            return state["clients"]
        state["tmux"].append(args)
        return ""

    def notify(argv, **_kwargs):
        state["notified"].append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=state["answer"] + "\n")

    monkeypatch.setattr(desktop.tmux, "run", run)
    monkeypatch.setattr(desktop.tmux, "select_pane", lambda pane: state["tmux"].append(
        ("select-pane", pane)))
    monkeypatch.setattr(desktop.subprocess, "run", notify)
    monkeypatch.setattr(desktop.shutil, "which", lambda _name: "/usr/bin/notify-send")
    return state


def clients(*rows):
    return "\n".join("\t".join(map(str, row)) for row in rows)


def test_only_blocks_reach_the_desktop(host):
    started = []
    sender = desktop.DesktopSender(start=started.append)
    assert not sender.send({"title": "Chat needs you", "tag": "chat"})
    assert not sender.send({"title": "Ready: report", "tag": "scratch:report"})
    assert sender.send(BLOCK)
    assert len(started) == 1


def test_no_notify_send_takes_nothing(host, monkeypatch):
    monkeypatch.setattr(desktop.shutil, "which", lambda _name: None)
    assert not desktop.DesktopSender(start=lambda _work: None).send(BLOCK)


def test_block_notifies_with_its_title_and_question(host):
    host["clients"] = clients((200, "attached,focused", "/dev/pts/1", "%3"))
    desktop.DesktopSender().show("%7", BLOCK)
    argv = host["notified"][0]
    assert argv[-2:] == ["api: deploy", "Run the migration?"]
    assert not host["tmux"]  # dismissed, not clicked: tmux left alone


def test_pane_in_front_of_the_user_is_not_notified(host):
    # The most recently used focused client shows %7; an older one shows something else.
    host["clients"] = clients((100, "attached,focused", "/dev/pts/2", "%3"),
                              (200, "attached,focused", "/dev/pts/1", "%7"))
    desktop.DesktopSender().show("%7", BLOCK)
    assert not host["notified"]


def test_unfocused_terminal_does_not_count_as_in_front(host):
    # With focus-events on, a terminal in the background drops `focused`.
    host["clients"] = clients((200, "attached", "/dev/pts/1", "%7"))
    desktop.DesktopSender().show("%7", BLOCK)
    assert host["notified"]


def test_click_switches_the_latest_client_to_the_pane(host):
    host["clients"] = clients((100, "attached,focused", "/dev/pts/2", "%3"),
                              (300, "attached,focused", "/dev/pts/1", "%5"))
    host["answer"] = "default"
    desktop.DesktopSender().show("%7", BLOCK)
    assert host["tmux"] == [("switch-client", "-c", "/dev/pts/1", "-t", "%7"),
                            ("select-pane", "%7")]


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
