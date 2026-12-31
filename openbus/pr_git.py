"""What local git says of a pull request's branch: how much it changes, where, whether it merges
cleanly, and when it was last written to."""
from __future__ import annotations

import io
import logging
import queue
import time
from collections.abc import Iterator
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from threading import Event, Thread

from PIL import Image

from .pr_lines import REFS, changes, fetch, git
from .repository import github_repository
from .scratch import load, save

logger = logging.getLogger(__name__)
LOCKS = (".lock", "-lock.json", "-lock.yaml", "go.sum")
# What a changed file alone proves, by its path: a lock file moves only with what it locks,
# where a manifest may have changed in any other way.
FLAGS = {"Prompt changed": lambda p: kind(p) == "code" and "prompt" in p.rpartition("/")[2],
         "Dependencies changed": lambda p: p.endswith(LOCKS),
         "Workflow changed": lambda p: p.startswith(".github/workflows/")}
SIDES = ("base", "head", "diff")  # CI's folders of a PR's screenshots
FETCH = 300  # seconds between two fetches of one clone, while the page is open
SOON = 60  # and of one with a merge sent and not landed yet, to see it land
UNREAD = 600  # seconds before a branch whose history couldn't be read is measured again
REFLOG = 50  # checkouts looked back through, for when a commit came into the running one
# Where GitHub looks for a repository's pull request template, whose headings are the fields
# each description fills in.
TEMPLATES = tuple(f"{folder}{name}" for folder in (".github/", "", "docs/")
                  for name in ("pull_request_template.md", "PULL_REQUEST_TEMPLATE.md"))


def kind(path: str) -> str:
    """Whether a changed file is tests, docs, code, or one nobody reads line by line."""
    *dirs, name = path.lower().split("/")
    if name.endswith((*LOCKS, ".png", ".jpg", ".gif", ".webp",
                      ".svg", ".pdf", ".min.js", ".min.css", ".snap")):
        return "unread"
    if {"test", "tests", "e2e", "__tests__"} & set(dirs) or name.startswith("test_") \
            or any(mark in name for mark in ("_test.", ".test.", ".spec.")):
        return "tests"
    return "docs" if "docs" in dirs or name.endswith((".md", ".mdx", ".rst")) else "code"


@lru_cache(maxsize=4096)  # a commit's parents and tree never change; a failure raises, uncached
def _clean_merge(at: str, tree: str, *parents: str) -> bool:
    """Whether a merge commit's tree is just its parents merged. LookupError where git can't say
    (it also fails on a merge with conflicts, which is no clean one either)."""
    if (merged := git(at, "merge-tree", "--write-tree", "--no-messages", *parents)) is None:
        raise LookupError(tree)
    return merged.strip() == tree


def _own_merge(at: str, tree: str, *parents: str) -> bool:
    try:
        return not _clean_merge(at, tree, *parents)
    except LookupError:
        return True


def _history(at: str, base: str, head: str) -> dict:
    """When the branch's own commits were written, newest first, and the last; None where its
    history can't be read, so no review is taken to stand for them. A clean merge of the base
    changes nothing of it, where one of any other branch (a parent not on the base), or one that
    changes its tree, does. One list of what the base lacks, each merge's tree checked once ever."""
    listed = git(at, "rev-list", f"{base}..{head}")
    log = git(at, "log", "--first-parent", "--no-show-signature", "--format=%H %ct %T %P",
              f"{base}..{head}")  # a signature's text would break the parse
    if listed is None or log is None:
        return {"own": None, "wrote_at": None, "commits": []}
    mine = set(listed.split())
    log = [line.split() for line in log.splitlines()]
    own = [
        float(stamp) for _, stamp, tree, *parents in log
        if len(parents) < 2 or mine.intersection(parents[1:])
        or _own_merge(at, tree, *parents)]
    return {"own": own, "wrote_at": max(own, default=0.0),
            "commits": [commit for commit, *_ in log]}  # its own, newest first


