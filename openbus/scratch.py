"""GET /scratch/: a gallery of what agents published to the scratch dir, newest first,
each card saying who made it and linking to that pane while it is still open
(docs/deploy/previews.md).

Who made a folder is the agent session whose transcript wrote its path, found where that
session runs now; its meta.json "pane" stands only until that session is found, or while
nobody can say where it runs. Never at all once Codex may have written it: a Codex pane, or
the pane a Codex app-server daemon was started from (daemon_panes), which every Codex
session names as its own. The transcripts are searched once per claim of a folder: a found
author goes into its meta.json with the pane it was found for (marked generated, like a
description), and is searched for again only once meta.json names another pane, a session
taking the page on; a miss is retried after a while, since
agent-history indexes a session only some time after it starts."""

import contextlib
import ctypes
import errno
import fcntl
import functools
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from contextlib import suppress
from datetime import datetime
from html import escape, unescape
from itertools import islice
from pathlib import Path
from urllib.parse import quote

from . import agent_history, scratch_markdown, tmux

logger = logging.getLogger(__name__)
_TITLE = re.compile(r"<title[^>]*>([^<]*)", re.IGNORECASE)
# How an agent names the folder: the served URL, the usual dir, or one of the variables.
# The whole path component, so "mock" never takes "mock+draft"'s author, up to what
# ends a path in prose, markdown, JSON or a URL.
_MENTION = r"(scratch|SCRATCH_[A-Z_]+)(\\?\"?\})?/[^]/\"'\\<>()[{}`,;:*|?#[:space:]]+"
_RETRY = 600
_FRESH = 86400  # a miss is retried while its folder is this young: after that, never found
_LOCK = threading.Lock()
SEARCHER = "scratch-writers"  # the author search's thread
_QUEUE = threading.Lock()
_queued: dict[tuple, dict] = {}  # the folders (by _key) its one thread searches for, or will
_ACT = threading.Lock()  # one Archive, Restore or Delete batch at a time
_BIND = threading.Lock()  # one bind() read-merge-replace at a time
_META = threading.Lock()  # one meta.json read-merge-replace at a time (authors, descriptions)
_INDEX_LOCK = threading.Lock()
_INDEXES: dict[str, object] = {}  # scratch root path -> active ScratchIndex
_FIND = shutil.which("find") or "find"  # resolved once: avoid PATH execve probes per call
_missed: dict[tuple, float] = {}  # when each _key was last not found
_BASIS: dict[tuple, tuple] = {}  # (name, inode): what its card's state was read from (resolve)
_found: dict[tuple, str] = {}  # for a refusing meta.json, or a listing older than it
_roots: dict[str, str] = {}  # each saved author looked up: its top-level session (_reown)
_reconciled = [0.0]
DAEMONS = 10  # seconds daemon_panes() keeps what it last read
_daemons: list = [float("-inf"), set()]  # when, and which panes Codex's daemons claim
_PAGE = Path(__file__).resolve().parent / "scratch.html"
_PENDING = Path(__file__).resolve().parent / "scratch_pending.html"
_ASK = Path(__file__).resolve().parent / "scratch_ask.js"
STALL = 30 * 60  # an in-progress folder's agent quiet this long has stopped
STUCK = 4 * STALL  # and one this old has, however busy its pane is (on other work)
# What a card, then the placeholder, says of a page in progress, by progress().
STATES = {"working": ("In progress",
                      "An agent is working on this page. It opens here once it's ready."),
          "quiet": ("In progress", "The agent's pane is idle. It may still be working."),
          "stopped": ("Stopped", "No page was made. Its agent stopped or moved on.")}
DOCS = "https://github.com/querystory/tmux-rc/blob/main/docs/scratch.md"
SIDECARS = ("meta.json", "thumb.webp")  # what tmux-rc and agents add beside a page
# What every /scratch/ response is served under (see server.py's no_cache middleware). A tab
# a page opens leaves its sandbox: a scratch link there goes to the app's viewer, which can't
# run sandboxed, and a scratch page there carries this policy again.
SANDBOX = ("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; "
           "form-action 'none'; connect-src 'none'")
PINS = 6  # pages pinned to the app's menu, at most: the sidebar's nav can't overflow
BINDINGS: Path | None = None  # where bind() keeps the panes pages were moved to (server sets it)


def configured() -> str | None:
    """TMUXRC_SCRATCH_DIR, absolute (panes get it as their env, and the gallery's find takes
    "-draft" for an option), when it names a directory: scratch exists only then."""
    root = os.environ.get("TMUXRC_SCRATCH_DIR")
    return os.path.realpath(root) if root and Path(root).is_dir() else None


def inside(path: Path, root: Path) -> bool:
    """The file is really in this folder of scratch, not a symlink out of it."""
    try:  # a plain entry of the folder needs no resolving (most calls: hot in the gallery)
        return ((path.parent == root and path.name not in ("", ".", "..")
                 and not path.is_symlink()) or path.resolve().is_relative_to(root.resolve()))
    except (OSError, RuntimeError):  # 3.12 raises RuntimeError for a symlink loop
        return False


def exported(folder: Path, on_error=None) -> dict[Path, os.stat_result]:
    """The files export copies, with their lstat: no meta.json, nothing hidden, no symlink."""
    kept = {}
    for d, dirs, files in folder.walk(on_error=on_error):
        dirs[:] = [n for n in dirs if not n.startswith(".")]  # a .git or .venv is never read
        for path in (d / f for f in files if not f.startswith(".")):
            try:
                if stat.S_ISREG((st := path.lstat()).st_mode):
                    kept[path] = st
            except OSError as e:
                if on_error and not isinstance(e, FileNotFoundError):  # one gone is just gone
                    on_error(e)
    kept.pop(folder / "meta.json", None)
    return kept


def export(folder: Path, out: Path, web: Path) -> None:
    """`tmux-rc scratch export <folder> <out>`: the folder as static files any file host can
    serve (docs/scratch.md), each .md page also rendered to its .html as the daemon renders
    it, with the app files the pages load copied under _app/. Its meta.json, anything
    hidden and every symlink (whose target could be either) are left out. `out` starts
    empty, so nothing deleted from the folder is published again. The host must send
    SANDBOX itself."""
    for refused, why in ((not folder.is_dir(), f"{folder} is not a folder"),
                         ((folder / "_app").exists(), f"{folder} has its own _app"),
                         (out.exists() and any(out.iterdir()), f"{out} is not empty")):
        if refused:
            raise SystemExit(why)
    out.mkdir(parents=True, exist_ok=True)  # there, even for a folder with nothing to export
    def unreadable(e: OSError):  # a folder the walk cannot read fails the export, not drops
        raise e
    kept = exported(folder, unreadable)
    used = set()
    for file in kept:
        rel = file.relative_to(folder)
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, out / rel)
        if file.suffix == ".md" and file.with_suffix(".html") not in kept:  # an .html wins
            app = "../" * (len(rel.parts) - 1) + "_app/"
            html = scratch_markdown.page(file, web, app=app, raw=quote(file.name))
            (out / rel).with_suffix(".html").write_text(html)
            used |= {a for a in ("scratch.svg", scratch_markdown.MERMAID[1:]) if app + a in html}
    for asset in used:
        (out / "_app" / asset).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(web / asset, out / "_app" / asset)


def _meta(folder: Path) -> dict | None:
    """meta.json's string fields: {} for none, None for one malformed (perhaps half-written)."""
    path = folder / "meta.json"
    try:
        meta = json.loads(path.read_text()) if inside(path, folder) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    return {k: v.strip().encode(errors="replace").decode()  # a lone surrogate: no JSON reply
            for k, v in meta.items() if isinstance(v, str) and v.strip()}


def when(stamp: str | None) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp() if stamp else None
    except (ValueError, TypeError):  # not a date, or not a string (a script's number)
        return None


def register_index(roots, index) -> None:
    """Register a live ScratchIndex for `roots` so read/items hit memory instead of find."""
    with _INDEX_LOCK:
        for key in roots:
            _INDEXES[key] = index


def unregister_index(roots, index) -> None:
    """Remove `index` from the active ScratchIndex registry on stop or failure."""
    with _INDEX_LOCK:
        for key in roots:
            if _INDEXES.get(key) is index:
                del _INDEXES[key]


def _active_index(root: Path):
    if not _INDEXES:
        return None
    key = str(root).rstrip(os.sep)
    with _INDEX_LOCK:
        if idx := _INDEXES.get(key):
            return idx
    real = os.path.realpath(root).rstrip(os.sep)
    if real == key:
        return None
    with _INDEX_LOCK:
        return _INDEXES.get(real)


