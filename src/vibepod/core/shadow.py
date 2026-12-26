"""Hide the project's secret files from the agent.

The workspace mount brings ``.env`` files along, and with them keys the agent has no use for but
a prompt injection does. An empty file is mounted over each one, read-only. The files on the host
stay as they are.

The agent can write the workspace, so nothing in it decides what the next session may read. git's
index is not believed, only compared with. And the files hidden so far are remembered outside of
the workspace: the agent cannot move a file with a mount on it, but the directory around it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

from rich.markup import escape

from vibepod.core.config import _load_yaml, get_config_root, get_global_config_path
from vibepod.core.docker import bind_mode
from vibepod.core.tracked import MAX_BYTES, staged_content
from vibepod.utils.console import info, warning

SHADOW_ENV = "VP_SHADOW"
DEFAULT_PATTERNS = (".env", ".env.*")
# Templates that hold no secrets and tell the agent which variables there are.
TEMPLATES = (".example", ".sample", ".template", ".dist", ".defaults")
_SKIPPED_DIRS = frozenset({".git", "node_modules", ".venv", "venv"})
_MAX_DEPTH = 5
_SHOWN = 5
_UNKNOWN = -1


def shadow_patterns() -> list[str]:
    """The file names to hide: ``shadow`` in the global config, else the default.

    ``VP_SHADOW=false`` turns it off for one launch. The project config is not asked: an agent
    can write it, and would uncover the files for its next session.
    """
    if os.environ.get(SHADOW_ENV, "").strip().lower() == "false":
        return []
    value = _load_yaml(get_global_config_path()).get("shadow", list(DEFAULT_PATTERNS))
    if value is False or value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError("shadow must be a list of file name patterns such as '.env.*', or false")
    if any("/" in item for item in value):
        raise ValueError("shadow patterns match file names, so they cannot contain '/'")
    return value


def _secret_names(patterns: list[str]) -> Callable[[str], bool]:
    matches = re.compile("|".join(map(fnmatch.translate, patterns))).match

    def is_secret(name: str) -> bool:
        # A template can still be hidden by its own name.
        return bool(matches(name)) and (not name.endswith(TEMPLATES) or name in patterns)

    return is_secret


def _inode(path: Path) -> int | None:
    """What stays the same when a file moves; None without a file, _UNKNOWN when unreadable."""
    try:
        return path.lstat().st_ino
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return _UNKNOWN


def _search(
    root: Path,
    is_secret: Callable[[str], bool],
    *,
    everywhere: bool = False,
) -> tuple[set[Path], set[Path]]:
    """The files with a secret name, and the directories that cannot be looked into.

    Leaves out dependencies and what lies very deep, unless *everywhere*. Follows links to other
    directories in *root*: they may lead to one that it leaves out.
    """
    found: set[Path] = set()
    closed: set[Path] = set()
    queue = [(root, 0)]
    seen = {root}
    for directory, depth in queue:
        inner: list[tuple[str, Path]] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = directory / entry.name
                    if entry.is_symlink() and os.path.isdir(path):
                        path = Path(os.path.realpath(path))
                        if root in path.parents:
                            inner.append((entry.name, path))
                    elif entry.is_dir(follow_symlinks=False):
                        inner.append((entry.name, path))
                    elif is_secret(entry.name):
                        found.add(path)
                        if _inode(path) == _UNKNOWN:
                            closed.add(directory)
        except OSError:
            if directory == root:
                raise
            closed.add(directory)
        for name, path in sorted(inner):
            wanted = everywhere or (depth < _MAX_DEPTH and name not in _SKIPPED_DIRS)
            if wanted and path not in seen:
                seen.add(path)
                queue.append((path, depth + 1))
    return found, closed


def _record() -> Path:
    return get_config_root() / "shadow" / "hidden.json"


def _remembered(root: Path, is_secret: Callable[[str], bool]) -> dict[Path, int]:
    """The files below *root* that were hidden at earlier launches, with their inodes."""
    return {
        path: inode
        for path, inode in ((Path(name), inode) for name, inode in _read_record().items())
        if root in path.parents and is_secret(path.name)
    }


def _read_record() -> dict[str, int]:
    path = _record()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ValueError(f"{path} is damaged. Delete it to start over.")
    return data


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(name, 0o644)  # The user in the container may be another one.
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


def _remember(before: Iterable[Path], now: dict[Path, int]) -> None:
    known = _read_record()
    outdated = {str(path) for path in before}
    changed = {name: inode for name, inode in known.items() if name not in outdated}
    changed |= {str(path): inode for path, inode in now.items()}
    if changed != known:
        _write(_record(), json.dumps(changed, indent=2, sort_keys=True).encode())


def _find(
    root: Path,
    is_secret: Callable[[str], bool],
    before: dict[Path, int],
) -> tuple[set[Path], set[Path], dict[Path, int]]:
    """The files with a secret name, and the directories where those of *before* may be that
    are missing, along with these."""
    found, _ = _search(root, is_secret)
    # Those in places that the search leaves out. A link on the way makes it another place.
    found |= {
        path
        for path, inode in before.items()
        if _inode(path) == inode and os.path.realpath(path.parent) == str(path.parent)
    }

    def missing() -> dict[Path, int]:
        here = {_inode(path) for path in found}
        return {path: inode for path, inode in before.items() if inode not in here}

    if lost := missing():
        # Deleted, saved as a new file, or in a directory that the agent moved or closed.
        everything, closed = _search(root, is_secret, everywhere=True)
        found |= {path for path in everything if _inode(path) in lost.values()}
        lost = missing()
        if lost and closed:
            return found, closed, lost
    return found, set(), {}


def _names(root: Path, paths: Iterable[Path]) -> str:
    shown = [path.relative_to(root).as_posix() for path in sorted(paths)]
    more = f" and {len(shown) - _SHOWN} more" if len(shown) > _SHOWN else ""
    # The agent may have chosen the names: no markup and no control characters.
    text = "".join(c if c.isprintable() else "\ufffd" for c in ", ".join(shown[:_SHOWN]))
    return escape(text) + more


def _is_same(path: Path, content: bytes) -> bool:
    """True when the file at *path* has this *content*, apart from Windows line ends."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False
            data = handle.read(2 * MAX_BYTES)
    except OSError:
        return False
    return content in (data, data.replace(b"\r\n", b"\n"))


