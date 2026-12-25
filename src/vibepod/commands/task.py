"""Task command implementation — create headless background agent tasks."""

from __future__ import annotations

import json as _json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.prompt import Confirm
from rich.table import Table

from vibepod import __version__
from vibepod.commands.stop import _release_agent_entries
from vibepod.constants import EXIT_DOCKER_NOT_RUNNING
from vibepod.core.agents import (
    AGENT_SPECS,
    agent_config_dir,
    effective_agent_image,
    get_agent_spec,
    resolve_agent_name,
    rootless_podman_identity,
    validate_llm_support,
)
from vibepod.core.allowed_dirs import add_allowed_dir, is_dir_allowed, is_protected_dir
from vibepod.core.config import get_config, get_config_root
from vibepod.core.dash import AGENT_ID_LABEL as DASH_ID_LABEL
from vibepod.core.dash import apply_dash_if_enabled, target_from_labels
from vibepod.core.dash import details as dash_details
from vibepod.core.dash import launch_labels as dash_launch_labels
from vibepod.core.dash import report as dash_report
from vibepod.core.dash import report_finished as dash_report_finished
from vibepod.core.docker import DockerClientError, DockerManager, _is_latest_tag, bind_mode
from vibepod.core.herdr import (
    PANE_LABEL,
    apply_herdr_if_enabled,
    clear_pane_metadata,
    pane_reporting_enabled,
    release_agent,
    report_pane_metadata,
)
from vibepod.core.image_metadata import collect_image_metadata
from vibepod.core.launch import (
    PROXY_CA_MOUNT_PATH,
    STRICT_NETWORK_LABEL,
    STRICT_NETWORK_NAME_LABEL,
    agent_custom_volumes,
    agent_extra_volumes,
    agent_init_commands,
    agent_port_bindings,
    apply_overlay_if_enabled,
    apply_proxy_env,
    check_custom_volume_targets,
    check_strict_launch,
    get_container_ip,
    host_identity_env,
    host_user,
    init_entrypoint,
    materialize_launch_policy,
    parse_env_pairs,
    prepare_strict_network,
    provision_proxy,
    read_claude_stored_token,
    strict_network_requested,
    terminal_env_defaults,
    update_container_mapping,
)
from vibepod.core.profiles import resolve_profile
from vibepod.core.provider_launch import prepare_launch
from vibepod.core.provider_runtime import WRAPPED_AGENTS, bootstrap_volume, wrap_provider_command
from vibepod.core.proxy_filter import remove_container_policy
from vibepod.core.tasks import (
    TASK_STATUS_CANCELLED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_STARTING,
    TERMINAL_TASK_STATUSES,
    TaskRecord,
    TaskStore,
)
from vibepod.utils.console import console, error, info, success, warning

app = typer.Typer(
    name="task",
    help="Create and manage headless background agent tasks",
    no_args_is_help=True,
)


def _task_store() -> TaskStore:
    db_path = get_config_root() / "tasks.db"
    return TaskStore(db_path)


def _resolve_task(store: TaskStore, id_or_prefix: str) -> TaskRecord:
    """Look up by full id first, then by prefix. Error on miss or ambiguous."""
    exact = store.get(id_or_prefix)
    if exact is not None:
        return exact
    matches = store.find_by_prefix(id_or_prefix)
    if not matches:
        error(f"No task with id matching '{id_or_prefix}'")
        raise typer.Exit(1)
    if len(matches) > 1:
        joined = ", ".join(m.id[:12] for m in matches[:5])
        error(f"Ambiguous task id '{id_or_prefix}' (matches: {joined}). Use a longer prefix.")
        raise typer.Exit(1)
    return matches[0]


def _context_args(ctx: typer.Context | None) -> list[str]:
    return list(ctx.args) if ctx is not None and ctx.args else []


def _state_timestamp(state: dict[str, Any], key: str) -> str | None:
    value = state.get(key)
    if value is None:
        return None
    timestamp = str(value)
    if not timestamp or timestamp.startswith("0001-01-01"):
        return None
    return timestamp


def _task_state_from_docker(
    state: dict[str, Any],
) -> tuple[str, int | None, str | None, str | None]:
    docker_status = str(state.get("Status") or "")
    exit_code = state.get("ExitCode")
    normalized_exit_code = exit_code if isinstance(exit_code, int) else None
    started_at = _state_timestamp(state, "StartedAt")
    finished_at = _state_timestamp(state, "FinishedAt")

    if docker_status == "exited":
        status = TASK_STATUS_COMPLETED if normalized_exit_code == 0 else TASK_STATUS_FAILED
    elif docker_status in {"dead", "removing"}:
        status = TASK_STATUS_FAILED
    elif docker_status == "created":
        status = TASK_STATUS_STARTING
    elif docker_status:
        status = TASK_STATUS_RUNNING
    else:
        status = TASK_STATUS_RUNNING

    if status not in TERMINAL_TASK_STATUSES:
        normalized_exit_code = None
        finished_at = None

    return status, normalized_exit_code, started_at, finished_at


def _record_with_container_state(
    store: TaskStore,
    record: TaskRecord,
    state: dict[str, Any],
    container: Any | None = None,
) -> TaskRecord:
    if record.status == TASK_STATUS_CANCELLED:
        return record
    status, exit_code, started_at, finished_at = _task_state_from_docker(state)
    if (
        record.status == status
        and record.exit_code == exit_code
        and record.started_at == started_at
        and record.finished_at == finished_at
    ):
        return record
    updated = (
        store.update(
            record.id,
            status=status,
            exit_code=exit_code,
            started_at=started_at,
            finished_at=finished_at,
        )
        or record
    )
    # The exit watcher started by `vp task create` normally gets here first;
    # this is the fallback when it could not run (host asleep, process killed).
    # Whichever path reports, the claim in report_finished keeps it to one.
    if container is not None and updated.status in TERMINAL_TASK_STATUSES:
        _report_dash_finished(container, updated)
    return updated


def _report_dash_finished(
    container: Any,
    record: TaskRecord,
    message: str | None = None,
    state: str | None = None,
) -> None:
    """Mark a finished task done on the dashboard, once, when one is configured."""
    labels = getattr(container, "labels", {}) or {}
    if not labels.get(DASH_ID_LABEL):
        return
    target = target_from_labels(labels, get_config())
    if target is None:
        return
    detail = f" (exit {record.exit_code})" if record.exit_code is not None else ""
    dash_report_finished(
        target,
        state or ("error" if record.status == TASK_STATUS_FAILED else "done"),
        event="task.finished",
        message=message or f"task {record.status}{detail}",
        cwd=record.workspace,
        # Status syncs run from `vp task list`; a down dashboard must not
        # print a warning per task per listing.
        quiet=True,
    )


