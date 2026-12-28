"""The model trace log holds pane text, so it is opt-in, owner-only, bounded, and cleared
whole by Expunge, even under a call still in flight."""

import json
import os
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from openbus import llm, watcher

pytestmark = pytest.mark.usefixtures("private_files")

@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "trace.log"
    monkeypatch.setattr(llm, "_TRACE_LOG", str(path))
    monkeypatch.setattr(llm, "_record", lambda *_a: None)
    monkeypatch.setattr(llm, "_emit", lambda *_a: None)
    return path


def _call(monkeypatch, during=lambda: None):
    def reply(**_):
        during()
        return SimpleNamespace(text=json.dumps({"headline": "Paint the shed"}))
    monkeypatch.setattr(llm, "_generate", reply)
    return llm.classify_text("system", "shed colours")


def test_nothing_is_traced_unless_a_file_is_named(log, monkeypatch):
    monkeypatch.setattr(llm, "_TRACE_LOG", "")
    assert _call(monkeypatch) and llm.clear_trace()
    assert not list(log.parent.iterdir())


def test_trace_is_owner_only_even_over_an_existing_file(log, monkeypatch):
    log.write_text("")
    log.chmod(0o644)
    _call(monkeypatch)
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert "shed colours" in log.read_text()
    assert " OUT: {" in log.read_text()


def test_a_log_others_could_write_is_left_alone(log, monkeypatch):
    log.write_text("planted")
    log.chmod(0o620)
    assert _call(monkeypatch)
    assert log.read_text() == "planted"
    assert stat.S_IMODE(log.stat().st_mode) == 0o620  # never adopted as the user's own


def test_an_unmetered_empty_answer_is_not_priced_as_free(monkeypatch):
    monkeypatch.setattr(llm, "_generate", lambda **_: SimpleNamespace(text="", usage_metadata=None))
    with pytest.raises(llm.llm_compatible.InvalidCompletionError) as e:
        llm._complete(None, "system", "shed colours")
    assert e.value.usage is None


def test_a_symlink_is_never_followed(log, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    log.symlink_to(target)
    assert _call(monkeypatch)  # a trace that can't be written never fails the call
    assert not llm.clear_trace()
    assert target.read_text() == "keep"


def test_a_fifo_neither_blocks_nor_gets_the_text(log, monkeypatch):
    os.mkfifo(log)
    assert _call(monkeypatch)  # no reader: the open would wait for one
    reader = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert _call(monkeypatch)
        assert not llm.clear_trace()
        assert not os.read(reader, 1000)
    finally:
        os.close(reader)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_only_a_missing_log_counts_as_cleared(log):
    assert llm.clear_trace()
    assert not log.exists()
    log.write_text("shed colours")
    log.parent.chmod(0o600)  # no search permission: the log is there but out of reach
    try:
        assert not llm.clear_trace()
    finally:
        log.parent.chmod(0o700)


def test_an_existing_log_past_the_cap_is_kept_aside(log, monkeypatch):
    """Pointing TMUXRC_LLM_LOG at a log from an older version must not lose it."""
    monkeypatch.setattr(llm, "_TRACE_MAX", 1000)
    kept, old = log.with_name("trace.log.1"), "x" * 5000
    log.write_text(old)
    log.chmod(0o644)
    for _ in range(40):  # well past the cap again: only the newer log starts over
        _call(monkeypatch)
    assert kept.read_text() == old
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert "shed colours" in log.read_text()
    assert log.stat().st_size < 1500
    assert sorted(p.name for p in log.parent.iterdir()) == ["trace.log", "trace.log.1"]
    assert llm.clear_trace()  # Expunge empties both
    assert not kept.read_text()
    assert not log.read_text()


def test_a_log_already_kept_aside_is_made_private_too(log, monkeypatch):
    monkeypatch.setattr(llm, "_TRACE_MAX", 1000)
    kept = log.with_name("trace.log.1")
    kept.write_text("older")
    kept.chmod(0o644)
    log.write_text("x" * 5000)
    _call(monkeypatch)
    assert kept.read_text() == "older"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600


def test_an_unusable_aside_still_leaves_the_log_private(log, tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "_TRACE_MAX", 1000)
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    log.with_name("trace.log.1").symlink_to(target)
    log.write_text("x" * 5000)
    log.chmod(0o644)
    assert _call(monkeypatch)
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert target.read_text() == "keep"


def test_clearing_takes_a_call_in_flight_with_it(log, monkeypatch):
    _call(monkeypatch)
    assert _call(monkeypatch, during=llm.clear_trace)
    assert not log.read_text()
    _call(monkeypatch)  # later calls trace again
    assert "shed colours" in log.read_text()


@pytest.mark.parametrize("call", [
    lambda: llm.classify_text("system", "shed colours"),
    lambda: llm.one_sentence("shed colours"),
])
def test_a_call_failing_after_clearing_writes_nothing(log, monkeypatch, call):
    def fail(**_):
        llm.clear_trace()
        raise RuntimeError("shed colours")  # an error message can echo the pane text
    monkeypatch.setattr(llm, "_generate", fail)
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    assert call() is None
    assert not log.exists() or not log.read_text()


def test_capture_holds_the_whole_call_and_each_prompt_once(log, tmp_path, monkeypatch):
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    monkeypatch.setattr(llm, "_captured", set())
    _call(monkeypatch)
    _call(monkeypatch)
    prompt, *calls = [json.loads(line) for line in cap.read_text().splitlines()]
    assert prompt["system"] == "system"
    assert [c["text"] for c in calls] == ["shed colours"] * 2
    assert calls[0]["output"] == {"headline": "Paint the shed"}
    assert calls[0]["prompt"] == prompt["prompt"]
    assert stat.S_IMODE(cap.stat().st_mode) == 0o600
    assert llm.clear_trace()
    assert not cap.read_text()
    _call(monkeypatch)  # an emptied capture names its prompt again
    assert "system" in json.loads(cap.read_text().splitlines()[0])


def test_a_write_cut_off_mid_line_does_not_swallow_the_next(log, tmp_path, monkeypatch):
    cap = tmp_path / "capture.jsonl"
    cap.write_text('{"prompt": "p0", "sys')
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    monkeypatch.setattr(llm, "_captured", set())
    _call(monkeypatch)
    assert json.loads(cap.read_text().splitlines()[1])["system"] == "system"


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs a device that is full")
def test_a_failed_capture_write_forgets_its_prompts_before_the_lock_is_free(
        log, tmp_path, monkeypatch):
    """Cleared after the lock, another call could find its prompt listed and write itself
    without it."""
    monkeypatch.setattr(llm, "_CAPTURE", str(tmp_path / "capture.jsonl"))
    monkeypatch.setattr(llm, "_captured", set())
    monkeypatch.setattr(llm, "_owner_only", lambda _path, flags: os.open("/dev/full", flags))
    lock, freed = llm._trace_lock, []

    class Watched:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *_):
            freed.append(set(llm._captured))
            lock.release()
    monkeypatch.setattr(llm, "_trace_lock", Watched())
    _call(monkeypatch)
    assert freed and not any(freed)  # the capture's write, then the trace line's


