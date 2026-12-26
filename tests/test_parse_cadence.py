"""Parse cadence: the LLM runs on a real content change (vs. the last PARSE) or on a
forced reparse — never on a timer. An unchanged screen must cost zero classify/parse
calls no matter how long it sits, and a slowly-drifting screen must still re-parse on content
alone (the parse-cadence note atop openbus/watcher.py; the ~58%-duplicate finding)."""

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import openbus.watcher as W
from openbus.watcher import Watcher


class _Pane:
    def __init__(self, pid="%1", label="work", current_command="bash"):
        self.id = pid
        self.pid = None  # no process: no agent transcript to read
        self.current_command = current_command  # real classify() anchors tool on this
        self.label = label
        self.title = self.display_title = label
        self.session = "work"
        self.window_index = "0"
        self.window_name = label
        self.session_active = True
        self.fit = ""  # never fitted (openbus/fit.py)


def needs_you(state):  # the phone's needsYou (web/m/pane-model.js)
    return state.get("activity") == "waiting" and state.get("waiting_on") != "external"


def _harness(monkeypatch, frame_holder):
    """A Watcher whose capture returns frame_holder[0] and whose classify is a counter."""
    calls = {"n": 0}
    monkeypatch.setattr(W.tmux, "capture_pane", lambda pid, mark_dim=False, **_kw: frame_holder[0])
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "srv:1:%1")

    def fake_classify(pane, text, **_kw):
        calls["n"] += 1  # one call == one LLM parse
        return {"activity": "idle", "events": [], "label": pane.label, "tool": "shell"}

    monkeypatch.setattr(W, "classify", fake_classify)
    # use_llm=False keeps the watcher fully off real LLM code (classify is stubbed above,
    # and the idle summarizer never reaches the network) so the test is CI-isolated.
    return Watcher(target=None, use_llm=False), calls


def test_states_carry_session_identity(monkeypatch):
    # Both tick paths must stamp the structural tmux identity (_stamp_identity) — the
    # phone groups windows under their session and follows per-session focus from it.
    frame = ["$ idle prompt"]
    w, _ = _harness(monkeypatch, frame)
    pane = _Pane()
    for _ in range(2):  # parse path first, then the cached (unchanged-screen) path
        w._forced_this_tick = set()
        s = w._tick_pane(pane)
        assert (s["session"], s["window_index"], s["window_name"], s["session_active"]) \
            == ("work", "0", "work", True)


def test_transcript_model_wins_over_the_screens(monkeypatch):
    # The transcript's model is exact; the parser's is a reading of the screen (absent on
    # a narrow pane). It stands on both tick paths, and with no transcript the parse does.
    frame = ["> idle prompt"]
    w, _ = _harness(monkeypatch, frame)
    read = [{"model": "Sonnet 5"}, {}]
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "activity": "idle", "events": [], "tool": "claude", **read.pop(0)})
    ran = ["Opus 5.5"]
    monkeypatch.setattr(W.transcript, "model", lambda pane, text: ran[0])
    pane = _Pane()
    for _ in range(2):  # parse tick, then a cached (unchanged) tick
        w._forced_this_tick = set()
        assert w._tick_pane(pane)["model"] == "Opus 5.5"
    ran[0] = "Fable 5.2"  # a later reply under /model: the screen needn't move for it
    w._forced_this_tick = set()
    before = Watcher._deck_fp([{**w._state[pane.id], "model": "Opus 5.5"}])
    assert w._tick_pane(pane)["model"] == "Fable 5.2"
    assert Watcher._deck_fp([w._state[pane.id]]) != before  # the phone is told
    frame[0], ran[0] = "> another prompt", None  # no transcript: the screen's read, if any
    w._forced_this_tick = set()
    assert "model" not in w._tick_pane(pane)


def test_refined_label_survives_idle_ticks(monkeypatch):
    # classify may refine label to the agent's own session name; an unchanged-screen
    # tick must NOT revert it to the tmux label. A tmux-side RENAME still wins.
    frame = ["$ x"]
    w, _ = _harness(monkeypatch, frame)
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "activity": "idle", "events": [], "tool": "shell",
        "label": "agent-name", "tmux_label": pane.label})  # as classify.py emits
    pane = _Pane()
    for _ in range(2):  # parse tick, then a cached (unchanged) tick
        w._forced_this_tick = set()
        assert w._tick_pane(pane)["label"] == "agent-name"
    w._forced_this_tick = set()
    assert w._tick_pane(_Pane(label="renamed"))["label"] == "renamed"


def test_explicit_title_wins_over_inferred_name_on_parse_cache_and_rename(monkeypatch):
    w, _ = _harness(monkeypatch, ["Webhook Retry Queue · GPT-6-Astra medium"])
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "activity": "idle", "events": [], "tool": "codex",
        "session": "Webhook Retry Queue",
        "label": "Webhook Retry Queue", "tmux_label": pane.label})
    pane = _Pane(label="shop-api-0:17")
    pane.display_title = "Working | shop-api | docs/order-sync"
    for _ in range(2):
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
        assert state["title"] == pane.display_title
    pane.label = "renamed:17"
    w._forced_this_tick = set()
    renamed = w._tick_pane(pane)
    assert renamed["title"] == pane.display_title
    assert renamed["label"] == "renamed:17"


def test_codex_title_matching_tmux_label_is_still_a_conversation_name(monkeypatch):
    w, _ = _harness(monkeypatch, ["work · GPT-6-Astra medium"])
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "activity": "idle", "events": [], "tool": "codex", "session": pane.label,
        "label": pane.label, "tmux_label": pane.label})
    pane = _Pane()
    pane.display_title = None
    w._forced_this_tick = set()
    assert w._tick_pane(pane)["title"] == "work"


@pytest.mark.parametrize("initial_title", [None, "Set title"])
@pytest.mark.parametrize("initial_tool", [None, "unknown", "codex"])
@pytest.mark.parametrize("replacement", ["shell", "gemini"])
def test_bootstrap_title_survives_cached_ticks_but_explicit_title_wins(
    monkeypatch, initial_title, initial_tool, replacement,
):
    w, _ = _harness(monkeypatch, ["unchanged idle screen"])
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "pane_id": pane.id, "label": pane.label, "tool": "codex",
        "activity": "idle", "events": []})
    pane = _Pane()
    pane.display_title = initial_title
    pane.pid = "100"
    w._birth[pane.id] = pane.pid
    w._boot[pane.id] = {"name": "Fix search", "summary": "Worked on search", "tool": initial_tool}
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: [pane])
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: pane.id)
    w._tick()
    assert w.states[0]["title"] == (initial_title or "Fix search")
    pane.display_title = None
    assert w._tick_pane(pane)["title"] == "Fix search"
    pane.display_title = "Explicit title"
    assert w._tick_pane(pane)["title"] == "Explicit title"
    # Even the full tick (which merges bootstrap again) must not resurrect the
    # old conversation name after an explicit tool change.
    pane.display_title = None
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "pane_id": pane.id, "label": pane.label, "tool": replacement,
        "activity": "idle", "events": []})
    assert w.states[0]["session_summary"] == "Worked on search"
    w._force_parse.add(pane.id)
    w._tick()
    assert w.states[0]["title"] is None
    assert w.states[0]["session_summary"] is None  # the old program's story, gone with it
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "pane_id": pane.id, "label": pane.label, "tool": "codex",
        "activity": "idle", "events": []})
    w._force_parse.add(pane.id)
    w._tick()
    assert w.states[0]["title"] is None


