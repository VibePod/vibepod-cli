"""An agent must not decide what git on the host runs (core/git_guard.py)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from vibepod.commands import run as run_cmd
from vibepod.core import git_guard

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs POSIX links and paths")


def _clean_env(**overrides: str) -> dict[str, str]:
    """The environment without git settings inherited from a caller such as a hook."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, **overrides}


def _git(cwd: Path, *args: str) -> str:
    env = _clean_env()
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    command = ["git", *identity, *args]
    return subprocess.run(
        command,
        cwd=cwd,
        check=True,
        capture_output=True,
        env=env,
        text=True,
    ).stdout


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "vp"))
    monkeypatch.delenv(git_guard.PROTECT_ENV, raising=False)
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "--quiet", "-b", "main")
    _git(path, "commit", "--quiet", "--allow-empty", "-m", "first")
    return path


def _source(tmp_path: Path, name: str) -> Path:
    """A repository with one commit to add as a submodule."""
    source = tmp_path / f"source-{name}"
    source.mkdir()
    _git(source, "init", "--quiet", "-b", "main")
    _git(source, "commit", "--quiet", "--allow-empty", "-m", "first")
    return source


def _add_submodule(repo: Path, source: Path, path: str) -> None:
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(source), path)
    _git(repo, "commit", "--quiet", "-m", f"add {path}")


def _embed(repo: Path, source: Path, path: str, *, register: bool = True) -> Path:
    """Clone *source* into *repo* at *path* and add it with its git directory left in place."""
    _git(repo, "clone", "--quiet", str(source), path)
    if register:
        _git(
            repo,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "--quiet",
            str(source),
            path,
        )
    else:
        _git(repo, "add", path)  # an "embedded repository", recorded without .gitmodules
    _git(repo, "commit", "--quiet", "-m", f"add {path}")
    return repo / path / ".git"


def _fsmonitor_proof(git_dir: Path, proof: Path) -> None:
    with (git_dir / "config").open("a") as config:
        config.write(f'[core]\n\tfsmonitor = "touch {proof}; false"\n')


def _update_submodules(repo: Path) -> None:
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--quiet",
        "--init",
        "--recursive",
    )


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


def test_a_missing_repository_config_is_created_so_the_agent_cannot(
    repo: Path,
    tmp_path: Path,
) -> None:
    """Git works without ``.git/config``, and would read one the agent writes."""
    submodule = _embed(repo, _source(tmp_path, "a"), "libs/a", register=False)
    _add_submodule(repo, _source(tmp_path, "b"), "libs/b")
    absorbed = repo / ".git" / "modules" / "libs" / "b"
    removed = [repo / ".git" / "config", submodule / "config", absorbed / "config"]
    for config in removed:
        config.unlink()
    _git(repo, "status")

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/.git/config"] == "ro"
    assert modes["/workspace/libs/a/.git/config"] == "ro"
    assert modes["/workspace/.git/modules/libs/b/config"] == "ro"
    assert [path.read_bytes() for path in removed] == [b"", b"", b""]
    _git(repo, "status")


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


def test_submodule_pointers_cannot_be_redirected(repo: Path, tmp_path: Path) -> None:
    """Pointed at a git directory of the agent's own, the .git file would bypass the rest."""
    outer = _source(tmp_path, "outer")
    _add_submodule(outer, _source(tmp_path, "inner"), "vendor/b")
    _add_submodule(repo, outer, "libs/a")
    _update_submodules(repo)
    assert (repo / "libs/a/vendor/b/.git").is_file()

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/libs/a/.git"] == "ro"
    assert modes["/workspace/libs/a/vendor/b/.git"] == "ro"
    # Each directory on the way is a mount point, so none can be swapped for one with its own .git.
    for pinned in ("libs", "libs/a", "libs/a/vendor", "libs/a/vendor/b"):
        assert modes[f"/workspace/{pinned}"] == "rw"
    assert modes["/workspace/.git/modules/libs/a/modules/vendor/b/config"] == "ro"


