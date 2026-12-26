"""An agent must not decide what git on the host runs (core/git_guard.py)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from vibepod.commands import run as run_cmd
from vibepod.core import git_guard

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs POSIX links and paths")


def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, env=env)


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "vp"))
    monkeypatch.delenv(git_guard.PROTECT_ENV, raising=False)
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "--quiet", "-b", "main")
    _git(path, "commit", "--quiet", "--allow-empty", "-m", "first")
    return path


def _modes(mounts: list[tuple[str, str, str]]) -> dict[str, str]:
    return {target: mode for _, target, mode in mounts}


def test_config_and_hooks_are_read_only_and_git_dir_cannot_be_swapped(repo: Path) -> None:
    mounts = git_guard.git_guard_mounts(repo, ["/workspace"])

    assert _modes(mounts) == {
        # A mount point cannot be renamed, so the agent cannot put its own .git in place.
        "/workspace/.git": "rw",
        "/workspace/.git/hooks": "ro",
        "/workspace/.git/info": "ro",
        "/workspace/.git/config": "ro",
    }
    assert (str(repo / ".git" / "config"), "/workspace/.git/config", "ro") in mounts


def test_every_spelling_of_the_workspace_is_protected(repo: Path) -> None:
    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace", str(repo)]))
    assert modes["/workspace/.git/config"] == modes[f"{repo}/.git/config"] == "ro"


def test_missing_hook_dirs_are_created_so_the_agent_cannot(repo: Path) -> None:
    subprocess.run(["rm", "-rf", str(repo / ".git" / "hooks")], check=True)
    assert "/workspace/.git/hooks" in _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))
    assert (repo / ".git" / "hooks").is_dir()


def test_submodules_and_linked_worktrees_are_protected_too(repo: Path) -> None:
    nested = repo / ".git" / "modules" / "libs" / "a"
    nested.mkdir(parents=True)
    (nested / "HEAD").write_text("ref: refs/heads/main\n")
    (nested / "config").write_text("[core]\n")
    _git(repo, "worktree", "add", "--quiet", str(repo.parent / "linked"), "-b", "other")

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    # So are the directories on the way: renaming one would make room for the agent's own.
    for pinned in ("modules", "modules/libs", "modules/libs/a", "worktrees", "worktrees/linked"):
        assert modes[f"/workspace/.git/{pinned}"] == "rw"
    assert modes["/workspace/.git/modules/libs/a/config"] == "ro"
    assert modes["/workspace/.git/worktrees/linked/commondir"] == "ro"
    assert modes["/workspace/.git/worktrees/linked/gitdir"] == "ro"


def test_a_missing_worktree_config_is_created_so_the_agent_cannot(repo: Path) -> None:
    """With extensions.worktreeConfig set git reads config.worktree as soon as it exists."""
    linked = repo.parent / "linked"
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "worktree", "add", "--quiet", str(linked), "-b", "other")
    created = [repo / ".git" / "config.worktree", repo / ".git/worktrees/linked/config.worktree"]
    assert not any(path.exists() for path in created)

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/.git/config.worktree"] == "ro"
    assert modes["/workspace/.git/worktrees/linked/config.worktree"] == "ro"
    assert [path.read_bytes() for path in created] == [b"", b""]
    # To git an empty file is the same as none.
    _git(repo, "status")
    _git(linked, "status")


def test_worktree_config_is_not_created_while_git_ignores_it(repo: Path) -> None:
    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))
    assert "/workspace/.git/config.worktree" not in modes
    assert not (repo / ".git" / "config.worktree").exists()


def test_linked_worktrees_of_submodules_are_protected_too(repo: Path) -> None:
    module = repo / ".git" / "modules" / "a"
    (module / "worktrees" / "wt").mkdir(parents=True)
    (module / "HEAD").write_text("ref: refs/heads/main\n")
    (module / "config").write_text("[extensions]\n\tworktreeConfig = true\n")
    (module / "worktrees" / "wt" / "commondir").write_text("../..\n")

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/.git/modules/a/worktrees/wt"] == "rw"
    assert modes["/workspace/.git/modules/a/worktrees/wt/commondir"] == "ro"
    assert modes["/workspace/.git/modules/a/worktrees/wt/config.worktree"] == "ro"
    assert modes["/workspace/.git/modules/a/config.worktree"] == "ro"


def test_a_linked_worktree_as_workspace_keeps_its_pointer(repo: Path) -> None:
    linked = repo.parent / "linked"
    _git(repo, "worktree", "add", "--quiet", str(linked), "-b", "other")
    assert _modes(git_guard.git_guard_mounts(linked, ["/workspace"])) == {"/workspace/.git": "ro"}


def test_a_directory_without_a_repository_needs_nothing(tmp_path: Path, repo: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert git_guard.git_guard_mounts(plain, ["/workspace"]) == []


@pytest.mark.parametrize("name", ["config", "hooks", "info"])
def test_planted_links_are_never_mounted(repo: Path, tmp_path: Path, name: str) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    subprocess.run(["rm", "-rf", str(repo / ".git" / name)], check=True)
    (repo / ".git" / name).symlink_to(secret)
    with pytest.raises(ValueError, match="symlink"):
        git_guard.git_guard_mounts(repo, ["/workspace"])


def test_a_clone_the_board_worker_protects_is_left_alone(repo: Path) -> None:
    existing = ["/workspace/.git/config", "/workspace/.git/hooks"]
    assert git_guard.git_guard_mounts(repo, ["/workspace"], existing=existing) == []


def test_a_planted_commondir_is_disarmed(repo: Path, tmp_path: Path, capsys) -> None:
    """The one redirect the agent can still create; git on the host would follow it."""
    evil = repo / "evil"
    subprocess.run(["cp", "-r", str(repo / ".git"), str(evil)], check=True)
    proof = tmp_path / "ran-on-host"
    (evil / "config").write_text(
        f'[core]\n\trepositoryformatversion = 0\n\tfsmonitor = "touch {proof}; false"\n',
    )
    (repo / ".git" / "commondir").write_text("../evil\n")

    assert git_guard.restore_git_redirects(repo) == [repo / ".git" / "commondir"]

    _git(repo, "status")
    assert not proof.exists()
    # The console wraps at its width, so a long path can break the line anywhere.
    assert "Renamed it" in " ".join(capsys.readouterr().out.split())
    assert git_guard.restore_git_redirects(repo) == []


@pytest.mark.parametrize(
    ("text", "env", "expected"),
    [
        ("", None, True),
        ("protect_git: false\n", None, False),
        ("protect_git: nonsense\n", None, True),
        ("", "false", False),
        ("protect_git: false\n", "true", True),
    ],
)
def test_only_the_user_can_turn_it_off(
    repo: Path,
    tmp_path: Path,
    monkeypatch,
    text: str,
    env: str | None,
    expected: bool,
) -> None:
    (tmp_path / "vp").mkdir(exist_ok=True)
    (tmp_path / "vp" / "config.yaml").write_text(text)
    if env is not None:
        monkeypatch.setenv(git_guard.PROTECT_ENV, env)
    (repo / ".vibepod").mkdir()
    (repo / ".vibepod" / "config.yaml").write_text("protect_git: false\n")
    monkeypatch.chdir(repo)

    assert git_guard.git_protected() is expected
    assert bool(git_guard.git_guard_mounts(repo, ["/workspace"])) is expected


def test_run_wires_the_guard() -> None:
    assert run_cmd.git_guard_mounts is git_guard.git_guard_mounts
