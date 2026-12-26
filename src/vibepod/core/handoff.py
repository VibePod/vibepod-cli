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
from pathlib import Path

from vibepod.utils.console import console, warning

# What runs the file, and the files, relative to the workspace. A pattern with a slash at the
# end stands for everything below that directory. The repository's own files are in _GIT_DIR.
WATCHED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("git", (".githooks/", ".husky/")),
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
_GIT_DIR = ("config", "config.worktree", "commondir", "info/attributes", "hooks/")
# Subdirectories are searched for repositories and for these.
_NESTED_FILES = ("Makefile", "package.json", "conftest.py", "setup.py", "build.rs")
_NESTED_GIT = "git in subdirectories"
_NESTED_BUILDS = "builds in subdirectories"
_NESTED_DEPTH = 4
_SKIPPED_DIRS = frozenset(
    {".git", "node_modules", ".venv", "venv", "target", "dist", "build", ".next"},
)
# Whole checkouts that Claude Code keeps for itself, not configuration.
_CHECKOUTS = ".claude/worktrees"

# A session must not become slow to end because of a huge directory. The limit is per pattern,
# so that filling one directory does not hide changes elsewhere, and reaching it is reported.
_MAX_FILES = 2000
_MAX_REPOSITORIES = 200
_MAX_BYTES = 1 << 20

# What programs look for by itself is listed first and in full, so that many other new files
# cannot push it out of the list.
_KNOWN_FILES = frozenset(
    pattern for _, patterns in WATCHED for pattern in patterns if not pattern.endswith("/")
)
_KNOWN_NAMES = frozenset(
    """
    .git config config.worktree commondir attributes
    applypatch-msg pre-applypatch post-applypatch pre-commit pre-merge-commit prepare-commit-msg
    commit-msg post-commit pre-rebase post-checkout post-merge pre-push pre-receive update
    proc-receive post-receive post-update reference-transaction push-to-checkout pre-auto-gc
    post-rewrite sendemail-validate fsmonitor-watchman post-index-change p4-changelist
    p4-prepare-changelist p4-post-changelist p4-pre-submit
    tasks.json launch.json settings.json settings.local.json devcontainer.json hooks.json
    mcp.json config.toml config.yaml
    """.split(),
)
_SHOWN_KNOWN = 40
_SHOWN = 12

# States of what could not be looked at, in the words of the report.
_UNCHECKED = "too many to check them all"
_UNREADABLE = "cannot be read"
# A file that is gone may have been a protection, such as a hook or a setting, and is named. These
# come and go with ordinary work.
_COME_AND_GO = frozenset({"virtual environments", _NESTED_GIT, _NESTED_BUILDS})

Snapshot = dict[str, tuple[str, str]]


def _read(path: Path, size: int) -> bytes:
    """The start of the file at *path*. Raises OSError for a link: it may have just been put
    there."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as handle:
        return handle.read(size)


def _file_state(path: Path) -> str | None:
    """What identifies the content of the regular file at *path*; None when there is none."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return _UNREADABLE
    if not stat.S_ISREG(info.st_mode):
        return None
    executable = f"{info.st_mode & 0o111:o}"
    # The ctime too: a program can set a file's mtime back.
    by_time = f"{executable}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
    if info.st_size > _MAX_BYTES:
        return by_time
    try:
        return f"{executable}:{hashlib.sha256(_read(path, _MAX_BYTES)).hexdigest()}"
    except OSError:  # Not for this user to read, but perhaps to run.
        return by_time


def _is_known(path: str) -> bool:
    return path in _KNOWN_FILES or path.rpartition("/")[2] in _KNOWN_NAMES


def _rank(path: str) -> tuple[bool, int, str]:
    return not _is_known(path), path.count("/"), path


def _is_important(change: tuple[str, str]) -> bool:
    path, happened = change
    return happened == _UNCHECKED or _is_known(path)


