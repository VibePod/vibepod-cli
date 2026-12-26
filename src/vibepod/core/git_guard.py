"""Keep an agent from rewriting what git on the host runs.

Git runs programs that a repository's own files name: ``core.fsmonitor``, ``core.pager``,
filters and hooks, among others. The workspace is the user's working copy, so an agent that can
write ``.git/config`` gets the host to run a command as soon as a shell prompt or an editor
calls ``git status``. The files that decide this are therefore mounted read-only in the
container. A ``config.worktree`` that git would read but that does not exist yet is created
empty first, since only an existing file can be mounted.

Read-only files alone are not enough. The agent could rename ``.git`` and put its own in its
place, so each git directory, and each directory on the way to it, is also mounted onto itself:
a mount point cannot be renamed or removed. And it can still add files to a git directory, which
it must for commits. One of those, ``commondir``, sends git to another configuration, so it is
taken out again after the run and before the next.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from pathlib import Path

from vibepod.core.config import _load_yaml, get_global_config_path
from vibepod.core.docker import bind_mode
from vibepod.utils.console import warning

PROTECT_ENV = "VP_PROTECT_GIT"
# Directories git runs programs from or reads attributes in; created when missing, so that the
# agent cannot create them itself.
_READ_ONLY_DIRS = ("hooks", "info")
# Files in a linked worktree's administrative directory that say where its repository is.
_LINK_FILES = ("commondir", "gitdir")
# Read after ``config`` by the repository and by each of its linked worktrees once
# ``extensions.worktreeConfig`` is set.
_WORKTREE_CONFIG = "config.worktree"
_REMOVED_SUFFIX = ".removed-by-vibepod"


def git_protected() -> bool:
    """True unless ``protect_git: false`` in the global config or ``VP_PROTECT_GIT=false``.

    The project config is not asked: an agent can write it.
    """
    raw = os.environ.get(PROTECT_ENV)
    if raw is not None:
        return raw.strip().lower() != "false"
    return _load_yaml(get_global_config_path()).get("protect_git", True) is not False


def _reject_link(path: Path) -> None:
    # A link an earlier session planted would mount what it points to on the host.
    if path.is_symlink():
        raise ValueError(
            f"{path} is a symlink, which VibePod does not mount. Replace it with what it points "
            f"to, or launch with {PROTECT_ENV}=false if you made it yourself.",
        )


def _reads_worktree_config(git_dir: Path) -> bool:
    """True when git may read ``config.worktree`` files for the repository at *git_dir*.

    Git takes ``extensions.worktreeConfig`` from the ``config`` file itself, never through an
    include, so finding the name anywhere in that file errs on the safe side.
    """
    try:
        return b"worktreeconfig" in (git_dir / "config").read_bytes().lower()
    except OSError:
        return False


def _create_empty(path: Path) -> None:
    """Create *path* as an empty file unless something is there already."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
    except FileExistsError:
        pass


def _linked_worktrees(git_dir: Path) -> list[Path]:
    """The entries of *git_dir*'s ``worktrees`` directory, one per linked worktree."""
    linked = git_dir / "worktrees"
    if linked.is_symlink() or not linked.is_dir():
        return []
    return sorted(linked.iterdir())


def _submodule_dirs(dot_git: Path) -> Iterator[Path]:
    """The git directories of absorbed submodules, nested ones included."""
    modules = dot_git / "modules"
    if modules.is_symlink() or not modules.is_dir():
        return
    for root, dirs, files in os.walk(modules):
        if "HEAD" in files and "config" in files:
            yield Path(root)
            # Submodules may nest; nothing else in a git directory holds another one.
            dirs[:] = [name for name in dirs if name == "modules"]


def _git_dirs(workspace: Path) -> list[Path]:
    dot_git = workspace / ".git"
    if dot_git.is_symlink() or not dot_git.is_dir():
        return []
    return [dot_git, *_submodule_dirs(dot_git)]


def _sources(workspace: Path) -> list[tuple[Path, str]]:
    """What to mount over the workspace, as (host path, mode)."""
    dot_git = workspace / ".git"
    _reject_link(dot_git)
    if dot_git.is_file():
        # A linked worktree or submodule: the file names the git directory, which lies outside
        # the workspace and is not mounted.
        return [(dot_git, "ro")]
    sources: list[tuple[Path, str]] = []

    def pin(directory: Path) -> None:
        """Make the directory and its parents up to .git mount points, so none can be renamed."""
        for path in reversed([directory, *directory.parents]):
            if (path == dot_git or dot_git in path.parents) and (path, "rw") not in sources:
                sources.append((path, "rw"))

    def protect(path: Path, *, create: bool = False) -> None:
        """Mount the file read-only where it exists, after creating it when *create* is set.

        A missing file cannot be mounted, and the agent could create it in the directory, which
        stays writable. The empty file means the same to git as no file.
        """
        _reject_link(path)
        if create:
            _create_empty(path)
        if path.is_file():
            sources.append((path, "ro"))

    for git_dir in _git_dirs(workspace):
        pin(git_dir)
        for name in _READ_ONLY_DIRS:
            _reject_link(git_dir / name)
            (git_dir / name).mkdir(exist_ok=True)
            sources.append((git_dir / name, "ro"))
        worktree_config = _reads_worktree_config(git_dir)
        protect(git_dir / "config")
        protect(git_dir / _WORKTREE_CONFIG, create=worktree_config)
        # Linked worktrees elsewhere on the host find their configuration through these.
        for entry in _linked_worktrees(git_dir):
            _reject_link(entry)
            if not entry.is_dir():
                continue
            pin(entry)
            for name in _LINK_FILES:
                protect(entry / name)
            protect(entry / _WORKTREE_CONFIG, create=worktree_config)
    return sources


def git_guard_mounts(
    workspace: Path,
    targets: Iterable[str],
    existing: Iterable[str] = (),
) -> list[tuple[str, str, str]]:
    """The bind mounts that protect the git metadata of *workspace*.

    *targets* are the container paths the workspace is mounted at. Those that *existing* mount
    targets already protect, as in the clones of ``vp board work``, are left alone. Raises
    ValueError for git metadata that cannot be mounted safely.
    """
    if not git_protected():
        return []
    taken = tuple(existing)
    open_targets = [
        target for target in targets if not any(t.startswith(f"{target}/.git") for t in taken)
    ]
    if not open_targets:
        return []
    restore_git_redirects(workspace)
    return [
        (str(path), f"{target}/{path.relative_to(workspace).as_posix()}", bind_mode(path, mode))
        for path, mode in _sources(workspace)
        for target in open_targets
    ]


def restore_git_redirects(workspace: Path) -> list[Path]:
    """Disarms ``commondir`` files in the workspace's own git directories; returns them.

    Git writes that file for linked worktrees only, under ``.git/worktrees``. Directly in a git
    directory it makes git on the host read the configuration of another one.
    """
    if not git_protected():
        return []
    found = []
    for git_dir in _git_dirs(workspace):
        planted = git_dir / "commondir"
        if not os.path.lexists(planted):
            continue
        aside = planted.with_name(planted.name + _REMOVED_SUFFIX)
        try:
            os.replace(planted, aside)
        except OSError as exc:
            warning(f"{planted} sends git on this host to other settings; remove it: {exc}")
            continue
        warning(
            f"{planted} would send git on this host to a configuration an agent can write. "
            f"Renamed it to {aside.name}; look at it before you run git here.",
        )
        found.append(planted)
    return found
