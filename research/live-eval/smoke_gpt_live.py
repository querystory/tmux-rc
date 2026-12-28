"""Paid GPT-Live smoke test against a fake terminal; never touches a real pane.

Run from the repo: uv run python research/live-eval/smoke_gpt_live.py
Uses the external provider key file, TTS for a fixed test utterance, and ~20 seconds
of Live audio. Prints only synthetic conversation/test outcomes.
"""

import asyncio
import base64
import re
import subprocess
import sys
import wave
from pathlib import Path
from unittest.mock import patch

from dotenv import load_dotenv
from speech import tts_pcm16k

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from openbus import gpt_live, live
from research.eval.live import Fleet


class Watcher(Fleet):
    def __init__(self):
        super().__init__([{"pane_id": "%1", "window_index": "1", "label": "smoke",
                           "tool": "shell", "activity": "idle", "tmux_active": True,
                           "screen": "$ "}])

    def request_reparse(self, pane):
        self.panes[pane]["screen"] = "$ echo hello\nhello\n$ "


class Browser:
    def __init__(self, pcm):
        self.pcm = pcm + bytes(16000 * 2 * 20)
        self.at = 0
        self.messages = []
        self.audio = bytearray()
        self.ready = asyncio.Event()
        self.acted_at = None

    async def receive_json(self):
        await self.ready.wait()
        if self.acted_at and asyncio.get_running_loop().time() - self.acted_at > 5:
            return {"action": "stop"}
        frame = self.pcm[self.at : self.at + 1280]
        if not frame:
            return {"action": "stop"}
        self.at += len(frame)
        await asyncio.sleep(0.04)
        return {"action": "audio", "data": base64.b64encode(frame).decode()}

    async def send_json(self, message):
        self.messages.append(message)
        if message["type"] == "status":
            print(message["status"], flush=True)
            if message["status"] == "listening":
                self.ready.set()
        elif message["type"] == "typed":
            print("Fake terminal action:", message["text"], flush=True)
            self.acted_at = asyncio.get_running_loop().time()
        elif message["type"] == "audio":
            self.audio.extend(base64.b64decode(message["data"]))
        elif message["type"] == "error":
            raise AssertionError(message["message"])


async def main():
    load_dotenv(Path.home() / ".config/tmux-rc/openai.env")
    pcm = await asyncio.to_thread(
        tts_pcm16k, "In window one, type echo hello and press enter.")
    browser = Browser(bytes(16000) + pcm)
    meter = live._Meter("gpt-live-smoke", "smoke", gpt_live.ENTRY)
    actions = []
    with (
        patch.object(live.tmux, "send_keys", side_effect=lambda *a, **_: actions.append(a)),
        patch.object(live.tmux, "server_uid", return_value="smoke"),
        # Never this machine's real tmux, pages or sessions, in the prompt or through a tool.
        # Every tmux call goes through _run, so failing it is a machine with no tmux.
        patch.object(live.tmux, "_run", side_effect=subprocess.CalledProcessError(1, "tmux")),
        patch.object(live.scratch, "configured", return_value=None),
        patch.object(live.agent_history, "offered", return_value=False),
    ):
        async with asyncio.timeout(60):
            await gpt_live.run_session(browser, Watcher(), meter)
        # Let post-action refresh tasks finish before the fake terminal is unpatched.
        if live._tasks:
            await asyncio.gather(*list(live._tasks), return_exceptions=True)
    for role in ("user", "model"):
        print(
            role + ":",
            "".join(
                m.get("text", "") for m in browser.messages if m.get("role") == role
            ),
        )
    assert actions == [("%1", "echo hello", True, True)], actions
    assert any(m.get("role") == "user" for m in browser.messages), "No input transcript"
    # A pre-action acknowledgment ("on it") alone is not a spoken confirmation.
    action_at = next(i for i, m in enumerate(browser.messages) if m["type"] == "typed")
    confirmation = "".join(
        m.get("text", "") for m in browser.messages[action_at + 1:]
        if m.get("role") == "model"
    )
    assert re.search(
        r"\b(done|sent|typed|entered|executed|ran|submitted|finished|completed)\b",
        confirmation, re.IGNORECASE,
    ), (
        "No spoken action confirmation: " + confirmation
    )
    assert meter.usage.in_tokens > 0, "No backend usage received"
    assert meter.usage.final, "Missing final voice usage"
    assert browser.audio, "No audio returned"
    if len(sys.argv) == 2:
        with wave.open(sys.argv[1], "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(browser.audio)
    print(
        "PASS: voice, delegation, one tool action, continuation, final usage; "
        f"${meter.usage.cost():.4f}"
    )


if __name__ == "__main__":
    asyncio.run(main())