class _Inspection:
    """One pass over the watched files in a workspace.

    A link is recorded as such. The files behind it count as well when it leads to another place
    in the workspace. Links to anywhere else are not followed: the agent can change nothing
    there, and it may have planted the link.
    """

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.root = Path(os.path.realpath(workspace))
        self.found: Snapshot = {}

    def _record(self, path: Path, runner: str, state: str | None, suffix: str = "") -> None:
        if state is not None:
            name = path.relative_to(self.workspace).as_posix()
            self.found[name + suffix] = (runner, state)

    def _real(self, path: Path) -> Path | None:
        """Where *path* leads in the workspace; None when that is elsewhere."""
        try:
            real = Path(os.path.realpath(path))
        except ValueError:  # a zero byte in a pointer to a repository
            return None
        return real if real == self.root or self.root in real.parents else None

    def file(self, path: Path, runner: str) -> None:
        try:
            target = os.readlink(path)
        except OSError:  # no link
            self._record(path, runner, _file_state(path))
            return
        real = self._real(path)
        content = _file_state(real) if real is not None else None
        self._record(path, runner, f"link:{target} {content}")

    def pattern(self, directory: Path, pattern: str, runner: str) -> None:
        path = directory / pattern
        for parent in reversed(path.relative_to(self.workspace).parents):
            above = self.workspace / parent
            if parent.parts and os.path.islink(above):
                self.file(above, runner)
                if self._real(above) is None:
                    return
        if pattern.endswith("/"):
            self._files_below(path, runner)
        else:
            self.file(path, runner)

    def _files_below(self, top: Path, runner: str) -> None:
        queue = [top]
        seen: set[Path] = set()
        looked_at = 0
        for directory in queue:
            real = self._real(directory)
            if os.path.islink(directory):
                self.file(directory, runner)
                parent = self._real(directory.parent)
                if parent is None or real == parent or real in parent.parents:
                    continue  # It leads to a directory that it is in itself.
            if real is None or real in seen:
                continue
            seen.add(real)
            try:
                with os.scandir(directory) as entries:
                    names = sorted((entry.name for entry in entries), key=_rank)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                self._record(directory, runner, _UNREADABLE, "/")
                continue
            for name in names:
                if looked_at == _MAX_FILES:
                    self._record(top, runner, _UNCHECKED, "/")
                    return
                looked_at += 1
                path = directory / name
                if os.path.isdir(path):
                    if path != self.workspace / _CHECKOUTS:
                        queue.append(path)
                elif not name.endswith(".sample"):  # git puts these next to the hooks
                    self.file(path, runner)

    def repository(self, git: Path, runner: str) -> None:
        """What git reads for the repository with *git* as its `.git`.

        In submodules and worktrees that is a file which says where the directory is.
        """
        self.file(git, runner)
        place = git
        if os.path.isfile(git):
            try:
                text = _read(git, _MAX_BYTES)
            except OSError:
                return
            if not text.startswith(b"gitdir: "):
                return
            place = git.parent / os.fsdecode(text[8:].rstrip(b"\r\n"))
        real = self._real(place)
        if real is not None:
            for pattern in _GIT_DIR:
                self.pattern(self.workspace / real.relative_to(self.root), pattern, runner)

    def subdirectories(self) -> None:
        repositories = builds = 0

        def closed(problem: OSError) -> None:
            if not isinstance(problem, FileNotFoundError):
                directory = Path(problem.filename or self.workspace)
                self._record(directory, "not checked", _UNREADABLE, "/")

        for root, dirs, names in os.walk(self.workspace, onerror=closed):
            here = Path(root)
            place = here.relative_to(self.workspace)
            if place.parts and (".git" in dirs or ".git" in names):
                repositories += 1
                if repositories <= _MAX_REPOSITORIES:
                    self.repository(here / ".git", _NESTED_GIT)
            if place.parts and Path(_CHECKOUTS) not in (place, *place.parents):
                for name in _NESTED_FILES:
                    if name in names:
                        builds += 1
                        if builds <= _MAX_FILES:
                            self.file(here / name, _NESTED_BUILDS)
            deeper = len(place.parts) < _NESTED_DEPTH
            dirs[:] = sorted(d for d in dirs if d not in _SKIPPED_DIRS) if deeper else []
        if repositories > _MAX_REPOSITORIES:
            self.found["repositories"] = (_NESTED_GIT, _UNCHECKED)
        if builds > _MAX_FILES:
            self.found["build files"] = (_NESTED_BUILDS, _UNCHECKED)


def snapshot(workspace: Path) -> Snapshot:
    """The watched files in *workspace*: path -> (what runs it, its state)."""
    inspection = _Inspection(workspace)
    inspection.repository(workspace / ".git", "git")
    for runner, patterns in WATCHED:
        for pattern in patterns:
            inspection.pattern(workspace, pattern, runner)
    inspection.subdirectories()
    return inspection.found


def changes(before: Snapshot, after: Snapshot) -> dict[str, list[tuple[str, str]]]:
    """What changed, by what runs it: the paths, the most important first, and what happened."""
    found: dict[str, list[tuple[str, str]]] = {}
    unseen = []
    for path, (runner, state) in after.items():
        if state in (_UNCHECKED, _UNREADABLE):
            unseen.append(path)
        # Files that this user could read neither before nor after are of no use to programs.
        if state != _UNCHECKED and path in before and before[path][1] == state:
            continue
        if state in (_UNCHECKED, _UNREADABLE):
            happened = state
        else:
            happened = "changed" if path in before else "new"
        found.setdefault(runner, []).append((path, happened))
    # Not found below these does not mean gone.
    dark = tuple(path for path in unseen if path.endswith("/"))
    for path, (runner, state) in before.items():
        if (
            path not in after
            and runner not in _COME_AND_GO
            and state not in (_UNCHECKED, _UNREADABLE)
            and not path.startswith(dark)
        ):
            found.setdefault(runner, []).append((path, "removed"))
    for paths in found.values():
        paths.sort(key=lambda change: (change[1] != _UNCHECKED, _rank(change[0])))
    return found


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "\ufffd" for c in text)


def _listed(paths: list[tuple[str, str]]) -> str:
    shown = max(_SHOWN, min(sum(map(_is_important, paths)), _SHOWN_KNOWN))
    text = ", ".join(
        path if happened == "changed" else f"{path} ({happened})"
        for path, happened in paths[:shown]
    )
    rest = paths[shown:]
    if rest:
        places = sorted({f"{path.rpartition('/')[0]}/" for path, _ in rest})
        text += f" and {len(rest)} more in {', '.join(places[:3])}"
        if len(places) > 3:
            text += " and elsewhere"
    return _printable(text)


def report(workspace: Path, before: Snapshot) -> bool:
    """Names the watched files that changed since *before*; False when there are none."""
    try:
        found = changes(before, snapshot(workspace))
        if not found:
            return False
        warning(
            "This session changed files that programs on your machine run. Look at them first:",
        )
        for runner, paths in found.items():
            # Neither markup nor highlighting: the agent chose the names.
            console.print(
                f"  {runner}: {_listed(paths)}",
                markup=False,
                highlight=False,
                emoji=False,
            )
    except Exception as exc:  # The session is just ending: do not hide how.
        warning(f"Could not list the changed files that your programs run ({type(exc).__name__})")
    return True