def test_submodule_pointers_are_protected_without_a_working_tree_setting(
    repo: Path,
    tmp_path: Path,
) -> None:
    """Git finds a submodule's working tree from the index too, not only from core.worktree."""
    outer = _source(tmp_path, "outer")
    _add_submodule(outer, _source(tmp_path, "inner"), "vendor/b")
    _add_submodule(repo, outer, "libs/a")
    _update_submodules(repo)
    modules = repo / ".git" / "modules" / "libs" / "a"
    for config in [modules / "config", modules / "modules" / "vendor" / "b" / "config"]:
        _git(repo, "config", "--file", str(config), "--unset", "core.worktree")
    _git(repo, "status", "--ignore-submodules=none")

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/libs/a/.git"] == "ro"
    assert modes["/workspace/libs/a/vendor/b/.git"] == "ro"
    assert modes["/workspace/libs/a/vendor/b"] == "rw"


def test_a_submodule_checked_out_as_a_linked_worktree_keeps_its_commondir(
    repo: Path,
    tmp_path: Path,
) -> None:
    """Git writes that `commondir`, and the worktree needs it; only a planted one goes."""
    _add_submodule(repo, _source(tmp_path, "a"), "libs/a")
    _git(repo / "libs" / "a", "worktree", "add", "--quiet", "../b", "-b", "side")
    _git(repo, "add", "libs/b")
    _git(repo, "commit", "--quiet", "-m", "add libs/b")
    entry = repo / ".git" / "modules" / "libs" / "a" / "worktrees" / "b"
    commondir = (entry / "commondir").read_text()

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert (entry / "commondir").read_text() == commondir
    assert modes["/workspace/libs/b/.git"] == "ro"
    assert modes["/workspace/.git/modules/libs/a/worktrees/b/commondir"] == "ro"
    _git(repo / "libs" / "b", "status")


def test_a_commondir_that_leads_elsewhere_from_a_linked_worktree_is_disarmed(
    repo: Path,
    tmp_path: Path,
) -> None:
    _add_submodule(repo, _source(tmp_path, "a"), "libs/a")
    _git(repo / "libs" / "a", "worktree", "add", "--quiet", "../b", "-b", "side")
    _git(repo, "add", "libs/b")
    _git(repo, "commit", "--quiet", "-m", "add libs/b")
    planted = repo / ".git" / "modules" / "libs" / "a" / "worktrees" / "b" / "commondir"
    planted.write_text("../../../../../../elsewhere\n")

    assert git_guard.restore_git_redirects(repo) == [planted]


def test_submodule_pointers_of_a_linked_worktree_are_protected(
    repo: Path,
    tmp_path: Path,
) -> None:
    outer = _source(tmp_path, "outer")
    _add_submodule(outer, _source(tmp_path, "inner"), "vendor/b")
    _add_submodule(repo, outer, "libs/a")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "--quiet", str(linked), "-b", "other")
    _update_submodules(linked)

    assert _modes(git_guard.git_guard_mounts(linked, ["/workspace"])) == {
        "/workspace/.git": "ro",
        "/workspace/libs": "rw",
        "/workspace/libs/a": "rw",
        "/workspace/libs/a/.git": "ro",
        "/workspace/libs/a/vendor": "rw",
        "/workspace/libs/a/vendor/b": "rw",
        "/workspace/libs/a/vendor/b/.git": "ro",
    }


def test_submodules_of_linked_worktrees_are_protected_too(repo: Path, tmp_path: Path) -> None:
    """A linked worktree elsewhere on the host keeps its submodules' git directories here."""
    outer = _source(tmp_path, "outer")
    _add_submodule(outer, _source(tmp_path, "inner"), "vendor/b")
    _add_submodule(repo, outer, "libs/a")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "--quiet", str(linked), "-b", "other")
    _update_submodules(linked)

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    for tree in (linked / "libs/a", linked / "libs/a/vendor/b"):
        # Under .git/worktrees/linked/modules, wherever exactly git keeps it.
        git_dir = Path(_git(tree, "rev-parse", "--absolute-git-dir").strip()).relative_to(repo)
        for name in ("config", "hooks", "info"):
            assert modes[f"/workspace/{git_dir.as_posix()}/{name}"] == "ro"
        for pinned in (git_dir, *git_dir.parents[:-1]):
            assert modes[f"/workspace/{pinned.as_posix()}"] == "rw"


@pytest.mark.parametrize("register", [True, False])
def test_submodules_that_keep_their_git_dir_in_the_working_tree_are_protected(
    repo: Path,
    tmp_path: Path,
    register: bool,
) -> None:
    """Unabsorbed submodules: git status in the superproject runs git with their config."""
    embedded = _embed(repo, _source(tmp_path, "a"), "libs/a", register=register)
    assert embedded.is_dir()

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    for name in ("config", "hooks", "info"):
        assert modes[f"/workspace/libs/a/.git/{name}"] == "ro"
    for pinned in ("libs", "libs/a", "libs/a/.git"):
        assert modes[f"/workspace/{pinned}"] == "rw"