def test_text_gathered_before_a_clear_stays_out_of_the_logs(log, tmp_path, monkeypatch):
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    asked = llm.trace_epoch()  # a job queued with the text, sent after Expunge
    llm.clear_trace()
    monkeypatch.setattr(llm, "_generate", lambda **_: SimpleNamespace(text="{}"))
    assert llm.classify_text("system", "shed colours", epoch=asked) == {}
    assert not cap.exists() and not log.exists()
    with llm.dated():  # gathered in the block, sent after a clear
        llm.clear_trace()
        assert llm.classify_text("system", "shed colours") == {}
        assert llm.one_sentence("shed colours") == "{}"
    assert not cap.exists() and not log.exists()


def test_an_idle_summary_dates_its_burst_from_before_it_is_read(log, tmp_path, monkeypatch):
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    w = watcher.Watcher(target=None)
    w.use_llm = True
    w._burst["%1"] = {"events": [{"text": "Painted the shed.", "ts": 1}]}

    def expunged_meanwhile(texts):
        llm.clear_trace()
        return llm.one_sentence(texts[0])
    monkeypatch.setattr(watcher, "summarize_events", expunged_meanwhile)
    monkeypatch.setattr(llm, "_generate", lambda **_: SimpleNamespace(text="Shed painted."))
    assert w._maybe_summarize("%1", watcher.IDLE_SUMMARY_AFTER)["text"] == "Shed painted."
    assert not cap.exists() and not log.exists()


def test_a_pane_read_dates_its_text_from_before_the_capture(log, tmp_path, monkeypatch):
    """Retries and nested blocks included: an Expunge during the first call keeps the rest out."""
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    monkeypatch.setattr(llm, "_generate", lambda **_: SimpleNamespace(text="{}"))
    w = watcher.Watcher(target=None)

    def read(pane, since, **_):
        llm.classify_text("system", "shed colours")
        llm.clear_trace()
        llm.classify_text("system", "shed colours")  # a grounding retry
        with llm.dated():
            llm.classify_text("system", "shed colours")
        return {}
    monkeypatch.setattr(w, "_read_pane", read)
    monkeypatch.setattr(w, "_first_seen", lambda state: state)
    w._tick_pane(SimpleNamespace(id="%1"))
    assert cap.read_text() == "" and log.read_text() == ""  # emptied, then kept empty


