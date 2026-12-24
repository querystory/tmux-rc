import io
import json
import logging
import urllib.error

import pytest

import openbus.jev_gate as J
import openbus.watcher as W
from openbus.tmux import DIM_CLOSE, DIM_OPEN, PLACEHOLDER_CLOSE, PLACEHOLDER_OPEN
from openbus.watcher import Watcher


class _Pane:
    def __init__(self, pid="%1", label="work", current_command="claude"):
        self.id = pid
        self.pid = None
        self.current_command = current_command
        self.label = label
        self.title = self.display_title = label
        self.session = "work"
        self.window_index = "0"
        self.window_name = label
        self.session_active = True
        self.fit = ""


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _jev_payload(choice="working", work_prob=0.97, need_prob=0.02):
    return json.dumps(
        {
            "model": "jev-latest",
            "answers": {
                "activity": {
                    "type": "choice",
                    "choice": choice,
                    "probabilities": {
                        "working": work_prob,
                        "needs_user": max(0.0, 1.0 - work_prob),
                        "idle_or_done": 0.0,
                    },
                },
                "needs_user": {
                    "type": "noul",
                    "noul": need_prob,
                },
            },
        }
    ).encode("utf-8")


def _enable_jev(monkeypatch):
    monkeypatch.setenv("TMUXRC_JEV_GATE", "1")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts_test_secret_key")


def _watcher_harness(monkeypatch, frame_holder, *, activity="running", question=None, use_llm=True):
    calls = {"classify": 0}
    monkeypatch.setattr(W.tmux, "capture_pane", lambda pid, mark_dim=False, **_kw: frame_holder[0])
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "srv:1:%1")
    monkeypatch.setattr(W, "summarize_events", lambda *a, **kw: None)

    def fake_classify(pane, text, **_kw):
        calls["classify"] += 1
        out = {
            "activity": activity,
            "events": [],
            "label": pane.label,
            "tool": "claude",
        }
        if question is not None:
            out["question"] = question
        return out

    monkeypatch.setattr(W, "classify", fake_classify)
    watcher = Watcher(target=None, use_llm=use_llm)
    return watcher, calls


