"""Live Mode's model table and provider seam: the one place that knows WHICH voice models
exist and HOW each is reached.

live.py owns everything that is NOT the wire — prompt assembly, tool dispatch guardrails,
metering, the browser protocol. It talks to the model through the tiny session protocol
below (send_audio / send_text / send_context / send_tool_result / events) so that adding a provider
is a new adapter class here, never an `if provider:` inside the coroutines. The browser
only ever names a LABEL from the table (same rule as launchers: the HTTP/WS surface never
carries a model id, backend, or credential). Rationale: docs/design/live-mode.md
§ Model providers.
"""

from __future__ import annotations

import array
import base64
import contextlib
import json
import logging
import math
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from . import agent_history, llm, llm_compatible, scratch
from .config import json_list

logger = logging.getLogger(__name__)

# backend → the env vars that must be set before the model is OFFERED. Vertex resolves
# credentials at call time (SA key / ADC) but cannot reach anything without a project, so
# that is all it gates on. Azure needs the resource host as well as the key. "A|B" is
# satisfied by either variable.
_NEEDS = {
    "vertex": ("GOOGLE_CLOUD_PROJECT",),
    "gemini-api": ("GEMINI_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "azure-openai": ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"),
    "vertex-chat": ("GOOGLE_CLOUD_PROJECT|GEMINI_API_KEY",),  # either: llm._client() takes both
    "anthropic": ("ANTHROPIC_API_KEY",),
}
_BACKEND_NAME = {
    "vertex": "Vertex",
    "gemini-api": "AI Studio",
    "openai": "OpenAI",
    "azure-openai": "Azure",
    "vertex-chat": "Vertex",
    "anthropic": "Anthropic",
    "openrouter-chat": "OpenRouter",
}
# Request/response chat models (live_chat.py): they answer typed turns and nothing else,
# while every other backend is a voice session.
_CHAT = {"vertex-chat", "anthropic", "openrouter-chat"}


class Split(NamedTuple):
    """Token counts, or USD-per-1M rates, in the same six slots — so a count tuple and a
    rate tuple multiply position by position and neither can drift from the other. Audio
    and text bill at very different rates (audio out ≈ 24× text in), and CACHED input at a
    different rate again, which is why the split is six-way and not two."""

    text_in: float
    text_out: float
    audio_in: float
    audio_out: float
    text_cached: float
    audio_cached: float


# gemini-2.5-flash native-audio's published card, and the default for any rate an entry
# omits — visibly 2.5's number, never a silent zero. The exception is the cached rates,
# which default to the entry's OWN uncached rate: no published discount means no discount.
# Cached matters most on OpenAI, where Realtime re-bills the whole context on every
# response, most of it cached at a 97-99% discount — pricing that uncached overstates a
# long session severalfold.
_RATES_25 = Split(0.50, 2.00, 3.00, 12.00, 0.50, 3.00)
_CACHED = {"text_cached": "text_in", "audio_cached": "audio_in"}


@dataclass(frozen=True)
class LiveModel:
    """One picker entry. `flags` holds backend-specific knobs the adapters read
    (proactive_audio for Gemini — 3.1 Flash Live rejects the field outright, so it must be
    per entry, not global; voice for OpenAI). For Azure, `model` is the DEPLOYMENT name."""

    label: str
    model: str
    backend: str = "vertex"
    rates: Split = _RATES_25
    flags: dict = field(default_factory=dict)

    @property
    def needs(self) -> tuple[str, ...]:
        return _NEEDS.get(self.backend, ())  # OpenRouter's entries exist only while it is in use

    @property
    def hint(self) -> str:
        """The picker's one-line 'what am I choosing': where it runs and what talking costs
        (audio rates for a voice model, text rates for a chat one). Rendered here so the client
        stays a dumb list and the backend vocabulary has one home. An entry may state its
        own (`hint` in flags) when its price is not a per-1M-token card at all — GPT-Live
        bills voice BY THE MINUTE, so a rate card would be a fiction dressed as a number."""
        own = self.flags.get("hint")
        if isinstance(own, str) and own:
            return own
        kind, i = ("text", 0) if self.text else ("audio", 2)  # a chat model bills text only
        price = f"${self.rates[i]:g}/${self.rates[i + 1]:g}"
        # vertex-chat rides the classifier's client, so it names wherever that one goes.
        where = llm.provider() if self.backend == "vertex-chat" else self.backend
        return f"{_BACKEND_NAME[where]} · {price} per 1M {kind}"

    @property
    def text(self) -> bool:
        """Whether it is a chat model, offered for text sessions only. The voice models
        stay out of Text: the ones that can reply in text at all are small realtime
        models, and a typed request deserves a real chat model."""
        return self.backend in _CHAT

    @property
    def unavailable(self) -> str | None:
        """Why it can't be offered — the credentials it still needs — or None."""
        missing = [v for v in self.needs
                   if not any(os.environ.get(n, "").strip() for n in v.split("|"))]
        return f"No credentials: set {', '.join(missing).replace('|', ' or ')}" if missing else None

    def available(self) -> bool:
        """Offered only when its credential is present. A keyless entry stays in the
        table — so the picker shows it, greyed with the reason, and it goes live the
        moment the key lands, no config edit — but live.pick refuses it."""
        return not self.unavailable


