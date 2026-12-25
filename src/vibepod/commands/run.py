"""Run command implementation."""

from __future__ import annotations

import os
import shlex
import sys
import time
from collections.abc import Mapping
from pathlib import Path, PurePath
from typing import Annotated, Any
from uuid import uuid4

import typer
from rich.prompt import Confirm, Prompt

from vibepod import __version__
from vibepod.constants import CONTAINER_LABEL_MANAGED, EXIT_DOCKER_NOT_RUNNING, SUPPORTED_AGENTS
from vibepod.core import microsandbox as msb
from vibepod.core import skills_engine
from vibepod.core.acp import AcpClientChannel
from vibepod.core.agents import (
    AGENT_SPECS,
    AgentSpec,
    agent_config_dir,
    effective_agent_image,
    get_agent_shortcut,
    get_agent_spec,
    resolve_agent_name,
    rootless_podman_identity,
    validate_llm_support,
)
from vibepod.core.allowed_dirs import add_allowed_dir, is_dir_allowed, is_protected_dir
from vibepod.core.config import get_config
from vibepod.core.docker import DockerClientError, DockerManager, _is_latest_tag, bind_mode
from vibepod.core.herdr import (
    PANE_LABEL as _HERDR_PANE_LABEL,
)
from vibepod.core.herdr import (
    apply_herdr_if_enabled as _apply_herdr_if_enabled,
)
from vibepod.core.herdr import (
    clear_pane_metadata as _clear_herdr_metadata,
)
from vibepod.core.herdr import (
    pane_reporting_enabled as _herdr_pane_reporting_enabled,
)
from vibepod.core.herdr import (
    reexec_with_agent_hint as _reexec_with_herdr_hint,
)
from vibepod.core.herdr import (
    release_agent as _release_herdr_agent,
)
from vibepod.core.herdr import (
    report_pane_metadata as _report_herdr_metadata,
)
from vibepod.core.image_metadata import ImageMetadata, collect_image_metadata
from vibepod.core.launch import (
    PROXY_CA_MOUNT_PATH as _PROXY_CA_MOUNT_PATH,
)
from vibepod.core.launch import (
    STRICT_NETWORK_LABEL as _STRICT_NETWORK_LABEL,
)
from vibepod.core.launch import (
    STRICT_NETWORK_NAME_LABEL as _STRICT_NETWORK_NAME_LABEL,
)
from vibepod.core.launch import (
    agent_custom_volumes as _agent_custom_volumes,
)
from vibepod.core.launch import (
    agent_extra_volumes as _agent_extra_volumes,
)
from vibepod.core.launch import (
    agent_init_commands as _agent_init_commands,
)
from vibepod.core.launch import (
    agent_port_bindings as _agent_port_bindings,
)
from vibepod.core.launch import (
    apply_overlay_if_enabled,
)
from vibepod.core.launch import (
    apply_proxy_env as _apply_proxy_env,
)
from vibepod.core.launch import (
    check_custom_volume_targets as _check_custom_volume_targets,
)
from vibepod.core.launch import (
    check_strict_launch as _check_strict_launch,
)
from vibepod.core.launch import (
    get_container_ip as _get_container_ip,
)
from vibepod.core.launch import (
    host_identity_env as _host_identity_env,
)
from vibepod.core.launch import (
    host_user as _host_user,
)
from vibepod.core.launch import (
    init_entrypoint as _init_entrypoint,
)
from vibepod.core.launch import (
    materialize_launch_policy as _materialize_launch_policy,
)
from vibepod.core.launch import (
    overlay_enabled as _overlay_enabled,
)
from vibepod.core.launch import (
    parse_env_pairs as _parse_env_pairs,
)
from vibepod.core.launch import (
    parse_volume_specs as _parse_volume_specs,
)
from vibepod.core.launch import (
    prepare_strict_network as _prepare_strict_network,
)
from vibepod.core.launch import (
    prepare_x11_auth as _prepare_x11_auth,
)
from vibepod.core.launch import (
    provision_proxy as _provision_proxy,
)
from vibepod.core.launch import (
    publish_port_bindings as _publish_port_bindings,
)
from vibepod.core.launch import (
    read_claude_stored_token as _read_claude_stored_token,
)
from vibepod.core.launch import (
    strict_network_requested as _strict_network_requested,
)
from vibepod.core.launch import (
    terminal_env_defaults as _terminal_env_defaults,
)
from vibepod.core.launch import (
    update_container_mapping as _update_container_mapping,
)
from vibepod.core.launch import (
    write_claude_stored_token as _write_claude_stored_token,
)
from vibepod.core.launch import (
    x11_volumes_and_env as _x11_volumes_and_env,
)
from vibepod.core.overlay import find_overlay_dockerfile
from vibepod.core.profiles import resolve_profile
from vibepod.core.provider_launch import ProviderLaunch, prepare_launch
from vibepod.core.provider_runtime import (
    WRAPPED_AGENTS as _PROVIDER_WRAPPED_AGENTS,
)
from vibepod.core.provider_runtime import (
    bootstrap_volume as _provider_bootstrap_volume,
)
from vibepod.core.provider_runtime import (
    wrap_provider_command as _wrap_provider_command,
)
from vibepod.core.proxy_filter import remove_container_policy
from vibepod.core.resume import show_resume_hint
from vibepod.core.session_logger import SessionLogger
from vibepod.utils.console import error, info, last_error, route_to_stderr, success, warning

# Container paths that must never be shadowed by the ACP path-parity mount of
# the workspace onto its own host path.
_ACP_RESERVED_CONTAINER_PATHS = (
    "/workspace",
    "/config",
    "/claude",
    "/qwen",
    "/etc",
    "/usr",
    "/tmp/.X11-unix",
)

# Install roots that exist only on one agent's image, reserved for that agent.
_ACP_RESERVED_AGENT_PATHS: dict[str, tuple[str, ...]] = {
    # Binding a workspace over it hides the entrypoint, virtualenv and
    # hermes-acp binary.
    "hermes": ("/opt/hermes",),
    # Junie's app bundle (launcher, JetBrains Runtime, jar).
    "junie": ("/opt/junie",),
    # The jcode binaries, which /usr/local/bin/jcode links into.
    "jcode": ("/opt/jcode",),
    # Cursor CLI's bash launcher, bundled node runtime and native modules.
    "cursor": ("/opt/cursor-agent",),
}


def _resolve_acp_command(spec: AgentSpec, agent_cfg: dict[str, Any]) -> list[str] | None:
    """Resolve the ACP adapter command: config override wins over the spec.

    A string override is parsed with shell quoting rules, so a quoted argument
    containing spaces stays one argv element. An empty override means "no
    adapter", the same as an agent without a default.
    """
    override = agent_cfg.get("acp_command")
    if override is None:
        default = spec.acp_command
        return list(default) if default is not None else None
    if isinstance(override, str):
        parts = shlex.split(override)
    else:
        parts = [str(part) for part in override]
    return parts or None


def _remove_container_quietly(container: Any) -> None:
    """Force-remove *container*, tolerating one that is already gone."""
    try:
        container.remove(force=True)
    except Exception:
        pass