def _format_task_status(record: TaskRecord) -> str:
    if record.status in TERMINAL_TASK_STATUSES and record.exit_code is not None:
        return f"{record.status} ({record.exit_code})"
    return record.status


_TASK_CREATE_CONTEXT = {"allow_extra_args": True, "ignore_unknown_options": True}
DEFAULT_TASK_TIMEOUT = "2h"
DEFAULT_TASK_TIMEOUT_SECONDS = 2 * 60 * 60
_DURATION_UNITS = {"s": 1, "m": 60, "h": 60 * 60}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_task_timeout(value: str) -> int | None:
    raw = value.strip().lower()
    if raw == "none":
        return None
    if not raw:
        raise typer.BadParameter("Timeout must be a duration like 30m or 2h, or 'none'.")

    unit = raw[-1]
    multiplier = 1
    number = raw
    if unit.isalpha():
        if unit not in _DURATION_UNITS:
            raise typer.BadParameter("Timeout unit must be one of: s, m, h.")
        multiplier = _DURATION_UNITS[unit]
        number = raw[:-1]

    try:
        amount = int(number)
    except ValueError as exc:
        raise typer.BadParameter("Timeout must be a duration like 30m or 2h, or 'none'.") from exc
    if amount <= 0:
        raise typer.BadParameter("Timeout must be greater than zero, or 'none'.")
    return amount * multiplier


def _spawn_detached(args: list[str]) -> None:
    """Start ``vp <args>`` in the background, outliving this process."""
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        # No sessions on Windows: detach from the console instead, so closing
        # the terminal does not take the watcher down with it.
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess,
            "CREATE_NEW_PROCESS_GROUP",
            0,
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(
        [sys.executable, "-m", "vibepod.cli", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **kwargs,
    )


def _start_timeout_watcher(task_id: str, timeout_seconds: int) -> None:
    _spawn_detached(["task", "_watch-timeout", task_id, str(timeout_seconds)])


def _start_exit_watcher(task_id: str) -> None:
    _spawn_detached(["task", "_watch-exit", task_id])


#: How often to re-check a container that the wait left still starting.
_EXIT_WATCH_POLL_SECONDS = 1.0
#: Give up on a container that never leaves ``created``/``restarting``; the
#: lazy sync from `vp task list` still reports it eventually.
_EXIT_WATCH_MAX_POLLS = 600


def _watch_task_exit(
    task_id: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Block until the task's container exits, then record and report it.

    Runs host-side in the background (see `_start_exit_watcher`), so a
    finished task reaches the dashboard when it ends rather than on the next
    `vp task list`. Works the same on every host OS: it only talks to the
    Docker API. Never raises; on any failure the lazy sync remains.
    """
    store = _task_store()
    record = store.get(task_id)
    if record is None or record.status in TERMINAL_TASK_STATUSES:
        return
    try:
        container = DockerManager().get_container(record.container_id)
    except DockerClientError:
        return
    for _ in range(_EXIT_WATCH_MAX_POLLS):
        try:
            # "not-running" answers at once for an already exited container,
            # unlike "next-exit"; no timeout, a task may run for hours.
            container.wait(condition="not-running", timeout=None)
            container.reload()
        except Exception:  # docker SDK raises APIError / DockerException / requests errors
            return
        state = container.attrs.get("State", {}) or {}
        if not isinstance(state, dict):
            state = {}
        current = store.get(task_id)
        if current is None:
            return
        current = _record_with_container_state(store, current, state, container)
        if current.status in TERMINAL_TASK_STATUSES:
            return
        # Still created or restarting: "not-running" returned early.
        sleep(_EXIT_WATCH_POLL_SECONDS)


def _enforce_task_timeout(
    task_id: str,
    timeout_seconds: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    sleep(timeout_seconds)

    store = _task_store()
    record = store.get(task_id)
    if record is None or record.status in TERMINAL_TASK_STATUSES:
        return

    try:
        manager = DockerManager()
        container = manager.get_container(record.container_id)
        container.reload()
        state = container.attrs.get("State", {}) or {}
        if not isinstance(state, dict):
            state = {}
        record = _record_with_container_state(store, record, state, container)
    except DockerClientError:
        if record.status not in TERMINAL_TASK_STATUSES:
            store.update(
                record.id,
                status=TASK_STATUS_FAILED,
                exit_code=record.exit_code,
                started_at=record.started_at,
                finished_at=_utcnow(),
            )
        return

    if record.status in TERMINAL_TASK_STATUSES:
        return

    # Claimed before the stop, or the exit watcher would see the container go
    # down first and report a bare exit code instead of the timeout.
    _report_dash_finished(container, record, message="task timed out", state="error")
    try:
        container.stop(timeout=10)
    except Exception as exc:  # docker SDK raises APIError / DockerException
        warning(f"Failed to stop timed-out task {record.id[:12]}: {exc}")
    store.update(
        record.id,
        status=TASK_STATUS_FAILED,
        exit_code=record.exit_code,
        started_at=record.started_at,
        finished_at=_utcnow(),
    )


@app.command("_watch-timeout", hidden=True)
def task_watch_timeout(
    task_id: Annotated[str, typer.Argument(help="Task id to enforce")],
    timeout_seconds: Annotated[int, typer.Argument(help="Timeout in seconds")],
) -> None:
    """Internal helper launched by `vp task create --timeout`."""
    _enforce_task_timeout(task_id, timeout_seconds)


@app.command("_watch-exit", hidden=True)
def task_watch_exit(
    task_id: Annotated[str, typer.Argument(help="Task id to watch")],
) -> None:
    """Internal helper launched by `vp task create` to report the task's end."""
    _watch_task_exit(task_id)


@app.command(
    "create",
    context_settings=_TASK_CREATE_CONTEXT,
)
def task_create_command(
    ctx: typer.Context,
    agent: Annotated[str, typer.Argument(help="Agent to run headlessly")],
    prompt: Annotated[str, typer.Argument(help="Prompt to send to the agent")],
    workspace: Annotated[
        Path,
        typer.Option("-w", "--workspace", help="Workspace directory"),
    ] = Path("."),
    env: Annotated[
        list[str] | None,
        typer.Option("-e", "--env", help="Environment variable KEY=VALUE", show_default=False),
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Custom container name")] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Additional Docker network to connect the container to"),
    ] = None,
    timeout: Annotated[
        str,
        typer.Option(
            "--timeout",
            help=(
                "Maximum task runtime before graceful stop. "
                "Use s/m/h suffixes, or 'none' to opt out."
            ),
        ),
    ] = DEFAULT_TASK_TIMEOUT,
    pull: Annotated[bool, typer.Option("--pull", help="Pull latest image before run")] = False,
    no_overlay: Annotated[
        bool,
        typer.Option("--no-overlay", help="Skip the project overlay image"),
    ] = False,
    rebuild_overlay: Annotated[
        bool,
        typer.Option("--rebuild-overlay", help="Force rebuilding the project overlay image"),
    ] = False,
    no_herdr: Annotated[
        bool,
        typer.Option("--no-herdr", help="Skip herdr terminal-multiplexer wiring"),
    ] = False,
    no_dash: Annotated[
        bool,
        typer.Option("--no-dash", help="Skip VibePod Dash state reporting"),
    ] = False,
    ikwid: Annotated[
        bool,
        typer.Option(
            "--ikwid",
            help="I Know What I'm Doing: enable auto-approval flags for supported agents",
        ),
    ] = False,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Credential profile to use (see `vp profile list`)"),
    ] = None,
    strict_network: Annotated[
        bool | None,
        typer.Option(
            "--strict-network/--no-strict-network",
            help="Confine the container to an internal network whose only way out is "
            "the proxy (default: proxy.strict)",
            show_default=False,
        ),
    ] = None,
    provider: Annotated[
        list[str] | None,
        typer.Option(
            "--provider",
            help="Temporary model provider(s) for this launch (see `vp provider list`)",
        ),
    ] = None,
) -> None:
    """Start an agent task in the background and print its id."""
    task_create(
        agent=agent,
        prompt=prompt,
        workspace=workspace,
        env=env,
        name=name,
        network=network,
        timeout=timeout,
        pull=pull,
        no_overlay=no_overlay,
        rebuild_overlay=rebuild_overlay,
        no_herdr=no_herdr,
        no_dash=no_dash,
        ikwid=ikwid,
        profile=profile,
        provider_names=provider,
        passthrough_args=_context_args(ctx),
        strict_network=strict_network,
    )


