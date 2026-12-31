"""A pull request explained, for the person who decides on it without reading every line: what
changes for whoever uses it, how it works, and what is risky. The model reads its title,
description and diff out of local git, every file by name and code first. Lock files, generated
and binary files and the tail of a large test file are cut, as is any file once the diff passes
BUDGET; the answer names each. Kept, as report.py's answers are, until what it reads changes."""
from __future__ import annotations

from .pr_git import kind
from .pr_lines import _DIFF, LARGE, git
from .report import _ask

ORDER = ("code", "docs", "tests", "unread")  # what the model reads first
FIXTURE = 300  # diff lines read of a test file: past them it is a fixture's bulk
BUDGET = 300_000  # characters of diff in all; the files past it are named, with their counts
ABOUT = 4000  # characters of the description


def evidence(f: dict) -> tuple[str, list[str]] | None:
    """What the model reads of PR `f` (Board.found), and the files it reads in part or not
    at all; None when git can't read them. One git call: its files come in numstat's order."""
    whole = git(f["clone"], "-c", LARGE, *_DIFF, "--submodule=short", f["at"]) or ""
    sections = []
    for part in f"\n{whole}".split("\ndiff --git ")[1:]:
        section = f"diff --git {part}"
        if sections and sections[-1].partition("\n")[0] == section.partition("\n")[0]:
            sections[-1] += f"\n{section}"  # a type change: two under one file's header
        else:
            sections.append(section)
    if not f["files"] or len(sections) != len(f["files"]):
        return None
    parts, trimmed, used = [], [], 0
    for (path, added, removed, *_), section in sorted(
            zip(f["files"], sections, strict=True),
            key=lambda x: (ORDER.index(kind(x[0][0])), x[0][0])):
        head = f"FILE {path} (+{added} -{removed})"
        # A binary file's notice is no lines read.
        diff = "" if kind(path) == "unread" or "\nBinary files " in section else section
        lines = diff.splitlines()
        cut = kind(path) == "tests" and len(lines) > FIXTURE
        if cut:
            diff = "\n".join([*lines[:FIXTURE], f"... {len(lines) - FIXTURE} more lines"])
        shown = bool(diff) and used + len(diff) <= BUDGET
        used += len(diff) if shown else 0
        parts.append(f"{head}\n{diff}" if shown else f"{head}: not shown")
        if cut or not shown:
            trimmed.append(path)
    about = (f.get("body") or "").strip() or "none"
    if len(about) > ABOUT:
        about = f"{about[:ABOUT]}\n... the rest of the description is cut"
        trimmed.append("the description")
    return (f"TITLE: {f['title']}\n\nDESCRIPTION:\n{about}\n\n"
            f"CHANGES ({len(f['files'])} files):\n\n" + "\n\n".join(parts)), trimmed


def shape(out: dict) -> dict | None:
    """The model's answer as shown and kept; None without a "what" and a "how" to show."""
    def said(key: str) -> list[str]:
        got = out.get(key)
        got = [got] if isinstance(got, str) else got  # one bullet, given bare
        return [s for x in got if isinstance(x, str) and (s := x.strip()[:300])][:6] \
            if isinstance(got, list) else []
    what, how = said("what")[:1], said("how")
    return {"what": what[0], "how": how, "risks": said("risks")} if what and how else None


def build(f: dict) -> dict | None:
    """The explanation of PR `f` at its diff range; None when git can't read it or the answer
    lacks a part, a ValueError saying why when the model fails."""
    if (read := evidence(f)) is None:
        return None
    text, trimmed = read
    out = _ask(f"explain:{f['repo'].lower()}#{f['number']}", "explain_prompt.txt", text,
               kind="explain", tap=True, shape=shape)
    return out and {"at": f["at"], **out, "trimmed": trimmed}