def test_bootstrap_title_survives_fresh_parse_before_outer_tick_merge(monkeypatch):
    w, _ = _harness(monkeypatch, ["conversation output"])
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "activity": "idle", "tool": "codex", "events": [], "label": pane.label})
    pane = _Pane()
    pane.display_title = None
    w._forced_this_tick = set()
    state = w._tick_pane(pane)
    state.update(bootstrap_title="Fix search", bootstrap_tool="codex")
    w._forced_this_tick = {pane.id}
    # Startup/new-pane progressive publication happens before the outer bootstrap
    # merge; that intermediate card must retain the already-visible name too.
    assert w._tick_pane(pane)["title"] == "Fix search"


def test_semantic_title_survives_omission_but_new_name_and_tool_win(monkeypatch):
    w, _ = _harness(monkeypatch, ["conversation output"])
    parsed = {"tool": "codex", "session": "Fix search"}
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "activity": "idle", "events": [], "label": pane.label, **parsed})
    pane = _Pane()
    pane.display_title = None

    def parse():
        w._forced_this_tick = {pane.id}
        return w._tick_pane(pane)["title"]

    assert parse() == "Fix search"
    parsed.pop("session")
    assert parse() == "Fix search"
    # Re-emitting a name during an unknown read must not erase its known owner.
    parsed.update(tool="unknown", session="Fix search")
    assert parse() == "Fix search"
    assert w._state[pane.id]["agent_title_tool"] == "codex"
    parsed.pop("session")
    for tool in ("unknown", None, "codex"):
        parsed["tool"] = tool
        assert parse() == "Fix search"
    parsed.update(tool="unknown", parse_ok=False)
    assert parse() == "Fix search"
    parsed.update(tool="codex", parse_ok=True, session="New task")
    assert parse() == "New task"
    parsed.pop("session")
    parsed["tool"] = "shell"
    parsed["parse_ok"] = False
    assert parse() is None


@pytest.mark.parametrize("tool_fields", [{}, {"tool": None}, {"tool": "unknown"}])
@pytest.mark.parametrize("replacement", ["shell", "gemini"])
def test_unowned_semantic_title_is_not_assigned_to_a_replacement(
    monkeypatch, tool_fields, replacement,
):
    w, _ = _harness(monkeypatch, ["conversation output"])
    parsed = {"session": "Old conversation", **tool_fields}
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "activity": "idle", "events": [], "label": pane.label, **parsed})
    pane = _Pane()
    pane.display_title = None
    w._forced_this_tick = set()
    assert w._tick_pane(pane)["title"] == "Old conversation"
    parsed.clear()
    parsed["tool"] = replacement
    w._forced_this_tick = {pane.id}
    assert w._tick_pane(pane)["title"] is None


@pytest.mark.parametrize("tool_fields", [{}, {"tool": None}, {"tool": "unknown"}])
def test_missing_tool_does_not_break_known_bootstrap_title(tool_fields):
    pane = _Pane()
    pane.display_title = None
    state = {"bootstrap_title": "Fix search", "bootstrap_tool": "codex", **tool_fields}
    W._stamp_identity(state, pane)
    assert state["title"] == "Fix search"


@pytest.mark.parametrize("bootstrap_tool", [None, "unknown"])
@pytest.mark.parametrize("replacement", ["codex", "shell", "gemini"])
def test_unowned_bootstrap_title_clears_for_shell_not_first_agent(bootstrap_tool, replacement):
    pane = _Pane()
    pane.display_title = None
    state = {"bootstrap_title": "Previous conversation", "bootstrap_tool": bootstrap_tool,
             "identity_tool": replacement}
    W._stamp_identity(state, pane)
    assert state["title"] == (None if replacement == "shell" else "Previous conversation")


def test_title_fallback_and_other_tools_keep_terminal_title():
    pane = _Pane()
    pane.display_title = "Terminal title"
    for tool, label in (("codex", pane.label), ("codex", None), ("claude", "Parsed name")):
        state = {"tool": tool, "label": label, "tmux_label": pane.label,
                 "agent_title": "Claude conversation" if tool == "claude" else None}
        W._stamp_identity(state, pane)
        assert state["title"] == "Terminal title"


def test_initial_shell_bootstrap_does_not_name_the_shell_from_agent_history(monkeypatch):
    w, _ = _harness(monkeypatch, ["user@host:~$ "])
    pane = _Pane()
    pane.pid, pane.display_title = "100", None
    w._birth[pane.id] = pane.pid
    monkeypatch.setattr(W, "classify", lambda pane, text, **kw: {
        "pane_id": pane.id, "label": pane.label, "tool": "shell",
        "activity": "idle", "events": []})
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: [pane])
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: pane.id)
    w._tick()
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *a, **kw: "old conversation\nuser@host:~$ ")
    monkeypatch.setattr(W, "bootstrap", lambda *a, **kw: {
        "name": "Old agent name", "summary": "Old work", "events": []})
    w._maybe_bootstrap([pane])
    assert w._boot[pane.id]["tool"] == "shell"
    state = {"bootstrap_title": "Old agent name", "bootstrap_tool": "shell", "tool": "shell"}
    W._stamp_identity(state, pane)
    assert state["title"] is None
    w._tick()
    assert w.states[0]["title"] is None
    assert w._boot[pane.id]["name"] is None
    pane.display_title = "My terminal"
    w._tick()
    assert w.states[0]["title"] == "My terminal"


def test_unchanged_screen_parses_once(monkeypatch):
    frame = ["$ idle prompt"]
    w, calls = _harness(monkeypatch, frame)
    pane = _Pane()
    for _ in range(50):  # 50 ticks, identical frame — a pane sitting idle
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert calls["n"] == 1, "an unchanged screen must never re-parse (no heartbeat)"


