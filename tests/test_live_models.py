"""Live Mode's model table: the server owns the list, the client only ever names a label.

Under test: table parsing and its no-config default, credential gating (a configured but
keyless entry is never offered), the rate card riding on the entry, and — the security
property shared with launchers — the WebSocket refusing any label the server did not
offer, so the client can never pick a model id or backend of its own."""

import asyncio
import json
from types import SimpleNamespace

import pytest
import starlette.websockets
from fastapi.testclient import TestClient

import openbus.live_providers as P
from openbus import gpt_live, server
from openbus import live as L

DEFAULTS = P._DEFAULT + P._CHAT_DEFAULT  # a table naming no chat model gets text's defaults

TABLE = [
    {
        "label": "Gemini 2.5",
        "model": "gemini-live-2.5-flash-native-audio",
        "proactive_audio": True,
    },
    {
        "label": "Gemini 3.1",
        "model": "gemini-3.1-flash-live-preview",
        "backend": "gemini-api",
        "rates": {"audio_in": 4, "audio_out": 16},
    },
]


@pytest.fixture(autouse=True)
def _live_on_without_keys(monkeypatch):
    """GPT-Live is added from outside the table when its key is set (it is an adapter, not a
    table entry): no key keeps it out, so a test covers the TABLE's own contribution."""
    monkeypatch.setenv("TMUXRC_LIVE_MODE", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def _configure(monkeypatch, *entries):
    monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps(entries))


def _menu():
    """The one list the client picks from."""
    return TestClient(server.app).get("/api/version").json()["live_models"]


def test_default_table_is_the_pre_table_behaviour(monkeypatch):
    monkeypatch.delenv("TMUXRC_LIVE_MODELS", raising=False)
    m, *chat = P.models()
    assert chat == P._CHAT_DEFAULT
    assert (m.model, m.backend) == ("gemini-live-2.5-flash-native-audio", "vertex")
    assert m.flags == {"proactive_audio": True} and m.rates == P._RATES_25
    assert m.available()  # Vertex gates on the project alone — creds resolve at call time
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    assert not m.available()  # no project: connect() could only fail, so never offered


def test_table_parses_inline_or_path_and_falls_back(monkeypatch, tmp_path):
    _configure(monkeypatch, *TABLE)
    a, b, *_ = P.models()
    assert (a.label, a.backend, a.flags) == (
        "Gemini 2.5",
        "vertex",
        {"proactive_audio": True},
    )
    # Missing rates fall back to 2.5's card per field — never a silent zero — except the
    # cached rates, which follow the entry's OWN uncached rate (no published discount).
    assert b.rates == (0.50, 2.00, 4.0, 16.0, 0.50, 4.0) and b.needs == ("GEMINI_API_KEY",)
    assert "AI Studio" in b.hint and "$4/$16" in b.hint
    p = tmp_path / "models.json"
    p.write_text(json.dumps(TABLE[:1]))
    monkeypatch.setenv("TMUXRC_LIVE_MODELS", str(p))
    assert [m.label for m in P.models()] == ["Gemini 2.5", "Gemini 3 Flash", "Claude Sonnet 5.5"]
    for bad in (
        "nope",
        "[]",
        json.dumps([{"label": "x", "model": "y", "backend": "wat"}]),
        json.dumps([TABLE[0], "not an entry"]),  # all-or-nothing: one bad entry sinks the list
    ):
        monkeypatch.setenv("TMUXRC_LIVE_MODELS", bad)
        assert P.models() == DEFAULTS


@pytest.mark.parametrize("field", ["label", "model"])
@pytest.mark.parametrize("invalid", ["", " \t\n", None, 42])
def test_table_rejects_empty_or_nonstring_identity(monkeypatch, field, invalid):
    entry = {**TABLE[0], field: invalid}
    _configure(monkeypatch, entry)
    assert P.models() == DEFAULTS


def test_table_trims_identity_and_round_trips_offered_label(monkeypatch):
    _configure(monkeypatch, {"label": "  Voice test \t", "model": " model-id \n"})
    offered = _menu()
    assert offered[0]["label"] == "Voice test"
    assert L.pick(offered[0]["label"]).model == "model-id"


def test_table_rejects_duplicate_normalized_labels(monkeypatch):
    _configure(
        monkeypatch,
        {"label": "Same", "model": "first"},
        {"label": " Same ", "model": "second"},
    )
    assert P.models() == DEFAULTS