def _acp_workspace_mount_path(
    workspace_path: PurePath,
    spec: AgentSpec,
    option: str = "--acp",
) -> str:
    """Return the host path the workspace is bound to for host-path parity.

    ACP clients (editors like Zed) send absolute host paths (session cwd,
    @-mentions) and expect absolute host paths back in diffs. Binding the
    workspace onto its own host path (in addition to /workspace) makes both
    sides agree. Aborts when the host path would shadow a container-reserved
    path, or is not a POSIX path: a Linux container's bind target cannot be a
    Windows path, so native Windows hosts run ACP mode from WSL2 instead.
    *option* names the flag that requested the mount in error messages.
    """
    host_path = str(workspace_path)
    if not host_path.startswith("/"):
        error(
            f"{option} requires a POSIX workspace path; '{host_path}' cannot be a "
            "container path. On Windows, run vp inside WSL2"
            + (" with the editor (see the ACP docs)." if option == "--acp" else "."),
        )
        raise typer.Exit(1)

    reserved = {
        *_ACP_RESERVED_CONTAINER_PATHS,
        *_ACP_RESERVED_AGENT_PATHS.get(spec.id, ()),
        spec.config_mount_path,
    }
    for reserved_path in sorted(reserved):
        shadows_reserved = host_path == reserved_path or host_path.startswith(
            reserved_path + "/",
        )
        # Also guard the reverse: binding /tmp over the container /tmp would
        # shadow the /tmp/.X11-unix mount target inside it.
        shadowed_by_mount = reserved_path.startswith(host_path + "/")
        if shadows_reserved or shadowed_by_mount:
            error(
                f"{option} cannot mount the workspace at '{host_path}': it collides "
                f"with the container-reserved path '{reserved_path}'. "
                "Move the project to a non-reserved host path.",
            )
            raise typer.Exit(1)
    return host_path


def _logical_absolute(path: Path) -> Path:
    """Return *path* made absolute without resolving symlinks.

    A relative path is anchored at the shell's ``$PWD`` rather than the process
    cwd, because the kernel only knows the physical cwd: after ``cd`` through a
    symlink, ``os.getcwd()`` returns the resolved target while ``$PWD`` keeps the
    spelling the user typed. ``$PWD`` is trusted only while it still names the
    process cwd, so a stale value from a parent process is ignored.
    """
    path = path.expanduser()
    if path.is_absolute():
        return Path(os.path.normpath(path))
    base = os.getcwd()
    shell_pwd = os.environ.get("PWD")
    if shell_pwd and os.path.isabs(shell_pwd):
        try:
            if os.path.samefile(shell_pwd, base):
                base = shell_pwd
        except OSError:
            pass
    return Path(os.path.normpath(os.path.join(base, path)))


def _system_workspace_mount_paths(
    workspace: Path,
    workspace_path: Path,
    spec: AgentSpec,
) -> list[str]:
    """Return the host paths `--workspace-system-path` binds the workspace to.

    *workspace_path* is the resolved workspace; *workspace* is the path as given
    (the shell cwd by default), whose symlinked spelling is bound too so scripts
    using either form work. A host path of exactly /workspace is already where
    the default mount puts it, so it needs no second bind.
    """
    logical = _logical_absolute(workspace)
    mounts: list[str] = []
    for path in dict.fromkeys((workspace_path, logical)):
        if str(path) == "/workspace":
            continue
        mounts.append(_acp_workspace_mount_path(path, spec, option="--workspace-system-path"))
    return mounts


# Separator for write-root lists. The variable is parsed by the agent INSIDE
# the Linux container (hermes splits on its own os.pathsep, which is ":"), so
# the host's os.pathsep must never leak in here: on a Windows host it is ";",
# and a ";"-joined value would reach the container as one nonexistent path.
_WRITE_ROOTS_SEP = ":"


def _extend_write_roots(env: dict[str, str], var: str, paths: list[str | None]) -> None:
    """Append *paths* to the ``:``-joined write-root list in ``env[var]``.

    Extends rather than replaces, so a value the user set through
    ``agents.<agent>.env`` or ``-e`` keeps its entries, and skips duplicates so
    repeated calls stay idempotent. Used for ``--acp``, where the editor sends
    absolute host paths that the agent's file sandbox must also allow.
    """
    existing = [root for root in env.get(var, "").split(_WRITE_ROOTS_SEP) if root]
    for path in paths:
        if path and path not in existing:
            existing.append(path)
    if existing:
        env[var] = _WRITE_ROOTS_SEP.join(existing)


# Codex's OAuth login server is hard-bound to 127.0.0.1:1455 (it can't be told
# to bind elsewhere), and the browser callback goes to http://localhost:1455.
# Docker publishes ports to the container's bridge interface, not its loopback,
# so the codex image runs a socat forwarder on CODEX_OAUTH_FORWARD_PORT that
# bridges bridge-interface -> 127.0.0.1:1455. We publish that forwarder port to
# the host as CODEX_OAUTH_CALLBACK_PORT so the host browser reaches Codex.
CODEX_OAUTH_CALLBACK_PORT = 1455
CODEX_OAUTH_FORWARD_PORT = 1456

# Codex's global options that take their value as a separate argument, so the
# value is not mistaken for the subcommand.
_CODEX_VALUE_OPTIONS = frozenset(
    {
        "-a",
        "--add-dir",
        "--ask-for-approval",
        "-c",
        "--config",
        "-C",
        "--cd",
        "--disable",
        "--enable",
        "-i",
        "--image",
        "--local-provider",
        "-m",
        "--model",
        "-p",
        "--profile",
        "-s",
        "--sandbox",
    },
)


def _codex_positionals(args: list[str]) -> list[str]:
    """Codex arguments without options: the subcommand comes first, if any."""
    positionals: list[str] = []
    rest = iter(args)
    for arg in rest:
        if arg in _CODEX_VALUE_OPTIONS:
            next(rest, None)
        elif not arg.startswith("-"):
            positionals.append(arg)
    return positionals


def _is_codex_oauth_login(agent: str, passthrough_args: list[str]) -> bool:
    """True when this is a `codex login` OAuth flow needing the localhost callback.

    The device-code and API-key flows don't use the callback, so they skip the
    port publishing and forwarder. Neither do `codex login status`, other
    subcommands such as `codex mcp login`, or a prompt that is just "login".
    """
    # Exactly `login`: a second positional is a subcommand of it, like `status`.
    if agent != "codex" or _codex_positionals(passthrough_args) != ["login"]:
        return False

    non_oauth_flags = ("--device-auth", "--with-api-key", "--help", "-h")
    return not any(
        arg == flag or arg.startswith(f"{flag}=")
        for arg in passthrough_args
        for flag in non_oauth_flags
    )


def _agent_skill_paths(agent: str, env: Mapping[str, str] | None = None) -> list[str]:
    """Container paths where each agent auto-discovers SKILL.md folders.

    All paths assume the in-container HOME or CONFIG_DIR conventions wired by
    vibepod-agents entrypoints. The SKILL.md format (Anthropic spec — frontmatter
    `name` + `description` + markdown body) is shared verbatim across agents.
    They differ only in which directory they scan.

      - claude   reads $CLAUDE_CONFIG_DIR/skills/   → /claude/skills/
      - codex    reads ~/.agents/skills/            → /config/.agents/skills/
      - pi       reads ~/.pi/agent/skills/          → /config/.pi/agent/skills/
      - opencode reads ~/.agents/skills/ (also ~/.claude/skills/, ~/.config/opencode/skills/)
      - auggie   reads ~/.agents/skills/ (also ~/.augment/skills/, ~/.claude/skills/)
      - tau      reads ~/.agents/skills/ (also ~/.tau/skills/)
      - jcode    reads ~/.agents/skills/ (also ~/.jcode/skills/)
      - freebuff reads ~/.agents/skills/ (also ~/.freebuff/skills/)
      - dsh      reads ~/.agents/skills/            → /config/.agents/skills/
      - cline    reads ~/.agents/skills/ (also ~/.cline/skills/)
      - cursor   reads ~/.agents/skills/ (also ~/.cursor/skills/, ~/.claude/skills/)
      - warp     reads ~/.agents/skills/            → /config/.agents/skills/
      - hermes   reads ~/.agents/skills/ once the image seeds it into
        skills.external_dirs in $HERMES_HOME/config.yaml (Hermes has no
        env-var override for that key). Its state volume is the official
        image's /opt/data, not /config  → /opt/data/.agents/skills/
      - qwen     reads ~/.qwen/skills/, which the image symlinks to /qwen/skills
        (also <project>/.qwen/skills/ in the workspace)
      - junie    reads $JUNIE_HOME/skills/          → /config/.junie/skills/ unless
        the agent env sets another absolute JUNIE_HOME
        (~/.agents/skills/ only at project level, as <project>/.agents/skills/)

    Gemini wraps skills inside an extension manifest and would need a generated
    gemini-extension.json — handled separately when we add that support.
    Copilot CLI and Mistral Vibe have no documented SKILL.md auto-discovery.
    """
    if agent == "claude":
        return ["/claude/skills"]
    if agent == "pi":
        return ["/config/.pi/agent/skills"]
    if agent == "qwen":
        return ["/qwen/skills"]
    if agent == "hermes":
        return ["/opt/data/.agents/skills"]
    if agent == "junie":
        junie_home = (env or {}).get("JUNIE_HOME", "").strip().rstrip("/")
        if not junie_home.startswith("/"):
            junie_home = "/config/.junie"
        return [f"{junie_home}/skills"]
    if agent in (
        "codex",
        "opencode",
        "auggie",
        "tau",
        "jcode",
        "freebuff",
        "dsh",
        "cline",
        "cursor",
        "warp",
    ):
        return ["/config/.agents/skills"]
    return []