def test_reply_landing_after_the_screen_settled_reparses_once(monkeypatch):
    w, calls = _harness(monkeypatch, ["• Run this:\n  make check"])
    reply = [None]  # the transcript write trails the frame the first parse read
    monkeypatch.setattr(W.transcript, "last_reply", lambda pane, text: reply[0])
    pane = _Pane()
    for i in range(6):
        reply[0] = "Run this:\n```\nmake check\n```" if i >= 2 else None
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert calls["n"] == 2
    # A restored card (no parse yet this run) takes the first reply it sees as the one
    # it was parsed with, so a later one still re-parses.
    w._parsed_reply.clear()
    for r in ("first", "first", "second"):
        reply[0] = r
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert calls["n"] == 3


def test_an_ask_whose_agent_moved_on_reparses_with_its_new_turn(monkeypatch):
    """A second, identical approval: the screen and the reply are the first one's, but the
    transcript moved on, so the card is read again and carries the new turn (push needs it
    to tell the two apart). An idle card does not re-read for it."""
    w, calls = _harness(monkeypatch, [" Run ls?\n ❯ 1. Yes\n   2. No"])
    activity, said = ["waiting"], ["s.jsonl:10"]

    def classify(pane, _text, **_kw):
        calls["n"] += 1
        return {"activity": activity[0], "events": [], "label": pane.label, "tool": "claude"}

    monkeypatch.setattr(W, "classify", classify)
    monkeypatch.setattr(W.transcript, "turn", lambda _pane, _text: said[0])
    pane = _Pane()
    for turn in ("s.jsonl:10", "s.jsonl:10", "s.jsonl:20", "s.jsonl:20"):
        said[0] = turn
        w._forced_this_tick = set()
        assert w._tick_pane(pane)["turn"] == turn
    assert calls["n"] == 2
    # A turn whose parse keeps failing retires like a screen: no call past the retries.
    monkeypatch.setattr(W, "classify", lambda pane, text, **_kw: (
        classify(pane, text) and {"activity": "unknown", "parse_ok": False, "events": []}))
    said[0] = "s.jsonl:25"
    for _ in range(W.PARSE_RETRIES + 3):
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert calls["n"] == 2 + W.PARSE_RETRIES
    monkeypatch.setattr(W, "classify", classify)
    calls["n"] = 2
    activity[0], said[0] = "idle", "s.jsonl:30"
    w._forced_this_tick = {pane.id}
    w._tick_pane(pane)
    said[0] = "s.jsonl:40"
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["n"] == 3


def test_a_reflow_keeps_a_screen_s_turn(monkeypatch):
    """No transcript: a resize moving rows across the visible screen's top re-reads the
    card (a menu is pending) but keeps its turn, so push does not take it for a new ask;
    nor does a restart onto a new CARD_VERSION, which re-reads it with no history."""
    vs = W.tmux.VISIBLE_SCREEN
    frame = [f"$ make\n{vs}Run ls?\n 1. Yes\n 2. No"]
    w, calls = _harness(monkeypatch, frame)
    monkeypatch.setattr(W.transcript, "turn", lambda _pane, _text: None)
    pane = _Pane()
    w._forced_this_tick = set()
    turn = w._tick_pane(pane)["turn"]
    frame[0] = f"$ make\nRun ls?\n{vs} 1. Yes\n 2. No"
    w._forced_this_tick = {pane.id}
    assert w._tick_pane(pane)["turn"] == turn and calls["n"] == 2
    monkeypatch.setattr(W, "CARD_VERSION", -1)
    restarted, _ = _harness(monkeypatch, frame)
    restarted._forced_this_tick = set()
    assert restarted._tick_pane(pane)["turn"] == turn
    for changed in ("Run l s?", "Run ls 20s?"):  # however alike: not a reflow
        frame[0] = f"$ make\nRun ls?\n{vs} 1. Yes\n 2. No".replace("Run ls?", changed)
        w._forced_this_tick = {pane.id}
        assert w._tick_pane(pane)["turn"] != turn


def test_content_change_reparses(monkeypatch):
    frame = ["$ idle prompt"]
    w, calls = _harness(monkeypatch, frame)
    pane = _Pane()
    w._forced_this_tick = set()
    w._tick_pane(pane)  # parse 1
    for _ in range(10):
        w._forced_this_tick = set()
        w._tick_pane(pane)  # no change
    frame[0] = "$ ls\nfile.txt"                          # real content change
    w._forced_this_tick = set()
    w._tick_pane(pane)  # parse 2
    assert calls["n"] == 2


def test_slow_drift_reparses_against_last_parse(monkeypatch):
    # Each tick differs from the PRIOR one only slightly, but every frame differs from
    # what we last parsed — so `changed` (vs _prev_fp, written only on parse) stays true
    # and we re-parse on content. This is the case the old heartbeat existed to catch.
    frame = ["line 0"]
    w, calls = _harness(monkeypatch, frame)
    pane = _Pane()
    for i in range(5):
        frame[0] = f"line {i}"
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert calls["n"] == 5


def test_forced_reparse_ignores_unchanged(monkeypatch):
    # An answered question: screen hasn't changed yet, but the phone sent input, so the
    # card must refresh promptly. Forced parses fire even with no content change.
    frame = ["question? > "]
    w, calls = _harness(monkeypatch, frame)
    pane = _Pane()
    w._forced_this_tick = set()
    w._tick_pane(pane)  # parse 1
    w._forced_this_tick = {pane.id}
    w._tick_pane(pane)  # forced -> parse 2
    assert calls["n"] == 2


def test_a_pane_never_read_stays_pending(monkeypatch):
    """parsed_at is the phone's "Summarizing…" switch: a first read that failed must not
    set it, or a still-unread card claims "No recent activity"."""
    frame = ["agent finished · done 10:28 PM"]
    w, _ = _harness(monkeypatch, frame)
    oks = [False, False, True, False]  # two failures: the second falls back on the first
    monkeypatch.setattr(W, "classify", lambda pane, text, **_kw: {
        "activity": "idle", "tool": "claude", "events": [], "parse_ok": oks.pop(0)})
    stamps = []
    for _ in range(4):
        w._forced_this_tick = {"%1"}
        stamps.append(w._tick_pane(_Pane()).get("parsed_at"))
    assert stamps[:2] == [None, None], "failed first reads leave the card pending"
    assert stamps[2] and stamps[3], "once read, a later failure keeps it read"



def test_a_first_read_given_up_on_stops_pending(monkeypatch):
    """Copilot: a screen that exhausts its retries is retired unread and never re-parsed
    while it stays the same, so leaving parsed_at unset would spin "Summarizing…" forever."""
    w, _ = _harness(monkeypatch, ["agent finished · done 10:28 PM"])
    monkeypatch.setattr(W, "classify", lambda pane, text, **_kw: {
        "activity": "idle", "tool": "claude", "events": [], "parse_ok": False})
    stamps = [w._tick_pane(_Pane()).get("parsed_at") for _ in range(W.PARSE_RETRIES + 1)]
    assert stamps[:W.PARSE_RETRIES - 1] == [None] * (W.PARSE_RETRIES - 1), "still retrying: pending"
    assert stamps[-2] and stamps[-1], "retired: the card stops spinning and stays so"