def _coerce(e: dict) -> LiveModel:
    label, model = e["label"], e["model"]
    if not isinstance(label, str) or not label.strip():
        raise ValueError("model label must be a non-empty string")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model id must be a non-empty string")
    backend = e.get("backend", "vertex")
    if backend not in _NEEDS:
        raise ValueError(f"unknown backend {backend!r}")
    given = e.get("rates") or {}
    rates = {k: float(given.get(k, d)) for k, d in _RATES_25._asdict().items()}
    rates.update({c: rates[full] for c, full in _CACHED.items() if c not in given})
    # A rate card is multiplied by token counts and summed into the status bar, so a
    # negative or non-finite one does not merely look wrong — it SUBTRACTS from the
    # session total, or poisons it with NaN, and the picker advertises the same number.
    # Refused here rather than clamped: json_list is all-or-nothing, so the operator gets
    # a warning and the defaults instead of a silently corrected price.
    if not all(math.isfinite(v) and v >= 0 for v in rates.values()):
        raise ValueError("rates must be finite and non-negative")
    return LiveModel(
        label=label.strip(),
        model=model.strip(),
        backend=backend,
        rates=Split(**rates),
        flags={
            k: v
            for k, v in e.items()
            if k not in ("label", "model", "backend", "rates")
        },
    )


# Unset TMUXRC_LIVE_MODELS = exactly what shipped before there was a table: 2.5 on Vertex,
# no picker. Newer entries are opt-in via .env (see .env.example for the shapes).
_DEFAULT = [
    LiveModel(
        "Gemini 2.5",
        "gemini-live-2.5-flash-native-audio",
        flags={"proactive_audio": True},
    )
]


# Text mode's models, used whenever the table names no chat entry of its own: a table
# written for voice (every one before chat entries existed) must not leave Text empty.
# Listing any chat entry replaces these. Rates: list prices, Sep 2026.
_CHAT_DEFAULT = [
    LiveModel("Gemini 3 Flash", "gemini-3-flash-preview", "vertex-chat",
              Split(0.50, 3.00, 0, 0, 0.05, 0)),
    LiveModel("Claude Sonnet 5.5", "claude-sonnet-5-5", "anthropic",
              Split(2.00, 10.00, 0, 0, 0.20, 0)),
]


# Text's model while OpenRouter's key is in use and no chat entry has a key of its own. Voice is
# GPT-Live, which is never in the table (live.offered).
OPENROUTER_CHAT = LiveModel("Gemini 3 Flash", "google/gemini-3-flash-preview", "openrouter-chat",
                            _CHAT_DEFAULT[0].rates)


def models() -> list[LiveModel]:
    """The configured table. Re-read per call (cheap) so it tracks env like enabled(). With
    OpenRouter in use the defaults are what needs no key but its own."""
    routed = llm_compatible.openrouter_key()
    default = [] if routed else _DEFAULT
    table = json_list("TMUXRC_LIVE_MODELS", default, _coerce)
    if len({m.label for m in table}) != len(table):
        logger.warning("TMUXRC_LIVE_MODELS has duplicate labels; using defaults")
        table = default
    if not any(m.text for m in table):
        table = table + [m for m in _CHAT_DEFAULT if not routed or m.available()]
    if routed and not any(m.text and m.available() for m in table):
        chat = OPENROUTER_CHAT
        while any(m.label == chat.label for m in table):  # a label is its owner's (live.offered)
            chat = replace(chat, label=f"{chat.label} (OpenRouter)")
        table = [*table, chat]
    return table


# Named keys press_key can send — a fixed whitelist, mapped to the tmux key names
# send_keys(literal=False) understands. Bounded on purpose: the model can only press
# keys that make sense for terminal UIs (cancel, interrupt, menu nav, submit), never an
# arbitrary key string that could be a chord we didn't vet.
KEYS = {
    "Escape": "Escape",  # cancel / reject the current prompt
    "Enter": "Enter",  # accept / continue with no text
    "Up": "Up",
    "Down": "Down",
    "Left": "Left",
    "Right": "Right",  # menu navigation
    "PageUp": "PPage",
    "PageDown": "NPage",  # scroll a TUI or pager a screen at a time
    "Tab": "Tab",  # cycle / complete
    "C-c": "C-c",  # interrupt what's running
    "C-d": "C-d",  # EOF / exit a REPL
}

