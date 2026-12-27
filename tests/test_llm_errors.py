"""429/backoff behavior of the LLM error path (openbus/llm.py).

These exercise _handle_llm_error and the backoff gate without any network: the
google.genai import happens lazily inside the try, and the gate returns before it.
"""

import json
import logging
import time

import pytest

from openbus import llm


@pytest.fixture(autouse=True)
def _own_backoff(monkeypatch):
    """The backoff and last error are the module's: one left armed has the next test on this
    worker skip its reads."""
    monkeypatch.setattr(llm, "_backoff", dict(llm._backoff))
    monkeypatch.setattr(llm, "last_error", dict(llm.last_error))


def _reset():
    llm._backoff.update(delay=0.0, until=0.0)
    llm.last_error["msg"] = None


def test_429_arms_backoff_and_short_message():
    _reset()
    msg = llm._handle_llm_error(Exception("429 RESOURCE_EXHAUSTED. try later"))
    assert "429" in msg and "backing off" in msg
    assert llm._backoff["until"] > time.time()
    assert "Traceback" not in msg  # single-line, not a dump


def test_backoff_doubles_then_caps():
    _reset()
    delays = []
    for _ in range(5):
        llm._handle_llm_error(Exception("RESOURCE_EXHAUSTED"))
        delays.append(llm._backoff["delay"])
    assert delays == [15.0, 30.0, 60.0, 120.0, 120.0]


def test_gate_skips_vertex_call_while_backing_off(monkeypatch):
    _reset()
    llm._backoff.update(delay=15.0, until=time.time() + 30, reason="rate limited (429)")
    called = []
    monkeypatch.setattr(llm, "_client", lambda: called.append(1))
    assert llm.classify_text("system", "pane text") is None
    assert not called, "must not touch Vertex during backoff"
    assert "429" in llm.last_error["msg"]


def test_success_message_shape_for_auth_and_timeout():
    _reset()
    assert "auth expired" in llm._handle_llm_error(
        Exception("Reauthentication is needed. Please run gcloud ...")
    )
    # These DO arm the backoff now (#210). They used not to, back when a failed parse
    # retired the screen and so was tried once; a failed parse now leaves the screen
    # unread and is retried every tick, and auth/timeout are exactly the failures that
    # persist — see tests/test_llm_backoff.py.
    assert llm._backoff["until"] > 0.0
    assert "timed out" in llm._handle_llm_error(TimeoutError("read timed out"))


def test_unknown_error_passes_through_truncated(caplog):
    _reset()
    err = ValueError("x" * 500)
    with caplog.at_level(logging.WARNING, logger="openbus.llm"):
        msg = llm._handle_llm_error(err)
    assert msg == "x" * 200
    assert llm._backoff["until"] == 0.0
    assert caplog.records[-1].exc_info[1] is err


def test_vertex_permission_error_keeps_its_message_and_traceback(caplog):
    _reset()
    err = RuntimeError("403 PERMISSION_DENIED: aiplatform.endpoints.predict")
    with caplog.at_level(logging.WARNING, logger="openbus.llm"):
        msg = llm._handle_llm_error(err, backend="vertex")
    assert msg.startswith("403 PERMISSION_DENIED")
    assert "LLM classifier failed" not in msg
    assert caplog.records[-1].exc_info[1] is err
    assert llm._backoff["until"] == 0.0


def test_parse_json_salvages_first_object_from_trailing_data():
    # flash-lite quirk: valid object then a duplicated block ("Extra data" from loads)
    assert llm._parse_json('{"a": 1}\n{"a": 1}') == {"a": 1}


def test_parse_json_raises_on_garbage():
    with pytest.raises(json.JSONDecodeError):
        llm._parse_json("not json at all")


def test_malformed_json_is_expected_single_line_error():
    _reset()
    msg = llm._handle_llm_error(json.JSONDecodeError("Extra data", "{}", 2))
    assert msg.startswith("model returned malformed JSON:")
    assert "Extra data" in msg
    # Still must NOT arm the SHARED backoff (#210): that pause applies to every pane, and
    # malformed JSON is a property of ONE pane's screen. The retry for that pane is
    # bounded per-pane in the watcher instead — see PARSE_RETRIES.
    assert llm._backoff["until"] == 0.0