def test_embedded_git_dirs_are_found_at_any_depth(repo: Path, tmp_path: Path) -> None:
    embedded = _embed(repo, _source(tmp_path, "a"), "libs/a")
    _embed(embedded.parent, _source(tmp_path, "b"), "vendor/b", register=False)
    _add_submodule(repo, _source(tmp_path, "c"), "libs/c")
    _embed(repo / "libs/c", _source(tmp_path, "d"), "tools/d", register=False)

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/libs/a/vendor/b/.git/config"] == "ro"
    assert modes["/workspace/libs/c/tools/d/.git/config"] == "ro"
    assert modes["/workspace/libs/c/tools/d/.git"] == "rw"


def test_finding_submodules_runs_nothing_from_their_config(repo: Path, tmp_path: Path) -> None:
    embedded = _embed(repo, _source(tmp_path, "a"), "libs/a")
    proof = tmp_path / "ran-on-host"
    _fsmonitor_proof(repo / ".git", proof)
    _fsmonitor_proof(embedded, proof)

    assert "/workspace/libs/a/.git/config" in _modes(
        git_guard.git_guard_mounts(repo, ["/workspace"]),
    )
    assert not proof.exists()


def test_a_commondir_planted_in_an_embedded_git_dir_is_disarmed(repo: Path, tmp_path: Path) -> None:
    embedded = _embed(repo, _source(tmp_path, "a"), "libs/a")
    (embedded / "commondir").write_text("../../evil\n")
    assert git_guard.restore_git_redirects(repo) == [embedded / "commondir"]


def _gitlink(repo: Path, git_dir: Path, tree: Path, path: str) -> None:
    """Record a submodule at *path* in the index of *git_dir*, as the agent can."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    env = _clean_env(GIT_DIR=str(git_dir), GIT_WORK_TREE=str(tree))
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", f"160000,{head},{path}"],
        cwd=tree,
        env=env,
        check=True,
        capture_output=True,
    )


def test_a_git_dir_that_leads_back_to_one_already_seen_is_visited_once(
    repo: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The agent can give a module of its own repository the workspace as its working tree."""
    embedded = _embed(repo, _source(tmp_path, "a"), "libs/a", register=False)
    module = embedded / "modules" / "b"
    _git(tmp_path, "init", "--quiet", "--bare", str(module))
    (module / "config").write_text("[core]\n\tworktree = ../../../../..\n")
    _gitlink(repo, module, repo, "libs/a")
    assert git_guard._working_tree(module) == repo
    calls = []
    listed = git_guard._gitlinks

    def counted(*args, **kwargs):
        calls.append(args[0])
        assert len(calls) < 20, "the search for submodules does not end"
        return listed(*args, **kwargs)

    monkeypatch.setattr(git_guard, "_gitlinks", counted)

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/libs/a/.git/modules/b/config"] == "ro"
    assert len(calls) == len(set(calls)) == 3


def _craft_gitlink_index(index: Path, name: str, head: str) -> None:
    """An index with one submodule at *name*, written byte by byte: git would refuse the name."""
    raw = name.encode()
    entry = struct.pack(">10I", 0, 0, 0, 0, 0, 0, 0o160000, 0, 0, 0) + bytes.fromhex(head)
    entry += struct.pack(">H", min(len(raw), 0xFFF)) + raw
    entry += b"\0" * (8 - len(entry) % 8)
    data = b"DIRC" + struct.pack(">II", 2, 1) + entry
    index.write_bytes(data + hashlib.sha1(data).digest())


@pytest.mark.parametrize("name", ["../outside", "libs/../../outside", "{outside}"])
def test_a_submodule_path_that_leaves_the_workspace_mounts_nothing_from_there(
    repo: Path,
    tmp_path: Path,
    name: str,
) -> None:
    """Git lists any path the index holds, and the agent can write the index."""
    outside = tmp_path / "outside"
    outside.mkdir()
    _git(outside, "init", "--quiet", "-b", "main")
    (repo / "libs").mkdir()
    name = name.format(outside=outside)
    _craft_gitlink_index(repo / ".git" / "index", name, _git(repo, "rev-parse", "HEAD").strip())
    assert name in _git(repo, "ls-files", "--stage")

    mounts = git_guard.git_guard_mounts(repo, ["/workspace"])

    assert "/workspace/.git/config" in _modes(mounts)
    for source, target, _ in mounts:
        assert repo in Path(os.path.normpath(source)).parents
        assert ".." not in target.split("/")