def test_only_the_daemon_turns_capture_on(monkeypatch):
    monkeypatch.setenv("TMUXRC_LLM_CAPTURE", "/nowhere/capture.jsonl")
    imported = "from openbus import llm; print(repr(llm._CAPTURE))"  # a fresh process
    assert subprocess.run([sys.executable, "-c", imported], capture_output=True, text=True,
                          check=True).stdout == "''\n"
    llm.start_capture()
    assert llm._CAPTURE == "/nowhere/capture.jsonl"


def test_a_scratch_description_dates_its_page_from_before_it_is_read(
        log, tmp_path, monkeypatch):
    from openbus import scratch_sidecars
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    monkeypatch.setattr(llm, "_generate", lambda **_: SimpleNamespace(text="A shed."))

    def read_then_expunged(*_a, **_k):
        llm.clear_trace()
        return "shed colours", False
    monkeypatch.setattr(scratch_sidecars, "text", read_then_expunged)
    monkeypatch.setattr(scratch_sidecars.scratch, "annotate", lambda *_a: True)
    assert scratch_sidecars.describe(tmp_path / "meta.json", tmp_path / "index.md", "Shed",
                                     tmp_path) == "A shed."
    assert not cap.exists() and not log.exists()


@pytest.mark.parametrize("env", [None, "low", "enormous"])
def test_capture_names_the_thinking_the_call_used(log, tmp_path, monkeypatch, env):
    """Resolved before sending, so a replay never inherits its own environment's setting."""
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    monkeypatch.setattr(llm, "_captured", set())
    if env is None:
        monkeypatch.delenv("TMUXRC_LLM_THINKING", raising=False)
    else:
        monkeypatch.setenv("TMUXRC_LLM_THINKING", env)
    sent = []

    def generate(config, **_):
        level = config.thinking_config and config.thinking_config.thinking_level
        sent.append(level.value.lower() if level else "")
        return SimpleNamespace(text="{}")
    monkeypatch.setattr(llm, "_generate", generate)
    llm.classify_text("system", "shed colours")
    llm.one_sentence("shed colours")
    calls = [c for c in map(json.loads, cap.read_text().splitlines()) if "text" in c]
    expected = env if env == "low" else ""  # an unknown level is not sent
    assert [c["thinking"] for c in calls] == sent == [expected, ""]


def test_capture_names_no_thinking_for_a_compatible_endpoint(log, tmp_path, monkeypatch):
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setattr(llm, "_CAPTURE", str(cap))
    monkeypatch.setattr(llm, "_captured", set())
    for name, value in {"API": "openai", "MODEL": "m", "THINKING": "low",
                        "BASE_URL": "https://gateway.example/s3cret/v1"}.items():
        monkeypatch.setenv(f"TMUXRC_LLM_{name}", value)
    monkeypatch.setattr(llm.llm_compatible, "complete", lambda *_a, **_k: ("{}", (1, 0, 1)))
    assert llm.classify_text("system", "shed colours") == {}
    assert json.loads(cap.read_text().splitlines()[1])["thinking"] == ""
    assert "s3cret" not in cap.read_text()


@pytest.mark.parametrize(("project", "name"), [
    ("garden", "GOOGLE_VERTEX_BASE_URL"), ("", "GOOGLE_GEMINI_BASE_URL")])
def test_a_destination_tells_gateways_apart_without_their_urls(monkeypatch, project, name):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", project)
    monkeypatch.delenv(name, raising=False)
    seen = {llm.destination(None)}
    for word in ("hunter", "fisher"):
        monkeypatch.setenv(name, f"https://user:{word}@gateway.example/?key={word}")
        seen.add(llm.destination(None))
        assert word not in llm.destination(None)
        assert "gateway.example" not in llm.destination(None)
    assert len(seen) == 3


def test_a_report_is_dated_from_before_its_pane_is_resolved(log, monkeypatch):
    from openbus import server
    seen = []

    def resolved_then_expunged(*_a):
        llm.clear_trace()  # Expunge clears the capture in the gap before the report's lock
        seen.append(llm.trace_epoch())
        raise server.HTTPException(409, "gone")
    monkeypatch.setattr(server, "_pane_session", resolved_then_expunged)
    asked = llm.trace_epoch()
    with pytest.raises(server.HTTPException):
        server.session_report("%1", "0")
    assert seen == [asked] != [llm.trace_epoch()]  # the report still holds the older epoch


def test_an_answer_that_would_not_parse_is_still_billed(monkeypatch):
    billed = []
    monkeypatch.setattr(llm, "_record", lambda usage, *_a: billed.append(usage))
    monkeypatch.setattr(llm, "_emit", lambda *_a: None)
    monkeypatch.setattr(llm, "_failure", lambda *_a: "bad")
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: None)
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_k: ("not json", (5, 0, 7, 0.25)))
    assert llm.classify_text("system", "shed colours") is None
    assert billed == [(5, 0, 7, 0.25)]