def _notify_index(root: Path, names) -> None:
    """Eagerly refresh `names` on an active index; drop the index if refresh raises so a
    committed disk mutation still reports success and callers fall back to disk."""
    if (idx := _active_index(root)) is None:
        return
    try:
        idx.refresh(names)
    except Exception:
        logger.warning("scratch: index refresh failed; falling back to on-disk scans",
                       exc_info=True)
        idx.invalidate()


def _files(root: Path, *tops: Path) -> dict[str, list[tuple[float, str]]]:
    """{name: [(mtime, path)]} of every file in the folders of scratch under `tops` (scratch
    or some of its folders), never descending into a hidden directory (.git) nor following a
    directory link, and a file link only to a file still in its folder. One `find` for
    them all: walked in Python, each stat waited on the GIL behind the daemon's threads,
    ten times slower. Its exit status is not checked: a file deleted mid-walk fails it,
    and what it listed is still right."""
    out: dict[str, list[tuple[float, str]]] = defaultdict(list)
    try:
        listed = subprocess.run(
            [_FIND, *map(str, tops), "-mindepth", "1", "-name", ".*", "-prune", "-o", "(",
             "-type", "f", "-o", "-type", "l", ")", "-printf", r"%y %T@ %p\0"],
            capture_output=True, check=False).stdout
    except OSError as e:  # no find: an empty gallery, not a 500
        logger.warning("scratch: cannot list %s: %s", root, e)
        listed = b""
    start = len(str(root)) + 1  # strings, not Paths: thousands of them, under the GIL too
    for row in listed.split(b"\0")[:-1]:
        kind, at, path = os.fsdecode(row).split(" ", 2)
        name, sub, _ = path[start:].partition("/")
        if not sub:  # a loose file of scratch, or a folder link, which find never enters
            continue
        if kind == "f" or (inside(Path(path), root / name) and os.path.isfile(path)):
            out[name].append((float(at), path))
    return out


def _item(root: Path, folder: Path, files: list[tuple[float, str]]) -> dict | None:
    """One card's data; None for a folder with nothing to open. Its sidecars and anything
    hidden (a sidecar half-written, a .git) are not the page and do not date it. A folder
    whose meta.json came first is `pending` until its index lands: its page is in progress
    (a site's assets may land ahead of its index, for a minute; loose files older than
    that are the publish). A published folder whose meta.json says `updating` is being
    revised: its state is read from its pane since that mark (meta.json's time). A pane is
    the one meta.json names if it was open when meta.json was last written."""
    sidecars = {str(folder / name) for name in SIDECARS}  # its own, not a page's images/thumb.webp
    files = [(at, f) for at, f in files if f not in sidecars]
    meta, thumb, names = _meta(folder), folder / "thumb.webp", {f for _, f in files}
    read, meta = meta is not None, meta or {}
    if not (files or meta):
        return None
    files = files or [((folder / "meta.json").stat().st_mtime, None)]
    # The folder's own page, served at folder/: index.html, or an index.md (rendered).
    index = next((i for i in (folder / "index.html", folder / "index.md") if str(i) in names),
                 None)
    page = index or (max(files)[1] and Path(max(files)[1]))
    pending = not index and bool(meta) and not any(  # a page not at its index: published
        f.endswith((".html", ".htm", ".md")) for f in names) and (
        not page or time.time() - max(files)[0] < 60)
    # The page is read: checked again, as it may have become a link out since find listed it.
    updating = "" if pending else meta.get("updating", "")
    title = meta.get("title") or (None if not page or inside(page, folder) else folder.name)
    if not title and page and page.suffix == ".md":
        title = scratch_markdown.render(page)[2]
    elif not title and page and page.suffix in (".html", ".htm"):
        with page.open(errors="replace") as f:
            m = _TITLE.search(f.read(65536))
        title = m and unescape(m.group(1)).strip()
    created = when(meta.get("created")) or min(files)[0]
    named = (folder / "meta.json").stat().st_mtime if meta else created
    # Another pane named since its writer was found (agent_for_pane): another session took
    # the page on, and is searched for afresh, from that claim.
    pane = meta.get("pane") or None
    anew = meta.get("agent_for_pane") not in (None, pane) and bool(pane)
    # Made by no agent, and saying so (a timer's script): a session naming it only talked of it.
    outside = bool(meta.get("author"))
    return {"name": folder.name, "title": title or folder.name,
            "description": meta.get("description", ""), "pane": pane,
            "server": meta.get("server"),  # the pane's tmux server, as _open noted it
            "icon": meta.get("icon"),  # a Lucide name, drawn only if the app ships it
            # an update's writer is its reviser, searched for from its mark, never the author
            "session_id": None if updating or anew or outside else meta.get("agent_session"),
            # its writer and the pane that was found for, as saved, and the pane named now
            "found": (meta.get("agent_session"), meta.get("agent_for_pane"), pane),
            "anew": anew, "outside": outside,
            "folder": folder,
            "href": quote(page.relative_to(root).as_posix() if page != index and not pending
                          else folder.name + "/"),
            "created": created, "updated": max(files)[0], "updating": updating,
            "stamped": when(meta.get("created")),  # the agent's own word, never a guess
            # when meta.json last named its pane (a reviser's, too), and what an update dates from
            "named": named, "since": named if updating or anew else created,
            "inode": folder.stat().st_ino,  # the folder until replaced, however rewritten
            "page": page, "pending": pending, "files": len(files),
            "listing": hash(frozenset(files)),  # its files and their mtimes: any one's change
            "revising": meta.get("updating", ""),  # its mark, pending a moment or not
            "publish": meta.get("publish"),  # its published copy's URL (scratch_publish)
            "publish_failed": meta.get("publish_failed"),  # why its last copy failed
            "read": read,  # meta.json read whole, or none: one half-written says nothing yet
            "thumb": inside(thumb, folder) and thumb.is_file() and thumb.stat().st_mtime}


def read(root: Path, folder: Path, files: list | None = None, *,
         fresh: bool = False) -> dict | None:
    """A folder's card, None for one hidden, a symlink, gone (deleted or rebuilt mid-scan,
    which leaves it out, not the whole gallery) or named in bytes no link can carry."""
    if (files is None and not fresh and folder.parent == root and folder_name(folder.name)
            and (idx := _active_index(root)) is not None
            and (hit := idx.lookup(folder.name)) is not None):
        return hit[0]
    try:
        if not (folder.name.startswith(".") or folder.is_symlink()) and folder.is_dir():
            return _item(root, folder, _files(root, folder)[folder.name]
                         if files is None else files)
    except (OSError, UnicodeError):
        pass
    return None


def folder_name(name: object) -> bool:
    """Whether `name` can only be one folder directly in scratch: not a path, a dot name
    (.., .archive) or anything with a NUL."""
    return isinstance(name, str) and name == Path(name).name and name[:1] not in ("", ".") \
        and "\0" not in name


def pinned(root: Path, store: Path) -> list[dict]:
    """The folders pinned to the app's menu, in order, while still in scratch: one deleted
    or archived (moved out) drops out here, and from `store` at the next pin or unpin."""
    found = (read(root, root / n) for n in load(store, []) if folder_name(n))
    return [{k: i[k] for k in ("name", "title", "icon", "href")} for i in found if i]


def pin(root: Path, store: Path, names: list[str]) -> list[dict]:
    """Pin exactly these folders of scratch, in this order (the app sends its pins with one
    added or removed). Each must be a folder there now; at most PINS of them."""
    if len(names) > PINS or len(set(names)) < len(names):
        raise ValueError(f"at most {PINS} pins, each once")
    if not all(folder_name(n) and read(root, root / n) for n in names):
        raise ValueError("a pin is one folder of scratch")
    save(store, names)
    return pinned(root, store)


def load(store: Path | None, empty: list | dict) -> list | dict:
    """What a store of tmux-rc's state holds, `empty` for none, or one unreadable or mistyped."""
    try:
        data = json.loads(store.read_text()) if store else empty
    except (OSError, ValueError):
        return empty
    return data if isinstance(data, type(empty)) else empty


