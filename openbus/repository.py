"""Resolve a pane's local checkout to its GitHub repository, without network access."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_GITHUB_REMOTE = re.compile(
    r"^(?:git@github\.com:|ssh://git@(?:ssh\.)?github\.com(?::[0-9]+)?/"
    r"|(?:https?|git)://github\.com(?::[0-9]+)?/)"
    r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$"
)

# Any git environment override changes discovery or config precedence: defer to git.
_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)
_RELEVANT_SECTIONS = frozenset({"remote", "url", "include", "includeif", "extensions"})
_MAX_INCLUDE_DEPTH = 4
_FALLBACK = object()


@dataclass
class _ConfigScan:
    urls: list[str] = field(default_factory=list)
    instead_ofs: list[str] = field(default_factory=list)
    includes: list[Path] = field(default_factory=list)
    complex: bool = False


def _parse_section(line: str) -> tuple[str, str | None] | None:
    """Parse ``[section]`` or ``[section "subsection"]``; None on unusual syntax."""
    rest = line[1:]
    q, b = rest.find('"'), rest.find("]")
    if 0 <= q < b or (q >= 0 and b < 0):
        before, _, after = rest.partition('"')
        sub, quote, tail = after.partition('"')
        if not quote or "\\" in before or "\\" in sub or not before.strip():
            return None
        tail = tail.lstrip(" \t")
        if not tail.startswith("]"):
            return None
        after_bracket = tail[1:].lstrip(" \t")
        if after_bracket and after_bracket[0] not in "#;":
            return None
        return before.strip().lower(), sub
    header, bracket, tail = rest.partition("]")
    if not bracket or "." in header or not header.strip():
        return None
    after_bracket = tail.lstrip(" \t")
    if after_bracket and after_bracket[0] not in "#;":
        return None
    return header.strip().lower(), None


def _parse_value(raw: str) -> str | None:
    """Parse a simple git config value; None when quotes/escapes need git's parser."""
    if "\\" in raw:
        return None
    if '"' in raw:
        val = raw.strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"' and '"' not in val[1:-1]:
            return val[1:-1]
        return None
    for sep in ("#", ";"):
        if sep in raw:
            raw = raw.split(sep, 1)[0]
    return raw.strip()


def _resolve_include(base_file: Path, raw: str) -> Path | None:
    if raw.startswith("~"):
        if not raw.startswith("~/"):
            return None
        try:
            return Path.home() / raw[2:]
        except RuntimeError:
            return None
    path = Path(raw)
    return path if path.is_absolute() else base_file.parent / path