def test_keyless_entry_is_configured_but_not_offered(monkeypatch):
    monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps(TABLE))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # GPT-Live joins the menu, not the table
    assert [m.label for m in P.models() if m.available()] == ["Gemini 2.5", "Gemini 3 Flash"]
    assert L.pick(None).label == "Gemini 2.5"  # no label → the first offered
    assert L.pick(None, text=True).label == "Gemini 3 Flash"  # ...for the session's mode
    assert L.pick("Gemini 3 Flash") is None  # the other mode's model is refused too
    assert L.pick("Gemini 3.1") is None  # configured, keyless: refused, not defaulted
    assert L.pick("rm -rf /") is None
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert L.pick("Gemini 3.1").backend == "gemini-api"


def test_version_lists_offered_labels_with_hints(monkeypatch):
    _configure(monkeypatch, *TABLE)
    got = _menu()
    # Offered first, then keyless entries greyed with the reason, as launchers show them.
    assert got == [
        {"label": "Gemini 2.5", "hint": "Vertex · $3/$12 per 1M audio", "text": False},
        {"label": "Gemini 3 Flash", "hint": "Vertex · $0.5/$3 per 1M text", "text": True},
        {"label": "Gemini 3.1", "hint": "No credentials: set GEMINI_API_KEY", "text": False,
         "unavailable": True},
        {"label": "Claude Sonnet 5.5", "hint": "No credentials: set ANTHROPIC_API_KEY",
         "text": True, "unavailable": True},
    ]


def test_only_chat_entries_are_text_models(monkeypatch):
    """Text lists chat models and Voice the rest: the realtime models that could reply in
    text are small, and a typed request deserves a real chat model."""
    assert P.LiveModel("Flash", "gemini-3-flash-preview", "vertex-chat").text
    assert P.LiveModel("Sonnet", "claude-sonnet-5-5", "anthropic").text
    assert not P.LiveModel("GPT", "gpt-realtime", "openai").text
    assert not P.LiveModel("Gemini", "gemini-live-2.5-flash-native-audio").text
    assert not gpt_live.ENTRY.text
    rated = P._coerce({"label": "Sonnet", "model": "m", "backend": "anthropic",
                       "rates": {"text_in": 2, "text_out": 10}})
    assert rated.hint == "Anthropic · $2/$10 per 1M text"
    # Configuring any chat entry replaces text's defaults rather than adding to them.
    _configure(
        monkeypatch, TABLE[0], {"label": "Mine", "model": "m", "backend": "vertex-chat"})
    assert [m.label for m in P.models()] == ["Gemini 2.5", "Mine"]


def test_gpt_live_joins_the_menu_on_its_key_alone(monkeypatch):
    """GPT-Live owns a whole session rather than a connection the seam can open, so it is
    not in TMUXRC_LIVE_MODELS at all. It still has to reach the same menu, under the same
    "only if its key is set" rule the table entries follow — /api/version is the one list
    the client picks from, so anything selectable has to appear in it, or the socket would
    refuse a pick the menu itself offered."""
    _configure(monkeypatch, *TABLE)

    def offered():
        return [m for m in _menu() if not m.get("unavailable")]

    without = offered()
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    with_key = offered()
    assert [m["label"] for m in with_key] == ["GPT-Live 1.2"] + [m["label"] for m in without]
    # First means default: no label picks GPT-Live; an explicit pick wins.
    assert L.pick(None).label == "GPT-Live 1.2"
    assert L.pick("Gemini 2.5").label == "Gemini 2.5"
    assert L.pick(None, text=True).label == "Gemini 3 Flash"  # voice only; Chat unchanged
    # Its own hint, not a rate card: GPT-Live bills voice by the MINUTE, so rendering the
    # per-1M-audio line every table entry gets would put a number on the picker that
    # describes nothing the user will be charged.
    assert with_key[0]["hint"] == "OpenAI · $0.05/min + backend"


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf")])
def test_table_rejects_rates_that_cannot_be_money(monkeypatch, bad):
    """A rate card is multiplied by token counts and summed into the status-bar total, so a
    negative one SUBTRACTS from the session cost and a NaN poisons it — and the picker
    advertises the same number. All-or-nothing, like every other malformed field: the
    operator gets the defaults and a warning, never a silently corrected price."""
    _configure(monkeypatch, {**TABLE[0], "rates": {"audio_out": bad}})
    assert P.models() == DEFAULTS