def save(store: Path, data: list | dict) -> None:
    """Write a store of tmux-rc's state whole or not at all, readable by its owner alone
    whatever the umask: they hold prompts, tokens and what was said. The mode is set before
    anything is in the file, and the rename swaps it in for an older, wider one."""
    store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=store.parent, prefix=f".{store.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            os.fchmod(fd, 0o600)
            json.dump(data, out)
        Path(tmp).replace(store)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def bind(root: Path, name: str, pane: str, birth: str, states: list[dict]) -> None:
    """Send what the scratch viewer says of folder `name` to this open pane, the one with
    this birth (not another under a recycled id), whoever made it: the user moved it. Kept in
    tmux-rc's state, not meta.json, which the page's agents rewrite."""
    if not (folder_name(name) and read(root, root / name)):
        raise ValueError("a page is one folder of scratch")
    if not (birth and any(s.get("pane_id") == pane and s.get("birth") == birth for s in states)):
        raise ValueError("that pane has closed")
    with _BIND:
        kept = {n: b for n, b in load(BINDINGS, {}).items() if (root / n).is_dir()}
        save(BINDINGS, {**kept, name: {"pane": pane, "birth": birth}})


def bound(states: list[dict]) -> dict:
    """{folder: pane} of the folders bind() moved to a pane that is still that one."""
    live = {(s.get("pane_id"), s.get("birth")) for s in states if s.get("birth")}
    return {n: b["pane"] for n, b in load(BINDINGS, {}).items()
            if isinstance(b, dict) and (b.get("pane"), b.get("birth")) in live}


def archive(root: Path) -> Path:
    """Where archived folders go: a real folder of scratch, never a link planted out of it.
    Reading it is checked, then read, as every live folder is (read, _item): a link swapped
    in between could only come from a process writing to scratch, which runs as the user and
    reads those files anyway. What can't be undone is guarded harder: act works on opened
    folders, so no swap can take a move or a delete out of scratch."""
    path = root / scratch_markdown.ARCHIVE
    if path.is_symlink() or (os.path.lexists(path) and not path.is_dir()):
        raise PermissionError(f"{path} is not a folder of scratch")
    return path


def act(root: Path, action: str, names: list[str]) -> list[str]:
    """Archive, unarchive or delete these folders, returning those done. A name is only
    ever a folder directly in scratch (or its archive): anything else (a path, a dot name,
    a link) fails the whole request. Delete only empties the archive, so nothing is lost
    in one step; a folder whose name is taken where it goes is left where it is. All of it
    works on scratch and its archive as opened, never their paths again, so a link swapped
    in meanwhile (for `.archive`, say) can't take a move or a delete out of scratch."""
    if not all(map(folder_name, names)):
        raise ValueError("a name is one folder of scratch")
    with _ACT:  # overlapping batches (a Delete and a Restore) never share a folder midway
        done = _act(root, action, names)
    if action != "delete" and done:
        _notify_index(root, done)
    return done


def _act(root: Path, action: str, names: list[str]) -> list[str]:
    archive_dir = scratch_markdown.ARCHIVE
    top = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if action == "archive":
            with suppress(FileExistsError):
                os.mkdir(archive_dir, dir_fd=top)
        try:
            shelf = os.open(archive_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=top)
        except FileNotFoundError:
            return []  # nothing archived yet
        except OSError as e:  # a link (ELOOP) or a file
            raise PermissionError(f"{archive_dir} is not a folder of scratch") from e
        try:
            src, dst = (top, shelf) if action == "archive" else (shelf, top)
            done = []
            for name in dict.fromkeys(names):
                try:  # one folder failing (changed under it) leaves the rest of the batch done
                    if _move(name, src, dst, action):
                        done.append(name)
                except OSError as e:
                    logger.warning("scratch: could not %s %s: %s", action, name, e)
            return done
        finally:
            os.close(shelf)
    finally:
        os.close(top)


def _move(name: str, src: int, dst: int, action: str) -> bool:
    """One folder of `act`, between the folders open as `src` and `dst`. A move never
    replaces what is there, even a folder an agent makes that instant (renameat2's
    RENAME_NOREPLACE; where libc lacks it, the name is checked just before)."""
    try:  # the entry itself, never what a link points at
        if not stat.S_ISDIR(os.stat(name, dir_fd=src, follow_symlinks=False).st_mode):
            return False
    except FileNotFoundError:
        return False
    if action == "delete":
        shutil.rmtree(name, dir_fd=src)
        return True
    folder = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=src)
    try:  # never from under a maker changing it (locked): left where it is, to try again
        try:
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        was, now = os.fstat(folder), os.stat(name, dir_fd=src, follow_symlinks=False)
        return (was.st_dev, was.st_ino) == (now.st_dev, now.st_ino) and _rename(name, src, dst)
    finally:
        os.close(folder)


def _rename(name: str, src: int, dst: int) -> bool:
    raw = os.fsencode(name)
    if _RENAMEAT2:
        if _RENAMEAT2(src, raw, dst, raw, 1) == 0:  # 1: RENAME_NOREPLACE
            return True
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            return False  # its name is taken there
        if err not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(err, os.strerror(err), name)
    try:  # without renameat2 (or on a filesystem that refuses it)
        os.stat(name, dir_fd=dst, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(name, name, src_dir_fd=src, dst_dir_fd=dst)
        return True
    return False


_RENAMEAT2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)


def listing(root: Path, *, archived: bool = False) -> list[dict]:
    """The gallery's folders, or the archive's."""
    return items(archive(root)) if archived else items(root)


def tag(listed: list[dict], states: list[dict] = ()) -> str:
    """What the open gallery compares to see that it changed: a folder came, went or
    changed (its page too, say renamed to its index), its thumbnail, title or description
    landed, its author was found or not, an update began or ended, a page was moved to a pane
    (bind), or a page in progress or being updated stopped (by `states`, the panes: its agent's
    pane closed or went quiet, or it got too old), or may have started again. Only that:
    working and quiet look the same. In no particular order, as the gallery sorts after
    listing."""
    panes = {s.get("pane_id"): s for s in states}
    return str(hash((*sorted((i["name"], i["href"], i["updated"], i["pending"], i["thumb"],
                              i["title"], i["description"], i["updating"], i["publish"],
                              i["publish_failed"], i["session_id"] or i["missed"])
                             for i in listed),
                     json.dumps(load(BINDINGS, {}), sort_keys=True),
                     # and its meta.json rewritten (another agent took it over) or its pane back
                     *sorted((i["name"], i["named"], _coming(i, panes) == "stopped",
                              bool(_open(i, panes)))
                             for i in listed if i["pending"] or i["updating"]))))


def _coming(i: dict, panes: dict) -> str:
    """A page in progress's progress: as its card last read it (resolve), else by meta.json."""
    pane, birth, named = (_BASIS.get((i["name"], i["inode"]))
                          or _basis(panes, _open(i, panes), i["pane"]))
    now = panes.get(pane)  # that pane, not another under its recycled id
    return progress(now if now and now.get("birth") == birth else None, named, i["since"])


def drawn_from(listed: list[dict], states: list[dict], shown=()) -> int:
    """What the kept gallery is drawn from, to draw it again only on a change: every card,
    each page in progress's progress, the panes its cards link (`shown`), and the five
    minutes within which what none of them says (a writer found, a failed shot) shows."""
    panes = {s.get("pane_id"): s for s in states}
    return hash((tag(listed, states), json.dumps(listed, sort_keys=True, default=str),
                 int(time.time() // 300), *((i["name"], _coming(i, panes)) for i in listed
                                            if i["pending"] or i["updating"]),
                 *(tuple(map(s.get, ("pane_id", "birth", "tool", "session", "title", "label",
                                     "window_name")))
                   for s in states if s.get("pane_id") in shown)))


def prepare(listed: list[dict]) -> list[dict]:
    """Sort `listed` newest-updated first and fill in any cached author lookups (_due)."""
    listed.sort(key=lambda i: -i["updated"])
    _due(listed)  # the authors found, for tag
    return listed


def items(root: Path, *, fresh: bool = False) -> list[dict]:
    """Every folder of scratch, most recently updated first."""
    if (not fresh and (idx := _active_index(root)) is not None
            and (listed := idx.try_listing()) is not None):
        return listed
    if not root.is_dir():  # an archive not made yet
        return []
    files = _files(root, root)
    return prepare([i for f in root.iterdir() if (i := read(root, f, files[f.name]))])


def changes(root: Path) -> dict[str, float]:
    """When each folder of scratch last changed (_newest), gone or unreadable ones left out.
    One level only: cheap enough for every scan (push.reread)."""
    out = {}
    with suppress(OSError):  # no scratch: nothing changed
        for d in os.scandir(root):
            with suppress(OSError):  # gone mid-scan
                if not d.name.startswith(".") and d.is_dir(follow_symlinks=False):
                    out[d.name] = _newest(d.path) or 0.0
    return out


