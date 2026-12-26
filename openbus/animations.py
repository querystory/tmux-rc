"""Agents' decorative animations, per account dir: whether they are on, and turning them off.

A pane that moves with nothing happening is read again by the parser, which costs tokens
(docs/agent-setup.md). Each agent has settings that stop it; they are written only when the
user asks, and nothing else in the file changes.
"""
import json
import os
import shutil
import tempfile
import tomllib
from pathlib import Path

import tomlkit

# provider -> its settings file in an account dir, the machine-wide one an administrator may
# set over it, the table the keys sit in ("" is the top level), and the keys' "off" values.
SETTINGS = {
    "claude": ("settings.json", Path("/etc/claude-code/managed-settings.json"), "",
               {"prefersReducedMotion": True}),
    "codex": ("config.toml", Path("/etc/codex/managed_config.toml"), "tui",
              {"animations": False, "whimsy": False}),
}


def _set(path: Path, table: str) -> dict:
    """The settings one file makes, {} for one that can't be read: the agent skips it too."""
    try:
        data = (tomllib if table else json).loads(path.read_text())
        data = data.get(table) if table else data
    except (OSError, ValueError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}


def on(provider: str, config: Path | str) -> bool:
    """Whether this account's agent still animates: a key that its own settings, under the
    machine's, leave on."""
    if provider not in SETTINGS:
        return False
    name, managed, table, off = SETTINGS[provider]
    found = _set(Path(config) / name, table) | _set(managed, table)
    return any(found.get(key) is not value for key, value in off.items())


def turn_off(provider: str, config: Path | str) -> None:
    """Set only those keys in the account's own settings: tomlkit keeps a TOML file's comments
    and order, and a [tui] it already has. A symlinked file is written where it really is,
    whole or not at all. A ValueError, and nothing written, for one that doesn't parse, that
    the agent saved meanwhile, or that the machine's settings overrule."""
    name, managed, table, off = SETTINGS[provider]
    if any(off.get(key, value) is not value for key, value in _set(managed, table).items()):
        raise ValueError(f"{managed} keeps them on for this whole machine")
    path = Path(os.path.realpath(Path(config) / name))
    before = path.read_bytes() if path.exists() else b""
    try:
        text = before.decode()
        data = tomlkit.parse(text) if table else json.loads(text or "{}")
        (data.setdefault(table, {}) if table else data).update(off)
    except (ValueError, AttributeError) as e:
        raise ValueError(f"{path} was left as it is: its settings can't be read ({e})") from e
    text = tomlkit.dumps(data) if table else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode())
        if path.exists():
            shutil.copymode(path, tmp)
        if (path.read_bytes() if path.exists() else b"") != before:
            raise ValueError(f"{path} was just changed by something else: try again")
        Path(tmp).replace(path)
    finally:
        Path(tmp).unlink(missing_ok=True)