def _source(content: bytes) -> Path:
    """A file on the host with this *content*, to mount."""
    name = hashlib.sha256(content).hexdigest()[:32] if content else "empty"
    path = get_config_root() / "shadow" / name
    if not path.is_file() or path.read_bytes() != content:
        _write(path, content)
    return path


def shadow_mounts(
    workspace: Path,
    targets: Iterable[str],
    taken: Iterable[str] = (),
) -> list[tuple[str, str, str]]:
    """Mounts of an empty file over each secret file of *workspace*, at every container path in
    *targets*. Where the user mounts something of their own, at a path in *taken*, the workspace's
    files are covered already and stay alone.

    Files that are as git has them are no secret, and an empty file in their place would look
    like a change to commit. Where only the host's version is one, the agent gets git's.

    Raises ValueError for unusable settings."""
    patterns = shadow_patterns()
    if not patterns:
        return []
    root = Path(os.path.realpath(workspace))
    is_secret = _secret_names(patterns)
    before = _remembered(root, is_secret)
    found, closed, lost = _find(root, is_secret, before)
    links = {path for path in found if os.path.islink(path)}
    files = {path for path in found - links if closed.isdisjoint(path.parents)}
    staged = staged_content(root, files)
    same = {path for path in files if path in staged and _is_same(path, staged[path])}
    files -= same
    replaced = files & staged.keys()
    inodes = {path: inode for path in files if (inode := _inode(path)) not in (None, _UNKNOWN)}
    _remember(before, lost | inodes)

    if links:
        # Mounting over a link would cover what it points to, if that is in the container at all.
        warning(f"Not hidden from the agent, because they are links: {_names(root, links)}")
    if same:
        warning(f"Not hidden from the agent, because git has the same: {_names(root, same)}")
    if replaced:
        info(f"The agent gets git's version instead of yours: {_names(root, replaced)}")
    if files - replaced:
        info(f"Hidden from the agent (empty in the container): {_names(root, files - replaced)}")

    covers = {path: _source(staged.get(path, b"")) for path in sorted(files)}
    if closed:
        warning(
            f"Hidden from the agent as a whole: {_names(root, closed)}. vp cannot look in there "
            f"for {_names(root, lost)}, which is gone from its place. Make it readable, or remove "
            f"the missing file from {escape(str(_record()))}",
        )
        nothing = get_config_root() / "shadow" / "nothing"
        nothing.mkdir(parents=True, exist_ok=True)
        covers |= dict.fromkeys(sorted(closed), nothing)
    reserved = [path.rstrip("/") for path in taken]
    return [
        (str(source), inside, bind_mode(source, "ro"))
        for path, source in covers.items()
        for target in targets
        for inside in [f"{target}/{path.relative_to(root).as_posix()}"]
        if not any(inside == own or inside.startswith(f"{own}/") for own in reserved)
    ]


def warn_if_uncovered(workspace: Path) -> None:
    """Names hidden files that were replaced on the host since the launch.

    The engine loses the mount over a file when another one takes its place, and the agent sees
    the new one. For the end of a session, so it does not raise.
    """
    try:
        patterns = shadow_patterns()
        if not patterns:
            return
        root = Path(os.path.realpath(workspace))
        replaced = [
            path
            for path, inode in _remembered(root, _secret_names(patterns)).items()
            if _inode(path) not in (None, _UNKNOWN, inode)
        ]
    except (OSError, ValueError):
        return
    if replaced:
        warning(
            f"Replaced on this machine during the session: {_names(root, replaced)}. The agent "
            "could read the new content. Many editors save like that, see 'Hidden secret files' "
            "in the docs.",
        )