def test_a_configured_entry_may_claim_gpt_lives_label_and_wins_it(monkeypatch):
    """GPT-Live is added to the menu, not configured into the table, so nothing stops an
    operator from naming a table entry after it. One menu and one resolver is what keeps
    that from splitting: the row the picker shows and the model the socket opens are read
    off the same list, so the configured entry wins BOTH — rather than the menu showing two
    rows while the gate sent them both to the adapter, leaving the configured one
    unreachable."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    _configure(monkeypatch, {
        "label": "GPT-Live 1.2", "model": "gemini-live-2.5-flash-native-audio",
    })
    labels = [m["label"] for m in _menu()
              if not m["text"]]
    assert labels == ["GPT-Live 1.2"]  # one row, and it is the operator's
    assert L.pick("GPT-Live 1.2").model == "gemini-live-2.5-flash-native-audio"


def test_a_keyless_entry_still_owns_its_label_against_gpt_live(monkeypatch):
    """The reservation holds while the configured entry is KEYLESS and therefore off the
    menu. A label belongs to whoever configured it, not to whoever currently has
    credentials — otherwise the remembered pick "GPT-Live 1.2" would answer as the adapter
    today and as the operator's own model the moment their key landed, which is the one
    thing label-only selection exists to prevent. Unoffered means refused, not reassigned."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    _configure(
        monkeypatch,
        {"label": "Gemini 2.5", "model": "gemini-live-2.5-flash-native-audio"},
        {"label": "GPT-Live 1.2", "model": "gemini-3.1-flash-live-preview",
         "backend": "gemini-api"},
    )
    labels = [m["label"] for m in _menu()
              if not m["text"] and not m.get("unavailable")]
    assert labels == ["Gemini 2.5"]  # neither the keyless entry nor the adapter squatting it
    assert L.pick("GPT-Live 1.2") is None
    # The key lands: the label resolves to the model the operator named, never the adapter.
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert L.pick("GPT-Live 1.2").model == "gemini-3.1-flash-live-preview"


def _refused(c, path):
    """Connect and return the 1008 close the route answers an unoffered model with."""
    with pytest.raises(starlette.websockets.WebSocketDisconnect) as ei, c.websocket_connect(path):
        raise AssertionError("an unoffered model must close the socket")
    assert ei.value.code == 1008
    return ei.value


def test_live_ws_refuses_unoffered_label(monkeypatch):
    _configure(monkeypatch, *TABLE)
    c = TestClient(server.app)
    for label in ("Gemini 3.1", "gemini-live-2.5-flash-native-audio", "OpenAI"):
        assert "reload" in _refused(c, f"/api/live-mode?model={label}").reason


def test_nothing_offered_greys_every_row_and_names_the_cause(monkeypatch):
    """Flag on but every entry key-gated and keyless: the button still appears, so the
    greyed rows can say which key each needs, and a probe is told it is a credential
    problem — "reload the page" would be a lie here."""
    _configure(monkeypatch, *TABLE[1:])
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")  # and text's default Flash on the project
    c = TestClient(server.app)
    v = c.get("/api/version").json()
    assert v["live_enabled"] is True
    assert all(m.get("unavailable") for m in v["live_models"])
    flash = next(m for m in v["live_models"] if m["label"] == "Gemini 3 Flash")
    assert flash["hint"].endswith("GOOGLE_CLOUD_PROJECT or GEMINI_API_KEY")
    assert "key" in _refused(c, "/api/live-mode").reason


def test_gemini_starts_the_users_line_at_a_finished_caption_or_a_pause(monkeypatch):
    """Gemini captions a few words at a time: they join until a caption is marked finished, or
    at a word (a space or a capital) after a pause or the model's turn when none is, so a split
    word stays whole."""
    clock = iter([0, 2.0, 2.2, 5.0, 5.1, 9.0, 12.0, 15.0, 18.0, 18.5, 18.6])
    monkeypatch.setattr(P, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    def heard(text, finished=None, *, turn=False):
        said = SimpleNamespace(input_transcription=SimpleNamespace(text=text, finished=finished),
                               output_transcription=None, interrupted=False, turn_complete=turn)
        return SimpleNamespace(usage_metadata=None, tool_call=None, data=None, server_content=said)

    replies = [heard("please reba"), heard("se onto main", finished=True),  # a late rest
               heard("then merge."), heard(" check docs"), heard(" first."),  # words past a pause
               heard("Run tests"), heard("Push it"), heard("Deploy 2."),
               heard("10 today", turn=True), heard("Then tag"), heard("ged")]  # then quickly

    class Live:
        async def receive(self):
            for r in replies:
                yield r
            raise RuntimeError  # ends the test's read

    s = P._GeminiSession(Live(), images=False)

    async def read():
        out = []
        with pytest.raises(RuntimeError):
            async for ev in s.events():
                out += [(ev.text, ev.new)] if ev.kind == "transcript" else []
        return out
    assert asyncio.run(read()) == [("please reba", True), ("se onto main", False),
                                   ("then merge.", True), (" check docs", True), (" first.", False),
                                   ("Run tests", True), ("Push it", True), ("Deploy 2.", True),
                                   ("10 today", False),  # a capital opens a line; a digit not
                                   ("Then tag", True), ("ged", False)]
