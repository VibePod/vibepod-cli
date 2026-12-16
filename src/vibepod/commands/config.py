"""Config subcommands."""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml
from rich.markup import escape

from vibepod.constants import SUPPORTED_AGENTS, agent_ids
from vibepod.core import overlay, project_trust
from vibepod.core.agents import resolve_agent_name
from vibepod.core.allowed_dirs import (
    add_allowed_dir,
    is_protected_dir,
    load_allowed_dirs,
    remove_allowed_dir,
)
from vibepod.core.config import (
    get_config,
    get_config_root,
    get_global_config_path,
    get_project_config_path,
)
from vibepod.utils.console import console, error, info, success, warning

app = typer.Typer(help="Manage configuration")

PROJECT_CONFIG_MINIMAL = "version: 1\n"


def _project_dir(project_path: Path) -> Path:
    """Return the project directory of a ``<dir>/.vibepod/config.yaml`` path."""
    return project_path.parent.parent


def _trust_written(project_path: Path, content: bytes) -> None:
    """Trust the config bytes this command has just written, keeping overlay trust."""
    try:
        project_trust.trust(get_config_root(), _project_dir(project_path), content)
    except (OSError, project_trust.TrustStoreError) as exc:
        warning(f"Could not trust the new project config: {escape(str(exc))}")


@app.command("init")
def init(
    agent: Annotated[
        str | None,
        typer.Argument(help="Optional agent config to copy into project"),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite existing project config if present"),
    ] = False,
) -> None:
    """Create a minimal project config or add a specific agent config."""
    project_path = get_project_config_path()
    shown_path = escape(str(project_path))
    if agent is not None:
        resolved = resolve_agent_name(agent)
        if resolved is None:
            error(f"Unknown agent '{agent}'. Supported: {', '.join(SUPPORTED_AGENTS)}")
            raise typer.Exit(1)
        agent = resolved

        try:
            project_path.parent.mkdir(parents=True, exist_ok=True)

            # The file is read once: the bytes checked for trust are the bytes
            # the new file is built from, so a change made meanwhile is never
            # approved along with the added block.
            try:
                original: bytes | None = project_path.read_bytes()
            except FileNotFoundError:
                original = None
            project_config: dict[str, Any] = {}
            if original is not None:
                loaded = yaml.safe_load(original.decode("utf-8"))
                if loaded is None:
                    loaded = {}
                if not isinstance(loaded, dict):
                    error(f"Project config must contain a YAML mapping: {shown_path}")
                    raise typer.Exit(1)
                project_config = loaded

            project_config.setdefault("version", 1)
            agents_config = project_config.setdefault("agents", {})
            if not isinstance(agents_config, dict):
                error(f"Project config key 'agents' must be a YAML mapping: {shown_path}")
                raise typer.Exit(1)

            if any(agent_id in agents_config for agent_id in agent_ids(agent)):
                error(f"Project config already contains agent '{agent}': {shown_path}")
                raise typer.Exit(1)

            effective_agents = get_config().get("agents", {})
            if not isinstance(effective_agents, dict):
                error(f"Could not resolve config for agent '{agent}'.")
                raise typer.Exit(1)

            effective_agent = effective_agents.get(agent)
            if not isinstance(effective_agent, dict):
                error(f"Could not resolve config for agent '{agent}'.")
                raise typer.Exit(1)

            agents_config[agent] = copy.deepcopy(effective_agent)
            # Only content the user already trusted stays trusted: adding a block
            # must not approve whatever else the file holds.
            was_trusted = original is None or project_trust.is_trusted(
                get_config_root(),
                _project_dir(project_path),
                original,
            )
            written = yaml.safe_dump(project_config, sort_keys=False).encode("utf-8")
            project_path.write_bytes(written)
            if was_trusted:
                _trust_written(project_path, written)
        except OSError as exc:
            error(f"Failed to update project config at {shown_path}: {escape(str(exc))}")
            raise typer.Exit(1) from exc
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            error(f"Failed to parse project config at {shown_path}: {escape(str(exc))}")
            raise typer.Exit(1) from exc

        success(f"Added agent config '{agent}' to project config: {shown_path}")
        if not was_trusted:
            warning(
                "This project config is not trusted, so its agent settings do not apply "
                "yet. Review it, then run "
                f"`vp config trust {escape(str(_project_dir(project_path)))}`.",
            )
        return

    if project_path.exists() and not force:
        error(f"Project config already exists: {shown_path}")
        error("Use --force to overwrite.")
        raise typer.Exit(1)

    try:
        project_path.parent.mkdir(parents=True, exist_ok=True)
        written = PROJECT_CONFIG_MINIMAL.encode("utf-8")
        project_path.write_bytes(written)
    except OSError as exc:
        error(f"Failed to create project config at {shown_path}: {escape(str(exc))}")
        raise typer.Exit(1) from exc
    _trust_written(project_path, written)
    success(f"Created project config: {shown_path}")


