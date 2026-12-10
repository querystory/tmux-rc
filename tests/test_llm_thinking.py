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
    out = llm.classify_text("system", "pane text", thinking=thinking)
    assert out == {"ok": True}
    return seen["config"].thinking_config


def test_unset_env_leaves_thinking_config_none(monkeypatch):
    monkeypatch.delenv("TMUXRC_LLM_THINKING", raising=False)
    assert _capture_config(monkeypatch) is None


def test_empty_env_leaves_thinking_config_none(monkeypatch):
    monkeypatch.setenv("TMUXRC_LLM_THINKING", "   ")
    assert _capture_config(monkeypatch) is None


@pytest.mark.parametrize("value", ["off", "OFF", "disabled", "none", "false", "0"])
def test_off_env_sets_zero_thinking_budget(monkeypatch, value):
    monkeypatch.setenv("TMUXRC_LLM_THINKING", value)
    cfg = _capture_config(monkeypatch)
    assert cfg == genai_types.ThinkingConfig(thinking_budget=0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("minimal", genai_types.ThinkingLevel.MINIMAL),
        ("low", genai_types.ThinkingLevel.LOW),
        ("MEDIUM", genai_types.ThinkingLevel.MEDIUM),
        ("high", genai_types.ThinkingLevel.HIGH),
    ],
)
def test_level_env_sets_thinking_level(monkeypatch, value, expected):
    monkeypatch.setenv("TMUXRC_LLM_THINKING", value)
    cfg = _capture_config(monkeypatch)
    assert cfg == genai_types.ThinkingConfig(thinking_level=expected)


def test_explicit_thinking_overrides_env(monkeypatch):
    monkeypatch.setenv("TMUXRC_LLM_THINKING", "off")
    cfg = _capture_config(monkeypatch, thinking="medium")
    assert cfg == genai_types.ThinkingConfig(thinking_level=genai_types.ThinkingLevel.MEDIUM)

    monkeypatch.setenv("TMUXRC_LLM_THINKING", "high")
    assert _capture_config(monkeypatch, thinking="off") == genai_types.ThinkingConfig(
        thinking_budget=0
    )
    assert _capture_config(monkeypatch, thinking="") is None


def test_invalid_env_logs_warning_and_falls_back_to_none(monkeypatch, caplog):
    monkeypatch.setenv("TMUXRC_LLM_THINKING", "bogus")
    with caplog.at_level(logging.WARNING, logger="openbus.llm"):
        cfg = _capture_config(monkeypatch)
    assert cfg is None
    assert any("bogus" in record.message for record in caplog.records)
