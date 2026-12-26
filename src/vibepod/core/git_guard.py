"""Keep an agent from rewriting what git on the host runs.

Git runs programs that a repository's own files name: ``core.fsmonitor``, ``core.pager``,
filters and hooks, among others. The workspace is the user's working copy, so an agent that can
write ``.git/config`` gets the host to run a command as soon as a shell prompt or an editor
calls ``git status``. The files that decide this are therefore mounted read-only in the
container. A ``config.worktree`` that git would read but that does not exist yet is created
empty first, since only an existing file can be mounted.

Read-only files alone are not enough. The agent could rename ``.git`` and put its own in its
place, so each git directory, and each directory on the way to it, is also mounted onto itself:
a mount point cannot be renamed or removed. A submodule's working tree has a ``.git`` file that
tells git where its git directory is; it is mounted read-only, and the directories on the way to
it onto themselves, for the same reason. And the agent can still add files to a git directory,
which it must for commits. One of those, ``commondir``, sends git to another configuration, so it
is taken out again after the run and before the next.
"""

from __future__ import annotations

import os
import re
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
_CONFIG_SECTION = re.compile(r'\s*\[\s*([A-Za-z0-9.-]+)\s*("(?:[^"\\]|\\.)*")?\s*\](.*)')
_CONFIG_ENTRY = re.compile(r"\s*([A-Za-z][A-Za-z0-9-]*)\s*(?:=(.*))?$")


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


def _config_text(raw: str) -> str:
    """A config value as git reads it: comment cut off, quotes removed, escapes applied."""
    value = space = ""
    quoted = False
    chars = iter(raw.lstrip())
    for char in chars:
        if not quoted and char in "#;":
            break
        if not quoted and char.isspace():
            space += char  # kept only between parts of the value
            continue
        if char == '"':
            quoted = not quoted
            continue
        if char == "\\":
            escaped = next(chars, "")
            char = {"n": "\n", "t": "\t", "b": "\b"}.get(escaped, escaped)
        value += space + char
        space = ""
    return value


def _config_value(path: Path, section: str, key: str) -> str | None:
    """The value of *section*.*key* in the git config file at *path*; None when not set.

    Reads the subset of git's syntax that git itself writes, and does not follow includes:
    enough for the settings git records in a submodule's own git directory.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    current = None
    value = None
    for line in lines:
        header = _CONFIG_SECTION.match(line)
        if header:
            current = header.group(1).lower() if header.group(2) is None else None
            line = header.group(3)
        entry = _CONFIG_ENTRY.match(line)
        if entry and current == section and entry.group(1).lower() == key:
            value = _config_text(entry.group(2) or "")
    return value


def _gitfile_target(dot_git: Path) -> Path | None:
    """The git directory that a ``.git`` file names."""
    try:
        line = next(iter(dot_git.read_text(encoding="utf-8", errors="replace").splitlines()), "")
    except OSError:
        return None
    if not line.startswith("gitdir: "):
        return None
    return Path(os.path.realpath(dot_git.parent / line[len("gitdir: ") :]))


def _working_tree(git_dir: Path) -> Path | None:
    """Where the submodule with the git directory *git_dir* is checked out."""
    value = _config_value(git_dir / "config", "core", "worktree")
    return Path(os.path.normpath(git_dir / value)) if value else None


def _linked_worktrees(git_dir: Path) -> list[Path]:
    """The entries of *git_dir*'s ``worktrees`` directory, one per linked worktree."""
    linked = git_dir / "worktrees"
    if linked.is_symlink() or not linked.is_dir():
        return []
    return sorted(linked.iterdir())


def _submodule_dirs(git_dir: Path) -> Iterator[Path]:
    """The git directories of the absorbed submodules that *git_dir* holds, not of theirs."""
    modules = git_dir / "modules"
    if modules.is_symlink() or not modules.is_dir():
        return
    for root, dirs, files in os.walk(modules):
        if "HEAD" in files and "config" in files:
            yield Path(root)
            dirs[:] = []


def _repository_dirs(git_dir: Path) -> Iterator[Path]:
    """*git_dir* and the git directories of the submodules below it, nested ones included.

    A linked worktree keeps the git directories of its submodules in its own entry under
    ``worktrees``, apart from those of the main worktree.
    """
    yield git_dir
    holders = [git_dir]
    holders += [entry for entry in _linked_worktrees(git_dir) if not entry.is_symlink()]
    for holder in holders:
        for module in _submodule_dirs(holder):
            yield from _repository_dirs(module)


def _git_dirs(workspace: Path) -> list[Path]:
    dot_git = workspace / ".git"
    if dot_git.is_symlink() or not dot_git.is_dir():
        return []
    return list(_repository_dirs(dot_git))


def _sources(workspace: Path) -> list[tuple[Path, str]]:
    """What to mount over the workspace, as (host path, mode)."""
    dot_git = workspace / ".git"
    _reject_link(dot_git)
    sources: list[tuple[Path, str]] = []

    def pin(directory: Path) -> None:
        """Mount the directory and its parents in the workspace onto themselves.

        A mount point cannot be renamed, so none of them can be replaced.
        """
        for path in reversed([directory, *directory.parents]):
            if workspace in path.parents and (path, "rw") not in sources:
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

    def protect_pointer(git_dir: Path) -> None:
        """Protect the ``.git`` file that leads git from a submodule's working tree to *git_dir*.

        Pointed at a git directory of the agent's own, it would bypass everything else here.
        """
        tree = _working_tree(git_dir)
        if tree is None or workspace not in tree.parents:
            return
        pointer = tree / ".git"
        for path in reversed([pointer, *pointer.parents]):
            if workspace in path.parents:
                _reject_link(path)
        if pointer.is_file():
            pin(tree)
            sources.append((pointer, "ro"))

    if dot_git.is_file():
        # A linked worktree or submodule: the file names the git directory, which lies outside
        # the workspace and is not mounted. The submodules checked out here point into it.
        sources.append((dot_git, "ro"))
        git_dir = _gitfile_target(dot_git)
        for module in _repository_dirs(git_dir) if git_dir is not None else ():
            protect_pointer(module)
        return sources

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
        protect_pointer(git_dir)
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
    try:
        git_dirs = _git_dirs(workspace)
    except OSError as exc:  # called after a run too, where it must not raise
        warning(f"Could not look for redirects in {workspace / '.git'}: {exc}")
        return []
    found = []
    for git_dir in git_dirs:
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