def test_failed_parse_retries_the_same_screen_instead_of_retiring_it(monkeypatch):
    """The permanent-"Running"-badge bug. A parse failure (a 429 returning None) used to
    advance the pane's fingerprint anyway, which marks the screen read — and since an
    unchanged screen is never re-parsed, the pane kept whatever the failed parse guessed.
    A finished agent's screen never changes again, so that guess was final. The failure
    must leave the screen unread so the next tick picks it up."""
    frame = ["agent finished · done 10:28 PM"]
    w, calls = _harness(monkeypatch, frame)
    outcomes = [None, None, {"activity": "idle", "events": [], "tool": "claude"}]

    def flaky(pane, text, prev_activity=None, **_kw):
        calls["n"] += 1
        got = outcomes.pop(0) if outcomes else {"activity": "idle", "events": [], "tool": "claude"}
        if got is None:  # what classify() returns when the model call failed
            return {"activity": prev_activity or "unknown", "tool": "unknown",
                    "events": [], "parse_ok": False}
        return dict(got, label=pane.label)

    monkeypatch.setattr(W, "classify", flaky)
    pane = _Pane()
    for _ in range(3):
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
    assert calls["n"] == 3, "each failure must leave the screen unread for the next tick"
    assert state["activity"] == "idle", "the parse that finally succeeded must win"
    # And once it HAS been read, the screen is retired again: no heartbeat re-parse.
    for _ in range(10):
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert calls["n"] == 3
    assert "parse_ok" not in state, "internal flag must not reach the UI"


def test_repeated_failures_dont_restart_the_pane_clocks(monkeypatch):
    """Copilot, #210: the retry must not make a STILL pane look busy. `changed` used to
    answer two questions at once — "is this screen new to us?" and "did the screen
    move?" — and leaving the fingerprint unset on failure told both yes. So a sustained
    LLM outage re-recorded a snapshot every tick and pinned idle_seconds at 0, and the
    pane never aged out of "Recent" for as long as it lasted."""
    frame = ["agent finished · done 10:28 PM"]  # an agent TUI: no bare shell prompt
    w, calls = _harness(monkeypatch, frame)

    def always_fails(pane, text, prev_activity=None, **_kw):
        calls["n"] += 1
        return {"activity": prev_activity or "unknown", "tool": "unknown",
                "events": [], "parse_ok": False}

    monkeypatch.setattr(W, "classify", always_fails)
    now = [1000.0]
    monkeypatch.setattr(W.time, "time", lambda: now[0])
    pane = _Pane()
    since = []
    for _ in range(6):
        w._forced_this_tick = set()
        since.append(w._tick_pane(pane)["state_since"])
        now[0] += 10.0
    # Retried, but BOUNDED: a screen that reliably breaks the parse is retired after
    # PARSE_RETRIES rather than re-sent every tick forever (Copilot, round 5).
    assert calls["n"] == W.PARSE_RETRIES, "the retry is bounded per pane"
    assert len(w.snapshots["%1"]) == 1, "a screen that never moved is ONE snapshot"
    assert since == [1000.0] * 6, "unread retries and cached ticks keep one entry clock"
    assert "%1" not in w._state_key, "no real reading yet: leave keying to the first one"


def test_service_backoff_does_not_spend_the_pane_budget(monkeypatch):
    """Copilot, #210: while llm.py's shared brake is armed, classify_text refuses every
    call, so each tick is a "failure" for every pane. Counting those would retire every
    screen unread 4.5s into an outage that lasts up to 120s, and once the brake lifted
    nothing would re-parse — the frozen-card bug again, fleet-wide. A refused call must
    leave the budget AND the screen alone; the first post-brake tick retries."""
    frame = ["agent finished · done 10:28 PM"]
    w, calls = _harness(monkeypatch, frame)
    braked = {"on": True}
    monkeypatch.setattr(W, "backing_off", lambda: braked["on"])

    def refused(pane, text, prev_activity=None, **_kw):
        calls["n"] += 1
        if braked["on"]:
            return {"activity": prev_activity or "unknown", "tool": "unknown",
                    "events": [], "parse_ok": False}
        return {"activity": "idle", "events": [], "tool": "claude", "label": pane.label}

    monkeypatch.setattr(W, "classify", refused)
    pane = _Pane()
    for _ in range(3 * W.PARSE_RETRIES):  # far past the per-pane budget
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert "%1" not in w._parse_fails, "a refused call is not this pane's failure"
    assert "%1" not in w._prev_fp, "the screen stays unread through the outage"
    braked["on"] = False
    w._forced_this_tick = set()
    state = w._tick_pane(pane)
    assert state["activity"] == "idle", "first tick after the brake lifts re-parses"
    assert w._prev_fp.get("%1"), "and that read retires the screen"


def test_a_new_screen_clears_the_failure_budget(monkeypatch):
    """Giving up is per-SCREEN, not per-pane-forever. Once the content changes, the pane
    gets a fresh budget — otherwise one bad screen would mute a pane for the rest of the
    session."""
    frame = ["screen one"]
    w, calls = _harness(monkeypatch, frame)

    def always_fails(pane, text, prev_activity=None, **_kw):
        calls["n"] += 1
        return {"activity": prev_activity or "unknown", "tool": "unknown",
                "events": [], "parse_ok": False}

    monkeypatch.setattr(W, "classify", always_fails)
    pane = _Pane()
    for _ in range(W.PARSE_RETRIES - 1):  # change the screen MID-budget, not after it
        w._forced_this_tick = set()
        w._tick_pane(pane)
    frame[0] = "screen two — genuinely different content"
    for _ in range(5):
        w._forced_this_tick = set()
        w._tick_pane(pane)
    assert calls["n"] == 2 * W.PARSE_RETRIES - 1, "a new screen earns a FULL new budget"


def test_no_llm_shell_prompt_retires_the_screen(monkeypatch):
    """Copilot, #210: with TMUXRC_NO_LLM=1 every parse takes the fallback, so marking the
    recognized shell prompt a failure would leave the fingerprint permanently unset —
    every tick a "change", the snapshot ring filling with one identical screen. The bare
    prompt is a real read (it is what _obvious_idle is FOR), so it retires the screen."""
    frame = ["user@host:~$ "]
    # The real classify(), reached with no llm_fn — exactly what use_llm=False does.
    monkeypatch.setattr(W.tmux, "capture_pane", lambda pid, mark_dim=False, **_kw: frame[0])
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "srv:1:%1")
    w = Watcher(target=None, use_llm=False)
    pane = _Pane()
    for _ in range(5):
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
    assert state["activity"] == "idle"
    assert len(w.snapshots["%1"]) == 1, "an unchanged shell prompt is ONE snapshot"


