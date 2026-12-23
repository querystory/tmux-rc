"""Several Antigravity CLI (agy) accounts, on two switches Google does not document.

agy keeps its settings, conversations and token file in ~/.gemini/antigravity-cli, and its
Google login in one OS keyring slot for the whole machine. Two switches, in agy's binary
but in none of its docs (tested in sandboxes on 1.5.32 and 1.6.1), give an account a dir of
its own:

- `--gemini_dir=<dir>` reads and writes in <dir> everything agy keeps in ~/.gemini.
- `SSH_TTY` set tells agy it runs over SSH, where it never touches the keyring and signs
  in to <dir>'s own token file instead. Every command agy runs sees it set too.

So another account is a ~/.gemini-<name> dir, run as `env SSH_TTY=1 agy --gemini_dir=<dir>`,
and the default ~/.gemini, when picked, as `env -u SSH_TTY agy`, on the keyring. Everything
that rests on the two is here and in agent-history's antigravityDirs. If an update drops
them, it fails safe: agy refuses an unknown flag and exits, so the window shows why, and
with SSH_TTY ignored a dir runs on the keyring's (default) login. Either way only the other
accounts stop working: their conversations stay in their dirs, indexed, and nothing here
deletes one.
"""
from __future__ import annotations

import shlex
from pathlib import Path

MORE = ".gemini-*"  # other accounts' dirs in HOME
DATA = "antigravity-cli"  # agy's own folder in each
TOKEN = f"{DATA}/antigravity-oauth-token"  # its login there, unless in the keyring
TOKENS = (f"{TOKEN}-unified", TOKEN)  # agy 1.6.3 signs in to the first; older builds, the second
PRESENCE = f"{DATA}/presence"  # where agy holds <id>.lock for the conversation it shows
FLAG = "--gemini_dir"
REMOTE = "SSH_TTY=1"


def default() -> Path:
    """The default account's dir, which agy uses unless told otherwise."""
    return Path.home() / ".gemini"


def flag(argv: list[str]) -> str | None:
    """The dir an agy command line names with `--gemini_dir=<dir>`, as command() writes it."""
    return next((a.partition("=")[2] for a in argv if a.startswith(f"{FLAG}=")), None)


def command(config: str | None, cmd: str | list[str]) -> list[str]:
    """`cmd`, an agy command line, on the account at `config`, or on the default one (None),
    with SSH_TTY unset there, as one inherited from tmux would leave the keyring unread.
    An argv gets the flag after its program; a launcher's string (pinnable), run by sh, gets
    it last, as side-by-side adds its arguments."""
    if isinstance(cmd, str):
        run = ["sh", "-c", f'{cmd} "$@"', "sh", f"{FLAG}={config}"] if config else ["sh", "-c", cmd]
    else:
        run = [*cmd[:1], f"{FLAG}={config}", *cmd[1:]] if config else list(cmd)
    return ["env", *([REMOTE] if config else ["-u", "SSH_TTY"]), *run]  # the keyring for ~/.gemini


def pinnable(cmd: str) -> bool:
    """Whether a launcher runs agy itself, so the flag added last reaches it: its first word
    is agy (a wrapper, or `AGY_ADC_AUTH=true agy` on gcloud, keeps the account it names)."""
    try:
        return Path(shlex.split(cmd)[0]).name == "agy"
    except (ValueError, IndexError):  # a quote left open, or nothing
        return False
