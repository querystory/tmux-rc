import logging
from types import SimpleNamespace

import pytest
from google.genai import types as genai_types

from openbus import llm


def _capture_config(monkeypatch, *, thinking=None):
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")
    seen = {}

    def fake_generate(**kwargs):
        seen["config"] = kwargs["config"]
        return SimpleNamespace(text='{"ok": true}')

    monkeypatch.setattr(llm, "_generate", fake_generate)
    assert llm.classify_text("system", "pane text", thinking=thinking) == {"ok": True}
    return seen["config"].thinking_config


@pytest.mark.parametrize(("value", "expected"), [
    (None, None),
    ("   ", None),
    ("off", genai_types.ThinkingConfig(thinking_budget=0)),
    ("MEDIUM", genai_types.ThinkingConfig(thinking_level=genai_types.ThinkingLevel.MEDIUM)),
])
def test_env_sets_thinking(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("TMUXRC_LLM_THINKING", raising=False)
    else:
        monkeypatch.setenv("TMUXRC_LLM_THINKING", value)
    assert _capture_config(monkeypatch) == expected


def test_explicit_thinking_overrides_env(monkeypatch):
    monkeypatch.setenv("TMUXRC_LLM_THINKING", "off")
    assert _capture_config(monkeypatch, thinking="low") == genai_types.ThinkingConfig(
        thinking_level=genai_types.ThinkingLevel.LOW)
    assert _capture_config(monkeypatch, thinking="") is None


def test_unknown_setting_warns_and_sends_none(monkeypatch, caplog):
    monkeypatch.setenv("TMUXRC_LLM_THINKING", "bogus")
    with caplog.at_level(logging.WARNING, logger="openbus.llm"):
        assert _capture_config(monkeypatch) is None
    assert "bogus" in caplog.text
