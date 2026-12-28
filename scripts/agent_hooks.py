#!/usr/bin/env python3
"""Install, or check, the user-level Claude Code hooks this repo's docs rely on.

The agent-history hooks (Stop, SessionEnd, SubagentStop) keep the session index the
daemon searches fresh; the guard (PreToolUse, scripts/agent_guard.py) enforces the
AGENTS.md rules that cannot be undone. Both live in the user's settings.json, outside
every checkout, so a new machine has neither and nothing fails loudly: an agent just
follows the docs as if they were enforced. `check` is how a host finds out.

  agent_hooks.py install   copy the guard to ~/.local/bin, merge missing hooks into settings
  agent_hooks.py check     report what this host lacks; exit 1 if anything (`make doctor`)
  agent_hooks.py link      point every installed agent CLI at one ~/.config/agents/AGENTS.md

Settings are ~/.claude/settings.json plus $CLAUDE_CONFIG_DIR's, deduplicated through
symlinks. A hook already present under any spelling of its command is left alone; a guard
whose matcher misses some tools gets a group for just those.
"""
import filecmp
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from openbus import google_quota

BIN = Path.home() / ".local/bin"
GUARD_SRC = Path(__file__).resolve().parent / "agent_guard.py"
GUARD = BIN / "tmux-rc-agent-guard"
HISTORY = BIN / "agent-history"
# event -> (matcher, command, marker that recognises the hook however it was spelled)
GUARD_CMD = "$HOME/.local/bin/tmux-rc-agent-guard"
HISTORY_CMD = "$HOME/.local/bin/agent-history hook"
HOOKS = {
    "PreToolUse":   ("Bash|Edit|Write|MultiEdit|NotebookEdit", GUARD_CMD, "tmux-rc-agent-guard"),
    "Stop":         (None, HISTORY_CMD, "agent-history hook"),
    "SessionEnd":   (None, HISTORY_CMD, "agent-history hook"),
    "SubagentStop": (None, HISTORY_CMD, "agent-history hook"),
}
# opencode and Freehand take their hooks in their own config (agent-history/README.md):
# without one, their sessions still arrive, only up to hours late with a reconcile.
OTHER_HOOKS = {"opencode": ("opencode/plugin/*.[jt]s", "opencode/plugins/*.[jt]s"),
               "freehand": ("config.json",)}


def hook_dir(harness: str) -> Path:
    """Where a harness's hook patterns are rooted: either's config home may be moved."""
    if harness == "freehand":
        return Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand")
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def settings_files(name: str = "settings.json") -> list[Path]:
    dirs = [Path.home() / ".claude"]
    if env := os.environ.get("CLAUDE_CONFIG_DIR"):
        dirs.append(Path(env).expanduser())
    return list(dict.fromkeys((d / name).resolve() for d in dirs))


