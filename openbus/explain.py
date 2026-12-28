"""A pull request explained, for the person who decides on it without reading every line: what
changes for whoever uses it, how it works, and what is risky. The model reads its title,
description and diff out of local git, every file by name and code first. Lock files, generated
and binary files and the tail of a large test file are cut, as is any file once the diff passes
BUDGET; the answer names each. Kept, as report.py's answers are, until what it reads changes."""
from __future__ import annotations

import threading

from .pr_git import kind
from .pr_lines import _DIFF, LARGE, git
from .report import _ask

ORDER = ("code", "docs", "tests", "unread")  # what the model reads first
FIXTURE = 300  # diff lines read of a test file: past them it is a fixture's bulk
BUDGET = 300_000  # characters of diff in all; the files past it are named, with their counts
ABOUT = 4000  # characters of the description
_ONE = threading.Lock()  # one at a time: two taps on one PR share its model call


def evidence(f: dict) -> tuple[str, list[str]] | None:
    """What the model reads of PR `f` (Board.found), and the files it reads in part or not
    at all; None when git can't read one."""
    parts, trimmed, used = [], [], 0
    for path, added, removed, *old in sorted(f["files"], key=lambda x: (ORDER.index(kind(x[0])),
                                                                        x[0])):
        head = f"FILE {path} (+{added} -{removed})"
        diff = "" if kind(path) == "unread" else git(f["clone"], "-c", LARGE, *_DIFF, f["at"],
                                                     "--", path, *old)
        if diff is None:
            return None
        diff = "" if "\nBinary files " in diff else diff  # its notice is no lines read
        lines = diff.splitlines()
        cut = kind(path) == "tests" and len(lines) > FIXTURE
        if cut:
            diff = "\n".join([*lines[:FIXTURE], f"... {len(lines) - FIXTURE} more lines"])
        shown = bool(diff) and used + len(diff) <= BUDGET
        used += len(diff) if shown else 0
        parts.append(f"{head}\n{diff}" if shown else f"{head}: not shown")
        if cut or not shown:
            trimmed.append(path)
    about = (f.get("body") or "").strip()[:ABOUT] or "none"
    return (f"TITLE: {f['title']}\n\nDESCRIPTION:\n{about}\n\n"
            f"CHANGES ({len(f['files'])} files):\n\n" + "\n\n".join(parts)), trimmed


def build(f: dict) -> dict | None:
    """The explanation of PR `f` at its diff range; None when git or the model doesn't answer."""
    with _ONE:
        if (read := evidence(f)) is None:
            return None
        text, trimmed = read
        out = _ask(f"explain:{f['repo'].lower()}#{f['number']}", "explain_prompt.txt", text,
                  "what", "how", kind="explain", tap=True)
    if not out:
        return None
    def said(key: str) -> list[str]:
        got = out.get(key)
        got = [got] if isinstance(got, str) else got  # one bullet, given bare
        return [str(x)[:300] for x in got][:6] if isinstance(got, list) else []
    return {"at": f["at"], "what": str(out["what"])[:300], "how": said("how"),
            "risks": said("risks"), "trimmed": trimmed}
