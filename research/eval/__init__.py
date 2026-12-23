"""Prompt evals against the daemon's real model client. Their calls cost money like the
daemon's own, so they run on its Google project and are counted in its metrics log."""

import os
import subprocess
from functools import cache
from pathlib import Path
from unittest import mock

from dotenv import load_dotenv

from openbus.config import dotenv_path
from openbus.llm_compatible import _ENV as _ENDPOINT

_HERE = Path(__file__).resolve().parent
_GOOGLE = ("GOOGLE_CLOUD_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS", "VERTEX_AI_REGION_GEMINI",
           "GEMINI_API_KEY")
_FILES = ("TMUXRC_METRICS_LOG", "XDG_STATE_HOME",  # where calls are logged
          "TMUXRC_LIVE_MODELS")  # and the replay models' prices
# The parser's model and its pinned price, for a script that loads them before openbus.llm.
_PARSER = ("TMUXRC_GEMINI_MODEL", "TMUXRC_IN_PER_M", "TMUXRC_OUT_PER_M")


@cache
def use_daemon_google() -> None:
    """Log where the daemon does, on its model and prices, and use its Google project or key
    unless the environment names one: from this checkout's .env, the main checkout's (a
    worktree has none of its own), or tmux-rc's config dir."""
    try:
        common = subprocess.run(["git", "-C", _HERE, "rev-parse", "--path-format=absolute",
                                 "--git-common-dir"], capture_output=True, text=True,
                                check=False).stdout.strip()
    except FileNotFoundError:  # no git: the other places still serve
        common = ""
    # No git, no main checkout: never `/.env`, which could be any project's.
    places = [_HERE.parents[1] / ".env", *([Path(common).parent / ".env"] if common else [])]
    env = next(filter(Path.exists, places), dotenv_path())
    # Read as the daemon does, in its order, so one file's ${VAR} can name the other's or the
    # shell's; only the settings below stay. An empty shell variable counts as unset.
    with mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if v}, clear=True):
        load_dotenv(env)
        load_dotenv(Path.home() / ".config/tmux-rc/openai.env")
        daemon = dict(os.environ)
    for k in _FILES:
        if (v := daemon.get(k)) and not v.strip().startswith("["):  # a path, not inline JSON
            daemon[k] = str(env.parent / v)  # as config.metrics_log reads it
    for k in _FILES[:2]:  # the shell's too: a worktree would read it beside another .env
        if v := os.environ.get(k):
            os.environ[k] = str(env.parent / v)
    named = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GEMINI_API_KEY")
    # The daemon's price is its own model's, not one the shell names, nor its compatible
    # endpoint's: an eval calls Gemini directly, at Gemini's price.
    parser = () if os.environ.get("TMUXRC_GEMINI_MODEL") else _PARSER
    if any(daemon.get(k, "").strip() for k in _ENDPOINT[:3]):
        parser = parser[:1]
    for k in (*_FILES, *parser, *(() if named else _GOOGLE)):
        if daemon.get(k) and not os.environ.get(k):
            os.environ[k] = daemon[k]