@app.command(
    "run",
    context_settings=_TASK_CREATE_CONTEXT,
    hidden=True,
)
def task_run_command(
    ctx: typer.Context,
    agent: Annotated[str, typer.Argument(help="Agent to run headlessly")],
    prompt: Annotated[str, typer.Argument(help="Prompt to send to the agent")],
    workspace: Annotated[
        Path,
        typer.Option("-w", "--workspace", help="Workspace directory"),
    ] = Path("."),
    env: Annotated[
        list[str] | None,
        typer.Option("-e", "--env", help="Environment variable KEY=VALUE", show_default=False),
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Custom container name")] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Additional Docker network to connect the container to"),
    ] = None,
    timeout: Annotated[
        str,
        typer.Option(
            "--timeout",
            help=(
                "Maximum task runtime before graceful stop. "
                "Use s/m/h suffixes, or 'none' to opt out."
            ),
        ),
    ] = DEFAULT_TASK_TIMEOUT,
    pull: Annotated[bool, typer.Option("--pull", help="Pull latest image before run")] = False,
    no_overlay: Annotated[
        bool,
        typer.Option("--no-overlay", help="Skip the project overlay image"),
    ] = False,
    rebuild_overlay: Annotated[
        bool,
        typer.Option("--rebuild-overlay", help="Force rebuilding the project overlay image"),
    ] = False,
    no_herdr: Annotated[
        bool,
        typer.Option("--no-herdr", help="Skip herdr terminal-multiplexer wiring"),
    ] = False,
    no_dash: Annotated[
        bool,
        typer.Option("--no-dash", help="Skip VibePod Dash state reporting"),
    ] = False,
    ikwid: Annotated[
        bool,
        typer.Option(
            "--ikwid",
            help="I Know What I'm Doing: enable auto-approval flags for supported agents",
        ),
    ] = False,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Credential profile to use (see `vp profile list`)"),
    ] = None,
    provider: Annotated[
        list[str] | None,
        typer.Option(
            "--provider",
            help="Temporary model provider(s) for this launch (see `vp provider list`)",
        ),
    ] = None,
) -> None:
    """Deprecated alias for `task create`."""
    task_create(
        agent=agent,
        prompt=prompt,
        workspace=workspace,
        env=env,
        name=name,
        network=network,
        timeout=timeout,
        pull=pull,
        no_overlay=no_overlay,
        rebuild_overlay=rebuild_overlay,
        no_herdr=no_herdr,
        no_dash=no_dash,
        ikwid=ikwid,
        profile=profile,
        provider_names=provider,
        passthrough_args=_context_args(ctx),
        deprecated_alias=True,
    )


@dataclass(frozen=True)
class LaunchedTask:
    """A task container that was started and recorded in the task store."""

    record: TaskRecord
    container: Any
    manager: DockerManager
    store: TaskStore