def running(root: Path) -> tuple[str, dict[str, float]] | None:
    """The repository the daemon runs from and the commits its checkout holds beyond main, each
    with when it came, where that is an integration branch (open work merged together for
    testing, checked out detached as a deploy is); None on a branch (main, or a feature branch a
    developer runs from) or an installed package, where no pull request is live before it lands.
    Integration is built anew for each change, but a pull request's own commits stay the same:
    one came with the oldest checkout of an unbroken run that held it (HEAD's reflog), and one
    the reflog doesn't show came by now."""
    repo, at = github_repository(str(root)), str(root / ".git")
    if not repo or git(at, "symbolic-ref", "-q", "HEAD"):  # a branch, not a detached deploy
        return None
    if not (listed := (git(at, "rev-list", "origin/main..HEAD") or "").split()):
        return None
    held, since = set(listed), dict.fromkeys(listed, time.time())
    log = git(at, "reflog", "--no-show-signature", "--date=unix", "--format=%H %gd")
    checkouts = [line.split() for line in (log or "").splitlines()[:REFLOG]]  # HEAD@{1798280683}
    # One walk of every checkout's commits beyond main, each with its parents; a git call per
    # checkout took seconds on a long-lived integration branch.
    walked = git(at, "rev-list", "--parents", *{c for c, _ in checkouts}, "^origin/main")
    parents = {c: ps for c, *ps in map(str.split, (walked or "").splitlines())}
    for commit, stamp in checkouts:
        seen, todo = set(), [commit]
        while todo:
            if (c := todo.pop()) in parents and c not in seen:
                seen.add(c)
                todo += parents[c]
        held &= seen
        since |= dict.fromkeys(held, float(stamp.strip("HEAD@{}")))
        if not held:
            break
    return repo.lower(), since


def live(here: tuple[str, dict[str, float]] | None, repo: str, f: dict) -> dict:
    """When PR facts `f`'s head came into the running checkout (`here`, running's), 0 if it hasn't,
    and when an earlier head of it did (`older`); None where no checkout of its repository runs,
    or its head isn't known yet."""
    if not here or here[0] != repo or not f.get("head"):
        return {"live": None}
    return {"live": here[1].get(f["head"], 0),
            "older": next((here[1][c] for c in f.get("commits", ()) if c in here[1]), 0)}