def test_a_submodule_behind_a_link_is_left_out(repo: Path, tmp_path: Path) -> None:
    """What the link points to is outside the workspace or the agent's own work."""
    _embed(repo, _source(tmp_path, "a"), "libs/a")
    (repo / "libs").rename(tmp_path / "elsewhere")
    (repo / "libs").symlink_to(tmp_path / "elsewhere")

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert not any(target.startswith("/workspace/libs") for target in modes)


def test_an_index_git_cannot_read_stops_the_launch(repo: Path) -> None:
    (repo / ".git" / "index").write_bytes(b"not an index")
    with pytest.raises(ValueError, match="Could not list the submodules"):
        git_guard.git_guard_mounts(repo, ["/workspace"])
    # After a run it only warns.
    assert git_guard.restore_git_redirects(repo) == []


def test_without_git_on_the_host_there_are_no_submodules_to_find(
    repo: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    _embed(repo, _source(tmp_path, "a"), "libs/a")
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert "/workspace/.git/config" in _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))


def test_a_link_on_the_way_to_a_submodule_is_never_mounted(repo: Path, tmp_path: Path) -> None:
    _add_submodule(repo, _source(tmp_path, "a"), "libs/a")
    (repo / "libs").rename(repo / "elsewhere")
    (repo / "libs").symlink_to(repo / "elsewhere")
    with pytest.raises(ValueError, match="symlink"):
        git_guard.git_guard_mounts(repo, ["/workspace"])


def test_a_link_in_the_path_a_submodule_pointer_names_stops_the_launch(
    repo: Path,
    tmp_path: Path,
) -> None:
    """The pointer is read-only, but the agent could aim the link at a git directory of its own."""
    _add_submodule(repo, _source(tmp_path, "a"), "libs/a")
    (repo / "alias").symlink_to(repo / ".git" / "modules" / "libs" / "a")
    (repo / "libs" / "a" / ".git").write_text("gitdir: ../../alias\n")
    _git(repo / "libs" / "a", "status")  # git follows it

    with pytest.raises(ValueError, match="alias is a symlink"):
        git_guard.git_guard_mounts(repo, ["/workspace"])


def test_a_link_in_the_path_the_workspace_pointer_names_stops_the_launch(
    repo: Path,
    tmp_path: Path,
) -> None:
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "--quiet", str(linked), "-b", "other")
    (linked / "alias").symlink_to(repo / ".git" / "worktrees" / "linked")
    (linked / ".git").write_text("gitdir: alias\n")
    _git(linked, "status")

    with pytest.raises(ValueError, match="alias is a symlink"):
        git_guard.git_guard_mounts(linked, ["/workspace"])


def test_an_include_reached_late_on_a_long_way_is_followed_again_on_a_short_one(
    repo: Path,
    tmp_path: Path,
) -> None:
    """Git stops ten includes deep, on the way it takes: a skipped long way must not count."""
    outside = tmp_path / "outside"
    outside.mkdir()
    chain = [outside / f"b{n}.gitconfig" for n in range(1, 9)]
    shared = outside / "x.gitconfig"
    for current, following in zip(chain, [*chain[1:], shared], strict=True):
        current.write_text(f"[include]\n\tpath = {following}\n")
    shared.write_text(f"[include]\n\tpath = {repo / 'y.gitconfig'}\n")
    (repo / "y.gitconfig").write_text(f"[include]\n\tpath = {repo / 'z.gitconfig'}\n")
    (repo / "z.gitconfig").write_text("[vp]\n\tprobe = read\n")
    with (repo / ".git" / "config").open("a") as config:
        # Git skips the long way, which reaches x.gitconfig nine includes deep.
        config.write(f'[includeIf "gitdir:/nowhere/"]\n\tpath = {chain[0]}\n')
        config.write(f"[include]\n\tpath = {shared}\n")
    assert _git(repo, "config", "vp.probe") == "read\n"

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/y.gitconfig"] == "ro"
    assert modes["/workspace/z.gitconfig"] == "ro"


