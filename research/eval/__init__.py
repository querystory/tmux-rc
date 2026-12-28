"""Prompt evals against the daemon's real model client. Their calls cost money, so the
environment must name who pays and where each call is logged: nothing is read from a .env."""

import os
import sys
from pathlib import Path

from openbus import llm_compatible

# Each entry: the variables any one of which satisfies it.
_NEEDED = (("GOOGLE_CLOUD_PROJECT", "GEMINI_API_KEY"),  # who pays: a Vertex project or a key
           ("TMUXRC_METRICS_LOG",))  # where each call is logged


def require_eval_env(*, google: bool = True, files=()) -> None:
    """Exit naming what's missing unless the environment names a Google project or key (when
    `google`, with no compatible endpoint to outrank it) and a metrics log it can append to.
    A blank one counts as unset, here and for the client's choice of route. A relative log
    path is taken from the current directory. `files`: what the run reads or replaces, which
    the log must not be."""
    for k in (k for alts in _NEEDED for k in alts if not os.environ.get(k, "x").strip()):
        del os.environ[k]
    missing = [" or ".join(alts) for alts in _NEEDED[0 if google else 1:]
               if not any(map(os.environ.get, alts))]
    fix = [f"set {' and '.join(missing)}"] if missing else []
    if google and llm_compatible.classifier_configured():
        fix.append("unset TMUXRC_LLM_API, _BASE_URL and _MODEL: evals call Gemini")
    if fix:
        sys.exit(f"{'; '.join(fix)} (evals read no .env: research/eval/README.md)")
    # Joined, not normalised: `link/..` stays the symlink target's parent, as open() reads it.
    log = os.environ["TMUXRC_METRICS_LOG"] = os.path.join(os.getcwd(),
                                                          os.environ["TMUXRC_METRICS_LOG"])
    try:  # a ledger that can't be written would let a whole run go uncounted
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600))  # owner-only
    except OSError as e:
        sys.exit(f"TMUXRC_METRICS_LOG can't be written: {e}")
    if any(w and Path(w).exists() and os.path.samefile(w, log) for w in files):
        sys.exit("TMUXRC_METRICS_LOG is one of the run's own files: name another")