def test_disabled_by_default_and_missing_key(monkeypatch):
    monkeypatch.delenv("TMUXRC_JEV_GATE", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("TMUXRC_JEV_URL", raising=False)

    called = {"n": 0}

    def boom(*a, **kw):
        called["n"] += 1
        raise AssertionError("urlopen must not be called when disabled")

    monkeypatch.setattr(J.urllib.request, "urlopen", boom)
    pane = _Pane()

    assert J.is_enabled() is False
    assert J.should_skip_running_parse(pane, "Working...") is False

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts_key")
    assert J.is_enabled() is False
    assert J.should_skip_running_parse(pane, "Working...") is False

    monkeypatch.setenv("TMUXRC_JEV_GATE", "false")
    assert J.is_enabled() is False
    assert J.should_skip_running_parse(pane, "Working...") is False

    monkeypatch.setenv("TMUXRC_JEV_GATE", "1")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    assert J.is_enabled() is False
    assert J.should_skip_running_parse(pane, "Working...") is False

    monkeypatch.setenv("TYPESAFE_API_KEY", "   ")
    assert J.is_enabled() is False
    assert J.should_skip_running_parse(pane, "Working...") is False
    assert called["n"] == 0


@pytest.mark.parametrize("flag", ["1", "true", "TRUE", "yes", "Yes", "on", " ON "])
def test_enabled_truthy_values(monkeypatch, flag):
    monkeypatch.setenv("TMUXRC_JEV_GATE", flag)
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts_key")
    assert J.is_enabled() is True


def test_request_payload_tail_trimming_and_env_overrides(monkeypatch):
    _enable_jev(monkeypatch)
    monkeypatch.setenv("TMUXRC_JEV_URL", "https://example.invalid/v1/systemone")
    monkeypatch.setenv("TMUXRC_JEV_MODEL", "jev-custom")
    monkeypatch.setenv("TMUXRC_JEV_TIMEOUT_S", "-5")

    captured = {}

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["auth"] = req.get_header("Authorization")
        captured["content_type"] = req.get_header("Content-type")
        captured["timeout"] = timeout
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResponse(_jev_payload("working", 0.90, 0.10))

    monkeypatch.setattr(J.urllib.request, "urlopen", fake_urlopen)

    lines = [f"line-{i}" for i in range(60)]
    lines[-1] = f"{DIM_OPEN}dim{DIM_CLOSE} real {PLACEHOLDER_OPEN}hint{PLACEHOLDER_CLOSE}"
    text = "\n".join(lines) + "\n\n   \n\n"

    assert J.should_skip_running_parse(_Pane(current_command="node"), text) is True
    assert captured["url"] == "https://example.invalid/v1/systemone"
    assert captured["method"] == "POST"
    assert captured["auth"] == "Bearer ts_test_secret_key"
    assert captured["content_type"] == "application/json"
    assert captured["timeout"] > 0
    assert captured["body"]["model"] == "jev-custom"
    assert captured["body"]["state"]["command"] == "node"
    tail_lines = captured["body"]["state"]["screen_tail"].splitlines()
    assert len(tail_lines) == 20
    assert tail_lines[0] == "line-40"
    assert tail_lines[-1] == "dim real "
    assert set(captured["body"]["questions"].keys()) == {"activity", "needs_user"}
    assert captured["body"]["questions"]["activity"]["type"] == "choice"
    assert captured["body"]["questions"]["needs_user"]["type"] == "noul"


def test_keyless_custom_url_enabled_and_omits_auth_header(monkeypatch):
    monkeypatch.setenv("TMUXRC_JEV_GATE", "1")
    monkeypatch.setenv("TMUXRC_JEV_URL", "http://127.0.0.1:3425/v1/systemone")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    assert J.is_enabled() is True

    captured = {}

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["auth"] = req.get_header("Authorization")
        captured["headers"] = dict(req.header_items())
        captured["content_type"] = req.get_header("Content-type")
        return _FakeResponse(_jev_payload("working", 0.96, 0.02))

    monkeypatch.setattr(J.urllib.request, "urlopen", fake_urlopen)

    assert J.should_skip_running_parse(_Pane(), "Working...") is True
    assert captured["url"] == "http://127.0.0.1:3425/v1/systemone"
    assert captured["method"] == "POST"
    assert captured["auth"] is None
    assert "Authorization" not in captured["headers"]
    assert captured["content_type"] == "application/json"


@pytest.mark.parametrize(
    "choice,work_prob,need_prob,expected",
    [
        ("working", 0.95, 0.03, True),
        ("working", 0.90, 0.10, True),
        ("working", 0.89, 0.02, False),
        ("working", 0.99, 0.11, False),
        ("needs_user", 0.99, 0.01, False),
        ("idle_or_done", 0.99, 0.01, False),
    ],
)
def test_threshold_and_choice_decisions(monkeypatch, choice, work_prob, need_prob, expected):
    _enable_jev(monkeypatch)
    monkeypatch.setattr(
        J.urllib.request,
        "urlopen",
        lambda req, timeout: _FakeResponse(_jev_payload(choice, work_prob, need_prob)),
    )
    assert J.should_skip_running_parse(_Pane(), "running tests...") is expected


@pytest.mark.parametrize(
    "response_or_exc",
    [
        urllib.error.URLError("connection refused"),
        TimeoutError("timed out"),
        b"not json",
        b"{}",
        json.dumps({"answers": {"activity": {"choice": "working"}}}).encode("utf-8"),
        json.dumps(
            {
                "answers": {
                    "activity": {"choice": "working", "probabilities": {"working": "bad"}},
                    "needs_user": {"noul": 0.01},
                }
            }
        ).encode("utf-8"),
    ],
)
def test_fail_open_on_errors_and_no_secret_logged(monkeypatch, caplog, response_or_exc):
    _enable_jev(monkeypatch)

    def fake_urlopen(req, timeout):
        if isinstance(response_or_exc, Exception):
            raise response_or_exc
        return _FakeResponse(response_or_exc)

    monkeypatch.setattr(J.urllib.request, "urlopen", fake_urlopen)
    with caplog.at_level(logging.DEBUG, logger=J.__name__):
        assert J.should_skip_running_parse(_Pane(), "running...") is False
    assert "ts_test_secret_key" not in caplog.text


def test_watcher_skips_classify_for_running_pane_and_advances_fp(monkeypatch):
    _enable_jev(monkeypatch)
    jev_calls = {"n": 0}

    def fake_urlopen(req, timeout):
        jev_calls["n"] += 1
        return _FakeResponse(_jev_payload("working", 0.96, 0.02))

    monkeypatch.setattr(J.urllib.request, "urlopen", fake_urlopen)

    clock = [1_700_000_000.0]
    monkeypatch.setattr(W.time, "time", lambda: clock[0])

    frame = ["building step 1\nWorking..."]
    w, calls = _watcher_harness(monkeypatch, frame, activity="running", use_llm=True)
    pane = _Pane()

    w._forced_this_tick = set()
    first = w._tick_pane(pane)
    assert calls["classify"] == 1
    assert jev_calls["n"] == 0
    assert first["activity"] == "running"
    first_snap = first["snapshot_id"]

    clock[0] += 2.0
    frame[0] = "building step 2\nWorking..."
    w._forced_this_tick = set()
    second = w._tick_pane(pane)
    assert calls["classify"] == 1
    assert jev_calls["n"] == 1
    assert second["activity"] == "running"
    assert second["idle_seconds"] == 0
    assert second["snapshot_id"] != first_snap

    clock[0] += 2.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["classify"] == 1
    assert jev_calls["n"] == 1


@pytest.mark.parametrize(
    "payload_or_exc",
    [
        _jev_payload("needs_user", 0.05, 0.92),
        _jev_payload("idle_or_done", 0.05, 0.02),
        _jev_payload("working", 0.85, 0.02),
        _jev_payload("working", 0.95, 0.25),
        urllib.error.URLError("down"),
    ],
)
def test_watcher_falls_back_to_classify_when_jev_rejects_or_errors(monkeypatch, payload_or_exc):
    _enable_jev(monkeypatch)

    def fake_urlopen(req, timeout):
        if isinstance(payload_or_exc, Exception):
            raise payload_or_exc
        return _FakeResponse(payload_or_exc)

    monkeypatch.setattr(J.urllib.request, "urlopen", fake_urlopen)

    frame = ["step 1\nWorking..."]
    w, calls = _watcher_harness(monkeypatch, frame, activity="running", use_llm=True)
    pane = _Pane()

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["classify"] == 1

    frame[0] = "step 2\nProceed? [y/n]"
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["classify"] == 2


@pytest.mark.parametrize("activity", ["idle", "waiting"])
def test_watcher_does_not_call_jev_for_non_running_panes(monkeypatch, activity):
    _enable_jev(monkeypatch)
    jev_calls = {"n": 0}

    def fake_gate(pane, text):
        jev_calls["n"] += 1
        return True

    monkeypatch.setattr(W.jev_gate, "should_skip_running_parse", fake_gate)

    frame = ["initial screen"]
    w, calls = _watcher_harness(monkeypatch, frame, activity=activity, use_llm=True)
    pane = _Pane()

    w._forced_this_tick = set()
    w._tick_pane(pane)
    frame[0] = "changed screen"
    w._forced_this_tick = set()
    w._tick_pane(pane)

    assert jev_calls["n"] == 0
    assert calls["classify"] == 2


def test_watcher_does_not_call_jev_on_forced_reparse_or_since(monkeypatch):
    _enable_jev(monkeypatch)
    jev_calls = {"n": 0}

    def fake_gate(pane, text):
        jev_calls["n"] += 1
        return True

    monkeypatch.setattr(W.jev_gate, "should_skip_running_parse", fake_gate)

    frame = ["step 1\nWorking..."]
    w, calls = _watcher_harness(monkeypatch, frame, activity="running", use_llm=True)
    pane = _Pane()

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["classify"] == 1

    frame[0] = "step 2\nWorking..."
    w._forced_this_tick = {pane.id}
    w._tick_pane(pane)
    assert jev_calls["n"] == 0
    assert calls["classify"] == 2

    frame[0] = "step 3\nWorking..."
    w._forced_this_tick = set()
    w._tick_pane(pane, since=w._state[pane.id]["parsed_at"] + 10.0)
    assert jev_calls["n"] == 0
    assert calls["classify"] == 3


def test_watcher_does_not_call_jev_when_question_pending(monkeypatch):
    _enable_jev(monkeypatch)
    jev_calls = {"n": 0}

    def fake_gate(pane, text):
        jev_calls["n"] += 1
        return True

    monkeypatch.setattr(W.jev_gate, "should_skip_running_parse", fake_gate)

    frame = ["step 1\nAllow command?"]
    w, calls = _watcher_harness(
        monkeypatch,
        frame,
        activity="running",
        question={"prompt": "Allow command?", "options": ["Yes", "No"]},
        use_llm=True,
    )
    pane = _Pane()

    w._forced_this_tick = set()
    w._tick_pane(pane)
    w._state[pane.id]["question"] = {"prompt": "Allow command?", "options": ["Yes", "No"]}

    frame[0] = "step 2\nAllow command?"
    w._forced_this_tick = set()
    w._tick_pane(pane)

    assert jev_calls["n"] == 0
    assert calls["classify"] == 2


def test_watcher_does_not_call_jev_when_transcript_changed(monkeypatch):
    _enable_jev(monkeypatch)
    jev_calls = {"n": 0}

    def fake_gate(pane, text):
        jev_calls["n"] += 1
        return True

    monkeypatch.setattr(W.jev_gate, "should_skip_running_parse", fake_gate)

    reply = ["first reply"]
    turn_live = [True]
    monkeypatch.setattr(W.transcript, "last_reply", lambda pane, text: reply[0])
    monkeypatch.setattr(W.transcript, "turn_live", lambda pane, text: turn_live[0])

    frame = ["step 1\nWorking..."]
    w, calls = _watcher_harness(monkeypatch, frame, activity="running", use_llm=True)
    pane = _Pane()

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["classify"] == 1

    frame[0] = "step 2\nWorking..."
    reply[0] = "second reply"
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 0
    assert calls["classify"] == 2

    frame[0] = "step 3\nWorking..."
    turn_live[0] = False
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 0
    assert calls["classify"] == 3


def test_watcher_disabled_by_default_makes_zero_network_calls(monkeypatch):
    monkeypatch.delenv("TMUXRC_JEV_GATE", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    def boom(*a, **kw):
        raise AssertionError("network must not be touched when TMUXRC_JEV_GATE is unset")

    monkeypatch.setattr(J.urllib.request, "urlopen", boom)

    frame = ["step 1\nWorking..."]
    w, calls = _watcher_harness(monkeypatch, frame, activity="running", use_llm=True)
    pane = _Pane()

    w._forced_this_tick = set()
    w._tick_pane(pane)
    frame[0] = "step 2\nWorking..."
    w._forced_this_tick = set()
    w._tick_pane(pane)

    assert calls["classify"] == 2


def test_tail_lines_default_and_env_override(monkeypatch):
    monkeypatch.delenv("TMUXRC_JEV_TAIL_LINES", raising=False)
    assert J.TAIL_LINES == 20

    text = "\n".join(f"line-{i}" for i in range(60))
    default_tail = J._screen_tail(text).splitlines()
    assert len(default_tail) == 20
    assert default_tail[0] == "line-40"
    assert default_tail[-1] == "line-59"

    monkeypatch.setenv("TMUXRC_JEV_TAIL_LINES", "12")
    custom_tail = J._screen_tail(text).splitlines()
    assert len(custom_tail) == 12
    assert custom_tail[0] == "line-48"

    monkeypatch.setenv("TMUXRC_JEV_TAIL_LINES", "0")
    clamped_tail = J._screen_tail(text).splitlines()
    assert clamped_tail == ["line-59"]

    monkeypatch.setenv("TMUXRC_JEV_TAIL_LINES", "-5")
    assert J._screen_tail(text).splitlines() == ["line-59"]

    monkeypatch.setenv("TMUXRC_JEV_TAIL_LINES", "not-an-int")
    assert len(J._screen_tail(text).splitlines()) == 20


def test_cooldown_seconds_defaults_and_env_overrides(monkeypatch):
    monkeypatch.delenv("TMUXRC_JEV_INTERVAL_VIEWED_S", raising=False)
    monkeypatch.delenv("TMUXRC_JEV_INTERVAL_IDLE_S", raising=False)
    assert J.cooldown_seconds(viewed=True) == 30.0
    assert J.cooldown_seconds(viewed=False) == 300.0

    monkeypatch.setenv("TMUXRC_JEV_INTERVAL_VIEWED_S", "15")
    monkeypatch.setenv("TMUXRC_JEV_INTERVAL_IDLE_S", "120")
    assert J.cooldown_seconds(viewed=True) == 15.0
    assert J.cooldown_seconds(viewed=False) == 120.0

    monkeypatch.setenv("TMUXRC_JEV_INTERVAL_VIEWED_S", "-10")
    monkeypatch.setenv("TMUXRC_JEV_INTERVAL_IDLE_S", "bad")
    assert J.cooldown_seconds(viewed=True) == 0.0
    assert J.cooldown_seconds(viewed=False) == 300.0


def test_watcher_viewed_cooldown_preserves_prev_fp_and_rechecks_after_30s(monkeypatch):
    _enable_jev(monkeypatch)
    monkeypatch.delenv("TMUXRC_JEV_INTERVAL_VIEWED_S", raising=False)
    monkeypatch.delenv("TMUXRC_JEV_INTERVAL_IDLE_S", raising=False)

    mono = [1000.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: mono[0])

    decisions = iter([True, False])
    jev_calls = {"n": 0}

    def fake_gate(pane, text):
        jev_calls["n"] += 1
        return next(decisions)

    monkeypatch.setattr(W.jev_gate, "should_skip_running_parse", fake_gate)

    frame = ["step 1\nWorking..."]
    w, calls = _watcher_harness(monkeypatch, frame, activity="running", use_llm=True)
    pane = _Pane()
    w.note_live_poll(pane.id)

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["classify"] == 1
    assert jev_calls["n"] == 0

    mono[0] += 5.0
    frame[0] = "step 2\nStill working..."
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 1
    assert calls["classify"] == 1
    fp_after_jev = w._prev_fp[pane.id]

    mono[0] += 10.0
    frame[0] = "step 3\nApprove command? [y/n]"
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 1
    assert calls["classify"] == 1
    assert w._prev_fp[pane.id] == fp_after_jev

    mono[0] += 20.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 2
    assert calls["classify"] == 2
    assert pane.id not in w._last_jev_at


def test_watcher_idle_cooldown_and_live_viewer_return_clears_it(monkeypatch):
    _enable_jev(monkeypatch)
    monkeypatch.delenv("TMUXRC_JEV_INTERVAL_VIEWED_S", raising=False)
    monkeypatch.delenv("TMUXRC_JEV_INTERVAL_IDLE_S", raising=False)

    mono = [1000.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: mono[0])

    decisions = iter([True, False])
    jev_calls = {"n": 0}

    def fake_gate(pane, text):
        jev_calls["n"] += 1
        return next(decisions)

    monkeypatch.setattr(W.jev_gate, "should_skip_running_parse", fake_gate)

    frame = ["step 1\nWorking..."]
    w, calls = _watcher_harness(monkeypatch, frame, activity="running", use_llm=True)
    woke = {"n": 0}
    monkeypatch.setattr(w, "wake", lambda: woke.__setitem__("n", woke["n"] + 1))
    pane = _Pane()

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["classify"] == 1

    mono[0] += 5.0
    frame[0] = "step 2\nStill working..."
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 1
    assert calls["classify"] == 1

    mono[0] += 299.0
    frame[0] = "step 3\nDone, proceed? [y/n]"
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 1
    assert calls["classify"] == 1

    w.note_live_poll(pane.id)
    assert woke["n"] == 1
    assert pane.id not in w._last_jev_at

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert jev_calls["n"] == 2
    assert calls["classify"] == 2