@pytest.mark.parametrize(
    "include",
    [
        b"\xef\xbb\xbf[include]\n\tpath = ../team.gitconfig\n",
        b"[include]\n\tpath = ../team\\\n.gitconfig\n",
        b'[include]\n\tpath = "../team"".gitconfig" ; joined\n',
    ],
)
def test_includes_are_found_as_git_reads_them(repo: Path, include: bytes) -> None:
    """A byte order mark or a continued line must not hide an include from VibePod."""
    config = repo / ".git" / "config"
    original = config.read_bytes()
    marked = include.startswith(b"\xef\xbb\xbf")
    config.write_bytes(include + original if marked else original + include)
    (repo / "team.gitconfig").write_text("[vp]\n\tprobe = read\n")
    assert _git(repo, "config", "vp.probe") == "read\n"

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/team.gitconfig"] == "ro"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[core]\n\tworktree = ../../../libs/a\n", "../../../libs/a"),
        ('[Core]\n  WorkTree = "../with space" ; comment\n', "../with space"),
        ("[core] worktree = same-line # comment\n", "same-line"),
        ('[core]\n\tworktree = "quoted \\"name\\""\n', 'quoted "name"'),
        ("[core]\n\tworktree = first\n[core]\n\tworktree = last\n", "last"),
        ('[core "sub"]\n\tworktree = other\n[remote]\n\tworktree = other\n', None),
        ("[core]\n# worktree = commented\n", None),
        # As git reads them: a byte order mark, and a value continued on the next line.
        ("\ufeff[core]\n\tworktree = ../marked\n", "../marked"),
        ("[core]\n\tworktree = ../con\\\ntinued\n", "../continued"),
    ],
)
def test_the_submodule_working_tree_is_read_from_its_config(
    tmp_path: Path,
    text: str,
    expected: str | None,
) -> None:
    (tmp_path / "config").write_text(text)
    assert git_guard._config_value(tmp_path / "config", "core", "worktree") == expected


@pytest.mark.parametrize(
    ("value", "lands"),
    [
        ("local-config", ".git/local-config"),  # relative to the including file
        ("../shared.gitconfig", "shared.gitconfig"),
        ("{repo}/tools/git/config", "tools/git/config"),
    ],
)
def test_included_config_files_in_the_workspace_are_read_only(
    repo: Path,
    value: str,
    lands: str,
) -> None:
    """Git reads them as part of .git/config, fsmonitor and all."""
    target = repo / lands
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"[core]\n\tabbrev = 12\n")
    _git(repo, "config", "--add", "include.path", value.format(repo=repo))
    assert _git(repo, "config", "core.abbrev").strip() == "12"

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes[f"/workspace/{lands}"] == "ro"
    for pinned in Path(lands).parents[:-1]:
        assert modes[f"/workspace/{pinned.as_posix()}"] == "rw"


def test_a_missing_included_file_is_created_so_the_agent_cannot(repo: Path) -> None:
    _git(repo, "config", "--add", "include.path", "local/dir/config")
    # Conditions are not evaluated: the agent can switch branches.
    _git(repo, "config", "--add", "includeIf.onbranch:elsewhere.path", "../branch.gitconfig")

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/.git/local/dir/config"] == "ro"
    assert modes["/workspace/.git/local"] == modes["/workspace/.git/local/dir"] == "rw"
    assert modes["/workspace/branch.gitconfig"] == "ro"
    assert (repo / "branch.gitconfig").read_bytes() == b""
    _git(repo, "status")


def test_includes_are_followed_as_deep_as_git_does(repo: Path, tmp_path: Path) -> None:
    _git(repo, "config", "--add", "include.path", "first")
    (repo / ".git" / "first").write_bytes(b"[include]\n\tpath = ../second.gitconfig\n")
    (repo / "second.gitconfig").write_bytes(b"[core]\n\tabbrev = 12\n")
    assert _git(repo, "config", "core.abbrev").strip() == "12"
    module = repo / ".git" / "modules" / "a"
    module.mkdir(parents=True)
    (module / "HEAD").write_text("ref: refs/heads/main\n")
    (module / "config").write_bytes(b'[includeIf "gitdir:/"]\n\tpath = submodule-config\n')
    # A loop ends, as it does in git.
    (module / "submodule-config").write_bytes(b"[include]\n\tpath = config\n")

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert modes["/workspace/.git/first"] == modes["/workspace/second.gitconfig"] == "ro"
    assert modes["/workspace/.git/modules/a/submodule-config"] == "ro"