@app.command("show")
def show(
    as_json: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
) -> None:
    """Show effective merged config."""
    cfg = get_config()
    if as_json:
        print(json.dumps(cfg, indent=2))
        return
    dumped = yaml.safe_dump(cfg, sort_keys=False)
    console.print(dumped)


@app.command("path")
def path(
    global_only: Annotated[
        bool,
        typer.Option("--global", help="Show global config path only"),
    ] = False,
    project_only: Annotated[
        bool,
        typer.Option("--project", help="Show project config path only"),
    ] = False,
) -> None:
    """Show configuration, logs, and proxy database paths."""
    global_path = get_global_config_path()
    project_path = get_project_config_path()

    if global_only and project_only:
        raise typer.BadParameter("Use only one of --global or --project")

    if global_only:
        print(global_path)
        return

    if project_only:
        print(project_path)
        return

    config = get_config()
    config_root = get_config_root()
    logs_path = Path(
        str(config.get("logging", {}).get("db_path", "~/.config/vibepod/logs.db")),
    )
    logs_path = logs_path.expanduser().resolve()
    proxy_db_path = Path(
        str(config.get("proxy", {}).get("db_path", "~/.config/vibepod/proxy/proxy.db")),
    )
    proxy_db_path = proxy_db_path.expanduser().resolve()

    print(f"Config:  {config_root}")
    print(f"Global:  {global_path}")
    print(f"Project: {project_path}{_trust_label(project_path)}")
    print(f"Logs:    {logs_path}")
    print(f"Proxy:   {proxy_db_path}")


def _trust_label(project_path: Path) -> str:
    try:
        content = project_path.read_bytes()
    except OSError:
        return ""
    if project_trust.is_trusted(get_config_root(), _project_dir(project_path), content):
        return " (trusted)"
    return " (not trusted)"


def _project_config_for(directory: Path | None) -> Path:
    try:
        project_dir = (directory or Path.cwd()).expanduser().resolve()
    except (OSError, ValueError) as exc:
        error(f"Could not resolve directory path: {escape(str(exc))}")
        raise typer.Exit(1) from exc
    return get_project_config_path(project_dir)


# Overlay files larger than this, or holding NUL bytes, are listed, not shown.
_SHOWN_FILE_LIMIT = 64 * 1024


def _visible(text: str) -> str:
    """Return *text* with every character a terminal would not show as itself escaped.

    Escape sequences could erase or rewrite the lines around them, and a lone
    carriage return or a Unicode line separator ends a YAML line where the
    terminal shows none, so they are written out (``\\x1b``, ``\\u2028``).
    """
    shown: list[str] = []
    for index, char in enumerate(text):
        if char in "\n\t" or char.isprintable():
            shown.append(char)
        elif char == "\r" and text[index + 1 : index + 2] == "\n":
            continue
        elif ord(char) < 0x100:
            shown.append(f"\\x{ord(char):02x}")
        elif ord(char) < 0x10000:
            shown.append(f"\\u{ord(char):04x}")
        else:
            shown.append(f"\\U{ord(char):08x}")
    return "".join(shown)


def _show_title(title: str) -> None:
    console.print(f"[bold]{escape(_visible(title))}[/bold]")


def _show_text(text: str) -> None:
    console.print(_visible(text.rstrip("\n")), markup=False, highlight=False, emoji=False)
    console.print()


def _show_project(
    project_path: Path,
    content: bytes | None,
    loaded: dict[str, Any],
    contexts: list[overlay.OverlayContext],
) -> None:
    """Print what trusting the project approves, as it will apply.

    The config is shown parsed and dumped again, not as written: comments and
    layout cannot hide a key that way, and every key shown is one that applies.
    """
    if content is not None:
        _show_title(f"{project_path}, as it applies (comments left out):")
        _show_text(yaml.safe_dump(loaded, sort_keys=False, allow_unicode=False))
        keys = project_trust.untrusted_keys(loaded)
        if keys:
            console.print(
                f"Applies only once trusted: {escape(_visible(', '.join(keys)))}",
                highlight=False,
            )
            console.print()
    for context in contexts:
        _show_title(f"{context.dockerfile} (overlay, built into the agent's image):")
        _show_text(context.fragment.decode("utf-8", errors="backslashreplace"))
        for name, data in context.files:
            _show_title(f"{context.dockerfile.parent / name} (in the overlay's build context):")
            if len(data) <= _SHOWN_FILE_LIMIT and b"\0" not in data:
                _show_text(data.decode("utf-8", errors="backslashreplace"))
            else:
                _show_text(
                    f"{len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}: "
                    "binary or large, not shown",
                )