def load(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def missing(settings: dict, event: str, matcher: str | None, marker: str) -> list[str]:
    """Tools in `matcher` that no group running `marker` covers ("*" stands for all tools)."""
    covered: set[str] = set()
    for g in settings.get("hooks", {}).get(event, []):
        if any(marker in h.get("command", "") for h in g.get("hooks", [])):
            if g.get("matcher", "") in {"", "*"}:
                return []
            covered |= set(g["matcher"].split("|"))
    return [t for t in (matcher or "*").split("|") if t not in covered]


# One instructions file every agent CLI reads (docs/deploy/previews.md). Claude reads CLAUDE.md,
# so it gets an import line. Gemini CLI saves the user's "remember this" into the first
# context.fileName in ~/.gemini, so the shared file sits beside GEMINI.md as AGENTS.md, listed
# second; agy reads ~/.gemini/AGENTS.md as is.
SHARED = Path.home() / ".config/agents/AGENTS.md"
IMPORT = "@~/.config/agents/AGENTS.md"
GEMINI = Path.home() / ".gemini"
STARTER = ("# Instructions for every coding agent\n\nEvery agent CLI on this machine reads this "
           "file. Keep standing rules here, and durable lessons here or in the repo's AGENTS.md.\n")


def append_import(path: Path) -> None:
    with path.open("a") as f:
        f.write(f"\n{IMPORT}\n")


def gemini_reads_agents(path: Path) -> None:
    settings = load(path)
    settings.setdefault("context", {})["fileName"] = ["GEMINI.md", "AGENTS.md"]
    path.write_text(json.dumps(settings, indent=2) + "\n")


def instructions() -> list[tuple[Path, str, Callable[[Path], object] | None]]:
    """What `link` does for the CLIs installed here: (file, what, how); no how: in the way."""
    home, env = Path.home(), os.environ.get
    paths = {"codex": Path(env("CODEX_HOME") or home / ".codex") / "AGENTS.md",
             "opencode": hook_dir("opencode") / "opencode/AGENTS.md",
             "omp": home / ".omp/agent/AGENTS.md", "freehand": hook_dir("freehand") / "AGENTS.md",
             "gemini": GEMINI / "AGENTS.md", "agy": GEMINI / "AGENTS.md"}
    todo = []
    for path in dict.fromkeys(p for cli, p in paths.items() if shutil.which(cli)):
        if not path.is_symlink() and not path.exists():
            todo.append((path, "linked", lambda p: p.symlink_to(SHARED)))
        elif path.resolve() != SHARED.resolve():
            todo.append((path, f"exists: move what it says into {SHARED}, delete it, rerun", None))
    if shutil.which("claude"):
        todo += [(f, f"imports {SHARED}", append_import) for f in settings_files("CLAUDE.md")
                 if not (f.exists() and IMPORT in f.read_text())]
    settings = GEMINI / "settings.json"
    try:
        names = load(settings).get("context", {}).get("fileName")
    except ValueError:
        names = "unreadable"
    names = [names] if isinstance(names, str) else names
    if shutil.which("gemini") and "AGENTS.md" not in (names or [])[1:]:
        how = None if names else gemini_reads_agents
        todo.append((settings, "context.fileName: GEMINI.md (its memories), then AGENTS.md", how))
    return todo


def link() -> int:
    if not SHARED.exists():
        SHARED.parent.mkdir(parents=True, exist_ok=True)
        SHARED.write_text(STARTER)
        print(f"{SHARED}: created, edit it to taste")
    for path, what, how in instructions():
        if how:
            path.parent.mkdir(parents=True, exist_ok=True)
            how(path)
        print(f"{'' if how else 'skipped  '}{path}: {what}")
    return 0


def install() -> int:
    BIN.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(GUARD_SRC, GUARD)
    GUARD.chmod(0o755)
    for path in settings_files():
        settings = load(path)
        added = []
        for event, (matcher, command, marker) in HOOKS.items():
            if tools := missing(settings, event, matcher, marker):
                group = {"hooks": [{"type": "command", "command": command}]}
                if matcher:
                    group = {"matcher": "|".join(tools), **group}
                settings.setdefault("hooks", {}).setdefault(event, []).append(group)
                added.append(event)
        if added:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(settings, indent=2) + "\n")
        print(f"{path}: {'added ' + ', '.join(added) if added else 'already has every hook'}")
    if not HISTORY.exists():
        print("agent-history is not built: `make install-units` builds it (needs Go)")
    return 0


def check() -> int:
    problems = []
    if not GUARD.exists():
        problems.append(f"{GUARD} is not installed")
    elif not filecmp.cmp(GUARD, GUARD_SRC, shallow=False):
        problems.append(f"{GUARD} differs from this checkout's scripts/agent_guard.py")
    if not HISTORY.exists():
        problems.append(f"{HISTORY} is not built (make install-units, needs Go)")
    for path in settings_files():
        settings = load(path)
        for event, (matcher, _, marker) in HOOKS.items():
            if tools := missing(settings, event, matcher, marker):
                tail = f" for {', '.join(tools)}" if matcher else ""
                problems.append(f"{path}: no {event} hook ({marker}){tail}")
    for harness, patterns in OTHER_HOOKS.items():
        hook = f"agent-history hook {harness}"
        files = [f for p in patterns for f in hook_dir(harness).glob(p)]
        if shutil.which(harness) and not any(hook in f.read_text() for f in files):
            problems.append(f"{harness} never runs `{hook}` (agent-history/README.md)")
    def unit_is(verb: str, unit: str) -> bool:
        return bool(shutil.which("systemctl")) and not subprocess.run(
            ["systemctl", "--user", verb, "--quiet", unit], check=False).returncode

    if not unit_is("is-active", "tmux-rc.service"):
        problems.append("tmux-rc.service is not running (make install-units)")
    # Said, or the Digest card that never appears reads as a missing feature. Never a
    # problem: the digest is made of GitHub pull requests, and not everyone uses GitHub.
    if not unit_is("is-enabled", "tmux-rc-digest.timer"):
        print("optional: tmux-rc-digest.timer is not enabled (make install-digest; needs gh "
              "signed in, docs/getting-started.md)")
    if todo := instructions():
        print(f"optional: {len(todo)} agent instruction files do not lead to one shared {SHARED} "
              "(make link-instructions)")
    if (GEMINI / "GEMINI.md").resolve() == SHARED.resolve():
        print(f"WARN     {GEMINI}/GEMINI.md is the shared file, so Gemini saves its memories into "
              "every agent's rules: delete the link and run make link-instructions")
    for p in problems:
        print(f"MISSING  {p}")
    # Advice, not a missing setup step, so it fails nothing (docs/agent-setup.md, agy).
    if google_quota.credits_off():
        print("WARN     agy leaves Google One AI credits unused on its personal login: set "
              f'"useG1Credits": true in {google_quota.settings()}')
    if problems:
        print("Fix with `make install-agent-hooks`, or the make target named beside a unit.")
        return 1
    print("ok: nothing tmux-rc needs on this host is missing")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    commands = {"install": install, "check": check, "link": link}
    if cmd not in commands:
        sys.exit(__doc__)
    sys.exit(commands[cmd]())
