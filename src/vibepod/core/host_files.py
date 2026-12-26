"""Workspace files that programs on the host run later, and which of them a session changed.

An agent can't reach the host from its container, but it can change files that a trusted
program outside runs later: a `Makefile` target, a `package.json` script, a `.vscode` task,
a git hook manager, a virtualenv's scripts. `snapshot` records hashes of those paths at
launch; `changes` says which were added or changed since, so `vp run` and `vp task status`
can point them out before anything on the host runs them. Only the listed paths are read.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

# Files and folders that tools on the host run or load, relative to the workspace. A folder
# ends with "/" and covers the files under it.
HOST_RUN_PATHS: tuple[str, ...] = (
    "Makefile",
    "makefile",
    "GNUmakefile",
    "justfile",
    "Justfile",
    "Taskfile.yml",
    "Taskfile.yaml",
    "package.json",
    "setup.py",
    "noxfile.py",
    ".envrc",
    ".pre-commit-config.yaml",
    ".git/config",
    ".git/hooks/",
    ".vscode/",
    ".idea/",
    ".devcontainer/",
    ".claude/",
    ".cursor/",
    ".husky/",
    ".github/workflows/",
    ".venv/bin/",
    "venv/bin/",
)

# Limits that keep a large or hostile folder from slowing the launch down.
MAX_FILES_PER_FOLDER = 2000
MAX_HASHED_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class Change:
    """A watched file that was added or changed, with a hint such as `scripts`."""

    path: str
    kind: str  # "added" or "changed"
    detail: str | None = None

    def describe(self) -> str:
        notes = [note for note in (self.detail, "added" if self.kind == "added" else None) if note]
        return f"{self.path} ({', '.join(notes)})" if notes else self.path


def watched_paths(config: dict[str, Any], agent_cfg: dict[str, Any]) -> list[str]:
    """The paths to watch: the fixed list, plus `watch` from the config and the agent's."""
    extra: list[str] = []
    for source in (config, agent_cfg):
        value = source.get("watch") if isinstance(source, dict) else None
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            extra.extend(str(item) for item in value if isinstance(item, str) and item.strip())
    paths = list(HOST_RUN_PATHS)
    for item in extra:
        cleaned = item.strip().replace("\\", "/").lstrip("/")
        parts = PurePosixPath(cleaned).parts
        if cleaned and ".." not in parts and cleaned not in paths:
            paths.append(cleaned)
    return paths


def _digest(path: Path, info: os.stat_result) -> str:
    """The file's content hash; a symlink's target, never followed; size and mtime for a
    file too large to read."""
    if stat.S_ISLNK(info.st_mode):
        return "link:" + os.readlink(path)
    if info.st_size > MAX_HASHED_BYTES:
        return f"large:{info.st_size}:{info.st_mtime_ns}"
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _files_under(root: Path, folder: str) -> Iterable[tuple[str, Path]]:
    """The files under `folder` of the workspace, as (relative path, path), with symlinked
    folders as entries of their own rather than followed, and no more than
    MAX_FILES_PER_FOLDER of them."""
    base = root / folder
    count = 0
    for current, dirs, files in os.walk(base, followlinks=False):
        dirs.sort()
        linked = [name for name in dirs if os.path.islink(os.path.join(current, name))]
        for name in sorted([*files, *linked]):
            count += 1
            if count > MAX_FILES_PER_FOLDER:
                return
            full = Path(current) / name
            yield full.relative_to(root).as_posix(), full


def _inside(root: Path, path: Path) -> bool:
    """Whether `path`, its last part not followed, stays in the workspace: a watched path
    under a symlinked folder may point anywhere."""
    try:
        path.parent.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return True


def snapshot(workspace: Path, paths: Sequence[str]) -> dict[str, str]:
    """Hashes of the watched files that exist in the workspace, by relative path. A file
    that can't be read is left out."""
    found: dict[str, str] = {}
    # On a case-insensitive filesystem, Makefile and makefile are one file: count it once.
    seen: set[tuple[int, int]] = set()
    root = Path(workspace).resolve()
    for entry in paths:
        candidates: Iterable[tuple[str, Path]]
        if entry.endswith("/"):
            folder = root / entry
            try:
                if not stat.S_ISDIR(os.lstat(folder).st_mode) or not _inside(root, folder):
                    continue
            except OSError:
                continue
            candidates = _files_under(root, entry)
        else:
            if not _inside(root, root / entry):
                continue
            candidates = [(entry, root / entry)]
        for relative, path in candidates:
            try:
                info = os.lstat(path)
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    continue
                identity = (info.st_dev, info.st_ino)
                if info.st_ino and identity in seen:
                    continue
                seen.add(identity)
                found[relative] = _digest(path, info)
            except OSError:
                continue
        if entry == "package.json" and "package.json" in found:
            scripts = _package_scripts(root / "package.json")
            if scripts is not None:
                found["package.json#scripts"] = scripts
    return found


def _package_scripts(path: Path) -> str | None:
    """A hash of package.json's `scripts`, to tell a change of them apart."""
    try:
        if os.lstat(path).st_size > MAX_HASHED_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    encoded = json.dumps(scripts, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def changes(before: dict[str, str], after: dict[str, str]) -> list[Change]:
    """The watched files added or changed between two snapshots, by path."""
    found: list[Change] = []
    for path in sorted(after):
        if path.endswith("#scripts"):
            continue
        if path not in before:
            found.append(Change(path, "added"))
        elif before[path] != after[path]:
            detail = None
            if path == "package.json":
                key = "package.json#scripts"
                detail = "scripts" if before.get(key) != after.get(key) else None
            found.append(Change(path, "changed", detail))
    return found


def report(found: Sequence[Change], limit: int = 20) -> str | None:
    """One line naming the changes, or None when there are none."""
    if not found:
        return None
    named = ", ".join(change.describe() for change in found[:limit])
    rest = len(found) - limit
    more = f" and {rest} more" if rest > 0 else ""
    return f"Changed files that run on your host: {named}{more}. Check them before you run them."
