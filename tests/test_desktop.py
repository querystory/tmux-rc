import subprocess

import pytest

from openbus import desktop, push

BLOCK = {"title": "api: deploy", "body": "Run the migration?", "tag": "block:%7"}


@pytest.fixture
def notified(monkeypatch):
    """What notify-send was asked to show; it exists and accepts everything."""
    shown = []

    def notify(argv, **_kwargs):
        shown.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(desktop.subprocess, "run", notify)
    monkeypatch.setattr(desktop.shutil, "which", lambda _name: "/usr/bin/notify-send")
    return shown


def test_block_notifies_with_its_title_and_question(notified):
    assert desktop.DesktopSender().send(BLOCK)
    assert notified[0][-2:] == ["api: deploy", "Run the migration?"]


def test_only_blocks_reach_the_desktop(notified):
    sender = desktop.DesktopSender()
    assert not sender.send({"title": "Chat needs you", "tag": "chat"})
    assert not sender.send({"title": "Ready: report", "tag": "scratch:report"})
    assert not notified


def test_no_notify_send_takes_nothing(notified, monkeypatch):
    monkeypatch.setattr(desktop.shutil, "which", lambda _name: None)
    assert not desktop.DesktopSender().send(BLOCK)
    assert not notified


def test_a_failed_notify_send_is_not_counted_as_sent(notified, monkeypatch):
    def broken(argv, **_kwargs):
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(desktop.subprocess, "run", broken)
    assert not desktop.DesktopSender().send(BLOCK)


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
