import subprocess

import pytest

from openbus import repository


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("git@github.com:querystory/tmux-rc.git", "querystory/tmux-rc"),
        ("ssh://git@github.com/example-org/example-app", "example-org/example-app"),
        ("https://github.com/querystory/tmux-rc.git", "querystory/tmux-rc"),
        ("git://github.com/querystory/tmux-rc.git", "querystory/tmux-rc"),
        ("ssh://git@github.com:22/querystory/tmux-rc.git", "querystory/tmux-rc"),
        ("ssh://git@ssh.github.com:443/querystory/tmux-rc.git", "querystory/tmux-rc"),
        ("https://github.com:443/querystory/tmux-rc.git", "querystory/tmux-rc"),
        ("ssh://git@github.com.evil.test:22/querystory/tmux-rc.git", None),
        ("https://github.com/../bad.git", None),
        ("https://github.com/org/" + "a" * 257, None),
        ("git@gitlab.com:querystory/tmux-rc.git", None),
    ],
)
def test_github_repository_parses_local_origin(monkeypatch, remote, expected):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=remote + "\n")

    monkeypatch.setattr(repository.subprocess, "run", run)
    assert repository.github_repository("/repo/worktree") == expected
    assert repository.github_repository("/repo/worktree") == expected
    assert len(calls) == 2  # cache lifetime belongs to the watcher, not this reader
    assert calls[0][0] == ["git", "-C", "/repo/worktree", "remote", "get-url", "origin"]
    assert calls[0][1]["timeout"] == 2


def test_github_repository_degrades_on_git_failure(monkeypatch):
    monkeypatch.setattr(
        repository.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired("git", 2)),
    )
    assert repository.github_repository("/repo") is None
    assert repository.github_repository("") is None


def _no_git(monkeypatch):
    monkeypatch.setattr(
        repository.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail(f"unexpected git subprocess: {args}"),
    )


def _make_repo(repo, config: str):
    git = repo / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs").mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "config").write_text(config, encoding="utf-8")
    return repo


def test_github_repository_reads_regular_repo_without_spawning_git(monkeypatch, tmp_path):
    _no_git(monkeypatch)
    monkeypatch.setattr(repository, "_global_config_paths", list)
    repo = _make_repo(
        tmp_path / "app",
        '[core]\n\trepositoryformatversion = 0\n'
        '[remote "origin"]\n\turl = git@github.com:example-org/example-app.git\n',
    )
    nested = repo / "src" / "pkg"
    nested.mkdir(parents=True)
    assert repository.github_repository(str(repo)) == "example-org/example-app"
    assert repository.github_repository(str(nested)) == "example-org/example-app"


def test_github_repository_reads_worktree_without_spawning_git(monkeypatch, tmp_path):
    _no_git(monkeypatch)
    monkeypatch.setattr(repository, "_global_config_paths", list)
    main = _make_repo(
        tmp_path / "main",
        '[remote "origin"]\n\turl = https://github.com/example-org/widgets.git\n',
    )
    wt_gitdir = main / ".git" / "worktrees" / "feat"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "HEAD").write_text("ref: refs/heads/feat\n", encoding="utf-8")
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    wt = tmp_path / "wt-feat"
    wt.mkdir()
    # Relative gitdir path, matching `git worktree add --relative-paths` / submodules.
    (wt / ".git").write_text("gitdir: ../main/.git/worktrees/feat\n", encoding="utf-8")
    sub = wt / "nested"
    sub.mkdir()
    assert repository.github_repository(str(sub)) == "example-org/widgets"


def test_github_repository_skips_git_for_non_git_dir_and_missing_origin(monkeypatch, tmp_path):
    _no_git(monkeypatch)
    monkeypatch.setattr(repository, "_global_config_paths", list)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert repository.github_repository(str(plain)) is None

    no_origin = _make_repo(tmp_path / "local-only", "[core]\n\tbare = false\n")
    assert repository.github_repository(str(no_origin)) is None


@pytest.mark.parametrize(
    "extra_config",
    [
        "[include]\n\tpath = extra.gitconfig\n",
        '[includeIf "gitdir:~/work/"]\n\tpath = work.gitconfig\n',
        '[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n',
        "[extensions]\n\tworktreeConfig = true\n",
        '[remote "origin"]\n\turl = https://github.com/example-org/second.git\n',
    ],
    ids=["include", "includeIf", "insteadOf", "worktreeConfig", "multi-url"],
)
def test_github_repository_falls_back_to_git_for_complex_config(
    monkeypatch, tmp_path, extra_config
):
    monkeypatch.setattr(repository, "_global_config_paths", list)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, stdout="https://github.com/example-org/from-git.git\n"
        )

    monkeypatch.setattr(repository.subprocess, "run", fake_run)
    repo = _make_repo(
        tmp_path / "repo",
        '[remote "origin"]\n\turl = https://github.com/example-org/local.git\n' + extra_config,
    )
    assert repository.github_repository(str(repo)) == "example-org/from-git"
    assert len(calls) == 1


def test_github_repository_respects_global_insteadof_and_benign_includes(monkeypatch, tmp_path):
    global_cfg = tmp_path / "gitconfig"
    included = tmp_path / "work.gitconfig"
    included.write_text("[user]\n\tname = Example Dev\n", encoding="utf-8")
    global_cfg.write_text(
        f'[includeIf "gitdir:/work/"]\n\tpath = {included}\n'
        '[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(repository, "_global_config_paths", lambda: [global_cfg])

    # SSH origin does not match the https:// insteadOf prefix -> no git subprocess needed.
    ssh_repo = _make_repo(
        tmp_path / "ssh-repo",
        '[remote "origin"]\n\turl = git@github.com:example-org/fast.git\n',
    )
    _no_git(monkeypatch)
    assert repository.github_repository(str(ssh_repo)) == "example-org/fast"

    # HTTPS origin matches the global insteadOf prefix -> falls back to git.
    https_repo = _make_repo(
        tmp_path / "https-repo",
        '[remote "origin"]\n\turl = https://github.com/example-org/rewritten.git\n',
    )
    calls = []
    monkeypatch.setattr(
        repository.subprocess,
        "run",
        lambda args, **kwargs: (
            calls.append(args)
            or subprocess.CompletedProcess(
                args, 0, stdout="git@github.com:example-org/rewritten.git\n"
            )
        ),
    )
    assert repository.github_repository(str(https_repo)) == "example-org/rewritten"
    assert len(calls) == 1
