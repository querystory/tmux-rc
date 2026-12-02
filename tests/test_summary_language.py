import json
from pathlib import Path

import pytest

from openbus import classify, config, llm
from openbus.config import summary_language, summary_language_prompt
from research.eval.harness import Sample, run_classifier
from scripts import digest


def _set(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TMUXRC_SUMMARY_LANGUAGE", raising=False)
    else:
        monkeypatch.setenv("TMUXRC_SUMMARY_LANGUAGE", value)


@pytest.mark.parametrize("value", [None, "", "en", "English", "en-GB", "en-AU"])
def test_english_is_the_default(monkeypatch, value):
    _set(monkeypatch, value)
    assert summary_language() is None
    assert summary_language_prompt("`headline`") == ""


@pytest.mark.parametrize(
    ("value", "language"),
    [
        ("zh", "Simplified Chinese (zh-CN)"),
        ("zh-CN", "Simplified Chinese (zh-CN)"),
        ("Chinese", "Simplified Chinese (zh-CN)"),
        ("简体中文", "Simplified Chinese (zh-CN)"),
        ("zh-TW", "Traditional Chinese (zh-TW)"),
        ("繁體中文", "Traditional Chinese (zh-Hant)"),
        ("Japanese", "Japanese"),
        ("ja", "Japanese (ja)"),
        ("ja-JP", "Japanese (ja-JP)"),
        ("de-DE", "German (de-DE)"),
        ("es-MX", "Spanish (es-MX)"),
        ("pt", "Portuguese (pt)"),
        ("pt-BR", "Portuguese (pt-BR)"),
    ],
)
def test_language_aliases(monkeypatch, value, language):
    _set(monkeypatch, value)
    assert summary_language() == language


@pytest.mark.parametrize(
    "value",
    ["ko", "ko-KR", "Korean", "한국어", "ru", "ar", "hi-IN", "العربية", "fil-PH", "français"],
)
def test_other_languages_pass_through(monkeypatch, value):
    _set(monkeypatch, value)
    assert summary_language() == value


@pytest.mark.parametrize("value", ["ko", "Korean", "한국어"])
def test_other_languages_reach_the_prompt(monkeypatch, value):
    _set(monkeypatch, value)
    assert f"entirely in `{value}`" in summary_language_prompt("`headline`")


def test_language_prompt_names_only_summary_fields(monkeypatch):
    _set(monkeypatch, "zh-CN")
    prompt = summary_language_prompt("`headline` and each `events[].text`")
    assert "Write `headline` and each `events[].text` entirely in `Simplified Chinese" in prompt
    for literal in ("commands", "URLs", "file paths", "offers", "copyables", "question"):
        assert literal in prompt


def test_parser_and_bootstrap_append_the_configured_language(monkeypatch):
    _set(monkeypatch, None)
    assert "SUMMARY LANGUAGE" not in classify.parser_prompt()
    assert "SUMMARY LANGUAGE" not in classify.bootstrap_prompt()
    _set(monkeypatch, "zh-CN")
    assert "`headline`" in classify.parser_prompt()
    assert "`name`, `summary`" in classify.bootstrap_prompt()


def test_one_sentence_uses_the_configured_language(monkeypatch):
    seen = {}

    class Config:
        def __init__(self, **values):
            seen["config"] = values

    class Types:
        GenerateContentConfig = Config

    class Response:
        text = "测试通过，改动已合并。"

    def generate(**values):
        seen["call"] = values
        return Response()

    monkeypatch.setattr(llm, "genai_types", lambda: Types)
    monkeypatch.setattr(llm, "_admit", lambda: (0, 0.0))
    monkeypatch.setattr(llm, "_generate", generate)
    monkeypatch.setattr(llm, "_record", lambda *_args: None)
    _set(monkeypatch, "zh-CN")

    assert llm.one_sentence("Summarize the burst") == "测试通过，改动已合并。"
    assert "SUMMARY LANGUAGE" in seen["call"]["contents"][0]
    assert "Simplified Chinese" in seen["call"]["contents"][0]


def test_digest_uses_the_configured_language(monkeypatch):
    fixture = Path(__file__).parents[1] / "research/eval/digest"
    facts = json.loads((fixture / "facts.json").read_text())
    seen = []
    _set(monkeypatch, "zh-CN")

    digest.build(facts, {}, lambda system, _text: seen.append(system) or {})

    assert len(seen) == 1
    assert "`themes[].name`" in seen[0]
    assert "`daily`" in seen[0] and "`weekly`" in seen[0]
    assert "Simplified Chinese" in seen[0]


def test_eval_sample_language_is_scoped_and_restored(monkeypatch):
    _set(monkeypatch, None)
    sample = Sample(
        name="language",
        description="",
        current_command="bash",
        capture="plain output",
        expected={},
        summary_language="zh-CN",
    )
    seen = []

    def fake_llm(system, _text):
        seen.append(system)
        return {"tool": "shell", "activity": "idle"}

    run_classifier(sample, fake_llm)

    assert "Simplified Chinese" in seen[0]
    assert config.summary_language() is None