def test_included_files_outside_the_workspace_are_left_alone(
    repo: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _git(repo, "config", "--add", "include.path", "~/personal.gitconfig")
    _git(repo, "config", "--add", "include.path", str(tmp_path / "team.gitconfig"))

    modes = _modes(git_guard.git_guard_mounts(repo, ["/workspace"]))

    assert set(modes) == {
        "/workspace/.git",
        "/workspace/.git/hooks",
        "/workspace/.git/info",
        "/workspace/.git/config",
    }
    assert not (tmp_path / "team.gitconfig").exists()


def test_a_link_on_the_way_to_an_included_file_is_never_mounted(
    repo: Path,
    tmp_path: Path,
) -> None:
    (tmp_path / "elsewhere").mkdir()
    (repo / "linked").symlink_to(tmp_path / "elsewhere")
    _git(repo, "config", "--add", "include.path", "../linked/gitconfig")
    with pytest.raises(ValueError, match="symlink"):
        git_guard.git_guard_mounts(repo, ["/workspace"])


def _within(seconds: float, call, unblock):
    """The result of *call*, which must not take longer than *seconds*."""
    result: dict = {}

    def target() -> None:
        try:
            result["value"] = call()
        except BaseException as exc:  # handed to the test below
            result["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        unblock()
        thread.join(5)
        pytest.fail("the guard waits on what a config names")
    if "error" in result:
        raise result["error"]
    return result["value"]


def _release(fifo: Path) -> None:
    with contextlib.suppress(OSError):
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))


@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_an_include_git_skips_cannot_stall_the_launch(
    repo: Path,
    tmp_path: Path,
    kind: str,
) -> None:
    """Every includeIf counts, so the guard reads targets git never opens itself."""
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    target = fifo if kind == "fifo" else Path("/dev/zero")
    _git(repo, "config", "includeIf.gitdir:/nowhere/.path", str(target))

    mounts = _within(
        10,
        lambda: git_guard.git_guard_mounts(repo, ["/workspace"]),
        lambda: _release(fifo),
    )

    assert "/workspace/.git/config" in _modes(mounts)


def test_an_included_file_in_the_workspace_that_is_not_a_file_stops_the_launch(
    repo: Path,
) -> None:
    """Git would read it, and the agent could put a file of its own in its place."""
    fifo = repo / "local.gitconfig"
    os.mkfifo(fifo)
    _git(repo, "config", "includeIf.gitdir:/nowhere/.path", "../local.gitconfig")

    with pytest.raises(ValueError, match="not a regular file"):
        _within(
            10,
            lambda: git_guard.git_guard_mounts(repo, ["/workspace"]),
            lambda: _release(fifo),
        )


def test_a_config_too_large_to_read_whole_stops_the_launch(repo: Path, monkeypatch) -> None:
    """Read in part, it could hide an include."""
    monkeypatch.setattr(git_guard, "_MAX_CONFIG_BYTES", 512)
    with (repo / ".git" / "config").open("a") as config:
        config.write("# padding\n" * 60 + "[include]\n\tpath = ../local.gitconfig\n")

    with pytest.raises(ValueError, match="larger than"):
        git_guard.git_guard_mounts(repo, ["/workspace"])


def test_a_linked_worktree_as_workspace_keeps_its_pointer(repo: Path) -> None:
    linked = repo.parent / "linked"
    _git(repo, "worktree", "add", "--quiet", str(linked), "-b", "other")
    assert _modes(git_guard.git_guard_mounts(linked, ["/workspace"])) == {"/workspace/.git": "ro"}


@pytest.mark.parametrize("config", ["common", "worktree", "submodule"])
def test_includes_into_a_workspace_with_its_git_directory_elsewhere_are_protected(
    repo: Path,
    tmp_path: Path,
    config: str,
) -> None:
    """A linked worktree or a submodule reads configuration from outside the workspace."""
    if config == "submodule":
        _add_submodule(repo, _source(tmp_path, "a"), "libs/a")
        workspace = repo / "libs" / "a"
        settings = repo / ".git" / "modules" / "libs" / "a" / "config"
    else:
        workspace = tmp_path / "linked"
        _git(repo, "config", "extensions.worktreeConfig", "true")
        _git(repo, "worktree", "add", "--quiet", str(workspace), "-b", "other")
        settings = repo / ".git" / "config"
        if config == "worktree":
            settings = repo / ".git" / "worktrees" / "linked" / "config.worktree"
    with settings.open("a") as handle:
        handle.write(f"[include]\n\tpath = {workspace / 'team.gitconfig'}\n")
    (workspace / "team.gitconfig").write_text("[vp]\n\tprobe = read\n")
    assert _git(workspace, "config", "vp.probe") == "read\n"

    modes = _modes(git_guard.git_guard_mounts(workspace, ["/workspace"]))

    assert modes["/workspace/team.gitconfig"] == "ro"


