"""send_keys must chunk large literals under tmux's ~16KB message cap.

A 30KB pasted transcript in ONE send-keys made tmux refuse the command
(CalledProcessError -> 500 to the phone). Chunks must cover the text exactly,
in order, each under the cap, with the Enter still last."""
import threading
import time

import pytest

import openbus.tmux as T


@pytest.fixture
def calls(monkeypatch):
    sent = []
    monkeypatch.setattr(T, "_run", sent.append)
    return sent


def _chunks(calls, text):
    """The literals sent, which cover `text` exactly, each within the byte cap."""
    literals = [c[-1] for c in calls if "-l" in c]
    assert "".join(literals) == text
    assert all(len(x.encode()) <= T._SEND_CHUNK_BYTES for x in literals)
    return literals


def test_large_literal_is_chunked_in_order(calls):
    text = "x" * (T._SEND_CHUNK_BYTES * 2 + 123)
    T.send_keys("%1", text, enter=True, literal=True)
    assert len(_chunks(calls, text)) == 3
    assert calls[-1] == ["send-keys", "-t", "%1", "Enter"]


def test_non_ascii_chunks_bounded_by_bytes(calls):
    # the tmux cap is in BYTES: 4-byte emoji must not ride a char-counted chunk past it,
    # and no chunk may split a code point (join+equality proves clean boundaries)
    # leading "a" misaligns the byte grid so a naive slice would land mid-emoji
    text = "a" + "🚀" * (T._SEND_CHUNK_BYTES // 2) + "é"  # ~2x the cap in bytes
    T.send_keys("%1", text, enter=False)
    assert len(_chunks(calls, text)) == 3


@pytest.mark.parametrize(("text", "typed"), [
    ("yes", "yes"),
    # tmux reads an argument ending in ";" as its command separator, which types nothing
    (";", "\\;"),
])
def test_small_literal_one_call(calls, text, typed):
    T.send_keys("%1", text, enter=False)
    assert calls == [["send-keys", "-t", "%1", "-l", typed]]


def test_empty_literal_still_sends(calls):
    # an empty text with enter=True is "press Return" — the empty -l call is harmless
    # and the Enter must still go
    T.send_keys("%1", "", enter=True)
    assert calls[-1] == ["send-keys", "-t", "%1", "Enter"]


def test_concurrent_sends_do_not_interleave(monkeypatch):
    # one logical send is now several tmux commands (chunks + Enter); concurrent callers
    # (asyncio.to_thread in live.py, parallel HTTP handlers) must not interleave mid-paste
    calls = []
    monkeypatch.setattr(
        T, "_run", lambda argv: (time.sleep(0.002), calls.append(argv), None)[-1]
    )
    ts = [
        threading.Thread(target=T.send_keys, args=("%1", ch * (T._SEND_CHUNK_BYTES * 3)))
        for ch in "ab"
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 8  # 2 sends x (3 chunks + Enter)
    for block in (calls[:4], calls[4:]):  # each send's calls must be contiguous
        assert len({c[-1][0] for c in block[:3]}) == 1  # all chunks from the same send
        assert block[3] == ["send-keys", "-t", "%1", "Enter"]


def test_key_names_never_chunk(calls):
    T.send_keys("%1", "C-c", enter=False, literal=False)
    assert calls == [["send-keys", "-t", "%1", "C-c"]]


def test_key_name_ending_in_semicolon_is_the_key(monkeypatch):
    # an Alt+; chord from a key notice: unescaped, tmux would read its ";" as a separator
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv: calls.append(argv))
    monkeypatch.setattr(T, "at_password_prompt", lambda _pane: False)
    T.send_keys("%1", "M-;", enter=False, literal=False)
    assert calls == [["send-keys", "-t", "%1", r"M-\;"]]