def _newest(folder: str | Path) -> float | None:
    """The time of the newest entry at a folder's top (its page, meta.json, a folder of its
    assets): its thumbnail aside (made after, no edit), nor anything hidden; None for none."""
    times = []
    for e in os.scandir(folder):
        if not e.name.startswith(".") and e.name != "thumb.webp":
            with suppress(OSError):  # gone meanwhile
                times.append(e.stat(follow_symlinks=False).st_mtime)
    return max(times, default=None)


def folder_newest(folder: str | Path) -> float:
    """Newest non-hidden, non-thumbnail entry mtime in `folder` (`0.0` if empty/gone)."""
    with suppress(OSError):
        return _newest(folder) or 0.0
    return 0.0


def opened(root: Path, visits: list[tuple[str, float]], n: int,
           states: list[dict] = (), *, changed: dict[str, float] | None = None,
           card=None) -> list[dict]:
    """The first `n` folders of scratch by when each was last opened (`visits`, (name,
    when)) or changed (changes): the title and link the gallery gives each, whether its page
    is still in progress or being updated (not stopped), and that time. A ScratchIndex gives
    its own `changed` (as changes) and `card` (a folder's, by name)."""
    changed = changes(root) if changed is None else changed
    card = card or (lambda name: read(root, root / name))
    seen = dict(visits)
    at = {name: max(when, seen.get(name, 0)) for name, when in changed.items()}
    found = list(islice(((item, t) for name, t in sorted(at.items(), key=lambda a: -a[1])
                         if (item := card(name))), n))
    _progress([i for i, _ in found], states)
    return [_link(i, t) for i, t in found]


def _link(i: dict, at: float) -> dict:
    """A page as the app links it: its title and link, `at`, whether it is still being made,
    and what its update mark says, a new page's too, while it is (not stopped)."""
    live = i.get("state") != "stopped"  # unresolved: not stopped
    return {"title": i["title"], "href": i["href"], "at": at,
            "pending": i["pending"] and live, "updating": i["revising"] if live else ""}


def named(root: Path, name: str, *, fresh: bool = False) -> dict | None:
    """The card of the folder of scratch called `name`, None for any name that is not one
    folder directly in it (a path, absolute or climbing out)."""
    return read(root, root / name, fresh=fresh) if name and Path(name).name == name else None


def maker(root: Path, name: str, states: list[dict],
          pane_of=lambda _entry: None, owner=lambda _item: None) -> dict | None:
    """The open pane (its state) where the scratch viewer's composer sends for folder `name`:
    the one it was moved to, else the pane its writer session runs in now, found by session
    id (resolve). A pane id alone is never a target: tmux deals ids out again after a
    restart, and a Codex daemon hands its own to every session it serves. No writer found
    in a pane, its `owner` (a side-by-side run's agent, side_by_side.owner) if any, else no
    target: the viewer offers the pane chooser."""
    def folder() -> int | None:  # which folder has the name now
        with suppress(OSError):
            return (root / name).stat().st_ino
        return None
    # From disk (the index may still hold one since replaced), and only while one folder
    # has the name, from before its meta.json is read until after the writer's lookup.
    first = folder_name(name) and folder()
    if not (first and (item := named(root, name, fresh=True)) and item["inode"] == first):
        return None
    # waits for the author's search: a message must not go to the wrong agent
    pane = _target(item, resolve([item], states, [], pane_of, wait=True), owner)
    return pane if folder() == first else None


def _target(i: dict, panes: dict, owner) -> dict | None:
    """The open pane (its state) a resolved page belongs to: its writer's, found by session
    id, else its `owner`'s (maker)."""
    return panes.get(i["pane"]) if i["sure"] else owner(i)


def _under(i: dict, panes: dict, owner) -> str | None:
    """The pane a resolved page is listed under, in that pane's Links and the gallery it opens
    (?pane=): the one its viewer sends to, else the pane named while it stands."""
    return (_target(i, panes, owner) or {}).get("pane_id") or i["pane"]


def writer(root: Path, name: str) -> str | None:
    """The conversation folder `name` was last found to be from (resolve): meta.json's, else
    the one a search of the transcripts found, as an update's reviser only ever is."""
    item = named(root, name)
    return item and (item["session_id"] or _found.get(_key(item)))


def about(root: Path, name: str) -> str | None:
    """What a message sent from the scratch viewer opens with, so its agent knows the page:
    one line naming the folder. None for no folder of scratch, or one whose name a shell
    would read specially (the pane may be a shell)."""
    if not (re.fullmatch(r"[\w.-]+", name) and named(root, name)):
        return None
    return f"Re scratch {name}: "


def _key(i: dict) -> tuple:
    """The writing an author is searched for: a page made again in its folder (Catch up, a
    fresh conversation each run) is dated anew, and has a writer of its own."""
    return (i["name"], i["inode"], i["stamped"], (i["updating"] or i["anew"]) and i["since"],
            i["found"][2])  # a pane named meanwhile is another claim: not this search's answer


def _due(todo: list[dict]) -> list[dict]:
    """Those of `todo` whose author is still to be searched for, the authors already found
    filled in. Searched once, then again only while young: an old miss's retry grepped weeks
    of transcripts for seconds, every _RETRY."""
    now = time.time()
    for i in todo:  # never a page whose author is no agent: one found before it said so
        i["session_id"] = i["session_id"] or (None if i["outside"] else _found.get(_key(i)))
        i["missed"] = _key(i) in _missed  # as the card is drawn, for tag: a search may end since
    return [i for i in todo if not i["session_id"] and not i["outside"] and (
        (key := _key(i)) not in _missed
        or (now - _missed[key] > _RETRY and now - max(i["since"], i["named"]) < _FRESH))]


def _writers(todo: list[dict], pane_of, *, wait: bool) -> set[str]:
    """Fill in each item's missing `session_id`, searching the transcripts for it: in the
    background unless `wait`, for a later load to show (pane_of: _search). The search takes
    seconds on an idle machine and a minute on a busy one, and a page held for it was blank
    that long. Returns the names nothing is known of yet, their first search still to answer."""
    if not (due := _due(todo) + [i for i in todo if _unpaired(i)]):
        return set()
    if wait:
        _search(due, pane_of)
        return set()
    first = {i["name"] for i in due if not i["session_id"] and _key(i) not in _missed}
    with _QUEUE:
        idle = not _queued
        for i in due:  # copies: the caller goes on reading its own
            _queued.setdefault(_key(i), dict(i))
    if idle:
        threading.Thread(target=_work, args=(pane_of,), daemon=True, name=SEARCHER).start()
    return first


def _work(pane_of) -> None:
    """Search for the folders queued, those that came meanwhile together in the next search.
    One of a name at a time: an archived folder and a new one can share theirs, and a search
    answers by name."""
    while True:
        with _QUEUE:
            todo = dict({i["name"]: (key, i) for key, i in _queued.items()}.values())
        try:
            _search(list(todo.values()), pane_of)
        except Exception:  # the next load asks again
            logger.warning("scratch: author search failed", exc_info=True)
        with _QUEUE:
            for key in todo:
                del _queued[key]
            if not _queued:
                return


def _search(todo: list[dict], pane_of) -> None:
    """Search the transcripts for each item's author, saving the one found with the pane it was
    found for (an update's reviser is kept only in memory): of the sessions at work from when
    the folder appeared (or meta.json named another pane) until meta.json last named its pane,
    as one that takes a page on does: the one running in the pane its meta.json names while
    that pane is open (`pane_of` an entry, resolve), else the latest started that runs in no
    other pane, else none yet (a miss, retried): one running elsewhere only talked of it,
    and the page's own may not be indexed yet."""
    with _LOCK:  # a second search waits for the first's answers instead of repeating it
        for i in filter(_unpaired, todo):
            _save(i, i["found"][0])
        if not (due := _due(todo)):
            return
        now = time.time()
        if now - _reconciled[0] > _RETRY:  # a running session's entry can be days old
            agent_history.reconcile()
            _reconciled[0] = now
        claims, daemons, panes = {i["name"]: i["pane"] for i in due}, daemon_panes(), {}
        def pick(name: str, roots: list[dict]) -> dict | None:
            # Only a session that wrote into the folder, itself or by a subagent: one that
            # only linked to it never made it. Then the pane named, if open, says which.
            if not (roots := [r for r in roots if r.get("wrote")]) or not (pane := claims[name]):
                return roots[0] if roots else None
            # A Codex session names the pane that started its app server, whatever runs there
            # now: the latest started claims the pane named, and only Codex claims a daemon's.
            # Any other session only by running in the pane named, or nowhere.
            if roots[0].get("harness") == "codex" or pane in daemons:
                return next((r for r in roots if r.get("harness") == "codex"), None)
            if ask := [r["session_id"] for r in roots if r["session_id"] not in panes]:
                if (live := agent_history.get_many(ask)) is None:  # can't tell: ask again later
                    return None
                for sid in ask:  # "?": running where no pane of ours shows it. One its
                    e = live.get(sid) or {}  # harness can't tell (Freehand) may have ended
                    panes[sid] = e and (pane_of(e) or "?" if e.get("running") else None)
            return next((r for r in roots if panes[r["session_id"]] == pane),
                        next((r for r in roots if not panes[r["session_id"]]), None))
        hits = agent_history.writers(
            _MENTION, {i["name"]: tuple(sorted((i["since"], i["named"]))) for i in due},
            pick=pick)
        for i in due:
            if hit := hits.get(i["name"]):
                i["session_id"] = _found[_key(i)] = hit["session_id"]
                if not i["updating"]:  # not into a folder rebuilt, or a run begun, meanwhile
                    _save(i, i["session_id"])
            else:
                _missed[_key(i)] = now