def launch_task(
    agent: str,
    prompt: str,
    workspace: Path = Path("."),
    env: list[str] | None = None,
    name: str | None = None,
    network: str | None = None,
    pull: bool = False,
    no_overlay: bool = False,
    rebuild_overlay: bool = False,
    no_herdr: bool = False,
    no_dash: bool = False,
    ikwid: bool = False,
    profile: str | None = None,
    provider_names: list[str] | None = None,
    passthrough_args: list[str] | None = None,
    extra_mounts: list[tuple[str, str, str]] | None = None,
    allow_check_path: Path | None = None,
    forbidden_env_values: Collection[str] = (),
    strict_network: bool | None = None,
) -> LaunchedTask:
    """Starts a headless agent task and records it, without waiting for it.

    `vp task create` prints the task and leaves it running; `vp board work` waits for it.
    `extra_mounts` adds volumes, `allow_check_path` checks another directory against the
    allow list than the workspace (a worktree inherits its repository's permission), and
    env entries whose value is in `forbidden_env_values` never reach the container.
    """
    passthrough_args = list(passthrough_args or [])
    config = get_config()
    try:
        active_profile = resolve_profile(profile, config)
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    selected = resolve_agent_name(agent)
    if selected is None:
        error(f"Unknown agent '{agent}'.")
        raise typer.Exit(1)

    spec = get_agent_spec(selected)
    try:
        validate_llm_support(selected, config)
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    if not spec.headless_prefix and not spec.headless_command:
        supported = ", ".join(
            agent
            for agent, agent_spec in AGENT_SPECS.items()
            if agent_spec.headless_prefix or agent_spec.headless_command
        )
        error(
            f"Agent '{selected}' does not yet support headless task mode. Supported: {supported}.",
        )
        raise typer.Exit(1)

    if spec.preview:
        warning(
            f"{selected} is a developer preview; upstream warns of "
            "compatibility-breaking changes. The default image pins an exact "
            "harness version.",
        )

    workspace_path = workspace.expanduser().resolve()
    if not workspace_path.exists() or not workspace_path.is_dir():
        raise typer.BadParameter(f"Workspace not found: {workspace_path}")

    # Provider selection resolves before the allow-dir prompt: validation must
    # fail before any interaction, and the prompt must never persist state for
    # a launch that is about to be refused.
    agent_cfg = config.get("agents", {}).get(selected, {})
    provider_env: dict[str, str] = {}
    provider_args: list[str] = []
    if provider_names:
        configured_env = {
            **{str(k): str(v) for k, v in agent_cfg.get("env", {}).items()},
            **parse_env_pairs(env or []),
        }
        try:
            provider_launch = prepare_launch(selected, provider_names, configured_env)
            provider_env = provider_launch.env
            # Explicit passthrough model wins over the provider default (run-mode rule).
            provider_args = provider_launch.arguments(passthrough_args)
        except (ValueError, OSError) as exc:
            error(str(exc) if isinstance(exc, ValueError) else "Cannot access provider credentials")
            raise typer.Exit(1) from exc
        explicit_model = any(
            arg in ("--model", "-m") or arg.startswith("--model=")
            for arg in [*provider_args, *passthrough_args]
        )
        if selected == "pi" and not explicit_model:
            # Without --model, headless Pi falls back to the model saved in its
            # own settings, which may belong to an unrelated provider.
            error(
                "Pi tasks need a model when no single provider has a default: "
                "set one with `vp provider` or pass `-- --model <provider>/<model>`.",
            )
            raise typer.Exit(1)

    # A worktree the board runner created inherits the permission of its repository.
    allowed_path = allow_check_path.expanduser().resolve() if allow_check_path else workspace_path
    if is_protected_dir(allowed_path):
        error(
            f"'{allowed_path}' is a protected directory (home or root) and cannot be "
            "added to the allow list. Change to a project directory first.",
        )
        raise typer.Exit(1)

    agent_ports = agent_port_bindings(selected, agent_cfg) or None
    if agent_ports and spec.web_container_port is not None:
        # The headless profile serves no web UI; publishing the web port would
        # collide with a concurrently running `vp run <agent>` (or a second
        # concurrent task) already holding the host port. Drop only the web
        # port binding — user-configured extra ports stay published.
        web_port = str(spec.web_container_port)
        agent_ports = {
            key: value for key, value in agent_ports.items() if key.split("/", 1)[0] != web_port
        } or None
    # Checked before the allow-dir prompt and before Docker is touched, so a
    # refused launch leaves nothing behind.
    try:
        strict = strict_network_requested(config, strict_network)
        if strict:
            check_strict_launch(
                proxy_enabled=bool(config.get("proxy", {}).get("enabled", True)),
                ports=agent_ports,
            )
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    if not is_dir_allowed(allowed_path):
        if not sys.stdin.isatty():
            error(
                f"'{allowed_path}' is not in the allowed directories list. "
                "Run `vp config allow-dir` to add it.",
            )
            raise typer.Exit(1)
        if not Confirm.ask(
            f"'{allowed_path}' is not allowed for `vp task`. Would you like to allow it?",
            default=True,
        ):
            error("Directory not allowed. Aborting.")
            raise typer.Exit(1)
        try:
            add_allowed_dir(allowed_path)
        except OSError as exc:
            error(f"Could not update allow list for '{allowed_path}': {exc}")
            raise typer.Exit(1) from exc

    init_commands = agent_init_commands(selected, agent_cfg)
    custom_volumes = agent_custom_volumes(selected, agent_cfg, base_dir=workspace_path)
    merged_env = {
        **host_identity_env(),
        **terminal_env_defaults(),
        **spec.extra_env,
        **{str(k): str(v) for k, v in agent_cfg.get("env", {}).items()},
        **parse_env_pairs(env or []),
        **provider_env,
    }
    if spec.headless_command:
        # No web UI in one-shot mode: without this the image entrypoint would
        # start a pointless socat forwarder for the (unpublished) web port.
        merged_env.pop("VIBEPOD_WEB_FORWARD_PORT", None)

    if selected == "codex" and "CODEX_API_KEY" not in merged_env and "OPENAI_API_KEY" in merged_env:
        merged_env["CODEX_API_KEY"] = merged_env["OPENAI_API_KEY"]

    if (
        selected == "claude"
        and "CLAUDE_CODE_OAUTH_TOKEN" not in merged_env
        and "ANTHROPIC_API_KEY" not in merged_env
    ):
        stored_token = read_claude_stored_token(agent_config_dir(selected, active_profile))
        if stored_token:
            merged_env["CLAUDE_CODE_OAUTH_TOKEN"] = stored_token
            info("Using stored Claude OAuth token")

    # LLM env vars are applied; CLI model flag is NOT appended in task mode.
    # Users who need a specific model can pass it via passthrough args after `--`.
    # An explicit --provider launch supersedes the legacy llm injection entirely.
    llm_cfg = config.get("llm", {})
    if llm_cfg.get("enabled") and spec.llm_env_map and not provider_names:
        llm_values = {
            "base_url": str(llm_cfg.get("base_url", "")).strip(),
            "api_key": str(llm_cfg.get("api_key", "")).strip(),
            "model": str(llm_cfg.get("model", "")).strip(),
        }
        for key, env_var in spec.llm_env_map.items():
            value = llm_values.get(key, "")
            if value:
                targets = [env_var] if isinstance(env_var, str) else env_var
                for target in targets:
                    merged_env.setdefault(target, value)

    # Secrets the agent must never see, such as the board token of `vp board work`.
    for key in [key for key, value in merged_env.items() if value in forbidden_env_values]:
        merged_env.pop(key)

    image = effective_agent_image(selected, config)

    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    podman_probe = getattr(manager, "is_rootless_podman", None)
    rootless_podman = bool(podman_probe()) if callable(podman_probe) else False
    agent_userns_mode: str | None = None
    rootless_user: str | None = None
    if rootless_podman:
        try:
            agent_userns_mode, rootless_user = rootless_podman_identity(selected, merged_env)
        except ValueError as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        merged_env["USER_UID"] = "0"
        merged_env["USER_GID"] = "0"

    network_name = str(config.get("network", "vibepod-network"))
    manager.ensure_network(network_name)
    # The network the agent itself joins; the proxy always keeps network_name.
    agent_network = network_name
    if strict:
        try:
            agent_network = prepare_strict_network(manager, network_name, extra_network=network)
        except (DockerClientError, ValueError) as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        info(f"Strict network mode: joining internal network {agent_network}")

    agent_auto_pull = agent_cfg.get("auto_pull")
    auto_pull_enabled = (
        agent_auto_pull if agent_auto_pull is not None else bool(config.get("auto_pull", False))
    )
    should_pull = pull or (auto_pull_enabled and _is_latest_tag(image))
    if should_pull:
        info(f"Pulling image: {image}")
        try:
            manager.pull_image(image, auto_clean=bool(config.get("auto_clean", True)))
        except DockerClientError as exc:
            if manager.image_id(image) is not None and not pull:
                warning(
                    f"Failed to pull latest image '{image}' ({exc}). Using existing local image.",
                )
            else:
                raise

    image = apply_overlay_if_enabled(
        manager=manager,
        workspace_path=workspace_path,
        agent=selected,
        image=image,
        agent_cfg=agent_cfg,
        no_overlay=no_overlay,
        rebuild_overlay=rebuild_overlay,
    )

    base_command = spec.command
    entrypoint: list[str] | None = None
    # Length of the resolved native entrypoint prefix in ``command``; the
    # provider wrapper must sit after it so UID mapping still runs first.
    native_prefix_len = 0
    if init_commands or (base_command is None):
        try:
            base_command = manager.resolve_launch_command(image=image, command=spec.command)
        except DockerClientError as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        native_prefix_len = max(0, len(base_command) - len(spec.command or []))
        if init_commands:
            info(f"Applying {len(init_commands)} init command(s) before startup")
            entrypoint = init_entrypoint(init_commands)

    ikwid_prefix: list[str] = []
    if ikwid:
        if spec.ikwid_args:
            ikwid_prefix = list(spec.ikwid_args)
        else:
            warning(f"--ikwid has no effect for agent '{selected}' (no auto-approve flag defined)")

    if spec.headless_command:
        # The one-shot invocation replaces the interactive command outright
        # (dsh runs `dsh web` interactively but `dsh --profile headless` one-shot).
        command = (
            list(spec.headless_command) + ikwid_prefix + provider_args + [prompt] + passthrough_args
        )
    elif spec.headless_options_before_prompt:
        # `--` ends option parsing, so a prompt starting with "-" stays a prompt.
        command = (
            list(base_command or [])
            + ikwid_prefix
            + list(spec.headless_prefix or [])
            + provider_args
            + passthrough_args
            + ["--", prompt]
        )
    else:
        command = (
            list(base_command or [])
            + ikwid_prefix
            + list(spec.headless_prefix or [])
            + provider_args
            + [prompt]
            + passthrough_args
        )

    provider_wrapped = bool(provider_names) and selected in WRAPPED_AGENTS
    if provider_wrapped:
        # Wrap last: the real agent argv travels in the environment, so image
        # entrypoints that re-parse argv through `sh -c "$*"` cannot mangle
        # quotes, braces, or prompt text.
        prefix = 0 if spec.headless_command else native_prefix_len
        wrapped, wrapper_env = wrap_provider_command(selected, command[prefix:])
        command = command[:prefix] + wrapped
        merged_env.update(wrapper_env)

    config_dir = agent_config_dir(selected, active_profile)
    config_dir.mkdir(parents=True, exist_ok=True)

    extra_volumes = agent_extra_volumes(selected, config_dir)
    for host_path, _, _ in extra_volumes:
        Path(host_path).mkdir(parents=True, exist_ok=True)
    if provider_wrapped:
        # Mounted, not inlined: keeps the launch argv shell-safe for every image.
        extra_volumes.append(bootstrap_volume(selected))

    socket_mount_probe = getattr(manager, "supports_host_socket_mounts", None)
    herdr_volumes, herdr_env = apply_herdr_if_enabled(
        selected,
        config_dir,
        config,
        no_herdr=no_herdr,
        mount_socket=bool(socket_mount_probe()) if callable(socket_mount_probe) else True,
    )
    extra_volumes.extend(herdr_volumes)
    extra_volumes.extend(extra_mounts or [])
    # Checked before the proxy is provisioned so a bad target leaves nothing
    # to roll back; the proxy CA target is reserved up front for the same reason.
    check_custom_volume_targets(
        custom_volumes,
        [
            "/workspace",
            spec.config_mount_path,
            PROXY_CA_MOUNT_PATH,
            *(target for _, target, _ in extra_volumes),
        ],
    )
    extra_volumes.extend(custom_volumes)
    # Host-side reporting works even when the socket cannot be mounted, so it
    # is gated on the pane, not on the container wiring (matches `vp run`).
    herdr_pane = pane_reporting_enabled(config, no_herdr=no_herdr)
    herdr_labels = (
        {PANE_LABEL: os.environ["HERDR_PANE_ID"]}
        if herdr_pane and os.environ.get("HERDR_PANE_ID")
        else {}
    )
    try:
        if herdr_pane:
            report_pane_metadata(selected)
        # setdefault: explicit -e HERDR_* overrides (already in merged_env) win
        for key, value in herdr_env.items():
            merged_env.setdefault(key, value)

        dash_target, dash_env = apply_dash_if_enabled(
            selected,
            config_dir,
            workspace_path,
            config,
            config_mount_path=spec.config_mount_path,
            no_dash=no_dash,
        )
        for key, value in dash_env.items():
            merged_env.setdefault(key, value)

        proxy_cfg = config.get("proxy", {})
        proxy_enabled = bool(proxy_cfg.get("enabled", True))
        proxy_ca_dir_value = str(proxy_cfg.get("ca_dir", "")).strip()
        proxy_ca_path_value = str(proxy_cfg.get("ca_path", "")).strip()
        proxy_ca_dir = (
            Path(proxy_ca_dir_value).expanduser().resolve() if proxy_ca_dir_value else None
        )
        proxy_ca_path = (
            Path(proxy_ca_path_value).expanduser().resolve() if proxy_ca_path_value else None
        )
        proxy_db_path: Path | None = None
        proxy_policy_id: str | None = None

        if proxy_enabled:
            proxy_image = str(proxy_cfg.get("image", "vibepod/proxy:latest"))
            proxy_db_path = (
                Path(str(proxy_cfg.get("db_path", "~/.config/vibepod/proxy/proxy.db")))
                .expanduser()
                .resolve()
            )

            actual_ca_dir = proxy_ca_dir or proxy_db_path.parent / "mitmproxy"
            try:
                provision_proxy(
                    manager,
                    image=proxy_image,
                    db_path=proxy_db_path,
                    ca_dir=actual_ca_dir,
                    network=network_name,
                    auto_clean=bool(config.get("auto_clean", True)),
                    strict=strict,
                )
                proxy_policy_id = materialize_launch_policy(
                    manager,
                    config,
                    profile=active_profile,
                    workspace=workspace_path,
                )
            except (DockerClientError, ValueError) as exc:
                error(str(exc))
                raise typer.Exit(1) from exc

            if proxy_ca_path:
                deadline = time.time() + 10
                while time.time() < deadline:
                    if proxy_ca_path.exists():
                        break
                    time.sleep(0.25)

            apply_proxy_env(merged_env, proxy_policy_id)

            extra_volumes.append(
                (str(actual_ca_dir), PROXY_CA_MOUNT_PATH, bind_mode(actual_ca_dir, "ro")),
            )

        info(f"Starting task on {selected} with image {image}")
        container_user = rootless_user
        if not rootless_podman and spec.run_as_host_user:
            container_user = host_user()
        launch_labels = dict(herdr_labels)
        launch_labels["vibepod.profile"] = active_profile
        if provider_names:
            launch_labels["vibepod.provider"] = ",".join(provider_names)
        if proxy_policy_id is not None:
            launch_labels["vibepod.proxy-policy"] = proxy_policy_id
        if strict:
            launch_labels[STRICT_NETWORK_LABEL] = "true"
            launch_labels[STRICT_NETWORK_NAME_LABEL] = agent_network
        if dash_target is not None:
            launch_labels.update(dash_launch_labels(dash_target))
        try:
            container = manager.run_agent(
                agent=selected,
                image=image,
                workspace=workspace_path,
                config_dir=config_dir,
                config_mount_path=spec.config_mount_path,
                env=merged_env,
                command=command,
                auto_remove=False,  # tasks keep the container so logs/exit survive
                name=name,
                version=__version__,
                network=agent_network,
                ports=agent_ports,
                extra_volumes=extra_volumes,
                platform=spec.platform,
                user=container_user,
                entrypoint=entrypoint,
                userns_mode=agent_userns_mode,
                extra_labels=launch_labels,
            )
        except Exception:
            if proxy_policy_id is not None:
                remove_container_policy(config, proxy_policy_id)
            raise

        container.reload()
        if container.status not in {"running", "created"}:
            recent = container.logs(tail=50).decode("utf-8", errors="replace")
            error("Container exited immediately after start.")
            if recent.strip():
                print(recent)
            if dash_target is not None:
                dash_report(
                    dash_target,
                    "error",
                    event="task.start",
                    message="container exited immediately after start",
                    cwd=workspace_path,
                )
            raise typer.Exit(1)

        if network and network != agent_network:
            try:
                manager.connect_network(container, network)
                info(f"Connected to additional network: {network}")
            except DockerClientError as exc:
                warning(str(exc))

        if proxy_db_path is not None:
            # The proxy sees the address on the network the agent reaches it over.
            container_ip = get_container_ip(container, agent_network)
            if container_ip:
                mapping_path = proxy_db_path.parent / "containers.json"
                update_container_mapping(
                    mapping_path,
                    container_ip,
                    container.id,
                    container.name,
                    selected,
                    policy_id=proxy_policy_id,
                    profile=active_profile,
                )

        state = container.attrs.get("State", {}) or {}
        if not isinstance(state, dict):
            state = {}
        initial_status = (
            TASK_STATUS_RUNNING if container.status == "running" else TASK_STATUS_STARTING
        )

        image_meta = collect_image_metadata(container, image)
        store = _task_store()
        try:
            record = store.create(
                agent=selected,
                prompt=prompt,
                workspace=str(workspace_path),
                container_id=container.id,
                container_name=container.name,
                image=image,
                image_tag=image_meta.image_tag,
                image_hash=image_meta.image_hash,
                agent_version=image_meta.agent_version,
                vibepod_version=__version__,
                status=initial_status,
                started_at=_state_timestamp(state, "StartedAt"),
            )
        except Exception as exc:
            error(f"Failed to persist task record: {exc}. Stopping container {container.name}.")
            try:
                manager.stop_container(container.id, force=True)
                container.remove(force=True)
            except Exception as cleanup_exc:
                warning(f"Container {container.name} may be orphaned: {cleanup_exc}")
            raise typer.Exit(1) from exc
    except BaseException:
        # A failed launch has no task lifecycle to clear its host-side report.
        # Include interruption and keep reports only once the task is persisted.
        if herdr_pane:
            release_agent(selected)
            clear_pane_metadata(selected)
        raise
    if dash_target is not None:
        # Reported here rather than right after start so the card carries the
        # task id — the handle for `vp task logs` / `vp task cancel`. A task is
        # also head-down from its first second, unlike an interactive run.
        dash_report(
            dash_target,
            "working",
            event="task.start",
            message=prompt,
            cwd=workspace_path,
            data=dash_details(
                workspace=workspace_path,
                image=image,
                profile=active_profile,
                container=container.name,
                task=record.id,
                vibepod=__version__,
            ),
        )

    if dash_target is not None:
        try:
            _start_exit_watcher(record.id)
        except OSError as exc:
            # Not fatal: `vp task list` / `status` still report the finish.
            warning(f"dash: could not watch the task for its exit: {exc}")

    return LaunchedTask(record=record, container=container, manager=manager, store=store)


