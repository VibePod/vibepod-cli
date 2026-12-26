"""Keep an agent from rewriting what git on the host runs.

Git runs programs that a repository's own files name: ``core.fsmonitor``, ``core.pager``,
filters and hooks, among others. The workspace is the user's working copy, so an agent that can
write ``.git/config`` gets the host to run a command as soon as a shell prompt or an editor
calls ``git status``. The files that decide this are therefore mounted read-only in the
container, and so are the files that configuration includes. A ``config.worktree`` or an
included file that git would read but that does not exist yet is created empty first, since only
an existing file can be mounted.

Read-only files alone are not enough. The agent could rename ``.git`` and put its own in its
place, so each git directory, and each directory on the way to it, is also mounted onto itself:
a mount point cannot be renamed or removed. A submodule's working tree has a ``.git`` file that
tells git where its git directory is; it is mounted read-only, and the directories on the way to
it onto themselves, for the same reason. A submodule that keeps its git directory in its working
tree gets the same protection as the workspace's own; the index says where submodules are, as it
does for git on the host. And the agent can still add files to a git directory,
which it must for commits. One of those, ``commondir``, sends git to another configuration, so it
is taken out again when the container exits and before the next launch.
"""

from __future__ import annotations

import functools
import os
import stat
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from vibepod.core.background import start_vp_helper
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
# How long apart a wait for a container's exit is tried again when it ends without one: at
# first, and at most.
_WAIT_RETRY_FIRST = 1.0
_WAIT_RETRY_MAX = 60.0
# As deep as git follows includes before it gives up.
_MAX_INCLUDE_DEPTH = 10
# Git config files are small. A larger one stops the launch rather than being read in part,
# which could miss an include further in.
_MAX_CONFIG_BYTES = 1 << 20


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


def _read_bytes(path: Path) -> bytes | None:
    """The content of the regular file at *path*; None when there is none.

    The agent can name a pipe, a terminal or ``/dev/zero`` where a config file is expected, and
    in an ``includeIf`` that git itself skips: a plain read would wait for it or never end.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError:
        regular = False
    if not regular:
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(_MAX_CONFIG_BYTES + 1)
    if len(data) > _MAX_CONFIG_BYTES:
        raise ValueError(f"{path} is larger than VibePod reads as git configuration")
    return data


def _read_text(path: Path) -> str | None:
    data = _read_bytes(path)
    return None if data is None else data.decode("utf-8", errors="replace")


def _reads_worktree_config(git_dir: Path) -> bool:
    """True when git may read ``config.worktree`` files for the repository at *git_dir*.

    Git takes ``extensions.worktreeConfig`` from the ``config`` file itself, never through an
    include, so finding the name anywhere in that file errs on the safe side.
    """
    return "worktreeconfig" in (_read_text(git_dir / "config") or "").lower()


def _create_empty(path: Path) -> None:
    """Create *path* as an empty file unless something is there already."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
    except FileExistsError:
        pass