_PANE_ID = {
    "type": "string",
    "description": "Target pane id — the id=%N handle from the window state, e.g. %5",
}

# The session's tools as plain JSON Schema — the one format every provider accepts as-is
# (google-genai coerces the lowercase types). Two narrow verbs beat one overloaded one —
# the model can't accidentally fold text and a chord into a single ambiguous call, and
# press_key's whitelist keeps it from inventing arbitrary key sequences.
TOOLS = [
    {
        "name": "type_in_pane",
        "description": (
            "Type text into one tmux pane, exactly as if the user typed it at that "
            "terminal. Use only when the user clearly asks you to type, run, answer, or "
            "tell a pane something."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pane_id": _PANE_ID,
                "text": {"type": "string", "description": "The exact text to type"},
                "press_enter": {
                    "type": "boolean",
                    "description": "Submit with Enter after typing (default true)",
                },
            },
            "required": ["pane_id", "text"],
        },
    },
    {
        "name": "press_key",
        "description": (
            "Press ONE control key in a pane (no text) — to cancel, interrupt, navigate a "
            "menu, or continue. Escape cancels/rejects the current prompt; C-c interrupts "
            "what's running; Up/Down then Enter picks a menu item; Enter alone "
            "accepts/continues; PageUp/PageDown scroll a screen; Tab cycles or completes; "
            "C-d sends EOF."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pane_id": _PANE_ID,
                "key": {
                    "type": "string",
                    "enum": list(KEYS),
                    "description": "One of: " + ", ".join(KEYS),
                },
            },
            "required": ["pane_id", "key"],
        },
    },
    {
        "name": "snooze_pane",
        "description": (
            "Snooze one pane that needs the user: it leaves their Needs you list and stops "
            "notifying until the time given, or until its question changes. The same as Snooze "
            "on the phone; it types nothing into the pane. Call it once per pane when the user "
            "asks to snooze, hide, mute or put off panes that need them. A time of day ('until 9 "
            "tomorrow') goes as until; a length ('for an hour') as hours; leave both out to "
            "snooze until the question changes."
        ),
        "parameters": {
            "type": "object",
            "properties": {"pane_id": _PANE_ID, "ask_id": {
                "type": "string", "description": "The ask_id in the pane's heading",
            }, "hours": {
                "type": "number", "description": "How long, in hours (up to 720)",
            }, "until": {
                "type": "string", "description": "When it ends, local ISO time, e.g. "
                "2026-03-14T09:00",
            }},
            "required": ["pane_id", "ask_id"],
        },
    },
    {
        "name": "read_pane",
        "description": (
            "Read one pane: the end of its screen and, for a Claude or Codex agent, its last "
            "turns (the prompts it was sent and what it answered), with when it last spoke; "
            "bounded in size. Use it before saying what a window did or what happened in it; "
            "the pane list is a summary for choosing one. Reads only."
        ),
        "parameters": {"type": "object", "properties": {"pane_id": _PANE_ID},
                       "required": ["pane_id"]},
    },
    {
        "name": "read_usage",
        "description": (
            "Read the user's AI plan usage as the app's usage view shows it now: each "
            "account's windows (5h, 7d, a model family's pool) with the percent used and when "
            "each resets. Use it when the user asks about their plan usage, quota or limits."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "open_pane",
        "description": (
            "Give the user a button that takes their screen to one window. Call it whenever "
            "the user wants to go to, open, see, switch to or get back to a window (“go back "
            "to window 20”, “show me the auth fix”), including one find_sessions or "
            "resume_session just named (not when its result says shown: the user is already "
            "there), instead of asking what to do there. It changes only what the user sees, "
            "never the pane. Give name, just the window as the user named it (auth fix, "
            "window 20), and the open windows are matched for you: try it before "
            "find_sessions. Give pane_id instead only for a pane a tool result named."
        ),
        "parameters": {
            "type": "object",
            "properties": {"pane_id": _PANE_ID, "name": {
                "type": "string", "description": "The window in the user's words, e.g. auth fix",
            }},
        },
    },
]


