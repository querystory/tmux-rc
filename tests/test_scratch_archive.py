"""The gallery's Archive, Restore and Delete (scratch.act): a name is one folder of
scratch and nothing else, archived folders leave the gallery but keep their links, and
Delete only ever empties the archive."""

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from openbus import scratch


@pytest.fixture(autouse=True)
def _no_author_search(monkeypatch):
    """No background search of this machine's agent-history: it holds scratch's search lock
    for seconds, into whichever test waits on it next."""
    monkeypatch.setattr(scratch, "_writers", lambda _todo, **_: set())


def _folder(root, name):
    (root / name).mkdir(parents=True)
    (root / name / "index.html").write_text(f"<title>{name}</title>")


@pytest.mark.parametrize("name", ["..", ".", "", "a/b", "../x", "/etc", ".archive", ".git",
                                  "a\0b"])
def test_a_name_is_one_folder_of_scratch(tmp_path, name):
    _folder(tmp_path, "a/b")
    with pytest.raises(ValueError, match="one folder"):
        scratch.act(tmp_path, "archive", ["ok", name])
    assert (tmp_path / "a" / "b").is_dir()


def test_a_link_is_never_followed(tmp_path):
    outside = tmp_path / "outside"
    _folder(outside, "victim")
    root = tmp_path / "scratch"
    root.mkdir()
    (root / "link").symlink_to(outside / "victim")
    assert scratch.act(root, "archive", ["link"]) == []
    (root / ".archive").rmdir()
    (root / ".archive").symlink_to(outside)  # a planted archive: refused outright
    with pytest.raises(PermissionError):
        scratch.act(root, "delete", ["victim"])
    assert (outside / "victim" / "index.html").is_file()


@pytest.mark.parametrize("renameat2", [True, False])
def test_archive_restore_and_delete(tmp_path, monkeypatch, renameat2):
    if not renameat2:  # a libc without it: the name is checked just before the move
        monkeypatch.setattr(scratch, "_RENAMEAT2", None)
    for name in ("old", "keep", "twin"):
        _folder(tmp_path, name)
    assert scratch.act(tmp_path, "archive", ["old", "twin", "old", "gone"]) == ["old", "twin"]
    assert [i["name"] for i in scratch.items(tmp_path)] == ["keep"]  # the archive is unlisted
    assert {i["name"] for i in scratch.listing(tmp_path, archived=True)} == {"old", "twin"}
    _folder(tmp_path, "twin")  # its name taken again: restoring it would clobber that one
    assert scratch.act(tmp_path, "unarchive", ["old", "twin"]) == ["old"]
    assert (tmp_path / "old" / "index.html").is_file()
    assert scratch.act(tmp_path, "delete", ["keep"]) == []  # never straight from the gallery
    assert scratch.act(tmp_path, "delete", ["twin"]) == ["twin"]
    assert not os.path.lexists(tmp_path / ".archive" / "twin")
    assert (tmp_path / "twin" / "index.html").is_file()


def test_the_archive_is_its_own_gallery(tmp_path):
    from openbus.server import WEB_DIR
    _folder(tmp_path, "old")
    style = WEB_DIR / "m" / "style.css"
    assert scratch.listing(tmp_path, archived=True) == []  # no archive yet
    scratch.act(tmp_path, "archive", ["old"])
    page = scratch.page(tmp_path, [], [], style, archived=True)
    assert page.startswith('<!doctype html><html class="archived">') and 'data-name="old"' in page
    assert 'href=".archive/old/"' in page  # its own link, even once "old" is taken again
    assert 'data-name="old"' not in scratch.page(tmp_path, [], [], style)




def test_a_folder_its_maker_holds_stays_put_until_it_lets_go(tmp_path):
    _folder(tmp_path, "page")
    for action, where in (("archive", tmp_path), ("unarchive", tmp_path / ".archive")):
        with scratch.locked(where / "page"):  # a maker checking, then changing, its page
            pool = ThreadPoolExecutor(1)  # never waits for the maker: fails, not hangs
            try:
                assert pool.submit(scratch.act, tmp_path, action, ["page"]).result(5) == []
            finally:
                pool.shutdown(wait=False)
            assert (where / "page" / "index.html").is_file()
        assert scratch.act(tmp_path, action, ["page"]) == ["page"]
    assert (tmp_path / "page" / "index.html").is_file()


def test_only_the_folder_it_locked_moves(tmp_path, monkeypatch):
    _folder(tmp_path, "page")
    flock = scratch.fcntl.flock

    def replaced(fd, how):  # another page put at the name once the first was opened
        (tmp_path / "page").rename(tmp_path / "old")
        _folder(tmp_path, "page")
        return flock(fd, how)
    monkeypatch.setattr(scratch.fcntl, "flock", replaced)
    assert scratch.act(tmp_path, "archive", ["page"]) == []
    assert (tmp_path / "page").is_dir() and not (tmp_path / ".archive" / "page").exists()