@functools.lru_cache(maxsize=128)
def _parse_config(data: bytes) -> tuple[tuple[str, bool, str, str], ...]:
    """(section, has a subsection, key, value) of each setting in the git config *data*.

    Git reads it, so that a byte order mark, a continued line or quoting means what it means
    to git on the host. Includes are not followed. Empty when git is not installed or cannot
    read the file: then git on the host never gets past it either.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = subprocess.run(
            ["git", "config", "--file", "-", "--no-includes", "--list", "-z"],
            input=data,
            cwd=os.path.abspath(os.sep),
            env=env,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        return ()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Could not read git configuration: {exc}") from exc
    if result.returncode != 0:
        return ()
    entries = []
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        key, _, value = record.partition(b"\n")
        # section[.subsection].key; git gives section and key in lower case.
        section, _, rest = os.fsdecode(key).partition(".")
        entry = rest.rpartition(".")[2]
        entries.append((section.lower(), "." in rest, entry.lower(), os.fsdecode(value)))
    return tuple(entries)


def _config_entries(path: Path) -> tuple[tuple[str, bool, str, str], ...]:
    """The settings in the git config file at *path*, as :func:`_parse_config` gives them."""
    data = _read_bytes(path)
    return _parse_config(data) if data else ()


def _config_value(path: Path, section: str, key: str) -> str | None:
    """The value of *section*.*key* in the git config file at *path*; None when not set."""
    values = [
        value
        for name, subsection, entry, value in _config_entries(path)
        if (name, subsection, entry) == (section, False, key)
    ]
    return values[-1] if values else None


def _included_paths(config: Path) -> list[str]:
    """The files that *config* includes with ``include.path`` or ``includeIf.<cond>.path``.

    Conditions are not evaluated: some depend on the branch, which the agent can switch.
    """
    return [
        value
        for name, subsection, entry, value in _config_entries(config)
        if entry == "path"
        and value
        and (name, subsection) in {("include", False), ("includeif", True)}
    ]


def _real_path(path: Path, workspace: Path) -> Path:
    """The absolute *path* with its symlinks resolved as the system does; none in *workspace*.

    The agent can replace a symlink in the workspace, and with it where the path leads.
    """
    current = Path(path.anchor)
    parts = list(path.parts[1:])
    hops = 0
    while parts:
        part = parts.pop(0)
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        if not candidate.is_symlink():
            current = candidate
            continue
        if workspace in candidate.parents:
            _reject_link(candidate)
        hops += 1
        if hops > 40:
            raise ValueError(f"{path} goes through too many symlinks")
        link = Path(os.readlink(candidate))
        if link.is_absolute():
            current = Path(link.anchor)
        parts[:0] = link.parts[1:] if link.is_absolute() else link.parts
    return current


def _gitfile_target(dot_git: Path, workspace: Path) -> Path | None:
    """The git directory that a ``.git`` file names; raises ValueError for a symlink in *workspace*.

    The file can be read-only and still lead through a symlink that the agent can replace.
    """
    line = next(iter((_read_text(dot_git) or "").splitlines()), "")
    if not line.startswith("gitdir: "):
        return None
    return _real_path(dot_git.parent.absolute() / line[len("gitdir: ") :], workspace)


def _common_dir(git_dir: Path) -> Path:
    """The git directory whose ``config`` the repository at *git_dir* reads.

    A linked worktree's own git directory names it in ``commondir``.
    """
    value = next(iter((_read_text(git_dir / "commondir") or "").splitlines()), "")
    return Path(os.path.realpath(git_dir / value)) if value else git_dir


def _worktree_entry(git_dir: Path) -> bool:
    """True for the git directory of a linked worktree, as ``git worktree add`` writes it.

    It lies in the ``worktrees`` directory of the repository it belongs to, and its
    ``commondir`` leads back to that repository, which is all git ever writes there.
    """
    value = next(iter((_read_text(git_dir / "commondir") or "").splitlines()), "")
    return git_dir.parent.name == "worktrees" and value == "../.."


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
        # Git needs no config file in a git directory; the agent could write one there.
        if "HEAD" in files and ("config" in files or "objects" in dirs):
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


def _gitlinks(git_dir: Path, tree: Path, *, own_common_dir: bool) -> list[Path]:
    """The submodules that the index of the repository at *git_dir* places in *tree*.

    ``git status`` on the host looks into each of them. Asked of git with the repository's
    fsmonitor off, which is the one setting that has ``git ls-files`` run a program, and without
    hooks. With *own_common_dir* a ``commondir`` file, which only the agent would have put there,
    is ignored. Empty when git is not installed, as then nothing on the host runs it either.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_DIR=str(git_dir), GIT_WORK_TREE=str(tree), GIT_OPTIONAL_LOCKS="0")
    if own_common_dir:
        env["GIT_COMMON_DIR"] = str(git_dir)
    command = ["git", "-c", "core.fsmonitor=", "-c", f"core.hooksPath={os.devnull}"]
    try:
        result = subprocess.run(
            [*command, "ls-files", "--stage", "-z"],
            cwd=tree,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except FileNotFoundError:
        return []
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Could not list the submodules in {tree}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"Could not list the submodules in {tree}: {detail}")
    links = set()
    for record in result.stdout.split(b"\0"):
        meta, _, name = record.partition(b"\t")
        if not meta.startswith(b"160000 "):
            continue
        relative = Path(os.fsdecode(name))
        # The agent can write the index, and git lists whatever it holds: a path that leaves
        # the tree leads to nothing the agent could write.
        if not relative.parts or relative.anchor or ".." in relative.parts:
            continue
        links.add(tree / relative)
    return sorted(links)


