"""Publishing a scratch folder beyond this machine (docs/scratch.md): `tmux-rc scratch
publish <folder>` opts it in, writing its published URL into its meta.json as "publish",
and copies scratch.export's static version of it to the TMUXRC_SCRATCH_PUBLISH prefix,
served at TMUXRC_SCRATCH_PUBLISH_URL. The daemon copies it again each time its page is
ready (push.landed: when it sends Ready or Updated). Only what changed since the last copy
is sent, by a record of what was, so the writer needs no permission to list the bucket.
An index.html at the prefix lists what is published, while anything is."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import math
import mimetypes
import os
import sys
import tempfile
import threading
import time
from html import escape
from pathlib import Path
from urllib.parse import quote

from . import accounts, scratch

logger = logging.getLogger(__name__)


class Gcs:
    """The driver: objects under a gs://bucket/prefix, written through the JSON API as the
    account in TMUXRC_SCRATCH_PUBLISH_KEY: one of its own, never the Vertex classifier's."""

    API = "https://storage.googleapis.com"

    def __init__(self, target: str):
        self.bucket, _, self.prefix = target.removeprefix("gs://").strip("/").partition("/")
        if not (key := os.environ.get("TMUXRC_SCRATCH_PUBLISH_KEY", "").strip()):
            raise SystemExit("set TMUXRC_SCRATCH_PUBLISH_KEY (the publisher's key file)")
        import google.auth  # noqa: PLC0415 - only a publish pays for it
        from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415
        self.http = AuthorizedSession(google.auth.load_credentials_from_file(
            key, scopes=["https://www.googleapis.com/auth/devstorage.read_write"])[0])

    def _name(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def put(self, key: str, path: Path) -> None:
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.http.post(f"{self.API}/upload/storage/v1/b/{self.bucket}/o", data=path.read_bytes(),
                       params={"uploadType": "media", "name": self._name(key)},
                       headers={"Content-Type": kind}, timeout=60).raise_for_status()

    def drop(self, key: str) -> None:
        r = self.http.delete(f"{self.API}/storage/v1/b/{self.bucket}/o/"
                             + quote(self._name(key), safe=""), timeout=60)
        if r.status_code != 404:  # already gone is gone
            r.raise_for_status()


DRIVER = Gcs


def _target() -> tuple[str, str]:
    target, base = (os.environ.get(v, "").strip() for v in
                    ("TMUXRC_SCRATCH_PUBLISH", "TMUXRC_SCRATCH_PUBLISH_URL"))
    if not (target.startswith("gs://") and base):
        raise SystemExit("set TMUXRC_SCRATCH_PUBLISH (gs://bucket/prefix) and "
                           "TMUXRC_SCRATCH_PUBLISH_URL (where that prefix is served)")
    return target.rstrip("/"), base.rstrip("/")


def configured() -> bool:
    try:
        return bool(_target())
    except SystemExit:
        return False


def store() -> Path:
    return accounts.store_path().with_name("published.json")  # {prefix/folder: {file: sha256}}


def _inventory() -> dict:
    """The record, {} before the first copy. One unreadable refuses: it alone finds what is
    hosted, and rewriting it would lose that."""
    try:
        record = json.loads(store().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        record = None
    if not isinstance(record, dict):
        raise SystemExit(f"{store()} is unreadable: fix it, or remove what it lists "
                         "by hand and delete it")
    return record


def hosted(name: str) -> bool:
    """Whether folder `name` has a copy at the target, by the record (not its meta.json)."""
    try:
        return bool(_inventory().get(f"{_target()[0]}/{name}"))
    except SystemExit:  # not configured, or a record that refuses: unpublish says so
        return configured()


def url(name: str) -> str:
    return f"{_target()[1]}/{quote(name)}/"


def _index(root: Path, names: list[str]) -> bytes:
    """The publish root's page: each published folder's title and description, from the
    folder (live or archived) opted in at its URL, else just its name."""
    def card(name: str) -> str:
        i = next((c for at in (root, scratch.archive(root)) if (c := scratch.named(at, name))
                  and c["publish"] == url(name)), {})
        return (f'<li><a href="{quote(name)}/">{escape(i.get("title", name))}</a>'
                f'<p>{escape(i.get("description", ""))}</p></li>')
    return ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-'
            'width, initial-scale=1"><title>Published</title><style>body{max-width:720px;'
            'margin:auto;padding:16px;font:16px/1.5 system-ui,sans-serif}li{margin-bottom:12px}'
            f'p{{margin:0;opacity:.7}}</style><h1>Published</h1><ul>{"".join(map(card, names))}'
            '</ul>').encode()


@contextlib.contextmanager
def _alone():
    """One copy at a time, the CLI's and the daemon's alike: each reads and rewrites the
    record, and exports under the lock, so an older snapshot never lands over a newer one,
    nor its outcome over a newer one's."""
    store().parent.mkdir(parents=True, exist_ok=True)
    with store().with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _sync(root: Path, name: str, web: Path | None) -> bool:
    """Make the copy at the target match the folder's export now (`web` None: nothing),
    sending only what changed, and the index what is then published; whether it did. The
    caller holds _alone()."""
    target = _target()[0]
    held = scratch.locked(root / name) if web and (root / name).is_dir() else (
        contextlib.nullcontext())  # the folder's lock while it is exported: no update starts
    with tempfile.TemporaryDirectory(dir=store().parent) as tmp:  # beside the record: never
        # a /tmp tmpfs, which fills apart from the disk
        with held:  # (stamp) between the check and the export; released before any upload
            # Re-read disk under the folder lock so a cached card never publishes an
            # in-progress revision or a folder unpublished since the last watch batch.
            card = scratch.named(root, name, fresh=True)
            if not (_copyable(card) if web else not (card and card["publish"])):
                return False
            if web:
                scratch.export(root / name, out := Path(tmp) / "folder" / name, web)  # a
                # folder may be named index.html: its export never meets the root's page
        record = _inventory()
        was = record.get(f"{target}/{name}", {})
        now = {f.relative_to(out).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
               for f in (out.rglob("*") if web else ()) if f.is_file()}
        sent = [r for r, digest in now.items() if was.get(r) != digest]
        # whatever may be sent is on record first (as unknown), so a failure midway leaves
        # nothing hosted that unpublish cannot find
        scratch.save(store(), {**record, f"{target}/{name}": {**was, **dict.fromkeys(sent, "")}})
        driver = DRIVER(target)
        for rel in sent:
            driver.put(f"{name}/{rel}", out / rel)
        for rel in was.keys() - now.keys():
            driver.drop(f"{name}/{rel}")
        record[f"{target}/{name}"] = now
        scratch.save(store(), {k: v for k, v in record.items() if v})  # before the index's
        if set(record.get(target, ())) == {"index.html"} and f"{target}/" not in record:
            record[f"{target}/"] = record.pop(target)  # the index's, before it had its own key
        # the index is on record at target/, and a folder at target/name: no name holds "/",
        # so neither is ever another target's, nested in this one or holding it
        names = sorted(n for k, v in record.items() if v and k.startswith(f"{target}/")
                       and scratch.folder_name(n := k.removeprefix(f"{target}/")))
        page = _index(root, names) if names else b""
        digest = hashlib.sha256(page).hexdigest() if page else None
        if not page or (record.get(f"{target}/") or {}).get("index.html") != digest:
            (index := Path(tmp) / "index.html").write_bytes(page)
            if page:
                driver.put("index.html", index)
            else:
                driver.drop("index.html")
            record[f"{target}/"] = {"index.html": digest} if page else {}
        scratch.save(store(), {k: v for k, v in record.items() if v})
    return True


def _indexed(card: dict | None) -> bool:
    return bool(card) and not card["pending"] and card["href"].endswith("/") and not card[
        "page"].is_symlink()  # it has one, which export copies


def _copyable(card: dict | None) -> bool:
    """Opted in, with its index, and not being revised."""
    return _indexed(card) and bool(card["publish"]) and not card["revising"]


def publish(root: Path, name: str, web: Path) -> str:
    """Copy the folder's current version to the target; its URL. Only while it is opted in
    and not being revised: a job queued before an unpublish or an update copies nothing."""
    if not _copyable(card := scratch.named(root, name, fresh=True)):
        raise SystemExit(f"{name} is not published, has no index, or is being updated: it "
                         "is copied once it is ready")
    with _alone():
        try:
            if _sync(root, name, web):
                _failed(root, name, card["inode"], None)
        except (Exception, SystemExit) as e:
            _failed(root, name, card["inode"], str(e)[:300])
            raise
    return url(name)


def _failed(root: Path, name: str, inode: int, why: str | None) -> None:
    """Keep why the last copy failed in meta.json as "publish_failed", for its card: the
    folder copied (`inode`), never one archived or replaced meanwhile, nor unpublished."""
    scratch.rewrite(root / name / "meta.json", root, lambda m: None if m.get(
        "publish_failed") == why or (why and not m.get("publish")) else {
            **_without(m, "publish_failed"), **({"publish_failed": why} if why else {})}, inode)


_WRITER = ("agent_session", "agent_pane")  # scratch.record's, kept through a regeneration


def stamp(meta: Path, fields: dict) -> None:
    """Write meta.json as `fields` for a writer regenerating a folder's page, carrying over
    its opt-in, its failure, any update mark (dropped only once every file of the folder
    is written: finished) and, once it has a page, its recorded writer (scratch.record),
    which a regeneration from another pane must not hand to the reviser. A folder with no
    page yet is a handoff (an orchestrator's pending folder its worker first writes): its
    writer is dropped, so the worker's pane is recorded. Whether it has a page is scratch's
    own call (a report.html published without an index is one). A recorded writer
    ("agent_pane") is saved only once a page lands, so a page pending again (a PDF just
    replaced, an index removed for a moment) keeps it; a searched one is kept so only once
    this daemon saw the page land, as an older tmux-rc saved some into placeholders. Read and
    written under opt()'s lock, so an Unpublish made meanwhile is never undone by a stale read."""
    card = scratch.read(meta.parent.parent, meta.parent, fresh=True)
    with scratch.locked(meta.parent):
        old = scratch.load(meta, {})
        paged = bool(old.get("agent_pane") or (card and (not card["pending"] or (
            card["name"], card["inode"]) in scratch.landed)))
        kept = {k: v for k, v in old.items() if k in (
            "publish", "publish_failed", "updating", *(_WRITER if paged else ()))}
        made = old.get("generated")  # malformed, as annotate reads it: none
        made = [g for g in made if g in _WRITER and g in kept] if isinstance(made, list) else []
        meta.write_text(json.dumps({**kept, **({"generated": made} if made else {}), **fields}))


def finished(meta: Path) -> None:
    """Drop the update mark once every file is written, from meta.json as it is now, under
    opt()'s lock: an Unpublish made meanwhile stays made."""
    with scratch.locked(meta.parent):
        meta.write_text(json.dumps(_without(scratch.load(meta, {}), "updating")))


def _without(meta: dict, *fields: str) -> dict:
    return {k: v for k, v in meta.items() if k not in fields}


def unpublish(root: Path, name: str) -> None:
    with _alone():
        _sync(root, name, None)


def opt(root: Path, name: str, on: bool) -> str:
    """Opt folder `name` in ("publish": its URL, in its meta.json) or out, archived or not;
    that URL. Only a folder with an index is opted in: it is served at name/."""
    there = url(name)
    if why := _refused(root, name, on):
        raise ValueError(why)
    if on and not scratch.rewrite(meta := root / name / "meta.json", root,
                                  lambda m: {**m, "publish": there}):
        raise ValueError(f"{meta} is unreadable")
    for at in () if on else (root, scratch.archive(root)):
        scratch.rewrite(at / name / "meta.json", at, lambda m: _without(
            m, "publish", "publish_failed") if {"publish", "publish_failed"} & m.keys() else None)
        if (scratch.named(at, name, fresh=True) or {}).get("publish"):
            raise ValueError(f"{at / name / 'meta.json'} could not be rewritten")
    return there


def _refused(root: Path, name: str, on: bool) -> str | None:
    if not scratch.folder_name(name) or (on and not _indexed(
            scratch.named(root, name, fresh=True))):
        return f"{name} is not a folder of {root} with an index.html or index.md"
    return None


def act(root: Path, action: str, names: list[str], web: Path, tell) -> list[str]:
    """The gallery's Publish or Unpublish (`action`): each folder opted in or out at once,
    its copy made or removed in the background; none of them if any is refused."""
    publishing = action == "publish"
    listed = {e.name: e.name for at in (root, scratch.archive(root)) if at.is_dir()
              for e in os.scandir(at)}  # each name as scratch lists it, never as sent
    folders = [listed.get(n) for n in names]
    if whys := [w for n, f in zip(names, folders, strict=True) if (
            w := _refused(root, f, publishing) if f else f"{n} is not a folder of {root}")]:
        raise ValueError("; ".join(whys))
    for name in folders:
        opt(root, name, publishing)
        later(lambda n=name: publish(root, n, web) if publishing else unpublish(root, n),
              name, tell)
    return folders


def later(job, name: str, tell) -> None:
    """Run job(), which publishes or unpublishes folder `name`, off the caller's thread: an
    upload never holds up the daemon. A failure is logged and pushed (`tell`)."""
    def run() -> None:
        try:
            job()
        except (Exception, SystemExit) as e:  # a refusal (export's, _target's) is SystemExit
            logger.warning("scratch: publishing %s failed", name, exc_info=True)
            tell({"title": f"Publish failed: {name}"[:100], "body": str(e)[:300],
                  "tag": f"publish:{name}", "url": "/m#view=scratch", "actions": []})
    threading.Thread(target=run, daemon=True, name="scratch-publish").start()


RETRY = (60.0, 3600.0)  # a failed copy's first wait for a retry, doubled to at most this
_retries: dict[str, tuple[float, float]] = {}  # name -> (when to retry, the last wait)
_admit = threading.Lock()


def ready(root: Path, name: str, web: Path, tell) -> None:
    """A folder changed and is whole (push.landed), or its thumbnail landed, or its last copy
    failed: copy it again if it is published and not being revised. A failed one is tried
    again a wait after it failed, or after its last retry finished, the wait doubling each
    time; its failure is not pushed again: the user was told once."""
    if not _copyable(card := scratch.named(root, name, fresh=True)):
        return
    if not card["publish_failed"]:
        _retries.pop(name, None)
        later(lambda: publish(root, name, web), name, tell)
        return
    with _admit:  # the scan and the thumbnail worker alike: one retry admitted
        due, wait = _retries.setdefault(name, (time.monotonic() + RETRY[0], RETRY[0]))
        if time.monotonic() < due:  # waiting, or a retry still running (due never)
            return
        _retries[name] = (math.inf, wait)

    def retry() -> None:
        try:
            publish(root, name, web)
        finally:
            _retries[name] = (time.monotonic() + (w := min(2 * wait, RETRY[1])), w)
    later(retry, name, lambda _m: None)


def cli(argv: list[str], web: Path) -> object:
    """`tmux-rc scratch export|publish|unpublish`."""
    cli = argparse.ArgumentParser(prog="tmux-rc scratch")
    sub = cli.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export", help="write a scratch folder as static HTML any file "
                            "host can serve")
    export.add_argument("folder", type=Path)
    export.add_argument("out", type=Path)
    for command, why in (("publish", "copy a scratch folder to TMUXRC_SCRATCH_PUBLISH"),
                         ("unpublish", "remove a scratch folder's published copy")):
        sub.add_parser(command, help=why).add_argument("name", help="the folder's name")
    args = cli.parse_args(argv)
    if args.command == "export":
        return scratch.export(args.folder, args.out, web)
    root = Path(scratch.configured() or cli.error("TMUXRC_SCRATCH_DIR is not a folder"))
    try:
        there = opt(root, args.name, args.command == "publish")
    except ValueError as e:
        cli.error(str(e))
    if args.command == "unpublish":
        unpublish(root, args.name)
        return sys.stdout.write(f"Unpublished {there}\n")
    return sys.stdout.write(publish(root, args.name, web) + "\n")