def _skills_mounts_for_agent(
    agent: str,
    workspace: Path,
    env: Mapping[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    """One bind-mount per resolved skill into the agent's discovery path(s)."""
    targets = _agent_skill_paths(agent, env)
    if not targets:
        return []
    mounts: list[tuple[str, str, str]] = []
    for skill_id, skill in skills_engine.installed_skills(workspace).items():
        for base in targets:
            mounts.append((str(skill.path), f"{base}/{skill_id}", bind_mode(skill.path, "ro")))
    return mounts


def _skill_mounts_outside_workspace(
    agent: str,
    workspace: Path,
    env: Mapping[str, str],
    workspace_targets: list[str],
) -> list[tuple[str, str, str]]:
    """Skill mounts for *agent*, or none when its skills dir is in the workspace.

    Junie's skills path follows JUNIE_HOME, which can point into the workspace;
    mounts nested there would leave their mount points in the host project.
    """
    skill_mounts = _skills_mounts_for_agent(agent, workspace, env)
    if any(
        target.startswith(f"{base}/") for _, target, _ in skill_mounts for base in workspace_targets
    ):
        warning(
            f"Installed skills are not mounted: the {agent} skills directory is inside "
            "the workspace. Set JUNIE_HOME outside the workspace to use them.",
        )
        return []
    return skill_mounts


def _web_ui_url(container_port: int | None, ports: dict[str, Any] | None) -> str | None:
    """Host URL for a published Web UI port.

    Accepts both the inspected `NetworkSettings.Ports` shape (`HostIp`/`HostPort`
    dicts — preferred, since it carries daemon-assigned ephemeral ports) and the
    requested docker-py bindings shape (tuples/strings).
    """
    if not container_port or not ports:
        return None
    for key, binds in ports.items():
        if str(key).split("/", 1)[0] != str(container_port):
            continue
        for bind in binds if isinstance(binds, list) else [binds]:
            if isinstance(bind, dict):
                host, host_port = bind.get("HostIp", ""), bind.get("HostPort", "")
            elif isinstance(bind, tuple):
                host, host_port = bind
            else:
                host, host_port = "", bind
            if not host_port or str(host_port) == "0":
                # Ephemeral binding in the requested shape: the daemon picks
                # the host port, so it isn't knowable from this dict.
                continue
            host = str(host or "")
            if not host or host in ("0.0.0.0", "::"):
                host = "127.0.0.1"
            elif ":" in host:
                # IPv6 literals must be bracketed to form a valid URL authority.
                host = f"[{host}]"
            return f"http://{host}:{host_port}"
    return None


def _compose_file_present(workspace: Path) -> bool:
    return (workspace / "docker-compose.yml").exists() or (workspace / "compose.yml").exists()


def _open_acp_channel() -> AcpClientChannel | None:
    """Bind the ACP client channel to our stdin/stdout; None without a real stdin fd."""
    try:
        read_fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None

    def _write(data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    return AcpClientChannel(read_fd, _write)


def _acp_abort_message() -> str:
    """Text for the JSON-RPC error the editor gets when run() aborts before launch."""
    return (
        last_error()
        or "vp run --acp aborted before the agent started; see the editor's ACP logs (stderr)."
    )


def _acp_choice_schema(
    title: str,
    options: list[tuple[str, str]],
    default: str | None = None,
) -> dict[str, Any]:
    """Single-select form field: ``enum`` for plain clients, ``oneOf`` for labelled ones."""
    schema: dict[str, Any] = {
        "type": "string",
        "title": title,
        "enum": [value for value, _ in options],
        "oneOf": [{"const": value, "title": label} for value, label in options],
    }
    if default is not None:
        schema["default"] = default
    return schema


_ACP_ALLOW_DIR_OPTIONS = [
    ("allow_always", "Allow and remember"),
    ("allow_once", "Allow this run only"),
    ("reject", "Do not allow"),
]


def _acp_ask_allow_dir(channel: AcpClientChannel, workspace: Path, agent: str) -> str | None:
    """Ask the editor whether *workspace* may be mounted.

    Returns ``allow_always``, ``allow_once`` or ``reject``; None when the
    editor cannot show the question, which callers treat like a missing TTY.
    """
    outcome = channel.elicit(
        f"VibePod: '{workspace}' is not in the allowed directories for `vp run`. "
        f"Mount it into the {agent} container?",
        {
            "decision": _acp_choice_schema(
                "Workspace access",
                _ACP_ALLOW_DIR_OPTIONS,
                default="allow_always",
            ),
        },
        ["decision"],
    )
    if outcome.status == "unavailable":
        return None
    if outcome.status != "accepted":
        return "reject"
    decision = outcome.content.get("decision")
    return decision if decision in {"allow_always", "allow_once"} else "reject"


def _acp_select_network(channel: AcpClientChannel, candidates: list[str]) -> str | None:
    """Editor-side variant of the compose network picker."""
    options = [("none", "Do not connect"), *[(name, name) for name in candidates]]
    outcome = channel.elicit(
        "VibePod: a compose file was found in the workspace. Connect the agent container "
        "to a network with running containers?",
        {"network": _acp_choice_schema("Network", options, default="none")},
        ["network"],
    )
    if outcome.status == "unavailable":
        warning("Compose file detected but the editor cannot show forms; skipping network prompt.")
        return None
    choice = outcome.content.get("network") if outcome.status == "accepted" else None
    return choice if isinstance(choice, str) and choice in candidates else None


def _maybe_select_network(
    workspace: Path,
    manager: DockerManager,
    primary_network: str,
    acp_channel: AcpClientChannel | None = None,
) -> str | None:
    if not _compose_file_present(workspace):
        return None
    if acp_channel is None and not sys.stdin.isatty():
        warning("Compose file detected but stdin is not interactive; skipping network prompt.")
        return None

    networks = manager.networks_with_running_containers()
    excluded = {primary_network, "bridge", "host", "none"}
    candidates = [name for name in networks if name not in excluded]
    if not candidates:
        return None

    if acp_channel is not None:
        return _acp_select_network(acp_channel, candidates)

    if not Confirm.ask(
        "Compose file detected. Connect this container to a network with running containers?",
        default=False,
    ):
        return None

    info("Available networks:")
    choices: dict[str, str] = {}
    for idx, name in enumerate(candidates, start=1):
        key = str(idx)
        choices[key] = name
        info(f"{key}. {name}")

    selected = Prompt.ask("Select a network", choices=list(choices.keys()), default="1")
    return choices[selected]


def run(
    agent: Annotated[str | None, typer.Argument(help="Agent to run")] = None,
    workspace: Annotated[
        Path,
        typer.Option("-w", "--workspace", help="Workspace directory"),
    ] = Path("."),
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
    detach: Annotated[
        bool,
        typer.Option("-d", "--detach", help="Run container in background"),
    ] = False,
    env: Annotated[
        list[str] | None,
        typer.Option("-e", "--env", help="Environment variable KEY=VALUE", show_default=False),
    ] = None,
    publish: Annotated[
        list[str] | None,
        typer.Option(
            "-p",
            "--publish",
            help="Publish a container port in `docker run -p` syntax "
            "(e.g. 127.0.0.1:3090:3081); replaces configured agents.<agent>.ports "
            "for this run",
            show_default=False,
        ),
    ] = None,
    volume: Annotated[
        list[str] | None,
        typer.Option(
            "-v",
            "--volume",
            help="Mount as SOURCE:TARGET[:ro|rw] or an absolute host path at the same path; "
            "added to configured agents.<agent>.volumes (same TARGET replaces)",
            show_default=False,
        ),
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Custom container name")] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Additional Docker network to connect the container to"),
    ] = None,
    paste_images: Annotated[
        bool,
        typer.Option(
            "--paste-images",
            help="Enable image pasting via X11 clipboard (requires DISPLAY to be set)",
        ),
    ] = False,
    ikwid: Annotated[
        bool,
        typer.Option(
            "--ikwid",
            help="I Know What I'm Doing: enable auto-approval / skip permission prompts",
        ),
    ] = False,
    acp: Annotated[
        bool,
        typer.Option(
            "--acp",
            help="Run as an Agent Client Protocol (ACP) adapter for ACP-capable editors",
        ),
    ] = False,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Credential profile to use (see `vp profile list`)"),
    ] = None,
    workspace_system_path: Annotated[
        bool,
        typer.Option(
            "--workspace-system-path",
            help="Also mount the workspace at its absolute host path (/workspace stays mounted)",
        ),
    ] = False,
    strict_network: Annotated[
        bool | None,
        typer.Option(
            "--strict-network/--no-strict-network",
            help="Confine the container to an internal network whose only way out is "
            "the proxy (default: proxy.strict)",
            show_default=False,
        ),
    ] = None,
    passthrough_args: list[str] | None = None,
    provider_names: list[str] | None = None,
    runtime: str | None = None,
) -> None:
    """Start an agent container.

    Any trailing arguments after the agent name are forwarded to the agent's
    command inside the container. Use `--` before agent flags when they could
    be parsed as VibePod flags.
    """
    passthrough_args = passthrough_args or []
    if acp:
        # Must happen before any output, including the --detach conflict
        # below: stdout carries only the ACP JSON-RPC stream, so all console
        # output is rerouted to stderr.
        route_to_stderr()
    if acp and detach:
        error("--acp cannot be combined with --detach: the ACP client owns the process lifetime.")
        raise typer.Exit(1)
    config = get_config()
    try:
        active_profile = resolve_profile(profile, config)
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    selected_agent_input = agent or str(config.get("default_agent", "claude"))
    selected_agent = resolve_agent_name(selected_agent_input)
    if selected_agent is None:
        supported_labels: list[str] = []
        for supported_agent in SUPPORTED_AGENTS:
            shortcut = get_agent_shortcut(supported_agent)
            supported_labels.append(
                f"{supported_agent} ({shortcut})" if shortcut else supported_agent,
            )
        error(f"Unknown agent '{selected_agent_input}'. Supported: {', '.join(supported_labels)}")
        raise typer.Exit(1)

    provider_env: dict[str, str] = {}
    provider_launch: ProviderLaunch | None = None
    if provider_names:
        if acp and selected_agent in _PROVIDER_WRAPPED_AGENTS:
            error(
                "Temporary provider injection is not yet supported in ACP mode for "
                f"{selected_agent}.",
            )
            raise typer.Exit(1)
        configured_env = {
            **{
                str(k): str(v)
                for k, v in config.get("agents", {}).get(selected_agent, {}).get("env", {}).items()
            },
            **_parse_env_pairs(env or []),
        }
        try:
            provider_launch = prepare_launch(selected_agent, provider_names, configured_env)
            provider_env = provider_launch.env
        except (ValueError, OSError) as exc:
            error(str(exc) if isinstance(exc, ValueError) else "Cannot access provider credentials")
            raise typer.Exit(1) from exc

    _reexec_with_herdr_hint(selected_agent, config, no_herdr=no_herdr or acp)

    # Reject unsupported wiring before any herdr hint or workspace processing:
    # the allow-dir prompt below persists a workspace to the allow list, which
    # must never happen for an agent/config this launch is about to refuse.
    try:
        if not provider_names:
            validate_llm_support(selected_agent, config)
        selected_runtime = msb.resolve_runtime(config, runtime)
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    msb_settings: msb.MicrosandboxSettings | None = None
    msb_binary = ""
    if selected_runtime == msb.RUNTIME_MICROSANDBOX:
        msb_settings, msb_binary = _check_microsandbox_launch(
            config,
            acp=acp,
            network=network,
            paste_images=paste_images,
        )

    acp_channel: AcpClientChannel | None = None
    if acp:
        acp_channel = _open_acp_channel()
    if acp_channel is not None:
        # Hold the editor's initialize: the questions and aborts below reach
        # the editor through it, and the container answers it once it runs.
        if not acp_channel.wait_for_initialize():
            error("ACP client closed the connection before sending initialize.")
            raise typer.Exit(1)
        acp_channel.install_exit_guard(_acp_abort_message)

    workspace_path = workspace.expanduser().resolve()
    if not workspace_path.exists() or not workspace_path.is_dir():
        if acp_channel is not None:
            error(f"Workspace not found: {workspace_path}")
            raise typer.Exit(1)
        raise typer.BadParameter(f"Workspace not found: {workspace_path}")

    if is_protected_dir(workspace_path):
        error(
            f"'{workspace_path}' is a protected directory (home or root) and cannot be "
            "added to the allow list. Change to a project directory first.",
        )
        raise typer.Exit(1)

    agent_cfg = config.get("agents", {}).get(selected_agent, {})
    # The flag replaces the resolved config list, mirroring the config chain's
    # list-replace semantics (defaults -> global -> project -> CLI), so the
    # replaced config list is never parsed or validated when the flag is given.
    agent_ports: dict[str, Any] | None
    if publish:
        agent_ports = _publish_port_bindings(publish, source="--publish") or None
    else:
        agent_ports = _agent_port_bindings(selected_agent, agent_cfg) or None
    codex_oauth_login = _is_codex_oauth_login(selected_agent, passthrough_args)
    # Checked before the allow-dir prompt and before Docker is touched, so a
    # refused launch leaves nothing behind.
    try:
        strict = _strict_network_requested(config, strict_network)
        if strict and selected_runtime == msb.RUNTIME_MICROSANDBOX:
            # The proxy runs on Docker and the microVM never reaches it, so the
            # launch would run unconfined.
            raise ValueError(
                "Strict network mode needs the VibePod proxy, which runs on Docker, so the "
                "microsandbox runtime cannot honor it. Use --no-strict-network (or "
                "proxy.strict: false) with the microsandbox runtime.",
            )
        if strict and codex_oauth_login:
            raise ValueError(
                "`codex login` publishes its OAuth callback port, which strict network "
                "mode cannot do. Log in once with `vp run codex --no-strict-network login`.",
            )
        if strict:
            _check_strict_launch(
                proxy_enabled=bool(config.get("proxy", {}).get("enabled", True)),
                ports=agent_ports,
            )
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    if not is_dir_allowed(workspace_path):
        allow_hint = (
            f"'{workspace_path}' is not in the allowed directories list. "
            f"Run `vp config allow-dir {workspace_path}` to add it."
        )
        decision = "allow_always"
        if acp_channel is not None:
            # Editor stdin is the protocol pipe, so the question goes out as
            # an ACP form instead of a TTY prompt.
            answer = _acp_ask_allow_dir(acp_channel, workspace_path, selected_agent)
            if answer is None:
                error(allow_hint)
                raise typer.Exit(1)
            if answer == "reject":
                error(f"'{workspace_path}' was not allowed for `vp run`. Aborting.")
                raise typer.Exit(1)
            decision = answer
        elif not sys.stdin.isatty():
            error(allow_hint)
            raise typer.Exit(1)
        elif not Confirm.ask(
            f"'{workspace_path}' is not allowed for `vp run`. Would you like to allow it?",
            default=True,
        ):
            error("Directory not allowed. Aborting.")
            raise typer.Exit(1)
        if decision == "allow_always":
            try:
                add_allowed_dir(workspace_path)
            except OSError as exc:
                error(f"Could not update allow list for '{workspace_path}': {exc}")
                raise typer.Exit(1) from exc
        else:
            warning(f"'{workspace_path}' allowed for this run only; not added to the allow list.")

    spec = get_agent_spec(selected_agent)

    acp_workspace_mount: str | None = None
    acp_workspace_alias: str | None = None
    acp_command: list[str] | None = None
    if acp:
        acp_command = _resolve_acp_command(spec, agent_cfg)
        if acp_command is None:
            acp_capable = [
                name for name, agent_spec in AGENT_SPECS.items() if agent_spec.acp_command
            ]
            error(
                f"Agent '{selected_agent}' has no ACP adapter. "
                f"Supported: {', '.join(sorted(acp_capable))}. "
                "Set agents.<agent>.acp_command in the config to provide one.",
            )
            raise typer.Exit(1)
        acp_workspace_mount = _acp_workspace_mount_path(workspace_path, spec)
        # resolve() above followed symlinks, but the editor keeps sending the
        # path as it was opened (macOS /tmp -> /private/tmp, ~/code -> another
        # volume). Bind that spelling too so either form works in the container.
        logical_workspace = _logical_absolute(workspace)
        if str(logical_workspace) != str(workspace_path):
            acp_workspace_alias = _acp_workspace_mount_path(logical_workspace, spec)
    # --workspace-system-path: extra CWD:CWD binds. ACP already binds both
    # spellings (as the working dir), so the flag adds nothing there.
    system_workspace_mounts: list[str] = []
    if workspace_system_path and not acp:
        system_workspace_mounts = _system_workspace_mount_paths(workspace, workspace_path, spec)
    if spec.preview:
        warning(
            f"{selected_agent} is a developer preview; upstream warns of "
            "compatibility-breaking changes. The default image pins an exact "
            "harness version.",
        )
    init_commands = _agent_init_commands(selected_agent, agent_cfg)
    merged_env = {
        **_host_identity_env(),
        **_terminal_env_defaults(),
        **spec.extra_env,
        **{str(k): str(v) for k, v in agent_cfg.get("env", {}).items()},
        **_parse_env_pairs(env or []),
        **provider_env,
    }
    # Unlike --publish, -v adds to the configured list: a flag entry only
    # replaces the configured entry mounted at the same container path.
    # Config paths are relative to the workspace, flag paths to the shell cwd.
    flag_volumes = _parse_volume_specs(volume or [], source="--volume", base_dir=Path.cwd())
    custom_volumes = [
        *_agent_custom_volumes(
            selected_agent,
            agent_cfg,
            base_dir=workspace_path,
            replaced_targets=[target for _, target, _ in flag_volumes],
        ),
        *flag_volumes,
    ]
    if spec.write_roots_env and system_workspace_mounts:
        # The agent's file sandbox must allow edits through the host-path spelling.
        _extend_write_roots(merged_env, spec.write_roots_env, [*system_workspace_mounts])
    if spec.write_roots_env and acp_workspace_mount is not None:
        # In ACP mode the workspace is also bound at its own host path, and the
        # editor sends that spelling, so the agent's file sandbox has to allow
        # it alongside /workspace. Merged after the user's env so an override
        # is extended, not discarded.
        _extend_write_roots(
            merged_env,
            spec.write_roots_env,
            [acp_workspace_mount, acp_workspace_alias],
        )
    if codex_oauth_login:
        # Tell the codex image to start the loopback forwarder, and publish it to
        # the host on the port Codex's redirect URI expects.
        merged_env["VIBEPOD_OAUTH_FORWARD_PORT"] = str(CODEX_OAUTH_FORWARD_PORT)
        # Merged last so a configured binding for the same container port loses:
        # during `codex login` the callback forwarder must own this port. A
        # proto-less config key ("1456") survives this literal merge, but
        # docker-py normalizes both keys to "1456/tcp" and insertion order
        # still makes the OAuth binding win.
        agent_ports = {
            **(agent_ports or {}),
            f"{CODEX_OAUTH_FORWARD_PORT}/tcp": CODEX_OAUTH_CALLBACK_PORT,
        }
        info(
            "codex login: publishing the OAuth callback on "
            f"http://localhost:{CODEX_OAUTH_CALLBACK_PORT}/auth/callback "
            "(open the URL Codex prints in your host browser)",
        )

    if (
        selected_agent == "claude"
        and "CLAUDE_CODE_OAUTH_TOKEN" not in merged_env
        and "ANTHROPIC_API_KEY" not in merged_env
        and "setup-token" not in passthrough_args
    ):
        stored_token = _read_claude_stored_token(agent_config_dir(selected_agent, active_profile))
        if stored_token:
            merged_env["CLAUDE_CODE_OAUTH_TOKEN"] = stored_token
            info("Using stored Claude OAuth token (from `vp run claude setup-token`)")

    llm_cfg = config.get("llm", {})
    llm_command_extra: list[str] = (
        provider_launch.arguments(passthrough_args) if provider_launch is not None else []
    )
    if not provider_names and llm_cfg.get("enabled") and spec.llm_env_map:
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
        llm_model = llm_values["model"]
        if llm_model and spec.llm_model_args:
            llm_command_extra = [*spec.llm_model_args, llm_model]

    image = effective_agent_image(selected_agent, config)

    if msb_settings is not None:
        _run_microsandbox(
            settings=msb_settings,
            binary=msb_binary,
            config=config,
            agent=selected_agent,
            spec=spec,
            agent_cfg=agent_cfg,
            image=image,
            workspace_path=workspace_path,
            env=merged_env,
            ports=agent_ports,
            custom_volumes=custom_volumes,
            system_workspace_mounts=system_workspace_mounts,
            init_commands=init_commands,
            command_extra=llm_command_extra,
            passthrough_args=passthrough_args,
            provider_names=provider_names or [],
            profile=active_profile,
            name=name,
            detach=detach,
            pull=pull,
            no_overlay=no_overlay,
            ikwid=ikwid,
        )
        return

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
            agent_userns_mode, rootless_user = rootless_podman_identity(selected_agent, merged_env)
        except ValueError as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        merged_env["USER_UID"] = "0"
        merged_env["USER_GID"] = "0"

    socket_mount_probe = getattr(manager, "supports_host_socket_mounts", None)
    herdr_socket_mounts = bool(socket_mount_probe()) if callable(socket_mount_probe) else True

    network_name = str(config.get("network", "vibepod-network"))
    manager.ensure_network(network_name)
    # The network the agent itself joins; the proxy always keeps network_name.
    agent_network = network_name
    extra_network: str | None
    if strict:
        try:
            agent_network = _prepare_strict_network(manager, network_name, extra_network=network)
        except (DockerClientError, ValueError) as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        # No compose-network prompt: it offers routed networks, which would
        # give the container a way around the proxy.
        extra_network = network
        info(f"Strict network mode: joining internal network {agent_network}")
    else:
        extra_network = network or _maybe_select_network(
            workspace_path,
            manager,
            network_name,
            acp_channel=acp_channel,
        )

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
        agent=selected_agent,
        image=image,
        agent_cfg=agent_cfg,
        no_overlay=no_overlay,
        rebuild_overlay=rebuild_overlay,
    )

    command = spec.command
    if acp:
        command = list(acp_command or [])
    entrypoint: list[str] | None = None
    provider_wrapped = bool(provider_names) and selected_agent in _PROVIDER_WRAPPED_AGENTS
    # Length of the resolved native entrypoint prefix in ``command``; the
    # provider wrapper below must sit after it, so UID mapping still runs first.
    native_prefix_len = 0
    if init_commands:
        info(f"Applying {len(init_commands)} init command(s) before startup")
        init_command = acp_command if acp else spec.command
        try:
            # The init wrapper replaces the image entrypoint, so the launch
            # argv has to be made explicit. In ACP mode that argv is the
            # adapter command, not the interactive one.
            command = manager.resolve_launch_command(
                image=image,
                command=init_command,
            )
        except DockerClientError as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        native_prefix_len = len(command) - len(init_command or [])
        entrypoint = _init_entrypoint(init_commands)

    if ikwid:
        if acp:
            warning(
                "--ikwid ignored in ACP mode: permissions are negotiated by "
                "the ACP client (i.e. the editor).",
            )
        elif spec.ikwid_args:
            if command is None:
                try:
                    command = manager.resolve_launch_command(image=image, command=spec.command)
                except DockerClientError as exc:
                    error(str(exc))
                    raise typer.Exit(1) from exc
            info(f"IKWID mode: appending {spec.ikwid_args} to {selected_agent} command")
            command = list(command or []) + spec.ikwid_args
        else:
            warning(f"IKWID mode not supported for agent '{selected_agent}', ignoring")

    if llm_command_extra and not acp:
        command = list(command or []) + llm_command_extra

    if passthrough_args:
        if command is None:
            try:
                command = manager.resolve_launch_command(image=image, command=spec.command)
            except DockerClientError as exc:
                error(str(exc))
                raise typer.Exit(1) from exc
        command = list(command or []) + passthrough_args

    if provider_wrapped:
        # Wrap last, after every argument is appended: the real agent argv
        # travels in the environment, so anything added later would be lost.
        full_command = list(command or [])
        wrapped, wrapper_env = _wrap_provider_command(
            selected_agent,
            full_command[native_prefix_len:],
        )
        command = full_command[:native_prefix_len] + wrapped
        merged_env.update(wrapper_env)

    config_dir = agent_config_dir(selected_agent, active_profile)
    config_dir.mkdir(parents=True, exist_ok=True)

    proxy_cfg = config.get("proxy", {})
    proxy_enabled = bool(proxy_cfg.get("enabled", True))
    proxy_ca_dir_value = str(proxy_cfg.get("ca_dir", "")).strip()
    proxy_ca_path_value = str(proxy_cfg.get("ca_path", "")).strip()
    proxy_ca_dir = Path(proxy_ca_dir_value).expanduser().resolve() if proxy_ca_dir_value else None
    proxy_ca_path = (
        Path(proxy_ca_path_value).expanduser().resolve() if proxy_ca_path_value else None
    )
    proxy_db_path: Path | None = None
    proxy_policy_id: str | None = None

    extra_volumes = _agent_extra_volumes(selected_agent, config_dir)
    for host_path, _, _ in extra_volumes:
        Path(host_path).mkdir(parents=True, exist_ok=True)

    extra_volumes.extend(
        _skill_mounts_outside_workspace(
            selected_agent,
            workspace_path,
            merged_env,
            [
                "/workspace",
                *(p for p in (acp_workspace_mount, acp_workspace_alias) if p),
                *system_workspace_mounts,
            ],
        ),
    )
    if acp_workspace_alias is not None:
        extra_volumes.append((str(workspace_path), acp_workspace_alias, bind_mode(workspace_path)))
    extra_volumes.extend(
        (str(workspace_path), target, bind_mode(workspace_path))
        for target in system_workspace_mounts
    )

    herdr_volumes, herdr_env = _apply_herdr_if_enabled(
        selected_agent,
        config_dir,
        config,
        no_herdr=no_herdr or acp,
        mount_socket=herdr_socket_mounts,
    )
    # Host-side reporting works even when the socket cannot be mounted, so it
    # is gated on the pane, not on the container wiring.
    herdr_pane = _herdr_pane_reporting_enabled(config, no_herdr=no_herdr or acp)
    herdr_labels = (
        {_HERDR_PANE_LABEL: os.environ["HERDR_PANE_ID"]}
        if herdr_pane and os.environ.get("HERDR_PANE_ID")
        else {}
    )
    if herdr_pane:
        _report_herdr_metadata(selected_agent)
    extra_volumes.extend(herdr_volumes)
    if provider_wrapped:
        # Mounted, not inlined: keeps the launch argv shell-safe for every image.
        extra_volumes.append(_provider_bootstrap_volume(selected_agent))
    # setdefault: explicit -e HERDR_* overrides (already in merged_env) win
    for key, value in herdr_env.items():
        merged_env.setdefault(key, value)

    if paste_images:
        display = os.environ.get("DISPLAY", "")
        if not display:
            warning("--paste-images requires DISPLAY to be set; skipping X11 forwarding")
        else:
            x11_auth = _prepare_x11_auth(display, config_dir)
            if x11_auth is None:
                warning(
                    "Could not prepare an X11 auth cookie (is `xauth` installed?); "
                    "clipboard access may be rejected by the X server",
                )
            x11_vols, x11_env = _x11_volumes_and_env(display, x11_auth)
            extra_volumes.extend(x11_vols)
            merged_env.update(x11_env)

    # Checked before the proxy is provisioned so a bad target leaves nothing
    # to roll back; the proxy CA target is reserved up front for the same reason.
    _check_custom_volume_targets(
        custom_volumes,
        [
            "/workspace",
            spec.config_mount_path,
            _PROXY_CA_MOUNT_PATH,
            *(path for path in (acp_workspace_mount, acp_workspace_alias) if path),
            *(target for _, target, _ in extra_volumes),
        ],
    )
    extra_volumes.extend(custom_volumes)

    if proxy_enabled:
        proxy_image = str(proxy_cfg.get("image", "vibepod/proxy:latest"))
        proxy_db_path = (
            Path(str(proxy_cfg.get("db_path", "~/.config/vibepod/proxy/proxy.db")))
            .expanduser()
            .resolve()
        )

        try:
            _provision_proxy(
                manager,
                image=proxy_image,
                db_path=proxy_db_path,
                ca_dir=proxy_ca_dir or proxy_db_path.parent / "mitmproxy",
                network=network_name,
                auto_clean=bool(config.get("auto_clean", True)),
                strict=strict,
            )
            proxy_policy_id = _materialize_launch_policy(
                manager,
                config,
                profile=active_profile,
                workspace=workspace_path,
            )
        except (DockerClientError, ValueError) as exc:
            error(str(exc))
            raise typer.Exit(1) from exc

        if proxy_ca_path:
            ca_ready = False
            deadline = time.time() + 10
            while time.time() < deadline:
                if proxy_ca_path.exists():
                    ca_ready = True
                    break
                time.sleep(0.25)
            if not ca_ready:
                warning(f"Proxy CA not found yet at {proxy_ca_path}")

        _apply_proxy_env(merged_env, proxy_policy_id)

        if proxy_ca_dir:
            extra_volumes.append(
                (str(proxy_ca_dir), _PROXY_CA_MOUNT_PATH, bind_mode(proxy_ca_dir, "ro")),
            )

    info(f"Starting {selected_agent} with image {image}")
    container_user = rootless_user
    if not rootless_podman and spec.run_as_host_user:
        container_user = _host_user()
    launch_labels = dict(herdr_labels)
    launch_labels["vibepod.profile"] = active_profile
    if provider_names:
        launch_labels["vibepod.provider"] = ",".join(provider_names)
    if proxy_policy_id is not None:
        launch_labels["vibepod.proxy-policy"] = proxy_policy_id
    if strict:
        launch_labels[_STRICT_NETWORK_LABEL] = "true"
        launch_labels[_STRICT_NETWORK_NAME_LABEL] = agent_network
    auto_remove = bool(config.get("auto_remove", True))
    try:
        container = manager.run_agent(
            agent=selected_agent,
            image=image,
            workspace=workspace_path,
            config_dir=config_dir,
            config_mount_path=spec.config_mount_path,
            env=merged_env,
            command=command,
            auto_remove=auto_remove,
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
            workspace_mount_path=acp_workspace_mount,
            start=not acp,
            tty=not acp,
        )
    except Exception:
        if proxy_policy_id is not None:
            remove_container_policy(config, proxy_policy_id)
        if herdr_pane:
            _release_herdr_agent(selected_agent)
            _clear_herdr_metadata(selected_agent)
        raise

    container.reload()
    if container.status != "running" and not (acp and container.status == "created"):
        recent = container.logs(tail=50).decode("utf-8", errors="replace")
        error("Container exited immediately after start.")
        if recent.strip():
            if acp:
                # stdout is the ACP JSON-RPC stream; keep diagnostics on stderr.
                sys.stderr.write(recent)
                sys.stderr.flush()
            else:
                print(recent)
        if herdr_pane:
            _release_herdr_agent(selected_agent)
            _clear_herdr_metadata(selected_agent)
        raise typer.Exit(1)

    def _wire_started_container() -> None:
        """Connect the extra network and record proxy attribution.

        Needs a running container: the IP is only known after start.
        """
        if extra_network and extra_network != agent_network:
            try:
                manager.connect_network(container, extra_network)
                info(f"Connected to additional network: {extra_network}")
            except DockerClientError as exc:
                warning(str(exc))
        if proxy_db_path is not None:
            # The proxy sees the address on the network the agent reaches it over.
            container_ip = _get_container_ip(container, agent_network)
            if container_ip:
                mapping_path = proxy_db_path.parent / "containers.json"
                mapping_updated = _update_container_mapping(
                    mapping_path,
                    container_ip,
                    container.id,
                    container.name,
                    selected_agent,
                    policy_id=proxy_policy_id,
                    profile=active_profile,
                )
                if not mapping_updated:
                    warning(
                        f"Could not write proxy container mapping at {mapping_path}. "
                        "Fix proxy directory permissions to restore container attribution.",
                    )

    acp_started = False

    def _finish_acp_launch() -> None:
        """Start the container once the attach socket is open, then wire it up.

        Called from attach_stdio before the first byte flows.
        """
        nonlocal acp_started
        container.start()
        acp_started = True
        if acp_channel is not None:
            acp_channel.mark_handed_over()
            info("ACP: container started; the adapter now answers the editor's initialize")
        # The pre-start inspect carries no network settings yet.
        container.reload()
        _wire_started_container()

    if not acp:
        # Prefer the inspected bindings (they resolve ephemeral 0-port publishes to
        # the daemon-assigned port); fall back to the requested bindings when the
        # inspect payload has no Ports section.
        inspected_ports = (container.attrs.get("NetworkSettings") or {}).get("Ports") or None
        web_url = _web_ui_url(spec.web_container_port, inspected_ports or agent_ports)
        if web_url:
            success(f"{selected_agent} Web UI → {web_url}")
            info("Sessions persist in the agent config dir.")
        _wire_started_container()

    if detach:
        if selected_agent == "claude" and "setup-token" in passthrough_args:
            error(
                "Cannot use --detach with `claude setup-token`: "
                "the setup-token flow requires an interactive session.",
            )
            container.stop(timeout=5)
            if herdr_pane:
                _release_herdr_agent(selected_agent)
                _clear_herdr_metadata(selected_agent)
            raise typer.Exit(1)
        success(f"Started {container.name}")
        return

    log_cfg = config.get("logging", {})
    log_enabled = bool(log_cfg.get("enabled", True))
    log_db_path = (
        Path(str(log_cfg.get("db_path", "~/.config/vibepod/logs.db"))).expanduser().resolve()
    )

    # Collecting metadata inspects the image via the engine API — skip the
    # roundtrip entirely when nothing will be persisted.
    image_meta = (
        collect_image_metadata(container, image)
        if log_enabled
        else ImageMetadata(image_tag=None, image_hash=None, agent_version=None)
    )
    logger = SessionLogger(log_db_path, enabled=log_enabled)
    logger.open_session(
        agent=selected_agent,
        image=image,
        workspace=str(workspace_path),
        container_id=container.id,
        container_name=container.name,
        profile=active_profile,
        vibepod_version=__version__,
        image_tag=image_meta.image_tag,
        image_hash=image_meta.image_hash,
        agent_version=image_meta.agent_version,
    )

    exit_reason = "normal"
    output_tail = b""
    exit_code = 0
    if not acp:
        warning("Attached to container. Use Ctrl+C to stop.")
    try:
        if acp:
            # No SessionLogger frames here: JSON-RPC payloads embed whole file
            # contents, and the ACP client owns the transcript.
            exit_code = manager.attach_stdio(
                container,
                on_attached=_finish_acp_launch,
                auto_remove=auto_remove,
                initial_stdin=acp_channel.take_replay() if acp_channel is not None else b"",
            )
        else:
            output_tail = manager.attach_interactive(container, logger=logger)
    except KeyboardInterrupt:
        exit_reason = "keyboard_interrupt"
        info("Stopping container...")
        container.stop(timeout=10)
        success("Stopped")
    except Exception:
        exit_reason = "error"
        if acp:
            # AutoRemove only fires on exit, so a container that never started
            # (the attach failed) would otherwise linger in `created`; a
            # started one has just lost its only client. Drop it either way,
            # plus the launch policy of a container that never ran.
            _remove_container_quietly(container)
            if proxy_policy_id is not None and not acp_started:
                remove_container_policy(config, proxy_policy_id)
        raise
    finally:
        logger.close_session(exit_reason)
        if herdr_pane:
            _release_herdr_agent(selected_agent)
            _clear_herdr_metadata(selected_agent)

    if selected_agent == "claude" and "setup-token" in passthrough_args and exit_reason == "normal":
        _capture_claude_setup_token(config_dir)

    if exit_reason == "normal" and not acp:
        show_resume_hint(selected_agent, output_tail)

    if acp and exit_code != 0:
        # Surface adapter failures to the ACP client instead of exiting 0.
        raise typer.Exit(exit_code)


