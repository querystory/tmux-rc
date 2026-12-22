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
_FILES = ("TMUXRC_METRICS_LOG", "XDG_STATE_HOME",  # where calls are logged
          "TMUXRC_LIVE_MODELS")  # and the replay models' prices


@cache
def use_daemon_google() -> None:
    """Log where the daemon does, at its prices, and use its Google project or key unless the
    environment names one: from this checkout's .env, the main checkout's (a worktree has
    none of its own), or tmux-rc's config dir."""
    try:
        common = subprocess.run(["git", "-C", _HERE, "rev-parse", "--path-format=absolute",
                                 "--git-common-dir"], capture_output=True, text=True,
                                check=False).stdout.strip()
    except FileNotFoundError:  # no git: the other places still serve
        common = ""
    places = [_HERE.parents[1] / ".env", Path(common or "/").parent / ".env"]
    env = next(filter(Path.exists, places), dotenv_path())
    daemon = {**dotenv_values(Path.home() / ".config/tmux-rc/openai.env"), **dotenv_values(env)}
    for k in _FILES:
        if (v := daemon.get(k)) and not v.strip().startswith("["):  # a path, not inline JSON
            daemon[k] = str(env.parent / v)  # as config.metrics_log reads it
    for k in _FILES[:2]:  # the shell's too: a worktree would read it beside another .env
        if v := os.environ.get(k):
            os.environ[k] = str(env.parent / v)
    named = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GEMINI_API_KEY")
    for k in (*_FILES, *(() if named else _GOOGLE)):
        if daemon.get(k) and not os.environ.get(k):
            os.environ[k] = daemon[k]
