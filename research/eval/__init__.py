"""Prompt evals against the daemon's real model client. Their calls cost money, so the
environment must name who pays and where each call is logged: nothing is read from a .env."""

import os
import sys

# Each entry: the variables any one of which satisfies it.
_NEEDED = (("GOOGLE_CLOUD_PROJECT", "GEMINI_API_KEY"),  # who pays: a Vertex project or a key
           ("TMUXRC_METRICS_LOG",))  # where each call is logged


def require_eval_env(*, google: bool = True) -> None:
    """Exit naming what's missing unless the environment names a Google project or key (when
    `google`) and a metrics log. A relative log path is taken from the current directory."""
    missing = [" or ".join(alts) for alts in _NEEDED[0 if google else 1:]
               if not any(os.environ.get(k, "").strip() for k in alts)]
    if missing:
        sys.exit(f"set {' and '.join(missing)}: evals read no .env (research/eval/README.md)")
    os.environ["TMUXRC_METRICS_LOG"] = os.path.abspath(os.environ["TMUXRC_METRICS_LOG"])