def _crosses_link(workspace: Path, path: Path) -> bool:
    """True when *path*, or a directory on the way to it in *workspace*, is a symlink."""
    return any(workspace in part.parents and part.is_symlink() for part in [path, *path.parents])


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_dev, status.st_ino


def _git_dirs(
    workspace: Path,
    found: list[Path],
    pointers: list[Path] | None = None,
) -> list[Path]:
    """Add the git directories in the workspace that git on the host may use to *found*.

    The workspace's own and its absorbed submodules', and those of submodules that keep theirs
    in their working tree, nested ones included. A submodule reached through a symlink is left
    out: what the link points to is either outside the workspace or the agent's own work. The
    ``.git`` files of the submodules that an index lists are added to *pointers*.

    Asking git where the submodules are can fail, and the agent can make it fail. *found* then
    holds every git directory seen until then, each repository's own among them, so that their
    redirects can still be disarmed.
    """
    dot_git = workspace / ".git"
    if dot_git.is_symlink():
        return found
    if dot_git.is_dir():
        top = dot_git
    elif dot_git.is_file() and (outside := _gitfile_target(dot_git, workspace)) is not None:
        top = outside
    else:
        return found
    # The agent can write git directories whose working tree leads back to one already seen,
    # under another name too, so each is collected once and its index read once.
    seen: set[tuple[int, int]] = set()
    walked: set[tuple[int, int]] = set()
    # Where the index of a superproject checks a git directory out. Git goes there from the
    # superproject whether or not the submodule's config names it in core.worktree.
    trees: dict[tuple[int, int], Path] = {}
    pending: list[Path] = []

    def collect(root: Path) -> None:
        for git_dir in _repository_dirs(root):
            key = _identity(git_dir)
            if key is None or key in seen:
                continue
            seen.add(key)
            if workspace in git_dir.parents:
                found.append(git_dir)
            pending.append(git_dir)

    if (top_key := _identity(top)) is not None:
        trees[top_key] = workspace
    collect(top)
    while pending:
        git_dir = pending.pop(0)
        key = _identity(git_dir)
        if key is None or key in walked:
            continue
        tree = trees.get(key) or _working_tree(git_dir)
        if tree is None or not (tree == workspace or workspace in tree.parents):
            continue
        # A planted config link stops the launch below, with a clearer message than git's.
        if not (git_dir / "HEAD").is_file() or (git_dir / "config").is_symlink():
            continue
        if not tree.is_dir():
            continue
        walked.add(key)
        inside = workspace in git_dir.parents
        # A submodule can be a linked worktree of another one. Its commondir is git's own then,
        # and leads to a repository protected here too.
        shared = _worktree_entry(git_dir) and _identity(git_dir.parent.parent) in seen
        for link in _gitlinks(git_dir, tree, own_common_dir=inside and not shared):
            embedded = link / ".git"
            crosses = _crosses_link(workspace, embedded)
            if embedded.is_dir():
                if crosses:
                    continue
                target: Path | None = embedded
            elif os.path.lexists(embedded):
                if pointers is not None:
                    pointers.append(embedded)  # a link on the way stops the launch there
                target = None if crosses else _gitfile_target(embedded, workspace)
            else:
                continue
            if target is None or (target_key := _identity(target)) is None:
                continue
            trees.setdefault(target_key, link)
            collect(target)
            pending.append(target)
    return found