@app.command("trust")
def trust(
    directory: Annotated[
        Path | None,
        typer.Argument(help="Project directory (defaults to current directory)"),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("-y", "--yes", help="Trust without showing the content and asking"),
    ] = False,
) -> None:
    """Trust the project's .vibepod/config.yaml and overlay as they are now.

    Until then only the config's harmless keys apply and no overlay is built.
    Any later change, including one pulled from a remote, needs trusting again.
    """
    project_path = _project_config_for(directory)
    project_dir = _project_dir(project_path)
    shown_path = escape(str(project_path))
    try:
        content: bytes | None = project_path.read_bytes()
    except FileNotFoundError:
        content = None
    except OSError as exc:
        error(f"Could not read project config at {shown_path}: {escape(str(exc))}")
        raise typer.Exit(1) from exc
    loaded: dict[str, Any] = {}
    if content is not None:
        try:
            parsed = yaml.safe_load(content.decode("utf-8")) or {}
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            error(f"Failed to parse project config at {shown_path}: {escape(str(exc))}")
            raise typer.Exit(1) from exc
        if not isinstance(parsed, dict):
            error(f"Project config must contain a YAML mapping: {shown_path}")
            raise typer.Exit(1)
        loaded = parsed
    try:
        contexts = overlay.overlay_contexts(project_dir)
    except OSError as exc:
        error(f"Could not read the project overlay: {escape(str(exc))}")
        raise typer.Exit(1) from exc
    if content is None and not contexts:
        error(f"No project config or overlay in {escape(str(project_dir))}")
        raise typer.Exit(1)

    if not yes:
        if not sys.stdin.isatty():
            error("Not a terminal: review the project, then pass --yes to trust it.")
            raise typer.Exit(1)
        _show_project(project_path, content, loaded, contexts)
        typer.confirm(
            f"Trust this for {_visible(str(project_dir))}? Agents launched there get these "
            "settings and run in the overlay image.",
            abort=True,
        )

    try:
        project_trust.trust(
            get_config_root(),
            project_dir,
            content,
            overlays=[context.digest for context in contexts],
        )
    except (OSError, project_trust.TrustStoreError) as exc:
        error(f"Could not update the trusted project list: {escape(str(exc))}")
        raise typer.Exit(1) from exc
    success(f"Trusted: {escape(str(project_dir))}")
    keys = project_trust.untrusted_keys(loaded)
    if keys:
        info(f"Now applied: {escape(', '.join(keys))}")
    for context in contexts:
        info(f"Overlay now built: {escape(str(context.dockerfile))}")
    info("Trust again with `vp config trust` after any change to them.")


@app.command("untrust")
def untrust(
    directory: Annotated[
        Path | None,
        typer.Argument(help="Project directory (defaults to current directory)"),
    ] = None,
) -> None:
    """Stop trusting the project's .vibepod/config.yaml and overlay."""
    project_dir = _project_dir(_project_config_for(directory))
    try:
        removed = project_trust.untrust(get_config_root(), project_dir)
    except (OSError, project_trust.TrustStoreError) as exc:
        error(f"Could not update the trusted project list: {escape(str(exc))}")
        raise typer.Exit(1) from exc
    if removed:
        success(f"No longer trusted: {escape(str(project_dir))}")
    else:
        error(f"Not trusted: {escape(str(project_dir))}")
        raise typer.Exit(1)


@app.command("allow-dir")
def allow_dir(
    directory: Annotated[
        Path | None,
        typer.Argument(help="Directory to allow (defaults to current directory)"),
    ] = None,
) -> None:
    """Add a directory to the vp run allow list."""
    try:
        target = (directory or Path.cwd()).expanduser().resolve()
    except (OSError, ValueError) as exc:
        error(f"Could not resolve directory path: {exc}")
        raise typer.Exit(1) from exc
    if not target.exists() or not target.is_dir():
        error(f"Not a valid directory: {target}")
        raise typer.Exit(1)
    if is_protected_dir(target):
        error(
            f"'{target}' is a protected directory (home or root) and cannot be added "
            "to the allow list.",
        )
        raise typer.Exit(1)
    try:
        add_allowed_dir(target)
    except OSError as exc:
        error(f"Could not update allow list: {exc}")
        raise typer.Exit(1) from exc
    print(f"Allowed: {target}")


@app.command("remove-dir")
def remove_dir(
    directory: Annotated[
        Path | None,
        typer.Argument(help="Directory to remove (defaults to current directory)"),
    ] = None,
) -> None:
    """Remove a directory from the vp run allow list."""
    try:
        target = (directory or Path.cwd()).expanduser().resolve()
    except (OSError, ValueError) as exc:
        error(f"Could not resolve directory path: {exc}")
        raise typer.Exit(1) from exc
    try:
        removed = remove_allowed_dir(target)
    except OSError as exc:
        error(f"Could not update allow list: {exc}")
        raise typer.Exit(1) from exc
    if removed:
        print(f"Removed: {target}")
    else:
        error(f"Directory not in allow list: {target}")
        raise typer.Exit(1)


@app.command("list-allowed-dirs")
def list_allowed_dirs() -> None:
    """List all directories in the vp run allow list."""
    dirs = load_allowed_dirs()
    if not dirs:
        console.print("No directories in the allow list.")
        return
    for d in dirs:
        print(d)
