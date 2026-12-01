"""Environment-backed configuration shared by the daemon, launchers and tools."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)


_ENGLISH = frozenset({"en", "en-gb", "en-us", "english"})
_LANGUAGE_ALIASES = {
    "zh": "Simplified Chinese (zh-CN)",
    "zh-cn": "Simplified Chinese (zh-CN)",
    "zh_cn": "Simplified Chinese (zh-CN)",
    "zh-hans": "Simplified Chinese (zh-Hans)",
    "zh_hans": "Simplified Chinese (zh-Hans)",
    "zh-hans-cn": "Simplified Chinese (zh-Hans-CN)",
    "zh-sg": "Simplified Chinese (zh-SG)",
    "chinese": "Simplified Chinese (zh-CN)",
    "simplified chinese": "Simplified Chinese (zh-CN)",
    "中文": "Simplified Chinese (zh-CN)",
    "简体中文": "Simplified Chinese (zh-CN)",
    "zh-hant": "Traditional Chinese (zh-Hant)",
    "zh_hant": "Traditional Chinese (zh-Hant)",
    "zh-hant-tw": "Traditional Chinese (zh-Hant-TW)",
    "zh-hk": "Traditional Chinese (zh-HK)",
    "zh-tw": "Traditional Chinese (zh-TW)",
    "traditional chinese": "Traditional Chinese (zh-Hant)",
    "繁體中文": "Traditional Chinese (zh-Hant)",
    "繁体中文": "Traditional Chinese (zh-Hant)",
    "arabic": "Arabic",
    "العربية": "Arabic",
    "bengali": "Bengali",
    "বাংলা": "Bengali",
    "czech": "Czech",
    "čeština": "Czech",
    "cestina": "Czech",
    "danish": "Danish",
    "dansk": "Danish",
    "dutch": "Dutch",
    "nederlands": "Dutch",
    "filipino": "Filipino",
    "tagalog": "Filipino",
    "finnish": "Finnish",
    "suomi": "Finnish",
    "french": "French",
    "français": "French",
    "francais": "French",
    "german": "German",
    "deutsch": "German",
    "greek": "Greek",
    "ελληνικά": "Greek",
    "hebrew": "Hebrew",
    "עברית": "Hebrew",
    "hindi": "Hindi",
    "हिन्दी": "Hindi",
    "हिंदी": "Hindi",
    "hungarian": "Hungarian",
    "magyar": "Hungarian",
    "indonesian": "Indonesian",
    "bahasa indonesia": "Indonesian",
    "italian": "Italian",
    "italiano": "Italian",
    "japanese": "Japanese",
    "日本語": "Japanese",
    "korean": "Korean",
    "한국어": "Korean",
    "malay": "Malay",
    "bahasa melayu": "Malay",
    "norwegian": "Norwegian",
    "norsk": "Norwegian",
    "persian": "Persian",
    "farsi": "Persian",
    "فارسی": "Persian",
    "polish": "Polish",
    "polski": "Polish",
    "portuguese": "Portuguese",
    "português": "Portuguese",
    "portugues": "Portuguese",
    "romanian": "Romanian",
    "română": "Romanian",
    "romana": "Romanian",
    "russian": "Russian",
    "русский": "Russian",
    "spanish": "Spanish",
    "español": "Spanish",
    "espanol": "Spanish",
    "swahili": "Swahili",
    "kiswahili": "Swahili",
    "swedish": "Swedish",
    "svenska": "Swedish",
    "thai": "Thai",
    "ไทย": "Thai",
    "turkish": "Turkish",
    "türkçe": "Turkish",
    "turkce": "Turkish",
    "ukrainian": "Ukrainian",
    "українська": "Ukrainian",
    "urdu": "Urdu",
    "اردو": "Urdu",
    "vietnamese": "Vietnamese",
    "tiếng việt": "Vietnamese",
    "tieng viet": "Vietnamese",
}
_LANGUAGE_CODES = {
    "af": "Afrikaans",
    "am": "Amharic",
    "ar": "Arabic",
    "az": "Azerbaijani",
    "be": "Belarusian",
    "bg": "Bulgarian",
    "bn": "Bengali",
    "bs": "Bosnian",
    "ca": "Catalan",
    "cs": "Czech",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "fi": "Finnish",
    "fil": "Filipino",
    "fr": "French",
    "ga": "Irish",
    "gl": "Galician",
    "gu": "Gujarati",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "hy": "Armenian",
    "id": "Indonesian",
    "is": "Icelandic",
    "it": "Italian",
    "ja": "Japanese",
    "ka": "Georgian",
    "kk": "Kazakh",
    "km": "Khmer",
    "kn": "Kannada",
    "ko": "Korean",
    "lo": "Lao",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mn": "Mongolian",
    "mr": "Marathi",
    "ms": "Malay",
    "my": "Burmese",
    "nb": "Norwegian",
    "ne": "Nepali",
    "nl": "Dutch",
    "no": "Norwegian",
    "pa": "Punjabi",
    "pl": "Polish",
    "ps": "Pashto",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "si": "Sinhala",
    "sk": "Slovak",
    "sl": "Slovenian",
    "so": "Somali",
    "sq": "Albanian",
    "sr": "Serbian",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "te": "Telugu",
    "th": "Thai",
    "tl": "Filipino",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "zu": "Zulu",
}


def summary_language() -> str | None:
    raw = " ".join(os.environ.get("TMUXRC_SUMMARY_LANGUAGE", "").split())
    key = raw.casefold()
    if not raw or key in _ENGLISH:
        return None
    if key in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[key]
    tag = key.replace("_", "-")
    base = tag.split("-", 1)[0]
    if base in {"en", "zh"}:
        if base == "en":
            return None
        traditional = any(part in tag for part in ("hant", "tw", "hk", "mo"))
        script = "Traditional" if traditional else "Simplified"
        code = "zh-CN" if tag == "zh" else raw
        return f"{script} Chinese ({code})"
    if name := _LANGUAGE_CODES.get(base):
        return f"{name} ({raw})"
    return raw


def summary_language_prompt(fields: str) -> str:
    language = summary_language()
    if language is None:
        return ""
    return (
        f"\n\nSUMMARY LANGUAGE: Write {fields} entirely in {language}, regardless of the "
        "language of the instructions and examples above. Translate short notes in those "
        "fields too. Keep every other field, and all quoted terminal text, commands, code, "
        "URLs, file paths, identifiers, PR titles, agent and model names, offers, "
        "copyables, and question text and options exactly as shown. Do not translate "
        "literal text the user must send or compare.\n"
    )


def dotenv_path() -> Path:
    """The .env the daemon loads: the checkout's, beside the package, else tmux-rc's config
    dir's (installed as a wheel, or none yet: export's import writes it there)."""
    repo = Path(__file__).resolve().parent.parent / ".env"
    return repo if repo.exists() else Path.home() / ".config/tmux-rc/.env"


def json_list(var: str, default: list, coerce: Callable[[dict], object]) -> list:
    """Parse `var` (inline JSON list or a path to one), passing each dict entry through
    `coerce` — which raises on anything malformed. A broken config must never brick the
    feature: it logs and yields `default`, the same as an unset var. All-or-nothing on
    purpose: a typo in one entry is a warning in the log, not one silently missing item."""
    raw = os.environ.get(var, "").strip()
    if not raw:
        return default
    try:
        if not raw.startswith("["):
            raw = Path(raw).read_text(encoding="utf-8")
        good = [coerce(e) for e in json.loads(raw)]  # a non-dict raises inside coerce
        if not good:
            # Raised, not returned: "the config parsed to nothing usable" is the same
            # outcome as "the config did not parse", and routing both through the one
            # handler keeps one warning and one fallback instead of two of each.
            raise ValueError("no valid entries")  # noqa: TRY301
        return good
    except Exception:
        logger.warning("%s invalid; using defaults", var, exc_info=True)
        return default
