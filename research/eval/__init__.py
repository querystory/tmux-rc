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


@cache
def use_daemon_google() -> None:
    """Log where the daemon does and, unless the environment names a project or key, use its:
    from this checkout's .env, the main checkout's (a worktree has none of its own), or
    tmux-rc's config dir."""
    git = subprocess.run(["git", "-C", _HERE, "rev-parse", "--path-format=absolute",
                          "--git-common-dir"], capture_output=True, text=True, check=False)
    places = [_HERE.parents[1] / ".env", Path(git.stdout.strip() or "/").parent / ".env"]
    daemon = {**dotenv_values(Path.home() / ".config/tmux-rc/openai.env"),
              **dotenv_values(next(filter(Path.exists, places), dotenv_path()))}
    named = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GEMINI_API_KEY")
    for k in ("TMUXRC_METRICS_LOG", *(() if named else _GOOGLE)):
        if daemon.get(k) and not os.environ.get(k):
            os.environ[k] = daemon[k]
