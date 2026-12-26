"""Hide the project's secret files from the agent.

The workspace mount brings ``.env`` files along, and with them keys the agent has no use for but
a prompt injection does. An empty file is mounted over each one, read-only. The files on the host
stay as they are.
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Iterable, Iterator
from pathlib import Path

from rich.markup import escape

from vibepod.core.config import _load_yaml, get_config_root, get_global_config_path
from vibepod.core.docker import bind_mode
from vibepod.core.worktrees import _run as run_git
from vibepod.utils.console import info, warning

SHADOW_ENV = "VP_SHADOW"
DEFAULT_PATTERNS = (".env", ".env.*")
# Templates that hold no secrets and tell the agent which variables there are.
TEMPLATES = (".example", ".sample", ".template", ".dist", ".defaults")
_SKIPPED_DIRS = frozenset({".git", "node_modules", ".venv", "venv"})
_MAX_DEPTH = 5
_SHOWN = 5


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


def _matches(workspace: Path, patterns: list[str]) -> Iterator[Path]:
    for root, dirs, names in os.walk(workspace):
        here = Path(root)
        depth = len(here.relative_to(workspace).parts)
        dirs[:] = [d for d in dirs if d not in _SKIPPED_DIRS] if depth < _MAX_DEPTH else []
        for name in sorted(names):
            hidden = any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)
            # A template can still be hidden by its own name.
            if hidden and (not name.endswith(TEMPLATES) or name in patterns):
                yield here / name


def _tracked(workspace: Path, paths: list[Path]) -> set[Path]:
    """Those of *paths* that git tracks: the repository holds their content anyway, and an empty
    file in their place would look like a change to commit."""
    names = [path.relative_to(workspace).as_posix() for path in paths]
    try:
        result = run_git(workspace, "--literal-pathspecs", "ls-files", "-z", "--", *names)
    except OSError:  # no git on this host
        return set()
    if result.returncode != 0:
        return set()
    return {workspace / name for name in result.stdout.split("\0") if name}


def shadow_mounts(
    workspace: Path,
    targets: Iterable[str],
    taken: Iterable[str] = (),
) -> list[tuple[str, str, str]]:
    """Mounts of an empty file over each secret file of *workspace*, at every container path in
    *targets*. Where the user mounts something of their own, at a path in *taken*, the workspace's
    files are covered already and stay alone. Raises
    ValueError for unusable settings."""
    patterns = shadow_patterns()
    if not patterns:
        return []
    found = list(_matches(workspace, patterns))
    links = [path for path in found if path.is_symlink()]
    files = [path for path in found if path.is_file() and path not in links]
    tracked = _tracked(workspace, files) if files else set()
    files = [path for path in files if path not in tracked]

    def names(paths: Iterable[Path]) -> str:
        shown = [path.relative_to(workspace).as_posix() for path in paths]
        more = f" and {len(shown) - _SHOWN} more" if len(shown) > _SHOWN else ""
        # The agent may have chosen the names: no markup and no control characters.
        text = "".join(c if c.isprintable() else "\ufffd" for c in ", ".join(shown[:_SHOWN]))
        return escape(text) + more

    if links:
        # Mounting over a link would cover what it points to, if that is in the container at all.
        warning(f"Not hidden from the agent, because they are links: {names(links)}")
    if tracked:
        warning(f"Not hidden from the agent, because git tracks them: {names(sorted(tracked))}")
    if not files:
        return []
    empty = get_config_root() / "empty"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_bytes(b"")
    info(f"Hidden from the agent (empty in the container): {names(files)}")
    reserved = [path.rstrip("/") for path in taken]
    mode = bind_mode(empty, "ro")
    return [
        (str(empty), inside, mode)
        for path in files
        for target in targets
        for inside in [f"{target}/{path.relative_to(workspace).as_posix()}"]
        if not any(inside == own or inside.startswith(f"{own}/") for own in reserved)
    ]
