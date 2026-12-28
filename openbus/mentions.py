"""Start an agent where a Markdown file addresses one: a line `@claude <request>` in the
folder TMUXRC_MENTIONS_DIR names opens a window with that agent started on the request,
and from there it is a pane like any other. The why: docs/design/mention-trigger.md."""
from __future__ import annotations

import asyncio
import logging
import os
import stat
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

from . import live, scratch, telemetry, tmux
from .agents import AGENTS

logger = logging.getLogger(__name__)
POLL = 5    # seconds between looks at the folder
QUIET = 30  # a file rests this long first: a note saved mid-sentence is not yet a request
OPEN = 5    # windows started here that may be open at once: all an agent's own mentions can cost
MARK = "@tmuxrc_mention"  # the tmux window option on each window started here
PROMPT = ("{file} addresses you:\n\n{request}\n\nWrite your answer in that file, directly "
          "beneath that line, and commit it. Name any agent without the @.")


def mentions(text: str) -> list[str]:
    """Each `agent request` a line addresses: `@agent request` from the line's first column,
    so never quoted or indented, and not inside a code fence: one opened by a run of ` or
    ~, however indented, until a line that is only a run of the same, at least as long."""
    out, fence = [], ""
    for line in text.splitlines():
        bare = line.lstrip()
        if fence:
            run = bare.rstrip()
            if len(run) >= len(fence) and not run.strip(fence[0]):
                fence = ""  # closed by the run alone: anything after it makes it content
        elif bare.startswith(("```", "~~~")):
            run = bare[0] * (len(bare) - len(bare.lstrip(bare[0])))
            fence = "" if "`" in run and "`" in bare[len(run):] else run  # ```a code span```
        elif line.startswith("@"):
            agent, _, request = line[1:].partition(" ")
            agent = agent.lower().rstrip(",:")
            if AGENTS.get(agent, {}).get("mention") and request.strip():
                out.append(f"{agent} {request.strip()}")
    return out


def add_to_inbox(root: str, line: str, file: str) -> bool | None:
    """Append `line` (one line, its indent kept) to the folder's inbox `file`, a visible .md
    made if missing, as a paragraph of its own, so a line starting @claude is a mention like
    any other; then commit that file alone where the folder is in a git work tree. None:
    no work tree; False: saved, but git refused the commit, which leaves nothing staged
    but a new file's intent to add. Only that file is written: each folder on its way is
    opened beside the last without following a link, and the file must be a plain one
    with no other name."""
    text, rel = " ".join(line.splitlines()).rstrip(), Path(file)
    if not text.strip() or "\0" in text or rel.is_absolute() or rel.suffix != ".md" \
            or any(p.startswith(".") for p in rel.parts):
        raise ValueError("an empty line, or an inbox that is not a .md in the notes folder")
    at = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in rel.parts[:-1]:
            at, was = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at), at
            os.close(was)
        fd = os.open(rel.name, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644,
                     dir_fd=at)
    finally:
        os.close(at)
    with open(fd, "a", encoding="utf-8") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("the inbox is not a plain file")
        f.write(("" if not st.st_size else "\n" if os.pread(fd, 1, st.st_size - 1) == b"\n"
                 else "\n\n") + text + "\n")
    def git(*args: str) -> bool:
        try:
            return not subprocess.run(["git", "--literal-pathspecs", "-C", root, *args],
                                      capture_output=True, timeout=30, check=False).returncode
        except (OSError, subprocess.SubprocessError):
            return False
    if not git("rev-parse", "--is-inside-work-tree"):
        return None
    return git("add", "-N", "--", str(rel)) and git(
        "commit", "-q", "-m", f"Inbox: {text.strip()[:60]}", "--", str(rel))


def windows() -> int:
    """How many windows a mention started are open: the ones poll marked, whatever they
    are named now. Counted by id: tmux lists a window once for each session that shares it."""
    listed = tmux.run("list-windows", "-a", "-F", f"#{{{MARK}}}#{{window_id}}") \
        if tmux.server_running() else ""
    return len({w for w in listed.splitlines() if w.startswith("1")})


def argv(command: str, *args: str) -> list[str]:
    """A launcher's command line (configuration, which sh reads) given `args` no shell parses."""
    return ["sh", "-c", f'{command} "$@"', "sh", *args]


def _identity(at: os.stat_result) -> str:
    return f"{at.st_dev}.{at.st_ino}.{at.st_mtime_ns}"


