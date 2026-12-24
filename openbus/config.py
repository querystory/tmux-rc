"""Environment-backed configuration shared by the daemon, launchers and tools."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

# Key on the actual asset, not a marker file: the repo-root web/ exists only in a source
# checkout, since the wheel carries the UI bundled at openbus/web/ instead. Its presence is
# therefore an unambiguous "running from a checkout" signal — a stray pyproject.toml beside
# the package in a shared venv (or a `pip install --target` into such a dir) can't fake it.
# Prefer the checkout copy so edits are served live (and /api/version's hash changes, so the
# client self-reloads); fall back to the bundled copy when installed. Same asset-existence
# predicate as dotenv_path below. Caveat: a *non-editable* `pip install .` from a
# checkout has no openbus/-adjacent web/ and serves the bundled install-time snapshot, so
# later edits to that checkout's web/ won't show — use an editable install or uvx for live
# edits. FROM_CHECKOUT reuses this predicate to gate reload in server.main().
_PKG_DIR = Path(__file__).resolve().parent
FROM_CHECKOUT = (_PKG_DIR.parent / "web").is_dir()
WEB_DIR = (_PKG_DIR.parent if FROM_CHECKOUT else _PKG_DIR) / "web"

def state_dir() -> Path:
    """The tmux-rc state folder, $XDG_STATE_HOME/tmux-rc: per user, so a second
    Unix account on the machine never collides with files the first one owns."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "tmux-rc"


_MAJOR_LANGUAGES = {
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "ja": "Japanese",
    "pt": "Portuguese",
}
_CHINESE_NAMES = {
    "chinese": "Simplified Chinese (zh-CN)",
    "simplified chinese": "Simplified Chinese (zh-CN)",
    "中文": "Simplified Chinese (zh-CN)",
    "简体中文": "Simplified Chinese (zh-CN)",
    "traditional chinese": "Traditional Chinese (zh-Hant)",
    "繁體中文": "Traditional Chinese (zh-Hant)",
    "繁体中文": "Traditional Chinese (zh-Hant)",
}


def summary_language() -> str | None:
    raw = " ".join(os.environ.get("TMUXRC_SUMMARY_LANGUAGE", "").split())
    if not raw:
        return None
    tag = raw.casefold().replace("_", "-")
    base = tag.split("-", 1)[0]
    if base == "en" or tag == "english":
        return None
    if tag in _CHINESE_NAMES:
        return _CHINESE_NAMES[tag]
    if base == "zh":
        traditional = any(part in tag for part in ("hant", "tw", "hk", "mo"))
        script = "Traditional" if traditional else "Simplified"
        code = "zh-CN" if tag == "zh" else raw
        return f"{script} Chinese ({code})"
    if name := _MAJOR_LANGUAGES.get(base):
        return f"{name} ({raw})"
    return raw


def summary_language_prompt(fields: str) -> str:
    language = summary_language()
    if language is None:
        return ""
    return (
        f"\n\nSUMMARY LANGUAGE: Write {fields} entirely in `{language}`, regardless of the "
        "language of the instructions and examples above. Translate short notes in those "
        "fields too. Keep every other field, and all quoted terminal text, commands, code, "
        "URLs, file paths, identifiers, PR titles, agent and model names, offers, "
        "copyables, and question text and options exactly as shown. Do not translate "
        "literal text the user must send or compare.\n"
    )


def metrics_log() -> str:
    """The per-call cost ledger openbus.llm appends to and scripts/llm_costs.py reads. A
    call, not a constant: it must read the environment after the .env is loaded. The default
    is the same from any checkout, so an eval run in a worktree is counted too. A relative
    path is taken beside the .env, not from wherever each of them happens to run. This host's
    own record, never exported or imported (export._local)."""
    return str(dotenv_path().parent / (
        os.environ.get("TMUXRC_METRICS_LOG") or state_dir() / "llm-metrics.jsonl"))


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