@pytest.mark.parametrize(
    "source",
    ["{repo}", "{repo}/..", "{repo}/.git", "{repo}/.git/hooks", "{repo}/libs", "{repo}/team"],
)
def test_a_writable_volume_that_reaches_protected_files_another_way_stops_the_launch(
    repo: Path,
    tmp_path: Path,
    source: str,
) -> None:
    """Mounted again elsewhere, the workspace's git files would be writable there."""
    _add_submodule(repo, _source(tmp_path, "a"), "libs/a")
    (repo / "team").mkdir()
    with (repo / ".git" / "config").open("a") as config:
        config.write("[include]\n\tpath = ../team/gitconfig\n")
    volume = (source.format(repo=repo), "/alias", "rw,z")

    with pytest.raises(ValueError, match="writable"):
        git_guard.git_guard_mounts(repo, ["/workspace"], volumes=[volume])


@pytest.mark.parametrize(
    "volume",
    [
        ("{repo}", "/alias", "ro"),
        ("{repo}/src", "/src", "rw"),
        ("{tmp}/elsewhere", "/elsewhere", "rw"),
        ("cache", "/cache", "rw"),
    ],
)
def test_other_volumes_launch_as_before(
    repo: Path,
    tmp_path: Path,
    volume: tuple[str, str, str],
) -> None:
    (repo / "src").mkdir()
    (tmp_path / "elsewhere").mkdir()
    source = volume[0].format(repo=repo, tmp=tmp_path)
    mounts = git_guard.git_guard_mounts(repo, ["/workspace"], volumes=[(source, *volume[1:])])
    assert _modes(mounts)["/workspace/.git/config"] == "ro"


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


def _redirect_to_a_copy(repo: Path) -> Path:
    """Send git to a copy of the metadata that the agent can write, and break the original."""
    shutil.copytree(repo / ".git", repo / "copy")
    planted = repo / ".git" / "commondir"
    planted.write_text("../copy\n")
    shutil.rmtree(repo / ".git" / "objects")
    _git(repo, "status")  # git on the host follows it
    return planted


def test_a_redirect_is_disarmed_after_a_run_even_when_git_cannot_list_submodules(
    repo: Path,
) -> None:
    planted = _redirect_to_a_copy(repo)

    assert git_guard.restore_git_redirects(repo) == [planted]
    assert not planted.exists()


def test_a_redirect_is_disarmed_at_launch_even_when_git_cannot_list_submodules(
    repo: Path,
) -> None:
    planted = _redirect_to_a_copy(repo)

    with pytest.raises(ValueError, match="Could not list the submodules"):
        git_guard.git_guard_mounts(repo, ["/workspace"])
    assert not planted.exists()


def test_a_redirect_in_a_submodule_git_cannot_read_is_disarmed_too(
    repo: Path,
    tmp_path: Path,
) -> None:
    embedded = _embed(repo, _source(tmp_path, "a"), "libs/a")
    planted = embedded / "commondir"
    planted.write_text("../../elsewhere\n")
    (embedded / "index").write_bytes(b"not an index")

    assert git_guard.restore_git_redirects(repo) == [planted]


@pytest.mark.parametrize("blocker", ["directory", "file", "every name"])
def test_a_redirect_is_disarmed_even_when_the_agent_took_the_name_it_is_renamed_to(
    repo: Path,
    blocker: str,
) -> None:
    git_dir = repo / ".git"
    planted = git_dir / "commondir"
    planted.write_text("../../elsewhere\n")
    taken = [git_dir / "commondir.removed-by-vibepod"]
    if blocker == "every name":
        taken += [git_dir / f"commondir.removed-by-vibepod.{n}" for n in range(1, 100)]
    for n, name in enumerate(taken):
        if blocker == "directory" or (blocker == "every name" and n % 2):
            name.mkdir()
        else:
            name.write_text("the agent's\n")

    assert git_guard.restore_git_redirects(repo) == [planted]

    assert not os.path.lexists(planted)
    for name in taken:  # nothing of the agent's is overwritten
        assert name.is_dir() or name.read_text() == "the agent's\n"
    if blocker != "every name":
        assert (git_dir / "commondir.removed-by-vibepod.1").read_text() == "../../elsewhere\n"