def _scan_config(path: Path) -> _ConfigScan:
    """Scan one git config file for origin URL, url.*.insteadOf, includes, worktreeConfig."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return _ConfigScan(complex=True)
    scan = _ConfigScan()
    section, subsection = "", None
    continued = False
    for raw in text.splitlines():
        ends_cont = raw.endswith("\\") and (len(raw) - len(raw.rstrip("\\"))) % 2 == 1
        if continued:
            if raw.lstrip(" \t").startswith("["):
                return _ConfigScan(complex=True)
            continued = ends_cont
            continue
        line = raw.lstrip(" \t")
        if not line or line[0] in "#;":
            continue
        if line[0] == "[":
            if ends_cont:
                return _ConfigScan(complex=True)
            parsed = _parse_section(line)
            if parsed is None:
                return _ConfigScan(complex=True)
            section, subsection = parsed
            continue
        if section not in _RELEVANT_SECTIONS:
            continued = ends_cont
            continue
        if ends_cont:
            return _ConfigScan(complex=True)
        key, eq, val = line.partition("=")
        if not eq:
            k = key.split("#", 1)[0].split(";", 1)[0].strip().lower()
            if (
                (section == "extensions" and k == "worktreeconfig")
                or (section == "remote" and subsection == "origin" and k == "url")
                or (section == "url" and k == "insteadof")
                or (section in ("include", "includeif") and k == "path")
            ):
                return _ConfigScan(complex=True)
            continue
        k = key.strip().lower()
        if section == "remote" and subsection == "origin" and k == "url":
            parsed_val = _parse_value(val)
            if parsed_val is None:
                return _ConfigScan(complex=True)
            scan.urls.append(parsed_val)
        elif section == "url" and k == "insteadof":
            parsed_val = _parse_value(val)
            if parsed_val is None:
                return _ConfigScan(complex=True)
            scan.instead_ofs.append(parsed_val)
        elif section in ("include", "includeif") and k == "path":
            parsed_val = _parse_value(val)
            if parsed_val is None:
                return _ConfigScan(complex=True)
            if parsed_val:
                inc = _resolve_include(path, parsed_val)
                if inc is None:
                    return _ConfigScan(complex=True)
                scan.includes.append(inc)
        elif section == "extensions" and k == "worktreeconfig":
            parsed_val = _parse_value(val)
            if parsed_val is None or parsed_val.lower() not in {"false", "no", "off", "0", ""}:
                return _ConfigScan(complex=True)
    return scan


def _global_config_paths() -> list[Path] | None:
    try:
        home = Path.home()
    except RuntimeError:
        return None
    xdg = os.environ.get("XDG_CONFIG_HOME")
    xdg_cfg = (Path(xdg) if xdg else home / ".config") / "git" / "config"
    return [Path("/etc/gitconfig"), home / ".gitconfig", xdg_cfg]


def _scan_global_instead_ofs() -> list[str] | None:
    """Return all global/system ``url.*.insteadOf`` prefixes, or None to fall back to git."""
    roots = _global_config_paths()
    if roots is None:
        return None
    instead_ofs: list[str] = []
    seen: set[Path] = set()
    stack: list[tuple[Path, int]] = [(p, 0) for p in roots]
    while stack:
        cfg, depth = stack.pop()
        if depth > _MAX_INCLUDE_DEPTH:
            return None
        try:
            st = cfg.stat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        resolved = cfg.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        scan = _scan_config(resolved)
        if scan.complex or scan.urls:
            return None
        instead_ofs.extend(scan.instead_ofs)
        stack.extend((inc, depth + 1) for inc in scan.includes)
    return instead_ofs


def _find_gitdir(cwd: str) -> Path | object | None:
    """Locate ``cwd``'s gitdir by walking up; None if not in a repo, _FALLBACK for git."""
    if any(k in os.environ for k in _GIT_ENV):
        return _FALLBACK
    try:
        start = Path(cwd).resolve()
        start_st = start.stat()
    except OSError:
        return _FALLBACK
    if not stat.S_ISDIR(start_st.st_mode):
        return _FALLBACK
    uid = os.getuid() if hasattr(os, "getuid") else None
    cur = start
    while True:
        try:
            cur_st = cur.stat()
        except OSError:
            return _FALLBACK
        if cur_st.st_dev != start_st.st_dev:
            return None
        dot_git = cur / ".git"
        try:
            dot_st = dot_git.stat()
        except FileNotFoundError:
            if dot_git.is_symlink():
                return _FALLBACK
            dot_st = None
        except OSError:
            return _FALLBACK
        if dot_st is not None:
            if stat.S_ISDIR(dot_st.st_mode):
                try:
                    is_repo = (dot_git / "HEAD").is_file() and (
                        (dot_git / "objects").is_dir() or (dot_git / "commondir").is_file()
                    )
                except OSError:
                    return _FALLBACK
                if is_repo:
                    if uid is not None and (cur_st.st_uid != uid or dot_st.st_uid != uid):
                        return _FALLBACK
                    return dot_git
            elif stat.S_ISREG(dot_st.st_mode):
                if uid is not None and (cur_st.st_uid != uid or dot_st.st_uid != uid):
                    return _FALLBACK
                try:
                    text = dot_git.read_text(encoding="utf-8").rstrip("\r\n")
                except (OSError, UnicodeDecodeError):
                    return _FALLBACK
                if "\n" in text or not text.startswith("gitdir:"):
                    return _FALLBACK
                raw = text[len("gitdir:"):].strip()
                if not raw:
                    return _FALLBACK
                target = Path(raw)
                gitdir = (cur / target).resolve() if not target.is_absolute() else target.resolve()
                try:
                    g_st = gitdir.stat()
                except OSError:
                    return _FALLBACK
                if not stat.S_ISDIR(g_st.st_mode) or (uid is not None and g_st.st_uid != uid):
                    return _FALLBACK
                return gitdir
            else:
                return _FALLBACK
        try:
            if (cur / "HEAD").is_file() and (cur / "config").is_file():
                return _FALLBACK  # bare repo or inside .git/: let git resolve it
        except OSError:
            return _FALLBACK
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _fast_origin_url(cwd: str) -> str | object | None:
    """Read ``remote.origin.url`` directly from ``.git/config``, or return ``_FALLBACK``."""
    gitdir = _find_gitdir(cwd)
    if not isinstance(gitdir, Path):
        return gitdir
    try:
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            raw = commondir_file.read_text(encoding="utf-8").strip()
            if not raw or "\n" in raw:
                return _FALLBACK
            cd_path = Path(raw)
            commondir = (
                (gitdir / cd_path).resolve() if not cd_path.is_absolute() else cd_path.resolve()
            )
            if (gitdir / "config.worktree").is_file():
                return _FALLBACK
        else:
            commondir = gitdir
        config_path = commondir / "config"
        if not config_path.is_file():
            return _FALLBACK
        local = _scan_config(config_path)
        if local.complex or local.includes or local.instead_ofs or len(local.urls) > 1:
            return _FALLBACK
        global_instead_ofs = _scan_global_instead_ofs()
        if global_instead_ofs is None:
            return _FALLBACK
        if not local.urls:
            if (commondir / "remotes" / "origin").exists() or (
                commondir / "branches" / "origin"
            ).exists():
                return _FALLBACK
            return None
    except (OSError, UnicodeDecodeError):
        return _FALLBACK
    url = local.urls[0]
    if any(url.startswith(prefix) for prefix in global_instead_ofs):
        return _FALLBACK
    return url


def _git_remote_origin(cwd: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", cwd, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def github_repository(cwd: str) -> str | None:
    """Return ``owner/name`` for cwd's origin, or None when it is not a GitHub repo.

    Reads ``.git/config`` directly (falling back to ``git remote get-url`` on includes,
    ``insteadOf`` rewrites, worktree configs, or unusual layouts) without network access.
    The watcher owns the bounded-lifetime cache, so a failed lookup or changed origin can
    be retried.
    """
    if not cwd:
        return None
    remote = _fast_origin_url(cwd)
    if remote is _FALLBACK:
        remote = _git_remote_origin(cwd)
    if not isinstance(remote, str):
        return None
    match = _GITHUB_REMOTE.fullmatch(remote)
    if not match:
        return None
    repo = match.group("repo")
    if len(repo) > 256 or any(part in {".", ".."} for part in repo.split("/")):
        return None
    return repo
