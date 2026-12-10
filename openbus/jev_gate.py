from __future__ import annotations

import http.client
import json
import logging
import math
import os
import urllib.request

from .classify import _visible

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "jev-latest"
DEFAULT_TIMEOUT_S = 3.0
DEFAULT_INTERVAL_VIEWED_S = 30.0
DEFAULT_INTERVAL_IDLE_S = 300.0
MIN_WORK_PROB = 0.90
MAX_NEED_PROB = 0.10
TAIL_LINES = 20

_ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})

_QUESTIONS = {
    "activity": {
        "type": "choice",
        "instructions": (
            "What is the current state of this terminal pane? Look at the most recent output, "
            "status lines, spinners, prompts, and menus at the bottom of the screen."
        ),
        "criteria": {
            "working": (
                "An agent or command is actively running right now: visible spinner, elapsed "
                "timer, 'Working'/'Thinking'/'Running' status, streaming logs/build/test output, "
                "or an active progress indicator with no prompt asking the user to act."
            ),
            "needs_user": (
                "The terminal is blocked waiting for the user to answer, confirm, approve, pick "
                "from a menu/options list, enter credentials/login, or reply to a question or "
                "decision request at the end of an agent's finished turn."
            ),
            "idle_or_done": (
                "A shell prompt or agent input box sits idle after a finished turn with no "
                "pending question, approval prompt, or active work running (including welcome "
                "screens or completed summaries that ask nothing of the user)."
            ),
        },
    },
    "needs_user": {
        "type": "noul",
        "instructions": (
            "Does this terminal screen currently need the user to reply, approve a permission, "
            "choose an option from a menu/picker, or make a decision?"
        ),
        "criteria": {
            "true": (
                "There is an active permission/confirmation box, numbered or cursor menu, y/n "
                "prompt, login/auth prompt, or a finished assistant message ending with a "
                "question or offer asking the user what to do next."
            ),
            "false": (
                "The agent or command is actively working/streaming output, OR sits at an idle "
                "shell/input prompt after finishing with no question or action requested."
            ),
        },
    },
}


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if math.isfinite(val) else default


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, val)


def cooldown_seconds(viewed: bool) -> float:
    if viewed:
        return max(0.0, _float_env("TMUXRC_JEV_INTERVAL_VIEWED_S", DEFAULT_INTERVAL_VIEWED_S))
    return max(0.0, _float_env("TMUXRC_JEV_INTERVAL_IDLE_S", DEFAULT_INTERVAL_IDLE_S))


def is_enabled() -> bool:
    flag = os.environ.get("TMUXRC_JEV_GATE", "").strip().lower()
    key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    custom_url = os.environ.get("TMUXRC_JEV_URL", "").strip()
    return flag in _ENABLED_VALUES and (bool(key) or bool(custom_url))


def _screen_tail(text: str) -> str:
    tail_lines = _int_env("TMUXRC_JEV_TAIL_LINES", TAIL_LINES)
    lines = _visible(text).splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines[-tail_lines:])


def should_skip_running_parse(pane, text: str) -> bool:
    if not is_enabled():
        return False

    api_key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    url = os.environ.get("TMUXRC_JEV_URL", DEFAULT_URL).strip() or DEFAULT_URL
    model = os.environ.get("TMUXRC_JEV_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    timeout = max(0.1, _float_env("TMUXRC_JEV_TIMEOUT_S", DEFAULT_TIMEOUT_S))
    min_work_prob = _float_env("TMUXRC_JEV_MIN_WORK_PROB", MIN_WORK_PROB)
    max_need_prob = _float_env("TMUXRC_JEV_MAX_NEED_PROB", MAX_NEED_PROB)

    body = json.dumps(
        {
            "model": model,
            "state": {
                "command": getattr(pane, "current_command", "") or "",
                "screen_tail": _screen_tail(text),
            },
            "questions": _QUESTIONS,
        }
    ).encode("utf-8")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        answers = data["answers"]
        activity = answers["activity"]
        choice = activity["choice"]
        work_prob = float(activity["probabilities"]["working"])
        need_prob = float(answers["needs_user"]["noul"])
    except (http.client.HTTPException, OSError, ValueError, KeyError, TypeError) as exc:
        logger.debug("jev_gate failed open: %s", type(exc).__name__)
        return False

    return (
        choice == "working"
        and work_prob >= min_work_prob
        and need_prob <= max_need_prob
    )