def _reown(listed: list[dict]) -> None:
    """Give a page whose saved author, found by an earlier search, is a subagent to its
    top-level session, in meta.json too. An author is looked up until that session
    is in the index."""
    def own(current: dict) -> dict | None:  # never over one an agent wrote itself
        made = current.get("generated")
        if current.get("agent_session") != was or "agent_session" not in (
                made if isinstance(made, list) else ()):
            return None
        return {**current, "agent_session": root}

    saved = [i for i in listed if i["session_id"]]
    if new := sorted({i["session_id"] for i in saved} - _roots.keys()):
        _roots.update(agent_history.roots(new))
    for i in saved:
        was, root = i["session_id"], _roots.get(i["session_id"], i["session_id"])
        if root != was and rewrite(i["folder"] / "meta.json", i["folder"].parent, own, i["inode"]):
            i["session_id"] = root


def _unpaired(i: dict) -> bool:
    """An author saved before the pane it was found for was (agent_for_pane): noted as the
    pane named now, in the background (_search), as the gallery never waits on a lock."""
    saved, at, pane = i["found"]
    return bool(saved and pane and not at and not i["updating"])


def _save(i: dict, session: str) -> None:
    """Note in i's meta.json its writer `session` and the pane named, which it was found
    for: both or neither, and only over the ones read with it (a page taken on since)."""
    def pair(current: dict) -> dict | None:
        keys = ("agent_session", "agent_for_pane", "pane")
        if tuple(v.strip() if isinstance(v := current.get(k), str) and v.strip() else None
                 for k in keys) != i["found"] or when(
                current.get("created")) != i["stamped"]:
            return None  # rewritten, or made again, meanwhile: the next look reads it again
        return _generated(current, {"agent_session": session, "agent_for_pane": i["found"][2]}
                          if i["found"][2] else {"agent_session": session})
    rewrite(i["folder"] / "meta.json", i["folder"].parent, pair, i["inode"])


def replace(path: Path, root: Path, write, *, exclusive: bool = False) -> None:
    """Write `path` whole or not at all, never through a symlink planted at its name, and
    only while its folder is still really in scratch: it may have been swapped for a
    symlink out since it was listed. `exclusive` never over a file there by then
    (FileExistsError): one an agent wrote meanwhile is kept."""
    if not inside(path.parent, root):
        raise PermissionError(f"{path.parent} is no longer in scratch")
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    write(tmp)
    if not exclusive:
        tmp.replace(path)
        return
    try:
        os.link(tmp, path)
    finally:
        tmp.unlink()


def annotate(meta: Path, root: Path, field: str, value: str, inode: int = 0,
             was: str | None = None, item: dict | None = None) -> bool:
    """Add a field tmux-rc worked out to meta.json, listed in its "generated". Never over
    one already there, but for `was`: the value it was read with, out of date since. With
    `item`, only while the page is dated as it was listed: made again, it has another writer."""
    def add(current: dict) -> dict | None:
        if item and when((_meta(meta.parent) or {}).get("created")) != item["stamped"]:
            return None
        if str(current.get(field) or "").strip() and current.get(field) != was:
            return None
        return _generated(current, {field: value})
    return rewrite(meta, root, add, inode)


def _generated(current: dict, fields: dict) -> dict:
    """meta.json with `fields` set and listed in its "generated"."""
    made = current.get("generated")
    made = [g for g in made if isinstance(g, str)] if isinstance(made, list) else []
    return {**current, **fields, "generated": [*dict.fromkeys([*made, *fields])]}