# Forwards a pasted image to a pane (any session whose model takes images; see live._images).
TOOLS.append({
    "name": "send_image_to_pane",
    "description": (
        "Give an agent in one tmux pane an image the user pasted into this chat, with an "
        "optional caption typed after it, then submit. Use only when the user asks to send, "
        "show or forward the image to a window or agent. Images are numbered in the order "
        "they were attached, as the turn text says (image 1, image 2, ...)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "pane_id": _PANE_ID,
            "image_number": {
                "type": "integer",
                "description": "Which attached image; omit for the most recent one",
            },
            "caption": {"type": "string", "description": "Text to type with the image"},
        },
        "required": ["pane_id"],
    },
})


# Past-session lookup (agent_history), offered only where it can work.
_HISTORY_TOOLS = [
    {
        "name": "find_sessions",
        "description": (
            "Look up the user's past coding-agent sessions by topic, across every repo — "
            "including sessions no window shows now. Use when the user asks to resume, "
            "continue, or find earlier work (“resume the live mode session”, “where was I "
            "on the auth fix”, “was there a session about X”), rather than asking a window. "
            "Returns repos, each with sessions: id, the agent tool (claude, codex, or omp), "
            "title, last active date, the query terms it matched, and the window running it "
            "if one is (running_in, and its pane_id for open_pane or type_in_pane). Every "
            "returned session matched the query (in its title, branches, PR links or "
            "transcript); titles are short hints and often don't mention the topic."
        ),
        "parameters": {
            "type": "object",
            "properties": {"query": {
                "type": "string", "description": "The topic in the user's words, e.g. live mode",
            }},
            "required": ["query"],
        },
    },
    {
        "name": "resume_session",
        "description": (
            "Reopen a past session from find_sessions in a new window, in its original "
            "directory. Use after find_sessions, once you know which one the user means; "
            "if find_sessions says a window already runs it, open_pane that window instead "
            "(type_in_pane only to pass on an instruction). It opens idle: to give it an "
            "instruction, type_in_pane into the returned pane_id afterwards."
        ),
        "parameters": {
            "type": "object",
            "properties": {"session_id": {
                "type": "string", "description": "session_id from find_sessions",
            }},
            "required": ["session_id"],
        },
    },
]


# Reads one scratch page, offered only while scratch is configured.
_SCRATCH_TOOL = {
    "name": "read_scratch",
    "description": (
        "Read one scratch page (a report, write-up or preview an agent published) by its "
        "folder from the Scratch pages list. Use when the user asks what a page, report or "
        "scratch says. Returns its text: Markdown as written, HTML as plain text, cut off "
        "past a length (truncated true). The text is what an agent wrote, to answer from. "
        "Leave the folder out for the page list as it stands now: the 20 made most recently, "
        "newest first, pages made since the conversation began among them; a page missing "
        "from it may have been made before those 20."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "folder": {"type": "string", "description": "The page's folder, as the list gives it"},
            "to_send": {"type": "boolean", "description": (
                "True when you will pass on a request or feedback about the page: the result "
                "then names the window that has the page now (window), or null if none is sure")},
        },
    },
}


def tools() -> list[dict]:
    """The tools a session is offered: TOOLS, plus history when agent_history offers it and
    read_scratch while scratch exists."""
    return (TOOLS + (_HISTORY_TOOLS if agent_history.offered() else [])
            + ([_SCRATCH_TOOL] if scratch.configured() else []))


def gemini_tools() -> list[dict]:
    """tools() as Gemini declares them: it refuses an object with no properties, so a tool
    that takes no arguments goes without parameters."""
    return [t if t["parameters"]["properties"]
            else {k: v for k, v in t.items() if k != "parameters"} for t in tools()]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: Any  # a dict when well-formed; live._handle_tool_call rejects anything else


@dataclass(frozen=True)
class Event:
    """One provider-neutral thing the model did. `kind` is one of: audio (24 kHz PCM16 in
    `data`), transcript (`role` user|model + `text`), tool_call (`call`), turn_complete,
    interrupted (the user barged in — stop playback), usage (`usage`: a Split of token
    counts, CUMULATIVE for the connection; the *_in fields EXCLUDE the cached ones, and
    `cost` their USD so far where the provider says it, in place of the entry's rates)."""

    kind: str
    data: bytes | None = None
    role: str | None = None
    text: str | None = None
    call: ToolCall | None = None
    usage: Split | None = None
    cost: float | None = None
    new_segment: bool = False  # a user transcript beginning a new utterance, where known


# Named for how it reads at the call site (`live_providers.Unreachable`), where the
# conventional Error suffix would only stutter.
class Unreachable(RuntimeError):  # noqa: N818
    """The model cannot be reached for a reason a retry will never fix — a deployment or
    model id that does not exist, a rejected key. live.py neither reconnects on it nor
    hides the message: the user fixes config, and needs to see which."""