def test_failed_parse_keeps_the_whole_card_not_just_the_activity(monkeypatch):
    """Copilot, #210 round 2: an unread screen must not REDACT the card either.
    classify()'s fallback can only carry `activity` forward, so a waiting pane came back
    without its `question` — and the phone gates the answer controls on that field
    (`show("question", !!pane.question && needsYou(pane))`). The card kept its "Needs
    you" badge while the buttons to answer it silently vanished, which is worse than a
    stale card: the user is told to act and given nothing to act with."""
    frame = ["? Do you want to proceed?  1. Yes  2. No"]
    w, calls = _harness(monkeypatch, frame)
    good = {"activity": "waiting", "waiting_on": "user", "tool": "claude", "events": [],
            "headline": "Asking to proceed",
            "question": {"answer_style": "menu", "prompt": "Proceed?", "options": ["Yes", "No"]}}
    seq = [good]

    def then_fails(pane, text, prev_activity=None, **_kw):
        calls["n"] += 1
        if seq:
            return dict(seq.pop(0))
        return {"activity": prev_activity or "unknown", "tool": "unknown",
                "events": [], "parse_ok": False}

    monkeypatch.setattr(W, "classify", then_fails)
    now = [1000.0]
    monkeypatch.setattr(W.time, "time", lambda: now[0])
    pane = _Pane(current_command="node")
    w._forced_this_tick = set()
    first = w._tick_pane(pane)
    assert first["state_since"] == 1000.0
    # A REAL content change (trailing whitespace is stripped by the fingerprint), so the
    # pane re-parses — and that parse fails.
    now[0] = 1050.0
    frame[0] = "? Do you want to proceed?  1. Yes  2. No  3. Later"
    w._forced_this_tick = set()
    state = w._tick_pane(pane)
    assert state["question"] == good["question"], "the answer affordance must survive"
    assert state["waiting_on"] == "user" and state["activity"] == "waiting"
    assert state["headline"] == good["headline"] and state["tool"] == "claude"
    # Still live fields, re-stamped from tmux rather than frozen with the old card.
    assert state["snapshot_id"] is not None
    assert "parse_ok" not in state
    # The next tab of a multi-question dialog: the kept question's words are gone, so its
    # buttons would answer the new ask. Not on one frame, which may be mid-repaint, but
    # once the screen holds through every retry: the card stays, the question does not.
    now[0] = 1100.0
    frame[0] = "? Use the browser too?  1. Yes  2. No"
    for _ in range(W.PARSE_RETRIES):
        assert state["question"] == good["question"]
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
    assert state["question"] is None and state["waiting_on"] is None
    assert state["activity"] == "unknown" and state["headline"] == good["headline"]
    assert state["state_since"] == 1100.0
    # Cached tick after retirement keeps that timestamp; if the same ask later returns,
    # its new wait starts fresh instead of reusing the retired ask's 1000.0 clock.
    now[0] = 1150.0
    w._forced_this_tick = set()
    assert w._tick_pane(pane)["state_since"] == 1100.0
    now[0] = 1200.0
    seq.append(good)
    frame[0] = "? Do you want to proceed?  1. Yes  2. No"
    w._forced_this_tick = set()
    returned = w._tick_pane(pane)
    assert returned["question"] == good["question"]
    assert returned["state_since"] == 1200.0


def test_failed_parse_keeps_an_open_codex_turn_running(monkeypatch):
    """Copilot, #585 round 3: a failed parse keeps the last card, which for a pane last
    read idle would undo the rollout's open turn and leave it idle once retries ran out.
    The open turn stands on the kept card; the screen is still retried, and a kept
    question still asks."""
    frame = ["• Done.\n› Ask Codex to do anything"]
    w, _calls = _harness(monkeypatch, frame)
    live = [False]
    monkeypatch.setattr(W.transcript, "last_reply", lambda pane, text: None)
    monkeypatch.setattr(W.transcript, "turn_live", lambda pane, text: live[0])
    ask = {"answer_style": "menu", "prompt": "Run it?", "options": ["Yes", "No"]}
    seq = [{"activity": "idle", "tool": "codex", "events": [], "headline": "Done"},
           {"activity": "running", "tool": "codex", "events": [], "parse_ok": False},
           {"activity": "waiting", "waiting_on": "user", "tool": "codex", "events": [],
            "question": ask},
           {"activity": "running", "tool": "codex", "events": [], "parse_ok": False}]
    failed = seq[-1]
    monkeypatch.setattr(W, "classify", lambda *_a, **_kw: dict(seq.pop(0) if seq else failed))
    pane = _Pane(current_command="node")
    w._forced_this_tick = set()
    assert w._tick_pane(pane)["activity"] == "idle"
    live[0] = True
    frame[0] = "• Yes. I'll do that next.\n› Ask Codex to do anything"
    w._forced_this_tick = set()
    state = w._tick_pane(pane)
    assert state["activity"] == "running" and state["headline"] == "Done"
    assert w._state_key[pane.id][0] == "running", "the fallback's activity keys the clock"
    assert pane.id not in w._prev_fp, "the unread screen is still retried"
    for text in ("Run it?  1. Yes  2. No", "Run it?  1. Yes  2. No  3. Later"):
        frame[0] = text
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
    assert state["activity"] == "waiting" and state["question"] == ask
    # Answered: its words gone through every retry, the question retires and the open
    # turn is running, not unknown.
    frame[0] = "• Running it now.\n› Ask Codex to do anything"
    for _ in range(W.PARSE_RETRIES + 1):
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
    assert state["question"] is None and state["activity"] == "running"


def test_failed_parse_still_publishes_the_links_it_read(monkeypatch):
    """A parse fails when its question is rejected, but the URLs it read are not part of
    that misread: a login link printed in the failing turn must reach the kept card."""
    frame = ["Working"]
    w, _calls = _harness(monkeypatch, frame)
    link = {"href": "https://auth.example.com/login?state=abc", "text": "Sign in"}
    seq = [{"activity": "running", "tool": "claude", "events": [], "headline": "Working"},
           {"activity": "unknown", "tool": "claude", "events": [], "links": [link],
            "parse_ok": False},
           {"activity": "unknown", "tool": "claude", "events": [], "parse_ok": False}]
    monkeypatch.setattr(W, "classify", lambda *_a, **_kw: dict(seq.pop(0)))
    pane = _Pane(current_command="node")
    for text in ("Working", "Open this link to sign in", "Open this link to sign in now"):
        frame[0] = text
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
        assert state["headline"] == "Working", "the rest of the card is kept whole"
        links = [{k: v for k, v in x.items() if k != "seen"} for x in state.get("links") or []]
        assert links == ([] if text == "Working" else [link])  # stamped when first shown