def _check_microsandbox_launch(
    config: dict[str, Any],
    *,
    acp: bool,
    network: str | None,
    paste_images: bool,
) -> tuple[msb.MicrosandboxSettings, str]:
    """Reject Docker-only options and check msb before any workspace prompt."""
    unsupported = [
        flag
        for flag, used in (
            ("--acp", acp),
            ("--network", network is not None),
            ("--paste-images", paste_images),
        )
        if used
    ]
    if unsupported:
        error(
            f"{', '.join(unsupported)} cannot be used with the microsandbox runtime: "
            "these features need Docker. Use `--runtime docker` for this run.",
        )
        raise typer.Exit(1)
    try:
        settings = msb.load_settings(config)
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    try:
        binary = msb.ensure_available(settings)
    except msb.MicrosandboxError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc
    return settings, binary


def _run_microsandbox(
    *,
    settings: msb.MicrosandboxSettings,
    binary: str,
    config: dict[str, Any],
    agent: str,
    spec: AgentSpec,
    agent_cfg: dict[str, Any],
    image: str,
    workspace_path: Path,
    env: dict[str, str],
    ports: dict[str, Any] | None,
    custom_volumes: list[tuple[str, str, str]],
    system_workspace_mounts: list[str],
    init_commands: list[str],
    command_extra: list[str],
    passthrough_args: list[str],
    provider_names: list[str],
    profile: str,
    name: str | None,
    detach: bool,
    pull: bool,
    no_overlay: bool,
    ikwid: bool,
) -> None:
    """Launch the agent image as a microsandbox microVM through `msb run`."""
    if init_commands:
        error(
            f"agents.{agent}.init is not supported with the microsandbox runtime yet. "
            "Bake the setup into the image, or use `--runtime docker`.",
        )
        raise typer.Exit(1)
    if (
        not no_overlay
        and _overlay_enabled(workspace_path, agent, agent_cfg)
        and find_overlay_dockerfile(workspace_path, agent) is not None
    ):
        error(
            "Project overlays are built with Docker and are not supported with the "
            "microsandbox runtime. Pass --no-overlay, set "
            f"agents.{agent}.overlay: false, or use `--runtime docker`.",
        )
        raise typer.Exit(1)
    if detach and agent == "claude" and "setup-token" in passthrough_args:
        error(
            "Cannot use --detach with `claude setup-token`: "
            "the setup-token flow requires an interactive session.",
        )
        raise typer.Exit(1)
    if spec.platform:
        warning(
            f"{agent} images are published for {spec.platform}; microsandbox runs "
            "images for the host architecture only.",
        )

    agent_auto_pull = agent_cfg.get("auto_pull")
    auto_pull_enabled = (
        agent_auto_pull if agent_auto_pull is not None else bool(config.get("auto_pull", False))
    )
    if pull or (auto_pull_enabled and _is_latest_tag(image)):
        info(f"Pulling image with microsandbox: {image}")
        try:
            msb.pull_image(binary, image)
        except msb.MicrosandboxError as exc:
            if pull:
                error(str(exc))
                raise typer.Exit(1) from exc
            warning(f"{exc} Using the cached image if there is one.")

    extra_args: list[str] = []
    if ikwid:
        if spec.ikwid_args:
            info(f"IKWID mode: appending {spec.ikwid_args} to {agent} command")
            extra_args.extend(spec.ikwid_args)
        else:
            warning(f"IKWID mode not supported for agent '{agent}', ignoring")
    extra_args.extend(command_extra)
    extra_args.extend(passthrough_args)
    command = spec.command
    if extra_args:
        if command is None:
            error(
                f"{agent} uses its image's default command, which the microsandbox "
                "runtime cannot extend with extra arguments. Use `--runtime docker`.",
            )
            raise typer.Exit(1)
        command = [*command, *extra_args]

    env = dict(env)
    config_dir = agent_config_dir(agent, profile)
    config_dir.mkdir(parents=True, exist_ok=True)
    volumes: list[tuple[str, str, str]] = [
        (str(workspace_path), "/workspace", "rw"),
        (str(config_dir), spec.config_mount_path, "rw"),
    ]
    extra_volumes = _agent_extra_volumes(agent, config_dir)
    for host_path, _, _ in extra_volumes:
        Path(host_path).mkdir(parents=True, exist_ok=True)
    extra_volumes.extend(
        _skill_mounts_outside_workspace(
            agent,
            workspace_path,
            env,
            ["/workspace", *system_workspace_mounts],
        ),
    )
    # --workspace-system-path: the workspace again at its host path(s).
    extra_volumes.extend((str(workspace_path), target, "rw") for target in system_workspace_mounts)
    if provider_names and agent in _PROVIDER_WRAPPED_AGENTS:
        wrapped, wrapper_env = _wrap_provider_command(agent, list(command or []))
        command = wrapped
        env.update(wrapper_env)
        extra_volumes.append(_provider_bootstrap_volume(agent))
    _check_custom_volume_targets(
        custom_volumes,
        ["/workspace", spec.config_mount_path, *(target for _, target, _ in extra_volumes)],
    )
    volumes.extend(extra_volumes)
    volumes.extend(custom_volumes)

    if bool(config.get("proxy", {}).get("enabled", True)):
        info("The VibePod proxy runs on Docker and is skipped with the microsandbox runtime.")

    labels = {
        CONTAINER_LABEL_MANAGED: "true",
        "vibepod.agent": agent,
        "vibepod.workspace": str(workspace_path),
        "vibepod.version": __version__,
        "vibepod.runtime": msb.RUNTIME_MICROSANDBOX,
        "vibepod.profile": profile,
    }
    if provider_names:
        labels["vibepod.provider"] = ",".join(provider_names)

    auto_remove = bool(config.get("auto_remove", True))
    # Unnamed sandboxes are removed by msb on exit; a detached or kept one
    # needs a name to be found again with `msb ls` / `msb stop`.
    sandbox_name = name
    if sandbox_name is None and (detach or not auto_remove):
        sandbox_name = f"vibepod-{agent}-{uuid4().hex[:8]}"

    try:
        runtime_conf = msb.write_runtime_conf(env=env, labels=labels, workdir="/workspace")
    except OSError as exc:
        error(f"Could not write the microsandbox runtime config: {exc}")
        raise typer.Exit(1) from exc
    try:
        argv = msb.build_run_argv(
            binary=binary,
            settings=settings,
            image=image,
            runtime_conf=runtime_conf,
            volumes=volumes,
            ports=ports,
            command=command,
            name=sandbox_name,
            detach=detach,
        )
        info(f"Starting {agent} with image {image} in a microsandbox microVM")
        exit_code = msb.run_foreground(argv)
    except msb.MicrosandboxError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    finally:
        runtime_conf.unlink(missing_ok=True)

    if detach:
        if exit_code != 0:
            error(f"microsandbox failed to start the sandbox (exit code {exit_code}).")
            raise typer.Exit(exit_code)
        success(f"Started {sandbox_name} (manage it with `msb ls` / `msb stop {sandbox_name}`)")
        return

    if name is not None and auto_remove:
        msb.remove_sandbox(binary, name)
    if agent == "claude" and "setup-token" in passthrough_args and exit_code == 0:
        _capture_claude_setup_token(config_dir)
    if exit_code != 0:
        raise typer.Exit(exit_code)


