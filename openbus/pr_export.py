"""What GitHub says of the pull requests the page tracks, looked up in an export kept outside
this daemon, so it costs no API quota: two CSV files a job writes, github_prs.csv (a row for each
pull request) and activity.csv (a row for each review, comment and request).

TMUXRC_PR_EXPORT says where they are: a folder, or gs://bucket/prefix. It is read only while
someone looks at the page, and only once it has changed."""
from __future__ import annotations

import csv
import json
import logging
import os
import threading
import time
from datetime import datetime
from functools import cache
from pathlib import Path
from urllib.parse import quote

from . import accounts

logger = logging.getLogger(__name__)
FILES = ("github_prs.csv", "activity.csv")
CHECK = 900  # seconds between looks at a bucket: its files are large, and change every few minutes
QS_REVIEW = "<!-- qs-review -->"  # on a line of each round qs-review posts, as its app or the author
COPILOT = "copilot-pull-request-reviewer"
BOTS = {COPILOT, "qs-review", "github-actions", "github-advanced-security"}
csv.field_size_limit(16_000_000)  # a description or a comment is one field


def is_round(text: str) -> bool:
    """Whether a review is one of qs-review's rounds: its marker and its name for itself, each
    on a line of the review's own. A reply that quotes one has them behind a ">"."""
    own = [line.strip() for line in text.splitlines() if not line.lstrip().startswith(">")]
    return QS_REVIEW in own and any("Codex review, round " in line for line in own)


def bot(login: str) -> bool:
    return login in BOTS or login.endswith("[bot]")


def when(stamp: str | None) -> float:
    return datetime.fromisoformat(stamp).timestamp() if stamp else 0.0


def configured() -> bool:
    return bool(os.environ.get("TMUXRC_PR_EXPORT", "").strip())


@cache
def shared() -> Export:
    """The one the daemon reads, so a bucket's files are copied once for all that use them."""
    return Export(accounts.store_path().with_name("pr-export"))


class Export:
    """`prs` are the rows of the pull requests asked for, as {(repo, number): row}; `at` is when
    the files were written."""

    def __init__(self, cache: Path):
        self.source = os.environ.get("TMUXRC_PR_EXPORT", "").strip().rstrip("/")
        self.cache, self.prs, self.at = cache, {}, None
        self._seen, self._http, self._lock = None, None, threading.Lock()
        self._asked: set[tuple[str, int]] = set()
        self._copied: dict[str, tuple] = {}  # a bucket's file -> (when written, generation)
        self._checked: dict[str, float] = {}
        self._titles: tuple = (None, {})

    def look_up(self, refs: set[tuple[str, int]]) -> None:
        """Find `refs` in the files, read again only if they changed or one of these was not
        asked for before. OSError when they can't be read: what was found last stands."""
        with self._lock:
            folder, seen = self._files(*FILES)
            if seen != self._seen or refs - self._asked:
                self.prs, self._asked = _read(folder, refs), refs
                self._seen, self.at = seen, min(at for at, _ in seen)

    def title(self, repo: str, number: int) -> dict | None:
        """A pull request's title, state and whether it is a draft, whichever it is; None for
        one the export doesn't list, or can't be read for."""
        with self._lock:
            try:
                folder, seen = self._files(FILES[0])
                if seen != self._titles[0]:
                    self._titles = (seen, _titles(folder))
            except (OSError, ValueError, LookupError) as e:
                logger.warning("pull request export: %s", e)
            return self._titles[1].get((repo.lower(), number))

    def _files(self, *names: str) -> tuple[Path, list[tuple]]:
        """The folder these files are in and each one's (when written, version)."""
        if self.source.startswith("gs://"):
            return self.cache, [self._copy(name) for name in names]
        folder = Path(self.source).expanduser()
        return folder, [(s.st_mtime, s.st_size) for s in ((folder / n).stat() for n in names)]

    def _copy(self, name: str) -> tuple:
        """Copy a bucket's file here when its generation is new."""
        was = self._copied.get(name)
        if was and time.time() - self._checked[name] < CHECK:
            return was
        self._checked[name] = time.time()
        bucket, _, prefix = self.source.removeprefix("gs://").partition("/")
        at = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/" + quote(
            f"{prefix}/{name}" if prefix else name, safe="")
        http = self._session()
        meta = http.get(at, params={"fields": "generation,updated"}, timeout=20)
        meta.raise_for_status()  # a requests error is an OSError
        stamp = (when(meta.json()["updated"]), meta.json()["generation"])
        if stamp != was:
            self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            with http.get(at, params={"alt": "media"}, timeout=120, stream=True) as got:
                got.raise_for_status()
                part = self.cache / f"{name}.part"
                with part.open("wb") as out:
                    for chunk in got.iter_content(1 << 20):
                        out.write(chunk)
                part.replace(self.cache / name)
            self._copied[name] = stamp
        return stamp

    def _session(self):
        if self._http is None:
            import google.auth  # noqa: PLC0415 - only a bucket pays for it
            from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415
            try:
                self._http = AuthorizedSession(google.auth.default(
                    scopes=["https://www.googleapis.com/auth/devstorage.read_only"])[0])
            except google.auth.exceptions.GoogleAuthError as e:
                raise OSError(str(e)) from e
        return self._http