def test_a_redirect_planted_while_a_container_runs_is_disarmed_when_it_exits(repo: Path) -> None:
    """Tasks and detached runs: nothing in `vp` waits for them, a watcher does."""
    planted = repo / ".git" / "commondir"

    def wait_for_exit() -> bool:
        planted.write_text("../../elsewhere\n")  # the agent, before it exits
        return True

    assert git_guard.disarm_after_exit(wait_for_exit, repo, sleep=pytest.fail) == [planted]
    assert not planted.exists()


def test_the_watcher_waits_until_the_exit_is_established(repo: Path) -> None:
    """A dropped wait, a daemon that cannot be reached or a container yet to start end nothing."""
    planted = repo / ".git" / "commondir"
    outcomes: list[object] = [ConnectionError("restarting"), False, *[RuntimeError()] * 7, True]
    disarmed: list[bool] = []

    def wait_for_exit() -> bool:
        disarmed.append(not planted.exists())
        planted.write_text("../../elsewhere\n")
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return bool(outcome)

    naps: list[float] = []
    assert git_guard.disarm_after_exit(wait_for_exit, repo, sleep=naps.append) == [planted]
    assert naps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]
    # Each time the state is unknown, what the agent planted until then is taken out.
    assert disarmed == [True] * 10
    assert not planted.exists()


def test_a_submodule_taken_out_of_the_index_is_still_disarmed_after_the_run(
    repo: Path,
    tmp_path: Path,
) -> None:
    embedded = _embed(repo, _source(tmp_path, "a"), "libs/a", register=False)
    found: list[Path] = []
    git_guard.git_guard_mounts(repo, ["/workspace"], found=found)
    assert embedded in found
    # The agent, with the protected files left as they are:
    _git(repo, "update-index", "--force-remove", "libs/a")
    planted = embedded / "commondir"
    planted.write_text("../../elsewhere\n")
    assert git_guard.restore_git_redirects(repo) == []

    assert git_guard.restore_git_redirects(repo, found) == [planted]


def test_a_known_git_directory_outside_the_workspace_is_left_alone(
    repo: Path,
    tmp_path: Path,
) -> None:
    other = tmp_path / "other" / ".git"
    other.mkdir(parents=True)
    (other / "commondir").write_text("../..\n")
    (repo / "link").symlink_to(other.parent)

    assert git_guard.restore_git_redirects(repo, [other, repo / "link" / ".git"]) == []
    assert (other / "commondir").exists()


def test_the_watcher_runs_on_its_own(repo: Path, monkeypatch) -> None:
    spawned: list[tuple[str, ...]] = []
    monkeypatch.setattr(git_guard, "start_vp_helper", lambda *args: spawned.append(args))
    git_guard.start_redirect_watcher("cid123", repo, [repo / ".git", repo / "libs/a/.git"])
    assert spawned == [
        ("task", "_disarm-git", "cid123", str(repo), str(repo / ".git"), str(repo / "libs/a/.git")),
    ]


def test_the_watcher_command_disarms_without_a_daemon_and_keeps_watching(
    repo: Path,
    tmp_path: Path,
) -> None:
    """The hidden command as the watcher runs it; with no engine to ask it cannot know the end."""
    planted = repo / ".git" / "commondir"
    planted.write_text("../../elsewhere\n")
    src = Path(git_guard.__file__).resolve().parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": str(src),
        "DOCKER_HOST": f"unix://{tmp_path / 'no-engine.sock'}",
        "CONTAINER_HOST": f"unix://{tmp_path / 'no-engine.sock'}",
    }
    command = ["task", "_disarm-git", "cid123", str(repo), str(repo / ".git")]
    watcher = subprocess.Popen(
        [sys.executable, "-m", "vibepod.cli", *command],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(600):
            if not planted.exists() or watcher.poll() is not None:
                break
            threading.Event().wait(0.1)
        assert watcher.poll() is None, watcher.stderr.read() if watcher.stderr else ""
        assert not planted.exists()
        assert (repo / ".git" / "commondir.removed-by-vibepod").exists()
    finally:
        watcher.kill()
        watcher.wait()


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