def test_failed_parse_never_restores_the_last_cards_offers(monkeypatch):
    """Offers are buttons that send: a failed parse keeps the card, but not offers this
    parse did not read (the user may have typed since)."""
    frame = ["Done merge 415"]
    w, _calls = _harness(monkeypatch, frame)
    seq = [{"activity": "idle", "tool": "claude", "events": [],
            "headline": "Done", "offers": ["merge 415"]},
           {"activity": "unknown", "tool": "claude", "events": [], "parse_ok": False}]
    monkeypatch.setattr(W, "classify", lambda *_a, **_kw: dict(seq.pop(0)))
    pane = _Pane(current_command="node")
    for text, offers in (("Done merge 415", ["merge 415"]), ("Done\n> merge 415", None)):
        frame[0] = text
        w._forced_this_tick = set()
        state = w._tick_pane(pane)
        assert state["headline"] == "Done" and state.get("offers") == offers


def test_an_unreparsed_screen_still_holds_offers_to_itself(monkeypatch):
    """The fingerprint ignores durations, so "10s" -> "20s" reuses the card, but its offer
    must still be what the screen shows: the 10s command no longer is."""
    screen = "● Run:\n\n  ! timeout {} make deploy\n\n✻ Worked for 3s\n\n❯\n"
    frame = [screen.format("10s")]
    w, calls = _harness(monkeypatch, frame)
    monkeypatch.setattr(W, "classify", lambda *_a, **_kw: calls.__setitem__("n", calls["n"] + 1)
                        or {"activity": "waiting", "waiting_on": "user", "tool": "claude",
                            "events": [], "offers": ["! timeout 10s make deploy"]})
    pane = _Pane(current_command="node")
    for duration, offers in (("10s", ["! timeout 10s make deploy"]), ("20s", None)):
        frame[0] = screen.format(duration)
        w._forced_this_tick = set()
        assert w._tick_pane(pane).get("offers") == offers
    assert calls["n"] == 1, "the second screen was not reparsed"


def test_failed_forced_reparse_still_advances_parsed_at(monkeypatch):
    """The phone stops spinning an answered control when `parsed_at` advances. A forced
    reparse that FAILS still has to move it, or the control spins forever."""
    frame = ["? Proceed?"]
    w, calls = _harness(monkeypatch, frame)
    seq = [{"activity": "waiting", "waiting_on": "user", "tool": "claude", "events": [],
            "question": {"prompt": "Proceed?"}}]

    def then_fails(pane, text, prev_activity=None, **_kw):
        calls["n"] += 1
        if seq:
            return dict(seq.pop(0))
        return {"activity": prev_activity or "unknown", "tool": "unknown",
                "events": [], "parse_ok": False}

    monkeypatch.setattr(W, "classify", then_fails)
    pane = _Pane(current_command="node")
    w._forced_this_tick = set()
    first = w._tick_pane(pane)["parsed_at"]
    w._forced_this_tick = {"%1"}  # phone sent input; screen unchanged
    assert w._tick_pane(pane)["parsed_at"] > first


def test_failed_forced_reparse_still_retries(monkeypatch):
    """Copilot, #210 round 3 — and they were right where I argued otherwise. A forced
    reparse runs on an UNCHANGED screen (the phone just answered a question), so
    _prev_fp already matches this text from the earlier successful parse. Declining to
    SET it on failure was not enough: the stale matching value kept `changed` False, so
    the retry never came and the answered question sat on the card until the screen
    moved on its own. That is the same stuck-card failure this PR exists to fix, reached
    by the path the user actually notices. The failure has to CLEAR the mark."""
    frame = ["? Proceed?"]
    w, calls = _harness(monkeypatch, frame)
    seq = [{"activity": "waiting", "waiting_on": "user", "tool": "claude", "events": [],
            "question": {"prompt": "Proceed?"}}]

    def then_fails(pane, text, prev_activity=None, **_kw):
        calls["n"] += 1
        if seq:
            return dict(seq.pop(0))
        return {"activity": prev_activity or "unknown", "tool": "unknown",
                "events": [], "parse_ok": False}

    monkeypatch.setattr(W, "classify", then_fails)
    pane = _Pane(current_command="node")
    w._forced_this_tick = set()
    w._tick_pane(pane)                      # 1: succeeds, retires the screen
    w._forced_this_tick = {"%1"}
    w._tick_pane(pane)                      # 2: forced reparse on the SAME screen, fails
    assert calls["n"] == 2
    w._forced_this_tick = set()             # 3: an ordinary tick must pick it back up
    state = w._tick_pane(pane)
    assert calls["n"] == 3, "a failed forced reparse must leave the screen unread"
    assert state["question"] == {"prompt": "Proceed?"}, "and the card stays answerable"


def test_a_links_first_seen_stamp_is_the_watchers_not_the_models(monkeypatch):
    frame = ["Open this link"]
    w, _calls = _harness(monkeypatch, frame)
    link = {"href": "https://example.com/report", "text": "Report", "seen": 1}
    monkeypatch.setattr(W, "classify", lambda *_a, **_kw: {
        "activity": "idle", "tool": "claude", "events": [], "links": [dict(link)]})
    [shown] = w._tick_pane(_Pane(current_command="node"))["links"]
    assert shown["seen"] > 1


def test_a_pass_batches_its_screens_and_reads_the_rest_alone(monkeypatch):
    w, _ = _harness(monkeypatch, ["$ alone"])
    one, two = _Pane("%1"), _Pane("%2")
    batches, alone = [], []
    monkeypatch.setattr(W.tmux, "capture_pane",
                        lambda pid, mark_dim=False, **_: alone.append(pid) or "$ alone")

    def capture_panes(ids, **_):  # %2 left out, as when a pane before it closed
        batches.append([p.id for p in ids])  # the panes themselves, for their checks
        return {"%1": "$ batched"}
    monkeypatch.setattr(W.tmux, "capture_panes", capture_panes)
    w._forced_this_tick = set()
    w._waves = W._Waves(w, [one, two])
    w._tick_pane(one)
    w._tick_pane(two)
    assert batches == [["%1", "%2"]] and alone == ["%2"]  # one batch; the left-out read alone

    def input_lands(ids, **_):  # a send reaches %1 while the batch is being read
        w.invalidate_input_actions("%1")
        return {"%1": "$ batched before the send"}
    monkeypatch.setattr(W.tmux, "capture_panes", input_lands)
    w._waves = W._Waves(w, [one])
    w._tick_pane(one)
    assert alone == ["%2", "%1"]  # a fresh screen, but from before the input: read again