@contextlib.contextmanager
def locked(folder: Path):
    """One meta.json read-modify-write in `folder` at a time, across processes too (the
    daemon's Publish and Unpublish, a producer regenerating its page): a lock on the folder,
    whose descriptor it yields, to change that very folder whatever its path names since."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def rewrite(meta: Path, root: Path, change, inode: int = 0) -> bool:
    """Replace meta.json with `change` of what it holds ({} for none; None changes
    nothing), keeping the file's time. Never into a meta.json that is unreadable or a
    symlink: those are the agent's to fix. With `inode`, only while its folder is still
    that one."""
    try:
        with _META, locked(meta.parent):
            if inode and meta.parent.stat().st_ino != inode:
                return False
            fresh = not os.path.lexists(meta)
            was = None if fresh else meta.stat(follow_symlinks=False)
            newest = _newest(meta.parent) if fresh else None  # read before anything is staged
            current = {} if fresh else None if meta.is_symlink() else json.loads(
                meta.read_text())
            if not isinstance(current, dict) or (data := change(current)) is None:
                return False
            text = json.dumps(data, indent=1) + "\n"

            def write(tmp: Path) -> None:  # keeping the agent's time: when it named its pane
                tmp.write_text(text)
                if was:
                    os.utime(tmp, ns=(was.st_atime_ns, was.st_mtime_ns))
                elif newest is not None:  # one made here dates from its page: no edit for
                    os.utime(tmp, (newest, newest))  # Recent scratch (changes)
            replace(meta, root, write, exclusive=fresh)
    except (OSError, ValueError):
        return False
    if meta.parent.parent == root:
        _notify_index(root, (meta.parent.name,))
    return True


def daemon_panes() -> set[str]:
    """The panes the running Codex app-server daemons were started from: the TMUX_PANE
    they inherited, which every Codex session's tool calls report as their own. Only a
    daemon started under this tmux server counts (the server pid in its TMUX), since pane
    ids repeat across servers, or under one gone since: a tmux restart deals its pane id to
    some pane of this server, which that daemon's sessions go on naming. Read afresh at
    most every DAEMONS seconds: walking /proc takes tens of ms, and every card, overview
    and viewer bar resolves."""
    if time.monotonic() - _daemons[0] > DAEMONS:
        found, server = set(), tmux.server_uid().rpartition(":")[2]
        with suppress(OSError):  # no /proc: no daemon to know of
            for pid in (p for p in os.listdir("/proc") if p.isdigit()):
                # The subcommand, as Codex spawns it: a client's prompt may say app-server too.
                if (tmux.proc_read(pid, "comm").strip() != "codex"
                        or tmux.proc_read(pid, "cmdline").split("\0")[1:2] != ["app-server"]):
                    continue
                env = dict(kv.partition("=")[::2]
                           for kv in tmux.proc_read(pid, "environ").split("\0"))
                started = env.get("TMUX", "").rsplit(",", 2)[1:2]  # socket,pid,session
                if env.get("TMUX_PANE") and started and started[0].isdigit() and (
                        started == [server] or _gone(started[0], pid)):
                    found.add(env["TMUX_PANE"])
        _daemons[:] = [time.monotonic(), found]
    return _daemons[1]


def _gone(server: str, daemon: str) -> bool:
    """Whether the tmux server `daemon` was started under has exited: no process at its
    pid, a zombie not reaped yet, another program, or a server younger than the daemon."""
    if not (born := tmux.proc_stat(daemon)[19:20]):  # the daemon exited meanwhile: no word
        return False
    stat = tmux.proc_stat(server)
    return (len(stat) < 20 or stat[0] == "Z" or int(stat[19]) > int(born[0])
            or not tmux.proc_read(server, "comm").startswith("tmux"))


def server_of(pane: dict) -> str | None:
    """The pane's tmux server as one process, as restore.identity() names one: this boot,
    its pid and its start (the pane program's parent, as a server always is), since a pid
    and its start repeat across boots and machines. None unreadable."""
    stat = tmux.proc_stat(pane["birth"]) if pane.get("birth") else []
    server = tmux.proc_stat(stat[1]) if len(stat) >= 20 else []
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f"{f.read().strip()}:{stat[1]}:{server[19]}" if len(server) >= 20 else None
    except OSError:
        return None


def made_in(pane: dict, created: float, server: str | None = None) -> bool:
    """Whether the pane was already open when the folder appeared (unknown counts as yes):
    its process older than the folder, or its tmux server the one meta.json recorded the
    pane under (`server`, noted by _open). A server never reuses a %N, so a pane whose
    program restarted since (respawn-pane, a resume) is still that pane, though younger
    than the folder. Across a server restart, or on a page imported from another machine,
    the id may name some other pane, and only the pane's own age can say."""
    stat = tmux.proc_stat(pane["birth"]) if pane.get("birth") else []
    return (len(stat) < 20 or tmux.started_at(stat[19]) <= created + 60
            or (server is not None and server == server_of(pane)))


def where(pane: dict) -> str:
    """Where a pane is, "session:name", named as the phone's own heading names it
    (pane-model.js paneName): the agent's title for its work, else tmux's label for the
    window. The window name alone is tmux's default ("Codex") for most agent panes; the
    label of an unnamed window already says the session ("dev:4")."""
    name = pane.get("title") or pane.get("label") or pane.get("window_name") or pane.get("pane_id")
    return name if name.startswith(f"{pane.get('session')}:") else f"{pane.get('session')}:{name}"


def _author(i: dict, tool: str | None, acct: dict) -> None:
    """The agent, its account and that account's chip colour, and `who` reading them as
    "claude · Work"; the account left out when it only repeats the agent ("Codex")."""
    account = acct.get("name")
    if account and account.lower() == (tool or "").lower():
        account = None
    i["tool"], i["account"], i["color"] = tool, account, acct.get("color")
    i["who"] = " · ".join(filter(None, (tool, account))) or "unknown"


def progress(pane: dict | None, named: str | None, created: float) -> str:
    """How a pending folder's page, or an update to one, is coming along (a STATES key),
    from the pane `named` in
    its meta.json, `pane` while that is still open: working while it runs or waits on its
    tools or subagents; quiet while it idles, which in the pane of a session whose subagent
    builds the page is not the end; stopped once it is gone, quiet for STALL, or STUCK
    after `created` (its agent busy since on other work). With no pane named, working
    until STALL after `created`."""
    if (named and not pane) or time.time() - created > STUCK:
        return "stopped"
    if pane and (pane.get("activity") in ("running", "compacting") or pane.get("agents")
                 or pane.get("waiting_on") == "external"):
        return "working"
    if time.time() - max(created, (pane or {}).get("state_since") or 0) > STALL:
        return "stopped"
    return "quiet" if pane else "working"


def _progress(listed: list[dict], states: list[dict]) -> dict:
    """Each item's `state` (progress, read while one is pending), and its `pane` while that
    pane is still open. Returns the panes by id."""
    panes = {s.get("pane_id"): s for s in states}
    for i in listed:
        pane = _open(i, panes)
        _read(i, panes, pane, i["pane"])
        i["pane"] = pane
    return panes


def _open(i: dict, panes: dict) -> str | None:
    """The pane i's meta.json names, while it is open and still that pane: an id from
    before a tmux restart names some other pane now."""
    if not (pane := panes.get(i["pane"])):
        return None
    if made_in(pane, i["named"]):  # its own: its server noted, for after a respawn makes it
        if (server := server_of(pane)) not in (None, i["server"]):  # young (made_in)
            annotate(i["folder"] / "meta.json", i["folder"].parent, "server", server,
                     i["inode"], was=i["server"])
        return i["pane"]
    return i["pane"] if made_in(pane, i["named"], i["server"]) else None


def _basis(panes: dict, pane: str | None, named: str | None) -> tuple:
    """What a state is read from: `pane` (open, or None) as it is now, and the pane its
    writer was `named` in."""
    return pane, (panes.get(pane) or {}).get("birth"), named


def _read(i: dict, panes: dict, pane: str | None, named: str | None) -> None:
    """i's `state` by `pane` and `named` (_basis), kept with it for resolve to note."""
    i["basis"] = _basis(panes, pane, named)
    i["state"] = progress(panes.get(pane), named, i["since"])


def _locate(ids: list[str], pane_of) -> dict[str, tuple[dict, str | None] | None]:
    """{session: (its agent-history entry, the pane it is in)}, None for one it can't give."""
    found = agent_history.get_many(ids) or {} if ids else {}
    return {sid: (found[sid], pane_of(found[sid])) if sid in found else None for sid in ids}


def resolve(listed: list[dict], states: list[dict], profiles: list[dict],
            pane_of=lambda _entry: None, *, wait: bool = False, known: dict | None = None) -> dict:
    """Who made each item: `who` (agent and account), `where` (session:pane name, or the
    agent session's title), `pane` when that pane is still open (the one it was moved to,
    bind), whether that pane is `sure`, and `state` (progress), which only a pending one
    shows. Returns the panes by id. An author not known yet is searched for in the
    background, for the next load, unless `wait` (_writers). `known` is what _locate already
    said of the sessions to ask about: no other is asked for (one found since joins at the
    next load)."""
    panes = _progress(listed, states)
    # Codex runs every session's tool calls through one app-server daemon, forked by the
    # first Codex pane with its TMUX_PANE, so a meta.json Codex wrote names that pane
    # whichever session wrote it: the transcript says which, the named pane failing that.
    # The daemon outlives that first session, so its pane may run anything now (Claude, a
    # shell): it is the daemon's TMUX_PANE that is distrusted, as well as any Codex pane
    # (a daemon on another CODEX_HOME may have exited since its sessions wrote).
    daemons = daemon_panes()
    sure = {p for p, s in panes.items() if s.get("tool") != "codex" and p not in daemons}
    # Every page is its writer session's, wherever that session runs now: a pane id is only
    # a hint, as a tmux restart deals the old ids out to other panes, and an agent can write
    # one it noted before the restart (a subagent resumed days later). The named pane stands
    # only while nobody can say where the writer is.
    account = {p: a for a in profiles for p in a.get("panes", [])}
    _reown(listed)
    searching = _writers(listed, pane_of, wait=wait)
    for i in listed:  # a writer found since `known` was asked waits, as one still searched for
        if known is not None and i["session_id"] and i["session_id"] not in known:
            i["session_id"] = None
            searching.add(i["name"])
    ids = sorted({i["session_id"] for i in listed if i["session_id"]})
    if known is None:
        known = _locate(ids, pane_of)
    running = {sid: hit[0] for sid, hit in known.items() if hit}
    live = dict(running)  # each a liveness scan's word, which side_by_side.owner reuses
    open_in = {sid: hit[1] for sid, hit in known.items() if hit}
    if missing := [sid for sid in ids if sid not in running]:  # no binary, or a subagent
        running = {**agent_history.indexed(missing), **running}  # the index still says who
    moves = bound(states)
    for i in listed:
        s, i["writer"] = running.get(i["session_id"]) or {}, live.get(i["session_id"])
        # The writer's pane, if open; else the pane named, which stands when nobody can say
        # where the writer is: only the index knows it (no binary, a subagent), or the
        # process scan failed (`running_unknown`). A pending card follows its writer; one
        # found but gone from every pane has stopped, however recent the folder; one alive
        # that no pane shows (Codex without `session-id` in its status bar) works on by time.
        # A daemon's pane never stands for a writer found: it names whoever started Codex.
        # Nor does an unsure pane while its writer is first searched for: it may be another's.
        unknown = i["name"] in searching and i["pane"] not in sure
        stand = None if unknown or (s and i["pane"] in daemons) else i["pane"]
        # A writer alive in no pane found (a lookup that missed) leaves a sure pane named
        # standing, as a link only: no reply goes there, and progress reads as for no pane.
        missed = (s.get("running") and not open_in.get(s["session_id"]) and i["pane"] in sure
                  and i["name"] not in moves)  # a pane the page was moved to stands as chosen
        located = s.get("session_id") in open_in and not s.get("running_unknown") and not missed
        at = open_in[s["session_id"]] if located else stand
        i["sure"] = bool(at) and located  # its writer's pane, found by session id
        if moved := moves.get(i["name"]):
            at, i["sure"] = moved, True
        if at != i["pane"] or unknown:  # unknown: not stopped because the pane named closed
            named = at or (None if unknown or s.get("running") else i["pane"])
            i["pane"] = at
            _read(i, panes, at, named)
        if missed:
            _read(i, panes, None, None)
        if (pane := panes.get(i["pane"])) is not None:
            if s and not missed:  # its session, found in a new pane: its page comes along
                _read(i, panes, i["pane"], i["pane"])
            _author(i, pane.get("tool"), account.get(i["pane"]) or {})
            i["where"] = where(pane)
            continue
        source = s.get("source") or ""
        acct = next((a for a in profiles if source.startswith(a.get("dir", "") + "/")), {})
        i["pane"] = None
        _author(i, s.get("harness"), acct)
        i["where"] = s.get("title") or ""
    # Noted only now, as each card reads: a _progress alone (opened's) knows less.
    _BASIS.update({(i["name"], i["inode"]): i["basis"] for i in listed})
    return panes


@functools.lru_cache(maxsize=4096)
def _claims(folder: str, _mtime: int, _inode: int) -> dict:
    """Keyed on its inode too: an author noted (rewrite) keeps meta.json's mtime."""
    meta = _meta(Path(folder)) or {}
    return {"name": Path(folder).name, "pane": meta.get("pane"), "server": meta.get("server"),
            "created": when(meta.get("created")), "session": meta.get("agent_session"),
            "updating": bool(meta.get("updating"))}


def stopped(i: dict, states: list[dict]) -> bool:
    """Whether a page in progress never will land, by the panes as they are (progress)."""
    if i["pending"]:
        _progress([i], states)
    return i.get("state") == "stopped"


def makers(root: Path) -> list[dict]:
    """Every folder with what its meta.json says made it (nothing, with none), each read again
    only once rewritten: for a look at all of them as often as a pane's state changes."""
    found = []
    for d in os.scandir(root):
        if d.name.startswith("."):  # never a page (read), and its files may be many
            continue
        with suppress(OSError):
            try:
                meta = os.stat(f"{d.path}/meta.json")
            except OSError:  # a page with no meta.json, or a link loop, claims nothing (made_by)
                if not d.is_dir(follow_symlinks=False):
                    continue
                # Uncached: one written since the stat is not kept for the folder rebuilt bare.
                claims = _claims.__wrapped__(d.path, 0, 0)
            else:
                claims = _claims(d.path, meta.st_mtime_ns, meta.st_ino)
            found.append(claims | {"inode": d.inode()})
    return found


def _read_all(root: Path, names) -> list[dict]:
    """The items of these folders: from memory, else one find for them all."""
    if not names or _active_index(root) is not None:
        return list(filter(None, (read(root, root / n) for n in names)))
    files = _files(root, *(root / n for n in names))
    return list(filter(None, (read(root, root / n, files.get(n, [])) for n in names)))


def made_by(root: Path, pane: str, states: list[dict], profiles: list[dict],
            pane_of=lambda _entry: None, owner=lambda _item: None) -> list[dict]:
    """The pages this pane's session made, newest first, linked from its overview for as long as
    they exist: matched as the gallery's cards are (resolve), so one made before a restore still
    finds the session in its new pane, and to the pane the viewer sends to (maker, `owner` as for
    it), else the pane named while it stands. Every folder when the watcher holds them in memory;
    else only those that may be its are read (makers): those naming the pane, being updated (its
    reviser is known only in memory), or with no author saved, for resolve to search, then those
    moved to it or whose saved author runs in it. Reading every folder took seconds on a busy
    daemon, and an author search is never waited on: a page it finds joins at the next ask. One
    batched lookup, which can take seconds to fail, asks where every session resolve will use runs:
    each read page's writer as resolve takes it (_writers), and the unread ones' saved authors."""
    idx = _active_index(root)
    if (listed := idx and idx.try_listing()) is not None:
        listed, unread = list(listed), []
    else:
        try:
            claims = makers(root)
        except OSError:  # scratch unmounted or unreadable: none, not a 500
            claims = []
        first = {c["name"] for c in claims
                 if c["pane"] == pane or c["updating"] or not c["session"]}
        listed, unread = _read_all(root, first), [c for c in claims if c["name"] not in first]
    noted = dict(_found)
    known = _locate(sorted(({i["session_id"] or noted.get(_key(i)) for i in listed}
                            | {c["session"] for c in unread}) - {None}), pane_of)
    moved = {n for n, p in bound(states).items() if p == pane}  # after the scan, as resolve
    mine = moved | getattr(owner, "names", set())  # a run's own, whose writer no pane may run
    listed += _read_all(root, {c["name"] for c in unread if c["name"] in mine
                               or (known.get(c["session"]) or (None, None))[1] == pane})
    listed.sort(key=lambda i: (-i["updated"], i["name"]))
    panes = resolve(listed, states, profiles, pane_of, known=known)
    return [thumbed(i) for i in listed if _under(i, panes, owner) == pane]


def _words(i: dict) -> str:
    return " ".join(i.get(k) or "" for k in ("title", "description", "who", "where"))


def searched(listed: list[dict], under: str = "") -> list[dict]:
    """Each page as the app links it, `under` its shelf, with the words its search looks in."""
    return [{**_link(i, i["updated"]), "href": under + i["href"], "words": _words(i)}
            for i in listed]


def thumbed(i: dict) -> dict:
    """A page as the app links it, with its thumbnail if one shows this page (a pending
    folder's is an earlier page's, as on its card), named by when it was shot so a new shot
    is fetched anew."""
    return {**_link(i, i["updated"]),
            "thumb": _thumb(i) if i["thumb"] and not i["pending"] else None}


def _thumb(i: dict) -> str:
    """Its thumbnail's URL, by the shot it is: kept for good (scratch_markdown.Files)."""
    return f'{i.get("under", "")}{quote(i["name"])}/thumb.webp?v={i["thumb"]}'


def page(root: Path, states: list[dict], profiles: list[dict], style: Path,  # noqa: PLR0913
         pane_of=lambda _entry: None, sidecars=lambda _listed: None, docs: str = DOCS,
         *, archived: bool = False, publishing: bool = False,
         listed: list[dict] | None = None, seen: str | None = None,
         owner=lambda _item: None) -> str:
    """The gallery, with `style` the app's stylesheet, `pane_of` the pane a running
    agent-history entry is in (live.running_pane), `sidecars` what queues the missing
    thumbnails and descriptions (scratch_sidecars.queue) and `docs` its documentation;
    `archived`, the archive's instead (an archived page is still served at its link);
    `publishing`, with Publish and Unpublish (scratch_publish.configured); `seen`, the
    open gallery's tag if not tag's; `owner` as for made_by, so the cards a pane's Links
    opens it on are that pane's."""
    listed = listing(root, archived=archived) if listed is None else listed
    sidecars([i for i in listed if not (i["pending"] or archived)])  # nothing to shoot yet
    unresolved = [dict(i) for i in listed]  # as the open gallery's check lists it
    panes = resolve(listed, states, profiles, pane_of)
    for i in listed:
        i["listed"] = _under(i, panes, owner)
    seen = seen or tag(unresolved, states)  # by the panes resolve read each card from
    for i in listed if archived else ():  # its own link: the name may be taken again since
        i["under"] = f"{scratch_markdown.ARCHIVE}/"
        i["href"] = i["under"] + i["href"]
    listed.sort(key=lambda i: not i["pending"] or i["state"] == "stopped")  # in progress: first
    empty = not (listed or archived)  # what scratch is, and how agents come to publish here
    shown = " ".join(c for c, on in (("archived", archived), ("publishing", publishing),
                                     ("empty", empty)) if on)
    out = _PAGE.read_text().replace("/*tokens*/", scratch_markdown.tokens(style)).replace(
        "DOCS_URL", docs).replace("LISTING_TAG", seen).replace("<html>", f'<html class="{shown}">')
    if empty:
        out = out.replace('<section id="empty" hidden>', '<section id="empty">')
    return out.replace("<!--cards-->", "".join(_card(i) for i in listed))


def _chip(i: dict, e: dict) -> str:
    """The agent, then its account as the app's own chip (accounts.js badge); a tap on
    either filters the cards to it."""
    tool = (f'<button type="button" class="who tool">{e["tool"]}</button>' if "tool" in e
            else '<span class="tool">unknown</span>')
    if not i["account"]:  # none, or it only repeats the agent (_author)
        return tool
    return (f'{tool}<button type="button" class="who acct-badge" '
            f'style="--a:var(--acct-{e.get("color", "")})"><i class="acct-dot"></i>'
            f'<span>{e["account"]}</span></button>')


def _where(i: dict, e: dict) -> str:
    """Where it was made, linking that pane while it is open (`e`: i's fields escaped)."""
    return (f'<a href="/m/#pane={quote(i["pane"], safe="")}">{e["where"]}</a>' if i["pane"]
            else e["where"])


def status(i: dict) -> str | None:
    """What a card, a tab and an updating page's bar call a folder's state: a pending one's
    by STATES, "Updating" while its page is revised ("Update stopped" once its agent has),
    None for a page at rest."""
    if i["pending"]:
        return STATES[i["state"]][0]
    if i.get("updating"):
        return "Update stopped" if i["state"] == "stopped" else "Updating"
    return None


def _card(i: dict) -> str:
    e = {k: escape(str(v)) for k, v in i.items() if v is not None}
    label = status(i)
    wait = label if i["pending"] else i.get("shot") == "pending" and "Making a preview…"
    # A pending folder's thumbnail is an earlier page's: its state shows instead, until the
    # page lands and is shot, which the open gallery sees (its tag) and reloads to show.
    thumb = (f'<img src="{_thumb(i)}" alt="" loading="lazy">'
             if i["thumb"] and not i["pending"]
             else f'<span class="{i["state"] if i["pending"] else ""}">{wait}</span>'
             if wait else "No preview") + (  # an update: the page so far, with a badge
        f'<span class="badge {i["state"]}">{label}</span>' if i.get("updating") else "")
    return (f'<article data-q="{escape(_words(i).lower())}" data-name="{e["name"]}"'
            f' data-pane="{e.get("listed") or ""}">'
            f'<a class="thumb" href="{e["href"]}" tabindex="-1" aria-hidden="true">{thumb}</a>'
            f'<h2><a href="{e["href"]}"'
            + (f' aria-label="{e["title"]}: {label}"' if label else "")  # the thumb's
            + f'>{e["title"]}</a></h2>'
            + (f'<p class="desc">{e["description"]}</p>' if i["description"] else "")
            + (f'<p class="pub"><a href="{e["publish"]}" target="_blank" data-icon="globe">'
               f'{e["publish"].split("//", 1)[-1]}</a></p>'
               if str(i["publish"]).startswith(("https://", "http://")) else "")
            + (f'<p class="pub failed" data-icon="alert">Publish failed: {e["publish_failed"]}</p>'
               if i["publish_failed"] else "")
            + f'<p class="by">{_chip(i, e)}'
            f'<span class="where">{_where(i, e)}</span></p>'
            f'<p class="muted"><time data-t="{i["created"]:.0f}"></time>'
            + (f' · updated <time data-t="{i["updated"]:.0f}"></time>'
               if i["updated"] - i["created"] > 60 else "") + "</p></article>")


def placeholder(root: Path, name: str, who) -> str | None:
    """What a pending folder's URL shows until its page lands: what it will be, who is
    making it and what that pane is doing now, reloading itself (the sandbox allows no
    fetch) every 5s, every 30s after ten minutes, and every minute once stopped. None
    for any other folder. Once stopped, it links the pane's pages published since instead of
    what the pane is doing. `who()` gives the panes, their accounts, the stylesheet and,
    optionally, pane_of (as page's); it scans every account, so only a pending folder asks.
    An archived folder answers at ARCHIVE/<name>, and at <name> while that is not taken."""
    i = _at(root, name)
    if not (i and i["pending"]):
        return None
    states, profiles, style, *pane_of = who()
    resolve([i], states, profiles, *pane_of)
    stopped = i["state"] == "stopped"
    e = {k: escape(str(v)) for k, v in i.items() if v is not None}
    headline = next((s.get("headline") for s in states if s.get("pane_id") == i["pane"]), "")
    where = _where(i, e)
    age = int(time.time() - i["created"]) // 60
    web = style.parent.parent
    icon = json.dumps((web / "scratch.svg").read_text())  # drawn on by the page, with tab-icon.js
    fill = {"tokens": scratch_markdown.tokens(style), "title": e["title"], "state": i["state"],
            "label": STATES[i["state"]][0], "icon": icon,
            "draw": (web / "tab-icon.js").read_text(),
            "say": STATES[i["state"]][1], "who": e["who"], "where": where and f" · {where}",
            "desc": f'<p>{e["description"]}</p>' if i["description"] else "",
            "now": _since(root, i, states, profiles, *pane_of) if stopped else
            f'<p class="now">Now: {escape(str(headline))}</p>' if headline else "",
            "ago": f"{age}m" if age < 60 else f"{age // 60}h {age % 60}m",
            "every": 60000 if stopped else 5000 if age < 10 else 30000}
    fill["seen"] = hash(tuple(fill.values()))  # what scratch_markdown.Files compares, as SEEN
    fill["ask"] = _ask(fill["seen"], fill["every"])
    return re.sub(r"\{(\w+)\}", lambda m: str(fill[m[1]]), _PENDING.read_text())


def _since(root: Path, i: dict, *who) -> str:
    """Links to the three newest pages i's pane, while open, published or revised after `i`
    began: matched by writer as the gallery's cards are (resolve, `who` as for it)."""
    listed = items(root) if i["pane"] else []
    resolve(listed, *who)
    newer = [f'<a href="/scratch/{o["href"]}">{escape(o["title"])}</a>' for o in listed
             if o["pane"] == i["pane"] and o["updated"] > i["since"] and not o["pending"]]
    return f'<p>Its newer pages: {", ".join(newer[:3])}</p>' if newer else ""


def _ask(seen, every: int) -> str:
    """The check-then-reload script (scratch_ask.js) of a page showing what hashes to `seen`."""
    script = _ASK.read_text().replace("{seen}", str(seen)).replace("{every}", str(every))
    return f"<script>{script}</script>"


def _at(root: Path, name: str) -> dict | None:
    """The card of the folder a link to `name` answers with: an archived one's at
    ARCHIVE/<name>, and at <name> while that is not taken."""
    under = name.startswith(scratch_markdown.ARCHIVE + "/") or not os.path.lexists(root / name)
    name = name.removeprefix(scratch_markdown.ARCHIVE + "/")
    try:
        base = archive(root) if under else root
    except PermissionError:
        return None
    return read(base, base / name)


def viewed(root: Path, name: str) -> dict | None:
    """The card of the folder the scratch viewer has open, archived as placeholder's: read once
    for all its check answers. None for no folder, or one in progress, whose placeholder
    asks on its own (scratch_ask.js)."""
    i = folder_name(name.removeprefix(scratch_markdown.ARCHIVE + "/")) and _at(root, name)
    return i if i and not i["pending"] else None


def version(i: dict) -> str:
    """What the scratch viewer compares, every few seconds, to see the page open changed on
    disk: its folder (a replacement is new), its page, how many files and the newest, never
    a sidecar."""
    return f'{i["inode"]}:{i["page"].name}:{i["files"]}:{i["updated"]}'


def update(i: dict | None, states: list[dict], pane_of=lambda _entry: None) -> dict | None:
    """The update under way to the page of `i` (a card), for its Markdown bar and the app's
    viewer: its `label` (status), `what` is changing, and whether it has `stopped`. None for
    any other folder. `states` and `pane_of` find its reviser as the gallery does (no
    accounts: it is asked every few seconds). Empty while meta.json is unreadable
    (mid-write): no answer yet."""
    if i and not i["read"]:
        return {}
    if not (i and i["updating"]):
        return None
    resolve([i], states, [], pane_of)
    return {"label": status(i), "what": str(i["updating"]), "stopped": i["state"] == "stopped",
            "updated": i["updated"]}


def bar(root: Path, name: str, *who) -> tuple[str, str] | None:
    """An updating folder's notice on its rendered (Markdown) pages (`who`: update's): the
    tab's label and a thin bar, whose ask (as the placeholder's) reloads the page once the
    update is done or its files change. None for any other folder, ("", "") for no answer yet.
    Archived, as placeholder's."""
    if not (u := update(_at(root, name), *who)):
        return u if u is None else ("", "")
    label, what = u["label"], u["what"]
    return label, (f'<p class="updating{" stopped" * u["stopped"]}" role="status">'
                   f'{label}: {escape(what)} · reloads when done'
                   '<span id="offline" hidden> · Reconnecting…</span></p>'
                   + _ask(hash((label, what, u["updated"])), 60000 if u["stopped"] else 5000))