def _read_masked_line(prompt: str) -> str:
    """Read a line from stdin echoing '*' for each character.

    Falls back to plain readline (no echo) on non-TTY stdin or platforms
    without termios (e.g., Windows).
    """
    sys.stdout.write(prompt)
    sys.stdout.flush()
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    try:
        import termios
        import tty
    except ImportError:
        from getpass import getpass

        return getpass(prompt="")
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    buf: list[str] = []
    try:
        tty.setraw(fd)
        while True:
            ch = sys.stdin.read(1)
            if ch in ("\r", "\n"):
                break
            if ch == "\x03":  # Ctrl-C
                raise KeyboardInterrupt
            if ch in ("\x7f", "\b"):  # backspace / delete
                if buf:
                    buf.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if ch < " ":  # other control chars — ignore
                continue
            buf.append(ch)
            sys.stdout.write("*")
            sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\n")
        sys.stdout.flush()
    return "".join(buf)


def _capture_claude_setup_token(config_dir: Path) -> None:
    """Prompt the user to paste the token printed by `claude setup-token`."""
    info("")
    info("Paste the long-lived token printed by `claude setup-token` above.")
    info("It will be saved to the host so `vp run claude` can reuse it.")
    token = _read_masked_line("Token: ").strip()
    if not token:
        warning("No token entered; nothing saved.")
        return
    try:
        path = _write_claude_stored_token(config_dir, token)
    except OSError as exc:
        error(f"Could not write stored token: {exc}")
        raise typer.Exit(1) from exc
    success(f"Saved Claude OAuth token to {path} ({len(token)} chars)")
    info("Future `vp run claude` invocations will use it automatically.")
