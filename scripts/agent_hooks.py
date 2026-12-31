#!/usr/bin/env python3
"""Install, or check, the user-level Claude Code hooks this repo's docs rely on.

The agent-history hooks (Stop, SessionEnd, SubagentStop) keep the session index the
daemon searches fresh; the guard (PreToolUse, scripts/agent_guard.py) enforces the
AGENTS.md rules that cannot be undone. Both live in the user's settings.json, outside
every checkout, so a new machine has neither and nothing fails loudly: an agent just
follows the docs as if they were enforced. `check` is how a host finds out.

  agent_hooks.py install   copy the guard to ~/.local/bin, merge missing hooks into settings
  agent_hooks.py check     report what this host lacks; exit 1 if anything (`make doctor`)
  agent_hooks.py link      point Claude, Codex, Gemini, agy, opencode, omp, Freehand at AGENTS.md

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

from openbus import accounts, animations, google_quota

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


def read(path: Path) -> str:
    return path.read_text() if path.is_file() else ""


def append_import(path: Path) -> None:
    with path.open("a") as f:
        f.write(f"\n{IMPORT}\n")


def gemini_reads_agents(path: Path) -> None:
    settings = load(path)
    names = {"fileName": ["GEMINI.md", "AGENTS.md"]}
    settings["context"] = {**(settings.get("context") or {}), **names}
    path.write_text(json.dumps(settings, indent=2) + "\n")


def gemini_names() -> list | None:
    """Gemini CLI's context.fileName, cleaned as Gemini does; None if unreadable or malformed."""
    path = GEMINI / "settings.json"
    try:
        context = json.loads(path.read_text()).get("context")
        names = None if context is None else context.get("fileName")
    except FileNotFoundError:  # unset, unless a link to it dangles
        if path.is_symlink():
            return None
        names = None
    except (OSError, ValueError, AttributeError):
        return None
    names = [] if names is None else [names] if isinstance(names, str) else names
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return None
    names = (n.strip().strip("\ufeff").strip() for n in names)
    return [os.path.normpath(n) for n in names if n]


def instructions() -> list[tuple[Path, str, Callable[[Path], object] | None]]:
    """What `link` does for the CLIs installed here: (file, what, how); no how: in the way."""
    home, env = Path.home(), os.environ.get
    memory, agents = GEMINI / "GEMINI.md", GEMINI / "AGENTS.md"  # memories go to the first name
    claude_md = home / ".claude/CLAUDE.md"  # opencode's fallback unless these switch it off
    off = {"true", "1", "yes", "y", "on"}
    fallback = not any((env(f"OPENCODE_DISABLE_CLAUDE_CODE{s}") or "").lower() in off
                       for s in ("", "_PROMPT"))
    paths = {"codex": Path(env("CODEX_HOME") or home / ".codex") / "AGENTS.md",
             "opencode": hook_dir("opencode") / "opencode/AGENTS.md",
             "omp": home / ".omp/agent/AGENTS.md", "freehand": hook_dir("freehand") / "AGENTS.md",
             "gemini": agents, "agy": agents}
    todo = [] if SHARED.is_file() else [(SHARED, "create", lambda p: p.write_text(STARTER))]
    gemini = shutil.which("gemini")
    names = gemini_names() if gemini else []
    default = names is not None and names[:1] in ([], ["GEMINI.md"])
    free = not (agents.exists() or agents.is_symlink())  # so setup would link it
    into = {SHARED.resolve(), *([agents.resolve()] if free else [])}  # the shared rules, or soon
    safe = default and memory.resolve() not in into
    for path in dict.fromkeys(p for cli, p in paths.items() if shutil.which(cli)):
        if path.is_symlink() or path.exists():
            if path.resolve() != SHARED.resolve():
                todo.append((path, f"move what it says into {SHARED}, delete it, rerun", None))
        elif path == paths["opencode"] and fallback and set(read(claude_md).split()) - {IMPORT}:
            todo.append((path, (f"opencode reads {claude_md} now: move all but its import line "
                                f"into {SHARED}"), None))
        elif path != agents or safe:
            todo.append((path, f"link to {SHARED}", lambda p: p.symlink_to(SHARED)))
    if shutil.which("claude"):
        todo += [(f, f"import {SHARED}", append_import) for f in settings_files("CLAUDE.md")
                 if f != SHARED.resolve() and IMPORT not in read(f).split()]
    for m in [memory] if default else [memory, agents]:  # where Gemini may save memories
        if m.is_symlink() and m.resolve() in into:
            todo.append((m, "Gemini may save memories into every agent's rules: unlink", None))
    if gemini and not (default and "AGENTS.md" in names):
        todo.append((GEMINI / "settings.json", "context.fileName: GEMINI.md, then AGENTS.md",
                     gemini_reads_agents if names == [] else None))
    return todo


def link() -> int:
    for path, what, how in instructions():
        if how:
            path.parent.mkdir(parents=True, exist_ok=True)
            how(path)
        print(f"{'done    ' if how else 'skipped '} {path}: {what}")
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
    for path, what, how in instructions():
        print(f"optional: {path}: {what}{' (make link-instructions)' if how else ''}")
    for p in problems:
        print(f"MISSING  {p}")
    # Advice, not a missing setup step, so it fails nothing (docs/agent-setup.md, agy).
    if google_quota.credits_off():
        print("WARN     agy leaves Google One AI credits unused on its personal login: set "
              f'"useG1Credits": true in {google_quota.settings()}')
    animated = {Path(c): p for c, p in accounts.in_home().items() if animations.on(p, c)}
    codex_says = accounts.codex_logins([c for c, p in animated.items()
                                         if p == "codex" and not (c / "auth.json").exists()])
    for config, provider in animated.items():
        if accounts.identity(provider, config, codex_says.get(config, False)):
            print(f"WARN     {accounts.tilde(str(config))} has animations on, which can cost "
                  "tokens: turn them off in Settings, Accounts (docs/agent-setup.md)")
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