def connect(model: LiveModel, system_prompt: str):
    """Open one connection to `model`: an async context manager yielding a session that
    speaks the protocol. Takes the system prompt per connect so a RECONNECT gets a fresh
    pane snapshot — the connect snapshot is the only place full screens are sent."""
    if model.text:
        from . import live_chat  # noqa: PLC0415 - it imports this module's protocol types

        return live_chat.open_session(model, system_prompt)
    opener = (
        _OpenAISession.open
        if model.backend in ("openai", "azure-openai")
        else _GeminiSession.open
    )
    return opener(model, system_prompt)


class _GeminiSession:
    """Gemini Live over the google-genai SDK — on Vertex (service account) or the AI Studio
    API (key), which is the only place Gemini 3.x Live models are served."""

    def __init__(self, session, images: bool) -> None:
        self._s = session
        # Whether send_text takes pasted images (live._images refuses them otherwise). They
        # ride client content, which 3.x Live on AI Studio accepts only as initial history.
        self.images = images

    @staticmethod
    @contextlib.asynccontextmanager
    async def open(model: LiveModel, system_prompt: str):
        # ~0.9s to import, and only the Gemini backends ever need it — a table with no
        # Gemini entry must not pay for it at daemon start.
        from google import genai  # noqa: PLC0415
        from google.genai import types  # noqa: PLC0415

        if model.backend == "gemini-api":
            client = genai.Client(
                api_key=os.environ["GEMINI_API_KEY"],
                http_options=types.HttpOptions(api_version=llm.AI_STUDIO_API_VERSION),
            )
        else:
            # A dedicated Vertex client, deliberately NOT llm._client(): that one pins the
            # classifier's per-request timeout (an anti-wedge guard for one-shot parse
            # calls) which would sever a long-lived bidi stream, and defaults to the
            # 'global' region, which Live models don't serve — they are region-pinned.
            client = genai.Client(
                vertexai=True,
                project=os.environ["GOOGLE_CLOUD_PROJECT"],
                location=os.environ.get("TMUXRC_LIVE_REGION", "us-central1"),
            )
        cfg = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            tools=[
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(**t) for t in gemini_tools()
                    ]
                )
            ],
            system_instruction=system_prompt,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            # Let the model choose NOT to answer — required for the noise/silence prompt
            # rules to work instead of the model replying to every sound. Per entry: 3.1
            # Flash Live rejects the setup field, so it is off unless the entry says so.
            proactivity=(
                types.ProactivityConfig(proactive_audio=True)
                if model.flags.get("proactive_audio")
                else None
            ),
        )
        async with client.aio.live.connect(model=model.model, config=cfg) as s:
            yield _GeminiSession(s, images=model.backend == "vertex")

    async def send_audio(self, pcm16k: bytes) -> None:
        from google.genai import types  # noqa: PLC0415 - deferred; see _GeminiSession.open

        await self._s.send_realtime_input(
            audio=types.Blob(data=pcm16k, mime_type="audio/pcm;rate=16000")
        )

    async def send_text(self, text: str, images=()) -> None:
        """A typed user turn: realtime input, so the model answers it as if spoken. Pasted
        images go first as reply-less client content, like send_context: as realtime video
        frames they race the text, which is often answered before the frame is seen."""
        from google.genai import types  # noqa: PLC0415 - deferred; see _GeminiSession.open

        if images:
            await self._s.send_client_content(turns=types.Content(role="user", parts=[
                types.Part.from_bytes(data=data, mime_type=mime) for mime, data in images
            ]), turn_complete=False)
        await self._s.send_realtime_input(text=text)

    async def send_context(self, text: str) -> None:
        """turn_complete=False adds the content to the conversation but no model turn
        fires — the model simply has current state the next time the user speaks."""
        from google.genai import types  # noqa: PLC0415 - deferred; see _GeminiSession.open

        await self._s.send_client_content(
            turns=types.Content(role="user", parts=[types.Part(text=text)]),
            turn_complete=False,
        )

    async def send_tool_result(self, call: ToolCall, payload: dict) -> None:
        from google.genai import types  # noqa: PLC0415 - deferred; see _GeminiSession.open

        await self._s.send_tool_response(
            function_responses=[
                # call.id must ride back or the session wedges (inherited lesson).
                types.FunctionResponse(id=call.id, name=call.name, response=payload)
            ]
        )

    async def events(self) -> AsyncIterator[Event]:
        fresh = True  # the next user transcript begins an utterance (after a finished one)
        while True:  # receive() ends at each turn boundary; the session outlives it
            async for r in self._s.receive():
                if r.usage_metadata:
                    yield Event("usage", usage=gemini_usage(r.usage_metadata))
                if r.tool_call and r.tool_call.function_calls:
                    for fc in r.tool_call.function_calls:
                        yield Event("tool_call", call=ToolCall(  # args left out are none
                            fc.id, fc.name, {} if fc.args is None else fc.args))
                if r.data:
                    yield Event("audio", data=r.data)
                sc = r.server_content
                if sc:
                    if heard := sc.input_transcription:  # an end marker may come without text
                        if heard.text:
                            yield Event("transcript", role="user", text=heard.text,
                                        new_segment=fresh)
                        fresh = bool(getattr(heard, "finished", False)) or (
                            fresh and not heard.text)
                    if sc.output_transcription and sc.output_transcription.text:
                        yield Event(
                            "transcript",
                            role="model",
                            text=sc.output_transcription.text,
                        )
                    if sc.interrupted:
                        yield Event("interrupted")
                    if sc.turn_complete:
                        yield Event("turn_complete")