class Mentions:
    """Owns what each file was last read to hold, and the store of what was started."""

    def __init__(self, root: str, store: Path, launchers: Callable[[], list[dict]]):
        self.root, self.store, self.launchers = Path(os.path.realpath(root)), store, launchers
        self.read: dict[Path, tuple[str, list[str]]] = {}

    def found(self) -> list[tuple[float, Path, str, str]]:
        """(changed, file, its identity, mention) for every mention in the folder's
        Markdown, the file changed longest ago first. The identity is the file's inode and
        its modification time: a rename keeps both, and a new file at an old path, or one
        on an inode an old file freed, has neither. Nothing outside the folder is read:
        fwalk enters no linked folder, even one swapped in mid-walk, and each note is
        opened beside its folder's descriptor without following a link, then checked on
        that descriptor, so what is checked is what is read."""
        out = []
        for folder, dirs, names, at_dir in os.fwalk(self.root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]  # .git and its like
            for name in (n for n in names if n.endswith(".md")):
                path = Path(folder, name)
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=at_dir)
                    with open(fd, encoding="utf-8", errors="replace") as f:
                        at = os.fstat(fd)
                        if not stat.S_ISREG(at.st_mode):
                            continue
                        ident = _identity(at)
                        if self.read.get(path, ("",))[0] != ident:
                            text = f.read()
                            if _identity(os.fstat(fd)) != ident:
                                continue  # saved while read: the text is newer than `at`
                            self.read[path] = ident, mentions(text)
                except OSError:  # gone since the walk, or a link
                    continue
                out += [(at.st_mtime, path, ident, m) for m in self.read[path][1]]
        return sorted(out, key=lambda m: m[0])

    def due(self, now: float, opened: int) -> list[tuple[str, str]]:
        """The (file, mention) to start now, with `opened` such windows open already. The
        store holds, per mention, how many copies of it each file held when they were
        started. More copies in the folder than that are new, and they are the ones in the
        files that gained some, so an old copy's file being edited takes no request from
        a new one's. The total only rises and is saved before anything starts, so a
        mention starts at most once, through restarts, renames and a file that vanishes
        and returns. Each file is stored as "identity:path", and a stored copy is placed
        in the file that still has its identity, wherever it moved, else at its path: so
        a new file at a renamed one's path is new. A folder's first reading starts
        nothing: all it holds is counted."""
        if not self.root.is_dir():
            return []
        state = scratch.load(self.store, {})
        first = str(self.root) not in state
        started = state.setdefault(str(self.root), {})
        here, changed, key, due, save = defaultdict(Counter), {}, {}, [], first
        for when, path, ident, mention in self.found():
            file = str(path.relative_to(self.root))
            here[mention][file] += 1
            changed[file], key[file] = when, f"{ident}:{file}"
        moved = {k.partition(":")[0]: f for f, k in key.items()}
        for mention, at in here.items():
            was = Counter()
            for k, n in started.get(mention, {}).items():
                ident, _, file = k.partition(":")
                was[moved.get(ident, file)] += n
            new = at.total() - was.total()
            if first or not new:
                was = at  # all of it is counted, wherever a renamed file took its copies
            gained = sorted((at - was).elements(), key=changed.get, reverse=True)
            for file in gained[:max(new, 0)]:
                # else still being written, or enough open: it waits, and starts later
                if changed[file] <= now - QUIET and opened + len(due) < OPEN:
                    was[file] += 1
                    due.append((file, mention))
            was = {key.get(f, f":{f}"): n for f, n in was.items()}
            save |= started.get(mention, {}) != was  # started, or moved or edited
            started[mention] = was
        if save:
            scratch.save(self.store, state)
        return due

    def poll(self) -> list[str]:
        """Start what is due: the panes opened. The request reaches the agent as one
        argument (sh's "$@"), which no shell parses, inside a prompt, so it is no option
        either; the launcher's own command is configuration, and sh reads that."""
        panes = []
        for file, mention in self.due(time.time(), windows()):
            agent, _, request = mention.partition(" ")
            command = next((e["command"] for e in self.launchers() if e["icon"] == agent),
                           AGENTS[agent]["commands"][0])
            opening = argv(command, PROMPT.format(file=file, request=request))
            name = f"@{agent} {Path(file).stem}"[:40]
            try:
                pane, _ = live.open_window(name, opening, str(self.root))
                tmux.run("set-option", "-w", "-t", pane, MARK, "1")
            except Exception as e:  # noqa: BLE001 - the rest of what is due still starts
                telemetry.audit("mention", "-", "mentions", file, outcome=f"error: {e}"[:80])
                continue
            telemetry.audit("mention", pane, "mentions", file)
            panes.append(pane)
        return panes

    async def run(self, watcher) -> None:
        while True:
            try:
                for pane in await asyncio.to_thread(self.poll):
                    watcher.request_reparse(pane)  # wakes a full tick, which finds the new pane
            except Exception:  # one bad look must not end the loop
                logger.warning("mention trigger failed", exc_info=True)
            await asyncio.sleep(POLL)