class Clones:
    def __init__(self, store: Path):
        self.store = store  # {a clone's git dir: [when a fetch last worked, if the last one did]}
        self._went: dict[str, list] = {at: went for at, went in load(store, {}).items()
                                       if isinstance(went, list) and len(went) == 2}
        self._at: dict[str, str | None] = {}  # repository, lowercase -> its clone's git dir
        self._fetched: dict[str, float] = {}
        self._retry: dict[str, float] = {}  # a clone's git dir -> when to try a failed fetch again
        self._heads: dict[str, dict[str, str]] = {}  # repository -> {branch: commit}
        self._pulls: dict[str, dict[int, str]] = {}  # repository -> {PR: its head commit}
        self._asked: dict[str, set[int]] = {}  # a clone's git dir -> the PRs whose heads it fetched
        self._facts: dict[tuple[str, str, str], dict] = {}
        self._measured: dict[tuple[str, str, str], float] = {}  # when each of _facts was
        self._landed: dict[tuple, bool] = {}
        self._fields: dict[tuple[str, str], tuple[str, ...]] = {}

    def find(self, rows: list[dict], repos: set[str]) -> None:
        """Place each of `repos` in a clone: one a pane is in (worktrees.scan's `rows`), else the
        folder of its name beside one of those."""
        clones = {r["key"]: r["path"] for r in rows}
        for key, path in clones.items():
            if (repo := (github_repository(path) or "").lower()) and not self._at.get(repo):
                self._at[repo] = key
        beside = {Path(key).parent.parent for key in clones if Path(key).name == ".git"}
        for repo in repos - {r for r, at in self._at.items() if at}:
            tried = (folder / repo.rpartition("/")[2] for folder in sorted(beside))
            self._at[repo] = next((str(at / ".git") for at in tried if (at / ".git").is_dir()
                                   and (github_repository(str(at)) or "").lower() == repo), None)

    def refresh(self, shots: dict[str, set[int]], stopping: Event,
                heads: dict[str, set[int]] | None = None,
                soon: frozenset[str] = frozenset()) -> Iterator[None]:
        """Fetch the clones of these repositories whose last fetch is old (SOON for `soon`), with
        the screenshots CI pushed for the PRs given and the head of each of `heads` (GitHub's
        refs/pull/N/head: a fork's branch is in no branch of this remote) into the app's own refs,
        at once for a PR none fetched before, and yield as each that brought something,
        or works again, is done. All at once: one whose remote or login never answers holds up no
        other. One that fails is logged once while it lasts, and stale() has it."""
        done, due = queue.Queue(), {}
        for repo, numbers in shots.items():
            prs = (heads or {}).get(repo, set())
            if (at := self._at.get(repo)) and (  # one failing waits its retry, new PRs or not
                    time.time() >= retry if (retry := self._retry.get(at)) else
                    time.time() - self._fetched.get(at, 0) >= (SOON if repo in soon else FETCH)
                    or prs - self._asked.get(at, set())):
                due[at] = (repo, numbers, prs)

        def one(at: str, numbers: set[int], prs: set[int]) -> None:
            def refs() -> str | None:
                return git(at, "for-each-ref", "refs/remotes/origin", "refs/screenshots", REFS)
            was = refs()
            # A ref named outright that isn't there fails the whole fetch: so only those the
            # remote has, by their exact names (a pattern pr-7* is pr-70's too).
            # A list that fails is a fetch that failed, though the branches came.
            shots = {f"refs/screenshots/pr-{n}" for n in numbers}
            listed = git(at, "ls-remote", "origin", *shots) if shots else ""
            there = shots & {line.partition("\t")[2] for line in (listed or "").splitlines()}
            worked = fetch(at, "+refs/heads/*:refs/remotes/origin/*", *(
                f"+{ref}:{ref}" for ref in sorted(there)), *(
                f"+refs/pull/{n}/head*:{REFS}{n}/head*" for n in prs)) and listed is not None
            done.put((at, worked, refs() != was))

        for at, (_, numbers, prs) in due.items():
            self._fetched[at] = time.time()
            self._asked.setdefault(at, set()).update(prs)
            Thread(target=one, args=(at, numbers, prs), daemon=True).start()
        left = len(due)
        while left and not stopping.is_set():
            try:
                at, worked, brought = done.get(timeout=1)
            except queue.Empty:
                continue
            left -= 1
            last, fine = self._went.get(at, (0, True))
            if not worked:  # tried again in a minute, not at the next ordinary fetch
                self._retry[at] = time.time() + SOON
                self._note(at, last, worked=False)
                if fine:
                    logger.warning("pull requests: %s can't be fetched, so its lines may be old",
                                   due[at][0])
            if brought or (worked and not fine):  # an agent's own fetch may have been first
                yield
            if worked:  # only now that what it brought is shown; as of its start, to be safe
                self._retry.pop(at, None)
                self._note(at, self._fetched[at], worked=True)

    def _note(self, at: str, last: float, *, worked: bool) -> None:
        self._went[at] = [last, worked]
        with suppress(OSError):  # a full disk costs what a restart would know, no more
            save(self.store, self._went)

    def stale(self) -> dict[str, float]:
        """{repository: when a fetch of it last worked} of those whose last one failed; 0 where
        none is known to have."""
        return {repo: self._went[at][0] for repo, at in list(self._at.items())
                if at in self._went and not self._went[at][1]}

    def look(self, repo: str) -> str | None:
        """Read the branches the clone has, for the facts() that follow. Returns the clone's git
        folder, if it has one here."""
        self._heads[repo], self._pulls[repo] = {}, {}
        if not (at := self._at.get(repo)):
            return None
        for line in (git(at, "for-each-ref", "--format=%(objectname) %(refname) %(symref:lstrip=3)",
                         "refs/remotes/origin", f"{REFS}*/head") or "").splitlines():
            oid, ref, main = line.split(" ")
            if ref.startswith(REFS):
                self._pulls[repo][int(ref.removeprefix(REFS).partition("/")[0])] = oid
            else:  # origin/HEAD names the default branch
                self._heads[repo][ref.removeprefix("refs/remotes/origin/")] = main or oid
        return at

    def facts(self, repo: str, base: str, number: int) -> dict | None:
        """What PR `number` changes over its base; None where no clone has both. Its head is
        GitHub's ref of the PR, never a branch of that name: a fork's `main` is not this one's."""
        heads = self._heads.get(repo) or {}
        ours, head = heads.get(base), (self._pulls.get(repo) or {}).get(number)
        if not (ours and head):
            return None
        if (key := (repo, ours, head)) not in self._facts:
            self._facts[key] = self._measure(self._at[repo], ours, head)
            self._measured[key] = time.time()
        elif self._facts[key]["own"] is None and time.time() - self._measured[key] > UNREAD:
            self._facts[key] = {**self._facts[key], **_history(self._at[repo], ours, head)}
            self._measured[key] = time.time()
        # GitHub asks for no approval to merge into a branch that is no main one.
        return {**self._facts[key], "stacked": base != heads.get("HEAD", base)}

    def fields(self, repo: str) -> tuple[str, ...]:
        """The "## " headings of the repository's pull request template on its default branch, by
        what look() read; () without one."""
        heads = self._heads.get(repo) or {}
        if not (main := heads.get(heads.get("HEAD", ""))):
            return ()
        if (key := (self._at[repo], main)) not in self._fields:
            text = next((t for p in TEMPLATES if (t := git(key[0], "show", f"{main}:{p}"))), "")
            self._fields[key] = tuple(line[3:].partition("<!--")[0].strip()
                                      for line in text.splitlines() if line.startswith("## "))
        return self._fields[key]

    def landed(self, repo: str, base: str, number: int, since: float) -> bool:
        """Whether a PR is on its base already, by what the clone fetched: a squash commit there
        whose subject ends "(#N)", or GitHub's head of the PR in it (never a branch of its name:
        a fork's is not this one's). Merged from anywhere, it is known here before the export
        says so."""
        ours, mark = (self._heads.get(repo) or {}).get(base), f"(#{number})"
        head = (self._pulls.get(repo) or {}).get(number)
        if not ours:
            return False
        if (key := (repo, ours, number, head, since)) not in self._landed:
            at = self._at[repo]
            subjects = git(at, "log", "--format=%s", "--fixed-strings", f"--grep={mark}",
                           f"--since=@{int(since)}", ours) or ""
            self._landed[key] = any(s.endswith(mark) for s in subjects.splitlines()) or (
                bool(head) and git(at, "merge-base", "--is-ancestor", head, ours) is not None)
        return self._landed[key]

    def shots(self, repo: str, number: int) -> dict[str, list[str]]:
        """{screenshot: the sides there are of it} CI pushed for a PR."""
        out = {}
        for path in (git(self._at.get(repo) or "", "ls-tree", "-r", "--name-only",
                         f"refs/screenshots/pr-{number}") or "").splitlines():
            side, _, name = path.rpartition("/")
            if side in SIDES:
                out.setdefault(name.removesuffix(".png"), []).append(side)
        return out

    def shot(self, repo: str, number: int, side: str, name: str, width: int) -> bytes | None:
        """One of them, as WebP no wider than `width`."""
        if not (name.replace("-", "").isalnum() and side in SIDES):
            return None
        png = git(self._at.get(repo) or "", "cat-file", "blob",
                  f"refs/screenshots/pr-{number}:{side}/{name}.png", text=False)
        if not png:
            return None
        with Image.open(io.BytesIO(png)) as image:
            image.thumbnail((width, 20 * width))
            image.save(out := io.BytesIO(), "WEBP", quality=80)
        return out.getvalue()

    @staticmethod
    def _measure(at: str, base: str, head: str) -> dict:
        # From where they part, as the base moving on alone is no news of the branch.
        since = (git(at, "merge-base", base, head) or base).strip()
        size, areas, changed = {}, {}, changes(at, f"{since}...{head}")
        for path, *lines in changed["files"]:
            was = size.setdefault(kind(path), [0, 0])
            size[kind(path)] = [was[0] + lines[0], was[1] + lines[1]]
            area = path.partition("/")[0] if "/" in path else "the top folder"
            areas[area] = areas.get(area, 0) + lines[0] + lines[1]
        return {**changed, "head": head, "size": size, **_history(at, base, head),
                "flags": [flag for flag, has in FLAGS.items() if any(
                    has(path.lower()) for path, *_ in changed["files"])],
                "areas": sorted(areas, key=areas.get, reverse=True),
                # It prints a tree either way, and fails when that tree has conflicts in it.
                "conflicts": git(at, "merge-tree", "--write-tree", "--no-messages",
                                 base, head) is None}