def _sources(
    workspace: Path,
    git_dirs: list[Path],
    pointers: Iterable[Path] = (),
) -> list[tuple[Path, str]]:
    """What to mount over the workspace, as (host path, mode), for the *git_dirs* in it.

    *pointers* are the ``.git`` files of submodules, as the index places them.
    """
    dot_git = workspace / ".git"
    _reject_link(dot_git)
    mounts: dict[Path, str] = {}

    def add(path: Path, mode: str) -> None:
        # Read-only wins: a read-only mount is a mount point too.
        if mounts.get(path) != "ro":
            mounts[path] = mode

    def pin(directory: Path) -> None:
        """Mount the directory and its parents in the workspace onto themselves.

        A mount point cannot be renamed, so none of them can be replaced.
        """
        for path in reversed([directory, *directory.parents]):
            if workspace in path.parents and path not in mounts:
                _reject_link(path)
                add(path, "rw")

    def protect(path: Path, *, create: bool = False) -> None:
        """Mount the file read-only where it exists, after creating it when *create* is set.

        A missing file cannot be mounted, and the agent could create it in the directory, which
        stays writable. The empty file means the same to git as no file.
        """
        _reject_link(path)
        if create:
            _create_empty(path)
        if path.is_file():
            add(path, "ro")
        elif os.path.lexists(path):
            # Git would read it, and the agent could put a file of its own in its place.
            raise ValueError(
                f"{path} is not a regular file, which VibePod cannot mount read-only. Remove "
                f"it, or launch with {PROTECT_ENV}=false if you made it yourself.",
            )

    # How few includes deep each config file was reached. Git counts the depth along the way it
    # takes, and the way found first can be a longer one that git skips: a file reached again on
    # a shorter way is read again. At most ten times, as each time is shallower.
    shallowest: dict[Path, int] = {}

    def protect_includes(config: Path, depth: int = 0) -> None:
        """Protect the files that *config* includes in the workspace, as deep as git follows."""
        if depth >= min(_MAX_INCLUDE_DEPTH, shallowest.get(config, _MAX_INCLUDE_DEPTH)):
            return
        shallowest[config] = depth
        for value in _included_paths(config):
            value = os.path.expanduser(value)
            if value.startswith(("~", "%(prefix)/")):
                continue  # a home git cannot find either, or git's own installation
            target = _real_path(config.parent / value, workspace)
            if workspace in target.parents:
                target.parent.mkdir(parents=True, exist_ok=True)
                pin(target.parent)
                protect(target, create=True)
            protect_includes(target, depth + 1)

    def protect_pointer(git_dir: Path) -> None:
        """Protect the ``.git`` file that leads git from a submodule's working tree to *git_dir*.

        Pointed at a git directory of the agent's own, it would bypass everything else here.
        """
        tree = _working_tree(git_dir)
        if tree is not None and workspace in tree.parents:
            protect_pointer_file(tree / ".git")

    def protect_pointer_file(pointer: Path) -> None:
        tree = pointer.parent
        for path in reversed([pointer, *pointer.parents]):
            if workspace in path.parents:
                _reject_link(path)
        if pointer.is_file():
            pin(tree)
            add(pointer, "ro")

    if dot_git.is_file():
        # A linked worktree or submodule: the file names the git directory, which lies outside
        # the workspace and is not mounted. The submodules checked out here point into it, and
        # the configuration there can include files in the workspace.
        add(dot_git, "ro")
        outside = _gitfile_target(dot_git, workspace)
        if outside is not None:
            protect_includes(_common_dir(outside) / "config")
            for module in _repository_dirs(outside):
                protect_includes(module / "config")
                protect_includes(module / _WORKTREE_CONFIG)
                protect_pointer(module)

    for git_dir in git_dirs:
        pin(git_dir)
        for name in _READ_ONLY_DIRS:
            _reject_link(git_dir / name)
            (git_dir / name).mkdir(exist_ok=True)
            add(git_dir / name, "ro")
        worktree_config = _reads_worktree_config(git_dir)
        protect(git_dir / "config", create=True)
        protect(git_dir / _WORKTREE_CONFIG, create=worktree_config)
        protect_includes(git_dir / "config")
        protect_includes(git_dir / _WORKTREE_CONFIG)
        # Linked worktrees elsewhere on the host find their configuration through these.
        for entry in _linked_worktrees(git_dir):
            _reject_link(entry)
            if not entry.is_dir():
                continue
            pin(entry)
            for name in _LINK_FILES:
                protect(entry / name)
            protect(entry / _WORKTREE_CONFIG, create=worktree_config)
            protect_includes(entry / _WORKTREE_CONFIG)
        protect_pointer(git_dir)
    for pointer in pointers:
        protect_pointer_file(pointer)
    return list(mounts.items())