def test_a_tick_reads_the_batched_screen_unless_it_is_stale(monkeypatch):
    w, _ = _harness(monkeypatch, ["$ read alone"])
    seen = []
    monkeypatch.setattr(W.tmux, "capture_pane",
                        lambda pid, mark_dim=False, **_: seen.append(pid) or "$ read alone")
    pane = _Pane()
    w._forced_this_tick = set()
    gen = w.pane_input_generation(pane.id)

    class Waves:  # one batched read per pane, as _Waves hands them out
        def __init__(self, began, ended, generation=gen):
            self.read = ("$ batched", time.time(), began, ended, generation)

        def take(self, _pane_id):
            read, self.read = self.read, None
            return read
    t = time.monotonic()
    w._waves = Waves(t, t)
    w._tick_pane(pane)
    assert seen == []  # the batch's screen
    w._waves = Waves(t - 0.5, time.monotonic())  # begun before the screen just used
    w._tick_pane(pane)
    w._looked.clear()  # nothing newer read: only its age tells
    w._waves = Waves(time.monotonic() - 3, time.monotonic() - 2)  # waited too long
    w._tick_pane(pane)
    w._looked.clear()
    w._waves = Waves(time.monotonic() - 1.5, time.monotonic())  # a slow batch, just done
    w._tick_pane(pane)
    w._waves = Waves(time.monotonic(), time.monotonic())
    with monkeypatch.context() as m:  # a resize of ours not yet settled
        m.setattr(W.fit, "resize_pending", lambda _pane_id: True)
        w._tick_pane(pane)
    w._waves = Waves(time.monotonic(), time.monotonic())
    w._tick_pane(pane, since=2.0)  # an input-driven read looks afresh
    assert seen == [pane.id] * 5


def test_a_batch_overlapping_an_input_driven_read_is_read_again(monkeypatch):
    w, _ = _harness(monkeypatch, ["unused"])
    pane, seen, overlap = _Pane(), [], []

    def capture_pane(pid, mark_dim=False, **_):
        seen.append(pid)
        overlap.append(time.monotonic())  # a batch begins while this read is under way
        return "$ newer"
    monkeypatch.setattr(W.tmux, "capture_pane", capture_pane)
    w._forced_this_tick = set()
    w._tick_pane(pane, since=2.0)
    batch = ("$ older", time.time(), overlap[0], time.monotonic(),
             w.pane_input_generation(pane.id))
    w._waves = SimpleNamespace(take=lambda _pane_id: batch)
    w._tick_pane(pane)
    assert seen == [pane.id] * 2
    assert [W._snap_text(s) for s in w.snapshots[pane.id]] == ["$ newer"]


def test_a_capture_from_its_activitys_own_second_is_not_expected_to_be_reused(monkeypatch):
    w, _ = _harness(monkeypatch, ["unused"])
    pane = W.tmux.Pane("work", "0", "agent", "0", "%1", "bash", "Task",
                       window_activity="100", width="80", height="24")
    monkeypatch.setattr(W.time, "time", lambda: 103.0)
    likely = []
    for cap_at in (100.4, 101.5):  # may have missed the rest of a burst; clear of it
        w._captured[pane.id] = (W._capture_key(pane), cap_at, True, True, "$ quiet")
        likely.append(w._likely_reused(pane))
    assert likely == [False, True]


def test_a_batch_left_unused_leaves_the_prompt_check_to_the_fresh_read(monkeypatch):
    w, _ = _harness(monkeypatch, ["$ read alone"])
    checked = []
    monkeypatch.setattr(W.tmux, "capture_pane", lambda pid, mark_dim=False, pane=None:
                        checked.append("secret" in pane.__dict__) or "$ read alone")
    pane = _Pane()
    pane.__dict__["secret"] = False  # the batch's check, as old as its screen
    w._forced_this_tick = set()
    stale = ("$ batched", time.time(), time.monotonic() - 3, time.monotonic() - 2,
             w.pane_input_generation(pane.id))
    w._waves = SimpleNamespace(take=lambda _pane_id: stale)
    w._tick_pane(pane)
    assert checked == [False]


def test_refreshes_batch_the_screens_the_skip_will_not_reuse_and_use_them(monkeypatch):
    w, _ = _harness(monkeypatch, ["unused"])
    panes = [W.tmux.Pane("work", str(i), f"agent-{i}", "0", f"%{i}", "bash", f"Task {i}",
                         window_activity=str(1_000 + i), width="80", height="24")
             for i in range(4)]
    clock = [time.time()]
    monkeypatch.setattr(W.time, "time", lambda: clock[0])
    monkeypatch.setattr(W, "WAVE", 2)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: panes)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%0")
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    monkeypatch.setattr(w, "_pool", ThreadPoolExecutor(max_workers=1))  # in the pass's order
    batches, alone, takes, checks = [], [], [], []
    take, likely = W._Waves.take, Watcher._likely_reused
    monkeypatch.setattr(W._Waves, "take", lambda self, pid: takes.append(pid) or take(self, pid))
    monkeypatch.setattr(Watcher, "_likely_reused",
                        lambda self, p, **k: checks.append(p.id) or likely(self, p, **k))
    monkeypatch.setattr(W.tmux, "capture_panes", lambda ps, **_: batches.append(
        [p.id for p in ps]) or {p.id: "$ quiet" for p in ps})
    monkeypatch.setattr(W.tmux, "capture_pane",
                        lambda pid, mark_dim=False, **_: alone.append(pid) or "$ quiet")
    monkeypatch.setattr(W, "classify", lambda pane, text, **_kw: {
        "activity": "idle", "events": [], "tool": "shell", "pane_id": pane.id})
    w._tick()  # first looks: every screen, WAVE at a time
    clock[0] += 5
    checks.clear()
    w._tick()  # quiet and young: all reused, nothing read
    assert batches == [["%0", "%1"], ["%2", "%3"]] and alone == []
    assert sorted(checks) == ["%0", "%1", "%2", "%3"]  # each looked at once
    for pid in ("%0", "%3"):  # due within a poll; %1 and %2 between them stay reusable
        key, _, *rest = w._captured[pid]
        w._captured[pid] = (key, clock[0] - W.IDLE_RECAPTURE_SECONDS + 1, *rest)
    w._tick()
    assert batches[2:] == [["%0", "%3"]] and alone == []  # one wave, past the quiet ones
    assert all(w._captured[pid][1] == clock[0] for pid in ("%0", "%3"))  # its screens used
    clock[0] += 5
    key, _, *rest = w._captured["%0"]
    w._captured["%0"] = (key, clock[0] - W.IDLE_RECAPTURE_SECONDS + 1, *rest)

    def slow(ps, **_):  # the rest come due while queued behind this one
        clock[0] += W.IDLE_RECAPTURE_SECONDS
        batches.append([p.id for p in ps])
        return {p.id: "$ quiet" for p in ps}
    monkeypatch.setattr(W.tmux, "capture_panes", slow)
    w._tick()
    assert batches[3:] == [["%0"], ["%1", "%2"], ["%3"]] and alone == []
    clock[0] += 5
    for pid, (key, _, *rest) in list(w._captured.items()):  # all fresh again
        w._captured[pid] = (key, clock[0] - 5, *rest)
    monkeypatch.setattr(W.tmux, "capture_panes", lambda ps, **_: batches.append(
        [p.id for p in ps]) or {p.id: "$ quiet" for p in ps})
    poll = W.POLL_SECONDS
    monkeypatch.setattr(W, "POLL_SECONDS", 0)  # a listing too old to trust: nothing reused
    w._tick()
    assert batches[6:] == [["%0", "%1"], ["%2", "%3"]] and alone == []
    # Quiet panes ahead of active ones: the wave starts with the first active one.
    monkeypatch.setattr(W, "POLL_SECONDS", poll)
    monkeypatch.setattr(W.tmux, "capture_panes", lambda ps, **_: batches.append(
        ([p.id for p in ps], list(takes))) or {p.id: "$ quiet" for p in ps})
    clock[0] += 5
    for pid, (key, _, *rest) in list(w._captured.items()):
        w._captured[pid] = (key, clock[0] - (W.IDLE_RECAPTURE_SECONDS if pid > "%1" else 5),
                            *rest)
    takes.clear()
    w._tick()
    assert batches[8:] == [(["%2", "%3"], ["%0", "%1", "%2"])] and alone == []
    w._pool.shutdown()