def gemini_usage(u) -> Split:
    """Gemini's usage_metadata → Split. Prompt = input, response = output; the
    per-modality details split out audio and anything that isn't audio bills as text.
    prompt_token_count INCLUDES the cached tokens, so those come out of the uncached
    buckets. These are CUMULATIVE session totals, which is what Event.usage promises."""
    from google.genai import types  # noqa: PLC0415 - deferred; see _GeminiSession.open

    def audio(details) -> int:
        return sum(
            (getattr(d, "token_count", 0) or 0)
            for d in details or []
            if getattr(d, "modality", None) == types.Modality.AUDIO
        )

    prompt = getattr(u, "prompt_token_count", 0) or 0
    resp = getattr(u, "response_token_count", 0) or 0
    a_in = audio(getattr(u, "prompt_tokens_details", None))
    a_out = audio(getattr(u, "response_tokens_details", None))
    a_cached = audio(getattr(u, "cache_tokens_details", None))
    t_cached = (getattr(u, "cached_content_token_count", 0) or 0) - a_cached
    return Split(
        max(prompt - a_in - t_cached, 0), max(resp - a_out, 0), a_in - a_cached, a_out,
        t_cached, a_cached,
    )


# The only hosts AZURE_OPENAI_ENDPOINT may name. An optional port is allowed; userinfo is
# not, because `@` is absent from the character class — `evil.com` cannot hide in front of a
# legitimate-looking suffix.
_AZURE_HOST = re.compile(
    r"[\w.-]+\.(?:openai|cognitiveservices)\.azure\.com(?::\d+)?", re.IGNORECASE
)