def git_guard_mounts(
    workspace: Path,
    targets: Iterable[str],
    existing: Iterable[str] = (),
    *,
    volumes: Iterable[tuple[str, str, str]] = (),
    found: list[Path] | None = None,
) -> list[tuple[str, str, str]]:
    """The bind mounts that protect the git metadata of *workspace*.

    *targets* are the container paths the workspace is mounted at. Those that *existing* mount
    targets already protect, as in the clones of ``vp board work``, are left alone. *volumes*
    are the user's own (source, target, mode) mounts. The git directories protected are added
    to *found*, for :func:`restore_git_redirects` after the run. Raises ValueError for git
    metadata that cannot be mounted safely, and for a writable volume that reaches it another
    way.
    """
    if not git_protected():
        return []
    taken = tuple(existing)
    open_targets = [
        target for target in targets if not any(t.startswith(f"{target}/.git") for t in taken)
    ]
    if not open_targets:
        return []
    git_dirs: list[Path] = []
    pointers: list[Path] = []
    try:
        _git_dirs(workspace, git_dirs, pointers)
    finally:
        # Also when the search fails: the launch stops, but git on the host goes on.
        _disarm_redirects(git_dirs)
    sources = _sources(workspace, git_dirs, pointers)
    root = Path(os.path.normpath(workspace))
    for path, _mode in sources:
        # Whatever the agent wrote into git's files, nothing from outside the workspace.
        if root not in Path(os.path.normpath(path)).parents:
            raise ValueError(f"{path} is not in the workspace {workspace}")
    _refuse_writable_aliases(sources, volumes)
    if found is not None:
        found.extend(git_dirs)
    return [
        (str(path), f"{target}/{path.relative_to(workspace).as_posix()}", bind_mode(path, mode))
        for path, mode in sources
        for target in open_targets
    ]


def _refuse_writable_aliases(
    sources: list[tuple[Path, str]],
    volumes: Iterable[tuple[str, str, str]],
) -> None:
    """Raise ValueError for a writable volume that holds, or lies in, a read-only source.

    Mounted read-only at the workspace targets only, the file would be writable at the target
    of such a volume. The project config, which the agent can write, can name volumes too.
    """
    protected = [Path(os.path.realpath(path)) for path, mode in sources if "ro" in mode.split(",")]
    for source, target, mode in volumes:
        if "ro" in mode.split(",") or not os.path.isabs(source):
            continue  # read-only, or a named volume
        real = Path(os.path.realpath(source))
        for path in protected:
            if real == path or real in path.parents or path in real.parents:
                raise ValueError(
                    f"the volume {source}:{target} would make {path} writable in the container. "
                    f"Mount it read-only, or launch with {PROTECT_ENV}=false if you trust the "
                    "agent with the workspace's git metadata.",
                )


def refuse_writable_aliases(
    mounts: Iterable[tuple[str, str, str]],
    volumes: Iterable[tuple[str, str, str]],
) -> None:
    """Raise ValueError for a writable volume that reaches a read-only one of *mounts* another way.

    For the read-only git mounts that ``vp board work`` brings for its clones. Nothing when the
    user turned the protection off.
    """
    if git_protected():
        _refuse_writable_aliases([(Path(source), mode) for source, _, mode in mounts], volumes)


