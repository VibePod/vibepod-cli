"""What git has of files in a working copy that an agent can write.

git must not run on the host with the settings of such a repository, because they can name
programs. Even a listing can run one: the index can refer to objects that the repository lacks on
purpose, and git then fetches them with the command from the settings. So git gets an empty
repository of its own here, and is only lent the index and the objects of the other one.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path

from vibepod.core.worktrees import SAFE_CONFIG, git_env

# Larger files are none of the kind this is for.
MAX_BYTES = 1 << 20
_MAX_REPOSITORIES = 200
_NAMES_AT_ONCE = 200


def _git_program() -> str:
    """Windows looks for a bare name in the current directory first. That is often the workspace,
    where an agent could leave a git.exe."""
    if os.name != "nt":
        return "git"
    for directory in os.get_exec_path():
        program = Path(directory, "git.exe")
        if program.is_absolute() and program.is_file():
            return str(program)
    raise FileNotFoundError("git")


def _is_in(path: Path, directory: Path) -> bool:
    return directory in (path, *path.parents)


def _pointer(file: Path, prefix: bytes = b"") -> Path | None:
    """The path that *file* holds, as git writes them; None when it holds something else."""
    text = file.read_bytes()
    if not text.startswith(prefix):
        return None
    return file.parent / os.fsdecode(text[len(prefix) :].rstrip(b"\r\n"))


def _git_dir(repository: Path, workspace: Path) -> Path | None:
    """The git directory of *repository*; None when it may be that of another one.

    The agent could have a `.git` in the workspace lead to any repository on the host, to learn
    what that one has under the same name. A directory outside of the workspace therefore has to
    name this working copy, as those of ``git worktree`` do.
    """
    dot_git = repository / ".git"
    place = _pointer(dot_git, b"gitdir: ") if os.path.isfile(dot_git) else dot_git
    if place is None:
        return None
    real = Path(os.path.realpath(place))
    if _is_in(repository, workspace) and not _is_in(real, workspace):
        back = _pointer(real / "gitdir")
        if back is None or back.name != ".git" or os.path.realpath(back.parent) != str(repository):
            return None
    return real


def _staged(repository: Path, git_dir: Path, files: list[Path]) -> dict[Path, bytes]:
    index = git_dir / "index"
    if index.is_symlink():
        return {}
    common = git_dir / "commondir"
    objects = (_pointer(common) or git_dir if common.is_file() else git_dir) / "objects"
    names = {file.relative_to(repository).as_posix(): file for file in files}
    program = _git_program()
    with tempfile.TemporaryDirectory() as empty:
        # The least that git takes for a repository.
        Path(empty, "refs").mkdir()
        Path(empty, "HEAD").write_text("ref: refs/heads/none\n", encoding="utf-8")
        env = {
            **git_env(),
            "GIT_DIR": empty,
            "GIT_WORK_TREE": str(repository),
            "GIT_INDEX_FILE": str(index),
            "GIT_OBJECT_DIRECTORY": str(objects),
        }

        def git(*args: str) -> bytes:
            result = subprocess.run(
                [program, *SAFE_CONFIG, "--literal-pathspecs", *args],
                cwd=repository,
                env=env,
                capture_output=True,
                check=False,
            )
            return result.stdout if result.returncode == 0 else b""

        found = {}
        for start in range(0, len(names), _NAMES_AT_ONCE):
            some = list(names)[start : start + _NAMES_AT_ONCE]
            for entry in git("ls-files", "--stage", "-z", "--", *some).split(b"\0"):
                about, _, name = entry.partition(b"\t")
                file = names.get(os.fsdecode(name))
                # An ordinary file, and no conflict: "<mode> <object> <stage>".
                if file is None or not about.startswith(b"100") or not about.endswith(b" 0"):
                    continue
                blob = about.split()[1].decode()
                size = git("cat-file", "-s", blob)
                if size and int(size) <= MAX_BYTES:
                    content = git("cat-file", "blob", blob)
                    if len(content) == int(size):
                        found[file] = content
        return found


def staged_content(workspace: Path, files: Iterable[Path]) -> dict[Path, bytes]:
    """The content that git has for those of *files* that it tracks. What cannot be found out
    counts as untracked. *workspace* is a real path, without links."""
    repositories: dict[Path, list[Path]] = {}
    for file in files:
        for directory in file.parents:
            if os.path.lexists(directory / ".git"):
                repositories.setdefault(directory, []).append(file)
                break
    found: dict[Path, bytes] = {}
    for repository, inside in list(repositories.items())[:_MAX_REPOSITORIES]:
        try:
            git_dir = _git_dir(repository, workspace)
            if git_dir is not None:
                found.update(_staged(repository, git_dir, inside))
        except (OSError, ValueError):  # no git on this host, or no repository after all
            continue
    return found
