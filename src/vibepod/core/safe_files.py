"""Host-side file access in directories that agents can write.

An agent's config dir is mounted into its container, so anything in it may be a link that the
agent planted and that leads elsewhere on the host. Reading through one hands a host file to the
next container; writing through one overwrites it.
"""

from __future__ import annotations

import atexit
import os
import shutil
import stat
import tempfile
from pathlib import Path

from vibepod.core.config import get_config_root


class UnsafeFileError(OSError):
    """The path is a link or no regular file, or it leaves the directory it should be in."""


def check_contained(path: Path, root: Path) -> None:
    """Raises UnsafeFileError when a directory between *root* and *path* is a link."""
    if path.parent.resolve() != root.resolve() / path.parent.relative_to(root):
        raise UnsafeFileError(f"{path} is reached through a symlink")


def read_regular_file(path: Path, *, max_bytes: int = 1 << 20) -> bytes:
    """The content of *path*, which must be a regular file and no link."""
    if path.is_symlink():  # O_NOFOLLOW says so without a race, but Windows lacks it.
        raise UnsafeFileError(f"{path} is a symlink")
    # O_NONBLOCK: opening a named pipe would otherwise wait for a writer.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise UnsafeFileError(f"{path} is not a regular file")
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UnsafeFileError(f"{path} is larger than {max_bytes} bytes")
    return data


def file_mode(path: Path) -> int:
    """The permissions of the regular file at *path*, or those a new file gets by the umask."""
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            return stat.S_IMODE(info.st_mode) & 0o777
    except FileNotFoundError:
        pass
    umask = os.umask(0o077)  # The only way to read it is to set it.
    os.umask(umask)
    return 0o666 & ~umask


def replace_file(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Writes *data* to a new file and moves it to *path*: a link there is replaced, not
    followed."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        # Always: the umask applies to what mkstemp makes, too.
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        os.unlink(name)
        raise


def private_run_dir(name: str) -> Path:
    """A directory of this run's own in ``<config root>/<name>``, deleted when vp exits.

    For files that are written on the host and mounted into the container. In a directory the
    agent can write it could put a link in their place, for vp to write through or for the
    engine to mount.
    """
    root = get_config_root() / name
    root.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(dir=root))
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return path