def task_create(
    agent: Annotated[str, typer.Argument(help="Agent to run headlessly")],
    prompt: Annotated[str, typer.Argument(help="Prompt to send to the agent")],
    workspace: Annotated[
        Path,
        typer.Option("-w", "--workspace", help="Workspace directory"),
    ] = Path("."),
    env: Annotated[
        list[str] | None,
        typer.Option("-e", "--env", help="Environment variable KEY=VALUE", show_default=False),
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Custom container name")] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Additional Docker network to connect the container to"),
    ] = None,
    timeout: Annotated[
        str,
        typer.Option(
            "--timeout",
            help=(
                "Maximum task runtime before graceful stop. "
                "Use s/m/h suffixes, or 'none' to opt out."
            ),
        ),
    ] = DEFAULT_TASK_TIMEOUT,
    pull: Annotated[bool, typer.Option("--pull", help="Pull latest image before run")] = False,
    no_overlay: Annotated[
        bool,
        typer.Option("--no-overlay", help="Skip the project overlay image"),
    ] = False,
    rebuild_overlay: Annotated[
        bool,
        typer.Option("--rebuild-overlay", help="Force rebuilding the project overlay image"),
    ] = False,
    no_herdr: Annotated[
        bool,
        typer.Option("--no-herdr", help="Skip herdr terminal-multiplexer wiring"),
    ] = False,
    no_dash: Annotated[
        bool,
        typer.Option("--no-dash", help="Skip VibePod Dash state reporting"),
    ] = False,
    ikwid: Annotated[
        bool,
        typer.Option(
            "--ikwid",
            help="I Know What I'm Doing: enable auto-approval flags for supported agents",
        ),
    ] = False,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Credential profile to use (see `vp profile list`)"),
    ] = None,
    provider_names: list[str] | None = None,
    passthrough_args: list[str] | None = None,
    deprecated_alias: bool = False,
    strict_network: bool | None = None,
) -> None:
    """Start an agent task in the background and print its id.

    Extra arguments after `--` are forwarded to the agent's command, after the
    prompt (matches the documented invocation for `claude -p`, `codex exec`, etc).
    """
    passthrough_args = list(passthrough_args or [])
    if deprecated_alias:
        warning("`vp task run` is deprecated; use `vp task create`.")
    timeout_seconds = _parse_task_timeout(timeout)

    launched = launch_task(
        agent=agent,
        prompt=prompt,
        workspace=workspace,
        env=env,
        name=name,
        network=network,
        pull=pull,
        no_overlay=no_overlay,
        rebuild_overlay=rebuild_overlay,
        no_herdr=no_herdr,
        no_dash=no_dash,
        ikwid=ikwid,
        profile=profile,
        provider_names=provider_names,
        passthrough_args=passthrough_args,
        strict_network=strict_network,
    )
    record = launched.record
    container = launched.container
    success(f"Task started: {record.id}")
    info(f"  container: {container.name}")
    if timeout_seconds is None:
        info("  timeout:   none")
    else:
        _start_timeout_watcher(record.id, timeout_seconds)
        info(f"  timeout:   {timeout} ({timeout_seconds}s)")
    info(f"  follow:    vp task logs {record.id[:12]} --follow")