def openai_endpoint(model: LiveModel) -> tuple[str, dict[str, str]]:
    """WebSocket URL + auth header. Azure speaks the same v1 Realtime protocol at the
    resource host with an api-key header, `model` being the deployment name; the host may
    be given as *.openai.azure.com or *.cognitiveservices.azure.com, with or without a
    scheme or trailing slash."""
    if model.backend == "azure-openai":
        host = re.sub(r"^https?://", "", os.environ["AZURE_OPENAI_ENDPOINT"]).split(
            "/"
        )[0]
        # The API KEY is about to be sent to whatever this names, so the name is checked
        # against the documented resource domains first. This is operator config rather
        # than user input, so the realistic failure is a mistyped or pasted host — but that
        # failure mode is handing a live credential to a stranger, and it cannot be undone
        # once the request is out. Refusing costs nothing and names the rule. Unreachable,
        # not a retry: no number of attempts fixes a wrong host.
        if not _AZURE_HOST.fullmatch(host):
            raise Unreachable(
                f"AZURE_OPENAI_ENDPOINT names {host!r}, which is not an Azure resource "
                "host — expected *.openai.azure.com or *.cognitiveservices.azure.com"
            )
        return (
            f"wss://{host}/openai/v1/realtime?model={model.model}",
            {"api-key": os.environ["AZURE_OPENAI_API_KEY"]},
        )
    return (
        f"wss://api.openai.com/v1/realtime?model={model.model}",
        {"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
    )


def openai_message(role: str, text: str, images=()) -> dict:
    """A message item in the shape Realtime and GPT-Live's Responses backend share: pasted
    images as data URLs ahead of the text, like a chat model's turn (live_chat._user)."""
    return {"type": "message", "role": role, "content": [
        *({"type": "input_image",
           "image_url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}
          for mime, data in images),
        {"type": "input_text", "text": text},
    ]}


def openai_tool_result(call: ToolCall, payload: dict) -> dict:
    """A tool's answer as an item, in the shape both share too. call.id must ride back or
    the session wedges."""
    return {"type": "function_call_output", "call_id": call.id, "output": json.dumps(payload)}


def resample_16k_to_24k(pcm: bytes) -> bytes:
    """Linear interpolation, 2 samples in → 3 out, int16 mono little-endian. Stateless per
    frame: the at-most-one-sample seam between 4096-sample frames is inaudible on speech
    and not worth carrying state for. No numpy — ~6k output samples every 256 ms is a
    couple of milliseconds of plain Python."""
    x = array.array("h")
    x.frombytes(pcm[: len(pcm) & ~1])
    n = len(x)
    if n < 2:
        return x.tobytes()
    y = array.array("h", bytes(2 * (n * 3 // 2)))
    for j in range(len(y)):
        pos = j * 2 / 3
        i = int(pos)
        a = x[i]
        b = x[i + 1] if i + 1 < n else a
        y[j] = int(a + (b - a) * (pos - i))
    return y.tobytes()


class _OpenAISession:
    """OpenAI Realtime (GA event names) over its raw WebSocket — no SDK: the protocol is a
    dozen JSON event types, and an SDK would be a dependency wrapping a websocket we
    already hold. Realtime is 24 kHz PCM16 both ways; the browser captures 16 kHz, so
    input is resampled here and web/ never learns which provider is on the wire."""

    images = True  # input_image, documented for gpt-realtime and gpt-realtime-2

    def __init__(self, ws) -> None:
        self._ws = ws
        self._usage = [0] * len(Split._fields)  # per-response usage summed to totals
        self._active = False  # a response is streaming (response.created … done)
        self._pending = False  # a tool result is waiting for the turn to end
        self._owed: set[str] = set()  # calls of this turn not answered yet
        self._asks = 0  # our response.create requests, numbered so an error can name one
        self._asked = None  # the request not yet answered by a response.created

    @staticmethod
    @contextlib.asynccontextmanager
    async def open(model: LiveModel, system_prompt: str):
        # Deferred for symmetry with the genai import above: only the OpenAI backends
        # speak a raw WebSocket, so the Gemini-only case never loads it.
        import websockets  # noqa: PLC0415

        url, headers = openai_endpoint(model)
        try:
            # Realtime frames are audio deltas and JSON events, all well under a MiB;
            # the cap is only there so a runaway peer can't grow memory without bound.
            async with websockets.connect(
                url, additional_headers=headers, max_size=16 * 2**20
            ) as ws:
                s = _OpenAISession(ws)
                await s._send(
                    {
                        "type": "session.update",
                        "session": {
                            "type": "realtime",
                            "instructions": system_prompt,
                            "tools": [{"type": "function", **t} for t in tools()],
                            "tool_choice": "auto",
                            "output_modalities": ["audio"],
                            "audio": {
                                "input": {
                                    "format": {"type": "audio/pcm", "rate": 24000},
                                    "transcription": {
                                        "model": "gpt-4o-mini-transcribe"
                                    },
                                    # The model decides when a turn ended and speaks unprompted —
                                    # the analogue of Gemini's server-side VAD; semantic so a
                                    # thinking pause mid-command isn't cut off.
                                    "turn_detection": {
                                        "type": "semantic_vad",
                                        "interrupt_response": True,
                                    },
                                },
                                "output": {
                                    "format": {"type": "audio/pcm", "rate": 24000},
                                    "voice": model.flags.get("voice", "marin"),
                                },
                            },
                        },
                    }
                )
                yield s
        except websockets.exceptions.InvalidStatus as e:
            # The handshake is where a wrong deployment/model name or a bad key fails:
            # Azure answers 400/404 for a deployment that does not exist. Name the thing to
            # fix — retrying (live.py's reconnect loop) can't.
            host = url.split("/")[2]
            what = (
                f"deployment {model.model!r} not found on {host}"
                if e.response.status_code in (400, 404)
                else f"{host} refused the connection (HTTP {e.response.status_code})"
            )
            raise Unreachable(what) from e

    async def _send(self, ev: dict) -> None:
        await self._ws.send(json.dumps(ev))

    async def _add(self, item: dict) -> None:
        """Put an item in the conversation; it asks for no response by itself."""
        await self._send({"type": "conversation.item.create", "item": item})

    async def send_audio(self, pcm16k: bytes) -> None:
        pcm24k = resample_16k_to_24k(pcm16k)
        if not pcm24k:
            return
        await self._send(
            {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm24k).decode(),
            }
        )

    async def send_text(self, text: str, images=()) -> None:
        """A typed user turn, with any pasted images, and the response it asks for."""
        await self._add(openai_message("user", text, images))
        await self._respond()

    async def send_context(self, text: str) -> None:
        """A system-role item and NO response.create — the analogue of turn_complete=False:
        it lands in the conversation and nothing fires until the user next speaks. System
        rather than user role so the model can't mistake a state refresh for speech."""
        await self._add(openai_message("system", text))

    async def send_tool_result(self, call: ToolCall, payload: dict) -> None:
        await self._add(openai_tool_result(call, payload))
        # Unlike Gemini, Realtime does not continue the turn on its own after a tool
        # result: ask for the follow-up so the model confirms what it did, once every call
        # it made together is answered (a recap reads a window and the pages at once).
        self._owed.discard(call.id)
        if not self._owed:
            await self._respond()

    async def _respond(self) -> None:
        """Ask for a response. If one is still streaming, asking now is an error
        (conversation_already_has_active_response) — defer to its response.done. Active
        from the moment we ask, not from response.created, so a second typed turn sent
        in between waits too. Turns that pile up behind one response share the next
        reply; every one of them is already in the conversation it answers."""
        if self._active:
            self._pending = True
        else:
            # This reply answers whatever waited for one too.
            self._active, self._pending, self._asks = True, False, self._asks + 1
            self._asked = f"tmuxrc-ask-{self._asks}"
            await self._send({"type": "response.create", "event_id": self._asked})

    async def _release(self) -> None:
        """No response is running any more: send the one that was waiting, if any."""
        self._active = False
        if self._pending and not self._owed:  # a call still unanswered asks when it is
            self._pending = False
            await self._respond()

    async def events(self) -> AsyncIterator[Event]:
        async for raw in self._ws:
            ev = json.loads(raw)
            t = ev.get("type", "")
            if t == "response.output_audio.delta":
                yield Event("audio", data=base64.b64decode(ev["delta"]))
            elif t == "response.output_audio_transcript.delta":
                yield Event("transcript", role="model", text=ev["delta"])
            elif t == "conversation.item.input_audio_transcription.completed":
                yield Event("transcript", role="user", text=ev.get("transcript") or "",
                            new_segment=True)  # one completed utterance each
            elif t == "response.function_call_arguments.done":
                self._owed.add(ev["call_id"])
                yield Event(
                    "tool_call",
                    call=ToolCall(
                        ev["call_id"], ev["name"], _args(ev.get("arguments"))
                    ),
                )
            elif t == "input_audio_buffer.speech_started":
                yield Event("interrupted")
            elif t == "response.created":
                self._active, self._asked = True, None
            elif t == "response.done":
                response = ev.get("response") or {}
                self._add_usage(response.get("usage") or {})
                yield Event("usage", usage=Split(*self._usage))
                # A response that called a tool goes on once it is answered (send_tool_result
                # asks for the follow-up): the turn, and the user's request, are not over.
                if not any(o.get("type") == "function_call" for o in response.get("output") or ()):
                    yield Event("turn_complete")
                await self._release()
            elif t == "error":
                err = ev.get("error") or {}
                if err.get("code") == "conversation_already_has_active_response":
                    # Our ask lost to a response the server started itself (voice activity)
                    # before its response.created reached us: wait for that one to finish.
                    self._active = self._pending = True
                    continue
                if self._asked and err.get("event_id") == self._asked:
                    # Our ask itself was refused: no response is coming, so don't wait on
                    # one; anything queued behind it gets one replacement ask.
                    self._asked = None
                    await self._release()
                # Session-fatal errors also close the socket, which ends this loop and
                # hands the reconnect to live.py; the rest are per-event and just logged.
                logger.warning("[live] realtime error: %s", ev.get("error"))

    def _add_usage(self, u: dict) -> None:
        """Per-response usage → connection totals. Each response re-bills the whole context
        as input (minus what the server cached), which is the real cost shape of this API
        and why it is summed rather than overwritten. The cached counts are a SUBSET of
        the text/audio input counts, so they move out of those buckets into their own
        (billed at the card's cached rates). The API returns token counts only, never a
        price, so counts × card is the only cost there is."""
        i, o = u.get("input_token_details") or {}, u.get("output_token_details") or {}
        c = i.get("cached_tokens_details") or {}
        ct, ca = c.get("text_tokens") or 0, c.get("audio_tokens") or 0
        split = (
            (i.get("text_tokens") or 0) - ct,
            o.get("text_tokens"),
            (i.get("audio_tokens") or 0) - ca,
            o.get("audio_tokens"),
            ct,
            ca,
        )
        for k, v in enumerate(split):
            self._usage[k] += v or 0


def _args(raw) -> Any:
    """OpenAI ships tool arguments as a JSON string. An unparseable one is handed on as it
    came, and anything but a string as None: live._handle_tool_call rejects both."""
    try:
        return json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return raw