def test_a_pass_reads_its_screens_in_one_batch_and_publishes_every_card(monkeypatch):
    w, _ = _harness(monkeypatch, ["unused"])
    panes = [W.tmux.Pane("work", str(i), f"agent-{i}", "0", f"%{i}", "bash", f"Task {i}",
                         window_activity=str(1_000 + i)) for i in range(2)]
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: panes)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%0")
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    batches, alone = [], []

    def capture_panes(ids, **_):  # %1 left out, as when a pane before it closed
        batches.append([p.id for p in ids])  # the panes themselves, for their checks
        return {p.id: "$ batched 0" for p in ids if p.id == "%0"}
    monkeypatch.setattr(W.tmux, "capture_panes", capture_panes)
    monkeypatch.setattr(w, "_pool", ThreadPoolExecutor(max_workers=1))  # in the pass's order
    monkeypatch.setattr(W.tmux, "capture_pane",
                        lambda pid, mark_dim=False, **_: alone.append(pid) or f"$ alone {pid}")
    monkeypatch.setattr(W, "classify", lambda pane, text, **_kw: {
        "activity": "idle", "events": [], "tool": "shell", "pane_id": pane.id})
    w._tick()
    assert batches == [["%0", "%1"]] and alone == ["%1"]
    for pane, screen in zip(panes, ("$ batched 0", "$ alone %1"), strict=True):
        card = next(s for s in w.states if s.get("pane_id") == pane.id)
        shot = next(h for h in w.snapshots[pane.id] if h["id"] == card["snapshot_id"])
        assert card["activity"] == "idle" and shot["text"] == screen  # parsed, from it


def test_watcher_tick_scans_claude_sessions_once_across_panes(monkeypatch, tmp_path):
    """A multi-pane tick resolves each pane's transcript once and shares one claude/sessions
    scan across worker threads and the _finish stale-check pass for old idle Claude panes."""
    import os
    from pathlib import Path

    w, _calls = _harness(monkeypatch, ["$ idle prompt"])
    monkeypatch.setattr(W, "classify", lambda pane, text, **_kw: {
        "activity": "idle", "events": [], "label": pane.label, "tool": "claude"})
    sessions_dir = tmp_path / "claude/sessions"
    sessions_dir.mkdir(parents=True)
    old_tty = tmp_path / "tty"
    old_tty.write_text("", encoding="utf-8")
    os.utime(old_tty, (1, 1))  # old atime so stale.check reaches transcript.claude_session()
    panes = []
    for i in range(6):
        p = _Pane(pid=f"%{i + 1}", label=f"w{i}")
        p.pid = str(910000 + i)
        p.is_attached = True
        p.window_activity = "1"
        p.tty = str(old_tty)
        p.cwd = "/x"
        p.secret = False
        panes.append(p)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: panes)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    scans, read_lookups, stale_lookups = [], [], []
    real_scandir = os.scandir
    real_claude = W.transcript.claude_session
    real_stale = W.stale.check

    def spy_scandir(p):
        if Path(p) == sessions_dir:
            scans.append(Path(p))
        return real_scandir(p)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(W.transcript, "claude_session",
                        lambda p: read_lookups.append(p.id) or real_claude(p))
    monkeypatch.setattr(W.stale, "check",
                        lambda s, p: stale_lookups.append(p.id) or real_stale(s, p))
    try:
        w._tick()
        assert len(stale_lookups) >= len(panes)
        assert len(read_lookups) >= 2 * len(panes)
        assert scans == [sessions_dir]
        # Steady-state tick (prepublish=False): _read_pane and the post-loop _finish pass
        # still share a single claude/sessions scan across all 6 old idle Claude panes.
        scans.clear()
        read_lookups.clear()
        stale_lookups.clear()
        w._tick()
    finally:
        w._pool.shutdown(wait=True)
    assert len(stale_lookups) == len(panes)
    assert len(read_lookups) == 2 * len(panes)
    assert scans == [sessions_dir]


def test_accumulate_prs_sees_claude_session_started_mid_tick(monkeypatch, tmp_path):
    """PR attribution during a tick (e.g. from _maybe_bootstrap) uses a fresh registration
    scan so a Claude session started after the tick's shared index was built still tags its PR."""
    import json

    w, _calls = _harness(monkeypatch, ["$ idle"])
    sessions_dir = tmp_path / "claude/sessions"
    sessions_dir.mkdir(parents=True)
    sid, pid = "3d4e5f6a-7b8c-4d9e-8f0a-1b2c3d4e5f6a", 920002
    pane = _Pane(pid="%1", label="w0")
    pane.pid = "920001"
    monkeypatch.setattr(W.transcript, "_started", lambda p: "start9" if p == pid else None)
    monkeypatch.setattr(W.transcript.tmux, "ancestors", lambda p: [p, 920001])
    try:
        with W.transcript.session_scan():
            # Populate the tick's shared index before the new Claude session exists.
            assert W.transcript.claude_session(pane) is None
            (sessions_dir / f"{pid}.json").write_text(
                json.dumps({"pid": pid, "sessionId": sid, "procStart": "start9"}) + "\n",
                encoding="utf-8",
            )
            w._accumulate_prs(pane.id, [{"repo": "example-org/app", "number": 42}], pane, "")
            # The outer tick scan stays intact for subsequent lookups.
            assert W.transcript.claude_session(pane) is None
        assert w._prs[pane.id] == [{"repo": "example-org/app", "number": 42, "session": sid}]
    finally:
        w._pool.shutdown(wait=True)
