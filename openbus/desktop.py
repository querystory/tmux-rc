"""Desktop notifications, over D-Bus, on the machine the daemon runs on.

A sender with PushSender's shape (send/close), so PushManager hands it the very payloads
it pushes to phones: a pane blocked on the user reaches the desktop under the same settle,
once-per-turn and rate rules, for every agent the watcher reads. Only those blocks
(`block:<pane>` tags) are its business; a chat card or a landed page is the app's.

It notifies even when the pane is on screen. tmux cannot say which client the user is
looking at: with one terminal tab per client, every client reports itself focused (with
`focus-events` off, and with it on for clients attached before), so "in front" guesses
wrong exactly when the user has switched tabs, the case a notification is for. A banner
too many is cheaper than a block missed.

A click shows the pane in a terminal attached to its session, preferring one already
showing its window (another client on the session switches window): a Ghostty client's
environment names its surface (GHOSTTY_SURFACE_ID), which Ghostty's present-surface action
brings forward, switching tab and split, with the activation token GNOME hands the click
so Wayland lets the window come to the front. In any other terminal, or when no client is
on the pane's session, the click only dismisses.

Notifications go over D-Bus directly, not through notify-send: libnotify 0.8.8 reports
"actions are not supported" against GNOME 50, which does support them, and shows the
notification unclickable. GNOME sends the click only to the connection that posted it.
"""

from __future__ import annotations

import html
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from jeepney import DBusAddress, DBusErrorResponse, HeaderFields, MatchRule, new_method_call
from jeepney.bus_messages import message_bus
from jeepney.io.blocking import Proxy, open_dbus_connection
from jeepney.wrappers import unwrap_msg

from . import config, tmux

logger = logging.getLogger(__name__)

ICON = config.WEB_DIR / "icon.svg"
# A notification holds a thread until it is clicked or dismissed. GNOME keeps unclicked
# ones in its tray indefinitely, so a wait is cut off after an hour: a click later than
# that only clears it, which is no loss for a question that old.
WAIT_SECONDS = 3600.0
WAITS_MAX = 32  # each holds a thread and a connection
NOTIFICATIONS = DBusAddress("/org/freedesktop/Notifications",
                            bus_name="org.freedesktop.Notifications",
                            interface="org.freedesktop.Notifications")
GHOSTTY = DBusAddress("/com/mitchellh/ghostty", bus_name="com.mitchellh.ghostty",
                      interface="org.gtk.Actions")


def _background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="tmux-rc-desktop", daemon=True).start()


