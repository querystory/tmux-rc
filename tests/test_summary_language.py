import pytest

from openbus import classify, config, llm
from openbus.classify import PARSER_SUMMARY_FIELDS
from openbus.config import summary_language, summary_language_prompt
from research.eval.__main__ import candidate_parser_prompt
from research.eval.harness import Sample, run_classifier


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


def test_candidate_prompt_applies_the_language_inside_the_sample(monkeypatch):
    """`--prompt` composes once. The suffix has to be read when the sample runs, or a
    candidate A/B drops the language the production parser would have appended."""
    import openbus.classify as C

    original = C.parser_prompt
    prompt = candidate_parser_prompt("CANDIDATE BASE")
    assert "SUMMARY LANGUAGE" not in prompt()
    monkeypatch.setattr(C, "parser_prompt", prompt)

    def seen_prompt(language):
        seen = []
        sample = Sample(
            name="candidate",
            description="",
            current_command="bash",
            capture="plain output",
            expected={},
            summary_language=language,
        )

        def fake(system, _text):
            seen.append(system)
            return {"tool": "shell", "activity": "idle"}

        run_classifier(sample, fake)
        return seen[0]

    chinese = seen_prompt("zh-CN")
    assert chinese.startswith("CANDIDATE BASE")
    assert "Simplified Chinese" in chinese
    assert PARSER_SUMMARY_FIELDS in chinese
    assert "SUMMARY LANGUAGE" not in prompt()
    assert config.summary_language() is None

    english = seen_prompt(None)
    assert english == "CANDIDATE BASE"
    assert "SUMMARY LANGUAGE" not in english

    _set(monkeypatch, "zh-CN")
    suffix = summary_language_prompt(PARSER_SUMMARY_FIELDS)
    assert prompt().endswith(suffix)
    assert original().endswith(suffix)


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
