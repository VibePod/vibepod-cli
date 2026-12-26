"""Say after a run which files the agent changed that programs on the host will run.

An agent that stays in its container can still have a command run on the host: it writes a file
that something out there executes later, such as an editor task, a ``package.json`` script or
the project's virtual environment. VibePod cannot tell a wanted change from a planted one, so it
blocks nothing and names what to look at.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path

from vibepod.utils.console import console, warning

# What runs the file, and the files, relative to the workspace. A pattern with a slash at the
# end stands for everything below that directory.
WATCHED: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "git",
        (
            ".git",
            ".git/config",
            ".git/config.worktree",
            ".git/commondir",
            ".git/info/attributes",
            ".git/hooks/",
            ".githooks/",
            ".husky/",
        ),
    ),
    (
        "editors",
        (".vscode/", ".idea/", ".zed/", ".devcontainer/", ".devcontainer.json", ".envrc"),
    ),
    (
        "agents on the host",
        (".claude/", ".cursor/", ".codex/", ".gemini/", ".mcp.json"),
    ),
    ("the next vp run", (".vibepod/",)),
    (
        "virtual environments",
        (".venv/bin/", ".venv/Scripts/", "venv/bin/", "venv/Scripts/", ".venv/pyvenv.cfg"),
    ),
    (
        "builds and scripts",
        (
            "Makefile",
            "GNUmakefile",
            "makefile",
            "justfile",
            "Taskfile.yml",
            "package.json",
            ".npmrc",
            ".pnpmfile.cjs",
            ".yarnrc.yml",
            ".yarn/plugins/",
            ".yarn/releases/",
            "gradlew",
            ".pre-commit-config.yaml",
            "conftest.py",
            "setup.py",
            "build.rs",
        ),
    ),
    (
        "CI",
        (
            ".github/workflows/",
            ".github/actions/",
            ".gitlab-ci.yml",
            ".circleci/",
            "Jenkinsfile",
        ),
    ),
)
# A session must not become slow to end because of a huge directory. The limit is per pattern,
# so that filling one directory does not hide changes elsewhere, and reaching it is reported.
_MAX_FILES = 2000
_MAX_REPOSITORIES = 200
_MAX_BYTES = 1 << 20
_SHOWN = 12
_NESTED_DEPTH = 4
_SKIPPED_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "target", "dist", "build"})
# Whole checkouts that Claude Code keeps for itself, not configuration.
_SKIPPED_BELOW = frozenset({".claude/worktrees"})

# The state of a directory with more files than are looked at.
_UNCHECKED = "unchecked"

Snapshot = dict[str, tuple[str, str]]


def _state(path: Path) -> str | None:
    """What identifies the file's content; None when there is none. Never follows links: the
    agent may have planted one."""
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            return f"link:{os.readlink(path)}"
        if not stat.S_ISREG(info.st_mode):
            return None
        mode = "x" if info.st_mode & stat.S_IXUSR else "-"
        if info.st_size > _MAX_BYTES:
            # The ctime too: a program can set a file's mtime back.
            return f"{mode}{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
        fd = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(fd, "rb") as handle:
            return mode + hashlib.sha256(handle.read(_MAX_BYTES)).hexdigest()
    except OSError:
        return None


def _first_link(path: Path, workspace: Path) -> Path | None:
    """The first directory between *workspace* and *path* that is a link."""
    parents = path.relative_to(workspace).parents
    for parent in reversed(parents):
        if (workspace / parent).is_symlink() and parent.parts:
            return workspace / parent
    return None


def _files_below(directory: Path, workspace: Path) -> Iterator[Path]:
    if directory.is_symlink():
        yield directory
        return
    for root, dirs, names in os.walk(directory):
        here = Path(root)
        dirs[:] = [
            d for d in dirs if (here / d).relative_to(workspace).as_posix() not in _SKIPPED_BELOW
        ]
        for name in sorted([*names, *(d for d in dirs if (here / d).is_symlink())]):
            yield here / name


def _nested_repositories(workspace: Path) -> Iterator[Path]:
    """The `.git` of repositories inside the workspace: git and shell prompts read them when
    you work in there."""
    for root, dirs, names in os.walk(workspace):
        here = Path(root)
        if here != workspace and (".git" in dirs or ".git" in names):
            yield here / ".git"
        depth = len(here.relative_to(workspace).parts)
        dirs[:] = [d for d in dirs if d not in _SKIPPED_DIRS] if depth < _NESTED_DEPTH else []


def snapshot(workspace: Path) -> Snapshot:
    """The watched files in *workspace*: path -> (what runs it, its state)."""
    found: Snapshot = {}

    def add(directory: Path, pattern: str, runner: str) -> None:
        path = directory / pattern
        # What a link leads to may lie outside the workspace; that it is there is what counts.
        link = _first_link(path, workspace)
        if link is not None:
            state = _state(link)
            if state is not None:
                found[link.relative_to(workspace).as_posix()] = (runner, state)
            return
        for number, file in enumerate(
            _files_below(path, workspace) if pattern.endswith("/") else [path],
        ):
            name = file.relative_to(workspace).as_posix()
            if number == _MAX_FILES:
                found[f"{path.relative_to(workspace).as_posix()}/"] = (runner, _UNCHECKED)
                return
            state = _state(file)
            if state is not None:
                found[name] = (runner, state)

    for runner, patterns in WATCHED:
        for pattern in patterns:
            add(workspace, pattern, runner)
    for number, git_dir in enumerate(_nested_repositories(workspace)):
        if number == _MAX_REPOSITORIES:
            found["repositories inside the workspace"] = ("git", _UNCHECKED)
            break
        for pattern in (".git", ".git/config", ".git/hooks/"):
            add(git_dir.parent, pattern, "git")
    return found


def changes(before: Snapshot, after: Snapshot) -> dict[str, list[str]]:
    """What changed, by what runs it. Removed files run nothing and are left out."""
    found: dict[str, list[str]] = {}
    for path, (runner, state) in after.items():
        if state == _UNCHECKED:
            found.setdefault(runner, []).append(f"{path} (too many to check them all)")
        elif path not in before:
            found.setdefault(runner, []).append(f"{path} (new)")
        elif before[path][1] != state:
            found.setdefault(runner, []).append(path)
    return found


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "\ufffd" for c in text)


def report(workspace: Path, before: Snapshot) -> bool:
    """Names the watched files that changed since *before*; False when there are none."""
    found = changes(before, snapshot(workspace))
    if not found:
        return False
    warning("This session changed files that programs on your machine run. Look at them first:")
    for runner, paths in found.items():
        shown = ", ".join(_printable(path) for path in paths[:_SHOWN])
        more = f" and {len(paths) - _SHOWN} more" if len(paths) > _SHOWN else ""
        # Neither markup nor highlighting: the agent chose the names.
        console.print(f"  {runner}: {shown}{more}", markup=False, highlight=False)
    return True