@app.command("list")
def task_list(
    agent: Annotated[str | None, typer.Option("--agent", help="Filter by agent name")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output JSON")] = False,
    limit: Annotated[int | None, typer.Option("--limit", help="Max rows to show")] = 20,
) -> None:
    """List recent tasks with container status."""
    filter_agent: str | None = None
    if agent:
        filter_agent = resolve_agent_name(agent)
        if filter_agent is None:
            error(f"Unknown agent '{agent}'.")
            raise typer.Exit(1)
    store = _task_store()
    tasks = store.list(agent=filter_agent, limit=limit)

    if not tasks:
        console.print("No tasks recorded.")
        return

    try:
        manager: DockerManager | None = DockerManager()
    except DockerClientError:
        manager = None

    rows: list[tuple[TaskRecord, str]] = []
    for task in tasks:
        record = task
        display_status = _format_task_status(record)
        if manager is not None and record.status != TASK_STATUS_CANCELLED:
            try:
                container = manager.get_container(record.container_id)
                container.reload()
                state = container.attrs.get("State", {}) or {}
                if not isinstance(state, dict):
                    state = {}
                record = _record_with_container_state(store, record, state, container)
                display_status = _format_task_status(record)
            except DockerClientError:
                if record.status not in TERMINAL_TASK_STATUSES:
                    display_status = "removed"
        rows.append((record, display_status))
    if as_json:
        payloads = []
        for record, display_status in rows:
            payload = record.as_dict()
            if display_status == "removed":
                payload["status"] = "removed"
                payload["exit_code"] = None
            payloads.append(payload)
        print(_json.dumps(payloads, indent=2))
        return

    table = Table(title="Tasks", title_justify="left")
    table.add_column("ID", style="cyan")
    table.add_column("AGENT", style="magenta")
    table.add_column("STATUS")
    table.add_column("CREATED")
    table.add_column("PROMPT")

    for task, status in rows:
        first_line = next((ln for ln in task.prompt.splitlines() if ln.strip()), "")
        prompt_preview = first_line.strip()
        if len(prompt_preview) > 60:
            prompt_preview = prompt_preview[:57] + "..."
        table.add_row(task.id[:12], task.agent, status, task.created_at, prompt_preview)

    console.print(table)


@app.command("logs")
def task_logs(
    task_id: Annotated[str, typer.Argument(help="Task id (full or prefix)")],
    follow: Annotated[
        bool,
        typer.Option("-f", "--follow", help="Stream logs as they are written"),
    ] = False,
) -> None:
    """Print the agent's stdout/stderr for a task."""
    store = _task_store()
    record = _resolve_task(store, task_id)

    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    try:
        container = manager.get_container(record.container_id)
    except DockerClientError as exc:
        error(
            f"{exc}. Container for this task is gone; "
            f"remove the registry entry with `vp task rm {record.id[:12]}`.",
        )
        raise typer.Exit(1) from exc

    if follow:
        try:
            for chunk in container.logs(stream=True, follow=True):
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
        except KeyboardInterrupt:
            pass
        return

    logs = container.logs().decode("utf-8", errors="replace")
    sys.stdout.write(logs)
    if logs and not logs.endswith("\n"):
        sys.stdout.write("\n")
    sys.stdout.flush()


@app.command("status")
def task_status(
    task_id: Annotated[str, typer.Argument(help="Task id (full or prefix)")],
    as_json: Annotated[bool, typer.Option("--json", help="Output JSON")] = False,
) -> None:
    """Show container status and exit code for a task."""
    store = _task_store()
    record = _resolve_task(store, task_id)

    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    payload: dict[str, Any]
    if record.status == TASK_STATUS_CANCELLED:
        payload = record.as_dict()
    else:
        try:
            container = manager.get_container(record.container_id)
            container.reload()
            state = container.attrs.get("State", {}) or {}
            if not isinstance(state, dict):
                state = {}
            record = _record_with_container_state(store, record, state, container)
            payload = record.as_dict()
        except DockerClientError:
            payload = record.as_dict()
            if record.status not in TERMINAL_TASK_STATUSES:
                payload["status"] = "removed"
                payload["exit_code"] = None

    if as_json:
        print(_json.dumps(payload, indent=2))
        return

    info(f"Task:       {record.id}")
    info(f"Agent:      {record.agent}")
    info(f"Workspace:  {record.workspace}")
    info(f"Container:  {record.container_name} ({record.container_id[:12]})")
    info(f"Status:     {payload.get('status')}")
    if payload.get("exit_code") is not None:
        info(f"Exit code:  {payload['exit_code']}")
    info(f"Created:    {record.created_at}")


@app.command("cancel")
def task_cancel(
    task_id: Annotated[str, typer.Argument(help="Task id (full or prefix)")],
) -> None:
    """Gracefully stop a running task while keeping its record and logs."""
    store = _task_store()
    record = _resolve_task(store, task_id)

    if record.status in TERMINAL_TASK_STATUSES:
        info(f"Task {record.id[:12]} already finished with status: {record.status}")
        return

    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    try:
        container = manager.get_container(record.container_id)
        container.reload()
        state = container.attrs.get("State", {}) or {}
        if not isinstance(state, dict):
            state = {}
        record = _record_with_container_state(store, record, state, container)
    except DockerClientError:
        store.update(
            record.id,
            status=TASK_STATUS_FAILED,
            exit_code=record.exit_code,
            started_at=record.started_at,
            finished_at=_utcnow(),
        )
        error(
            f"Container for this task is gone. "
            f"Use `vp task rm {record.id[:12]}` to remove the stale registry entry.",
        )
        raise typer.Exit(0) from None

    if record.status in TERMINAL_TASK_STATUSES:
        info(f"Task {record.id[:12]} already finished with status: {record.status}")
        return

    # Before the stop, so the exit watcher cannot report a bare exit first.
    _report_dash_finished(container, record, message="task cancelled", state="done")
    if getattr(container, "status", "") in {"running", "restarting", "paused"}:
        try:
            container.stop(timeout=10)
        except Exception as exc:  # docker SDK raises APIError / DockerException
            try:
                container.reload()
                status = getattr(container, "status", "")
            except Exception:
                status = ""
            if status in {"exited", "dead"}:
                state = container.attrs.get("State", {}) or {}
                if not isinstance(state, dict):
                    state = {}
                record = _record_with_container_state(store, record, state, container)
            else:
                error(f"Failed to cancel task {record.id[:12]}: {exc}")
                raise typer.Exit(1) from exc
    elif getattr(container, "status", "") == "created":
        try:
            container.remove(force=True)
        except Exception as exc:
            error(f"Failed to remove created task container {record.id[:12]}: {exc}")
            raise typer.Exit(1) from exc

    _release_agent_entries([container])

    updated: TaskRecord | None
    if record.status in TERMINAL_TASK_STATUSES:
        updated = record
    else:
        updated = store.update(
            record.id,
            status=TASK_STATUS_CANCELLED,
            exit_code=record.exit_code,
            started_at=record.started_at,
            finished_at=_utcnow(),
        )
    if updated is None:
        error(f"Task {record.id[:12]} disappeared before it could be cancelled.")
        raise typer.Exit(1)
    success(f"Cancelled task {updated.id[:12]}")


@app.command("rm")
def task_rm(
    task_id: Annotated[
        str | None,
        typer.Argument(help="Task id (full or prefix); omit when using --all"),
    ] = None,
    all_tasks: Annotated[
        bool,
        typer.Option("--all", help="Remove all task records and their containers"),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("-f", "--force", help="Kill a running container before removing"),
    ] = False,
) -> None:
    """Remove one task, or all tasks with --all."""
    store = _task_store()

    if all_tasks and task_id is not None:
        raise typer.BadParameter("Do not provide TASK_ID when using --all")
    if not all_tasks and task_id is None:
        raise typer.BadParameter("Provide TASK_ID, or use --all")

    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    if all_tasks:
        records = store.list(limit=None)
        if not records:
            info("No tasks recorded.")
            return

        if not force:
            running = _running_task_records(records, manager)
            if running:
                ids = ", ".join(record.id[:12] for record in running[:8])
                if len(running) > 8:
                    ids += ", ..."
                error(
                    f"{len(running)} task container(s) are still running: {ids}. "
                    "Use --force to kill and remove them.",
                )
                raise typer.Exit(1)

        removed = 0
        for record in records:
            _remove_task_record(store, manager, record, force=force)
            removed += 1
        success(f"Removed {removed} task(s)")
        return

    assert task_id is not None
    record = _resolve_task(store, task_id)
    _remove_task_record(store, manager, record, force=force)
    success(f"Removed task {record.id[:12]}")


def _get_task_container(manager: DockerManager, record: TaskRecord) -> Any | None:
    container: Any = None
    try:
        container = manager.get_container(record.container_id)
    except DockerClientError:
        container = None
    return container


def _running_task_records(records: list[TaskRecord], manager: DockerManager) -> list[TaskRecord]:
    running: list[TaskRecord] = []
    for record in records:
        container = _get_task_container(manager, record)
        if container is None:
            continue
        container.reload()
        if getattr(container, "status", "") == "running":
            running.append(record)
    return running


def _remove_task_record(
    store: TaskStore,
    manager: DockerManager,
    record: TaskRecord,
    force: bool,
) -> None:
    container = _get_task_container(manager, record)
    if container is not None:
        container.reload()
        if getattr(container, "status", "") == "running" and not force:
            error(
                f"Task {record.id[:12]} is still running. "
                "Use --force to kill and remove, or wait for it to finish.",
            )
            raise typer.Exit(1)
        _release_agent_entries([container])
        try:
            container.remove(force=True)
        except Exception as exc:  # docker SDK raises APIError / DockerException
            error(f"Failed to remove container '{record.container_name}': {exc}")
            raise typer.Exit(1) from exc

    store.delete(record.id)