def _ghostty_surface(client_pid: str) -> str | None:
    try:
        env = Path(f"/proc/{client_pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return None
    return next((e.split(b"=", 1)[1].decode() for e in env
                 if e.startswith(b"GHOSTTY_SURFACE_ID=")), None)


def notify(title: str, body: str) -> str | None:
    """Show a notification and wait for it: the activation token of a click ("" if GNOME
    sent none), None when it was dismissed; TimeoutError after WAIT_SECONDS."""
    with open_dbus_connection(bus="SESSION") as bus:
        signals = MatchRule(type="signal", interface=NOTIFICATIONS.interface,
                            path=NOTIFICATIONS.object_path)
        Proxy(message_bus, bus, timeout=5).AddMatch(signals)
        (can,) = unwrap_msg(bus.send_and_get_reply(
            new_method_call(NOTIFICATIONS, "GetCapabilities"), timeout=5))
        if "body-markup" in can:  # the body is a pane's own words, never markup or a link
            body = html.escape(body, quote=False)
        # The token, the click and a close can all arrive before Notify's reply.
        with bus.filter(signals, bufsize=16) as queue:
            reply = bus.send_and_get_reply(new_method_call(
                NOTIFICATIONS, "Notify", "susssasa{sv}i",
                ("tmux-rc", 0, str(ICON), title, body, ["default", "Show"], {}, -1)), timeout=5)
            (ours,) = unwrap_msg(reply)
            server = reply.header.fields.get(HeaderFields.sender)  # a restarted one reuses ids
            token = ""
            deadline = time.monotonic() + WAIT_SECONDS  # another app's signals don't extend it
            while True:
                signal = bus.recv_until_filtered(queue, timeout=deadline - time.monotonic())
                if time.monotonic() > deadline:  # jeepney hands over a queued one past it
                    raise TimeoutError
                if signal.header.fields.get(HeaderFields.sender) != server or tuple(
                        signal.body[:1]) != (ours,):
                    continue
                member = signal.header.fields[HeaderFields.member]
                if member == "ActivationToken":
                    token = "".join(signal.body[1:2])  # a server may omit it
                elif member == "ActionInvoked":
                    return token
                elif member == "NotificationClosed":
                    return None


def present(surface: str, token: str) -> None:
    """Ghostty's present-surface: switch to the surface's tab and split, and with a click's
    activation token, raise its window."""
    with open_dbus_connection(bus="SESSION") as bus:
        unwrap_msg(bus.send_and_get_reply(new_method_call(
            GHOSTTY, "Activate", "sava{sv}",
            ("present-surface", [("t", int(surface, 16))],
             {"activation-token": ("s", token)} if token else {})), timeout=5))


def show_pane(pane_id: str, token: str = "") -> bool:
    """Bring `pane_id` forward in the Ghostty surface whose tmux client is on its window,
    preferring one already showing that window. False when no Ghostty surface is. A client
    inside a pane (a viewer) is passed over: its environment is the tmux server's, whose
    GHOSTTY_SURFACE_ID is the terminal that started the server."""
    window = tmux.run("display-message", "-p", "-t", pane_id, "#{window_id}")
    clients = [row.split("\t") for row in tmux.run(
        "list-clients", "-F", "#{client_pid}\t#{session_id}\t#{window_id}\t#{client_tty}"
    ).splitlines()]
    clients = [c for c in clients if len(c) == 4 and c[3]]  # a control client has no tty
    nested = {tty for tty, in tmux.rows("list-panes", "#{pane_tty}")}
    sessions = {row.split("\t")[0] for row in tmux.run(
        "list-windows", "-a", "-F", "#{session_id}\t#{window_id}").splitlines()
        if row.endswith(f"\t{window}")}
    candidates = sorted((c for c in clients if c[1] in sessions and c[3] not in nested),
                        key=lambda c: c[2] != window)
    for pid, session, *_ in candidates:
        if surface := _ghostty_surface(pid):
            tmux.run("select-window", "-t", f"{session}:{window}")
            tmux.run("select-pane", "-t", pane_id)
            present(surface, token)
            return True
    return False


class DesktopSender:
    def __init__(self, start: Callable[[Callable[[], None]], None] = _background):
        self.start = start
        self.waits = threading.BoundedSemaphore(WAITS_MAX)
        self.available = bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
        if not self.available:
            logger.warning("desktop notifications on, but there is no D-Bus session bus")

    def send(self, payload: dict) -> bool:
        tag = str(payload.get("tag", ""))
        if not self.available or not tag.startswith("block:"):
            return False
        # A silent one renews a phone's buttons on a question the desktop already showed.
        if payload.get("silent") or not self.waits.acquire(blocking=False):
            return False

        def work() -> None:
            try:
                self.show(tag.removeprefix("block:"), payload)
            finally:
                self.waits.release()

        try:
            self.start(work)
        except RuntimeError:  # no thread to spare: the slot goes back
            self.waits.release()
            return False
        return True

    def close(self) -> None:
        pass  # a notification still on screen outlives the daemon; its wait thread does not

    def show(self, pane_id: str, payload: dict) -> None:
        try:
            birth = tmux.pane_pid(pane_id)  # a tmux restarted meanwhile reuses the id
            token = notify(payload.get("title") or pane_id, payload.get("body") or "")
            if token is not None and not (
                    birth == tmux.pane_pid(pane_id) and show_pane(pane_id, token)):
                logger.info("desktop notification for %s clicked; no Ghostty tab shows it",
                            pane_id)
        except TimeoutError:
            pass
        except (OSError, ValueError, subprocess.SubprocessError, DBusErrorResponse,
                RuntimeError):  # a bus address jeepney can't dial (macOS's launchd:)
            logger.warning("desktop notification for %s failed", pane_id, exc_info=True)