def _titles(folder: Path) -> dict[tuple[str, int], dict]:
    with (folder / FILES[0]).open(newline="", encoding="utf-8") as rows:
        return {("/".join(r["pr_url"].split("/")[3:5]).lower(), int(r["pr_number"])): {
            "title": r["pr_title"].strip()[:300] or None, "state": r["pr_state"],
            "draft": r["pr_is_draft"] == "True"} for r in csv.DictReader(rows)}


def _read(folder: Path, refs: set[tuple[str, int]]) -> dict[tuple[str, int], dict]:
    prs = {}
    with (folder / FILES[0]).open(newline="", encoding="utf-8") as rows:
        for r in csv.DictReader(rows):
            repo = "/".join(r["pr_url"].split("/")[3:5])
            if (repo.lower(), int(r["pr_number"])) not in refs:
                continue
            prs[repo.lower(), int(r["pr_number"])] = {
                "repo": repo, "number": int(r["pr_number"]), "title": r["pr_title"],
                "url": r["pr_url"], "state": r["pr_state"],
                "author": r["pr_author"], "draft": r["pr_is_draft"] == "True",
                "branch": r["pr_head_branch"], "base": r["pr_base_branch"],
                "opened_at": when(r["pr_created_at"]),
                "lines": [int(r["pr_additions"] or 0), int(r["pr_deletions"] or 0)],
                "threads": int(r["pr_review_thread_count"] or 0)
                - int(r["pr_resolved_thread_count"] or 0),
                "asked": json.loads(r["pr_requested_reviewers"] or "[]"),
                "decision": r["pr_review_decision"] or None, "reviews": []}
    by_name = {(repo.rpartition("/")[2], str(number)): pr for (repo, number), pr in prs.items()}
    if not prs:
        return prs
    with (folder / FILES[1]).open(newline="", encoding="utf-8") as lines:
        # Positions, not a dict for each row: nearly all of a hundred thousand are skipped.
        rows = csv.reader(lines)
        at = {name: i for i, name in enumerate(next(rows))}
        repo, kind, number, event, actor, stamp, detail, text = (at[name] for name in (
            "repo_name", "parent_type", "parent_number", "event_type", "actor", "event_at",
            "detail", "text"))
        for r in rows:
            if r[event] == "reviewed" and r[kind] == "pr" \
                    and (pr := by_name.get((r[repo].lower(), r[number]))):
                pr["reviews"].append({"who": r[actor], "said": r[detail], "at": when(r[stamp]),
                                      "round": is_round(r[text])})
    for pr in prs.values():
        pr["reviews"].sort(key=lambda r: r["at"])
    return prs