def restore_git_redirects(workspace: Path, known: Iterable[Path] = ()) -> list[Path]:
    """Disarms ``commondir`` files in the workspace's own git directories; returns them.

    Git writes that file for linked worktrees only, under ``.git/worktrees``. Directly in a git
    directory it makes git on the host read the configuration of another one. *known* are the
    git directories found at launch: the agent can take a submodule out of the index, which
    hides it from a new search, and leave its git directory where git on the host finds it.
    """
    if not git_protected():
        return []
    git_dirs: list[Path] = []
    try:
        _git_dirs(workspace, git_dirs)
    except (OSError, ValueError) as exc:  # called after a run too, where it must not raise
        warning(f"Could not look for every redirect in {workspace / '.git'}: {exc}")
    for git_dir in known:
        if git_dir in git_dirs or workspace not in git_dir.parents:
            continue
        if not _crosses_link(workspace, git_dir):
            git_dirs.append(git_dir)
    return _disarm_redirects(git_dirs)


class WatcherNotStarted(RuntimeError):
    """The process that disarms a container's redirects could not start."""


def start_redirect_watcher(
    container_id: str,
    workspace: Path,
    known: Iterable[Path] = (),
) -> None:
    """Disarm the redirects in *workspace* once the container has exited, from a process of its own.

    Started for every protected container once it is created and before it starts, so that a
    launch that fails later, or a session that loses its terminal, still ends with the redirects
    disarmed. *known* are the git directories found at launch. Raises WatcherNotStarted when the
    process cannot start; the container must not start then, as nothing would disarm what it
    plants.
    """
    try:
        start_vp_helper("task", "_disarm-git", container_id, str(workspace), *map(str, known))
    except OSError as exc:
        raise WatcherNotStarted(str(exc)) from exc


def disarm_after_exit(
    wait_for_exit: Callable[[], bool],
    workspace: Path,
    known: Iterable[Path] = (),
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Path]:
    """Disarm the redirects in *workspace* once the container has exited.

    *wait_for_exit* waits while the container runs and returns True once it has exited or is
    gone. False, or an error such as a daemon that cannot be reached, leaves that open: the
    redirects planted until then are disarmed, and the wait is tried again, a little later each
    time and at most a minute apart, for as long as the container may still run.
    """
    known = list(known)
    delay = _WAIT_RETRY_FIRST
    while True:
        try:
            if wait_for_exit():
                break
        except Exception:  # the daemon dropped the wait or cannot be reached
            pass
        restore_git_redirects(workspace, known)
        sleep(delay)
        delay = min(delay * 2, _WAIT_RETRY_MAX)
    return restore_git_redirects(workspace, known)


def _set_aside(planted: Path) -> str | None:
    """Rename *planted* out of git's way; the new name, or None when it had to be removed.

    The agent can take the usual name first, as a directory for example, so the next free one
    is used, and when none is free the file goes.
    """
    base = planted.name + _REMOVED_SUFFIX
    for n in range(100):
        aside = planted.with_name(f"{base}.{n}" if n else base)
        if os.path.lexists(aside):
            continue
        try:
            os.rename(planted, aside)
        except OSError:
            continue  # taken in the meantime
        return aside.name
    os.unlink(planted)
    return None


def _disarm_redirects(git_dirs: list[Path]) -> list[Path]:
    found = []
    # The linked worktrees of these repositories need theirs, and get it read-only.
    repositories = {_identity(git_dir) for git_dir in git_dirs} - {None}
    for git_dir in git_dirs:
        planted = git_dir / "commondir"
        if not os.path.lexists(planted):
            continue
        if _worktree_entry(git_dir) and _identity(git_dir.parent.parent) in repositories:
            continue
        try:
            aside = _set_aside(planted)
        except OSError as exc:
            warning(f"{planted} sends git on this host to other settings; remove it: {exc}")
            continue
        done = f"Renamed it to {aside}; look at it" if aside else "Removed it; check the repository"
        warning(
            f"{planted} would send git on this host to a configuration an agent can write. "
            f"{done} before you run git here.",
        )
        found.append(planted)
    return found
