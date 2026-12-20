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
FLAG = "--gemini_dir"
REMOTE = "SSH_TTY=1"


def default() -> Path:
    """The default account's dir, which agy uses unless told otherwise."""
    return Path.home() / ".gemini"


def flag(argv: list[str]) -> str | None:
    """The dir an agy command line names, `--gemini_dir=<dir>` or `--gemini_dir <dir>`
    with one dash or two, as Go's flag package reads it; None when it names none."""
    for i, arg in enumerate(argv):
        name, eq, value = arg.partition("=")
        if name in (FLAG, FLAG[1:]):
            return value if eq else next(iter(argv[i + 1:i + 2]), None)
    return None


def command(config: str | None, cmd: str | list[str]) -> list[str]:
    """`cmd`, an agy command line, on the account at `config`, or on the default one (None),
    with SSH_TTY unset there, as one inherited from tmux would leave the keyring unread.
    An argv gets the flag after its program; a string (a launcher's, run by sh whatever its
    form: `exec agy`, `~/bin/agy`, `VAR=x agy`) gets it last, as side-by-side adds its
    arguments, and Go's flag package reads a flag after other flags alike."""
    if isinstance(cmd, str):
        run = ["sh", "-c", f'{cmd} "$@"', "sh", f"{FLAG}={config}"] if config else ["sh", "-c", cmd]
    else:
        run = [*cmd[:1], f"{FLAG}={config}", *cmd[1:]] if config else list(cmd)
    return ["env", *([REMOTE] if config else ["-u", "SSH_TTY"]), *run]  # the keyring for ~/.gemini


def pinnable(cmd: str) -> bool:
    """Whether a launcher's agy can be put on an account, by the flag added last: one simple
    command that runs agy itself (past any VAR=value, and `exec` or `command`), not a wrapper
    that could drop the flag (`sh -c`, `env`, a pipe or comment), with nothing the shell
    expands (`$`), naming no dir flag and no `--` of its own, setting no SSH_TTY (which picks
    the login), and not on gcloud ADC, which bills a project rather than a plan."""
    try:
        words = shlex.split(cmd)
    except ValueError:  # a quote left open
        return False
    at = next((i for i, w in enumerate(words)
               if "=" not in w or not w.partition("=")[0].isidentifier()), len(words))
    lead, run = words[:at], words[at + (words[at:at + 1] in (["exec"], ["command"])):]
    return (not set(cmd) & set("|&;<>()#`$\n") and Path(next(iter(run), "")).name == "agy"
            and not any(w == "--" or w.partition("=")[0] in (FLAG, FLAG[1:]) for w in run)
            and not any(w.startswith(("AGY_ADC_AUTH=", "SSH_TTY=")) for w in lead))
