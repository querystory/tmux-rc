"""Prompt evals against the daemon's real model client. Their calls cost money like the
daemon's own, so they run on its Google project and are counted in its metrics log."""

import os
import subprocess
from functools import cache
from pathlib import Path

from dotenv import dotenv_values

from openbus.config import dotenv_path

_HERE = Path(__file__).resolve().parent
_GOOGLE = ("GOOGLE_CLOUD_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS", "VERTEX_AI_REGION_GEMINI",
           "GEMINI_API_KEY")
_FILES = ("TMUXRC_METRICS_LOG", "TMUXRC_LIVE_MODELS")  # where calls are logged, and prices
_GPT_LIVE = tuple(f"TMUXRC_GPT_LIVE_{n}" for n in (
    "BACKEND", "INPUT_PER_M", "CACHED_PER_M", "OUTPUT_PER_M"))  # the rates are the backend's


@cache
def use_daemon_google() -> None:
    """Log where the daemon does, at its prices, and use its Google project or key unless the
    environment names one: from this checkout's .env, the main checkout's (a worktree has
    none of its own), or tmux-rc's config dir."""
    git = subprocess.run(["git", "-C", _HERE, "rev-parse", "--path-format=absolute",
                          "--git-common-dir"], capture_output=True, text=True, check=False)
    places = [_HERE.parents[1] / ".env", Path(git.stdout.strip() or "/").parent / ".env"]
    env = next(filter(Path.exists, places), dotenv_path())
    daemon = {**dotenv_values(Path.home() / ".config/tmux-rc/openai.env"), **dotenv_values(env)}
    for k in _FILES:
        if (v := daemon.get(k)) and not v.strip().startswith("["):  # a path, not inline JSON
            daemon[k] = str(env.parent / v)  # the daemon runs beside its .env
    named = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GEMINI_API_KEY")
    for k in (*_FILES, *_GPT_LIVE, *(() if named else _GOOGLE)):
        if daemon.get(k) and not os.environ.get(k):
            os.environ[k] = daemon[k]
