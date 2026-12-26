"""Helpers shared by `vp run` and `vp task create` for launching agent containers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer
from docker.utils.ports import build_port_bindings
from rich.markup import escape

from vibepod.core import overlay
from vibepod.core.config import get_config_root, load_project_config
from vibepod.core.docker import (
    PROXY_POLICY_SCHEMA,
    DockerClientError,
    DockerManager,
    _is_latest_tag,
    bind_mode,
)
from vibepod.utils.console import error, warning

CLAUDE_TOKEN_FILENAME = "oauth-token"


def claude_stored_token_path(config_dir: Path) -> Path:
    return config_dir / CLAUDE_TOKEN_FILENAME


def read_claude_stored_token(config_dir: Path) -> str | None:
    path = claude_stored_token_path(config_dir)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        warning(f"Could not read stored claude token at {path}: {exc}")
        return None
    return token or None


def write_claude_stored_token(config_dir: Path, token: str) -> Path:
    path = claude_stored_token_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        fchmod = getattr(os, "fchmod", None)
        if callable(fchmod):
            # fchmod overrides umask; os.open mode alone is umask-filtered
            fchmod(fd, 0o600)
    except OSError:
        warning(f"Could not restrict permissions on {path}; token may be readable by other users")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token.strip() + "\n")
    return path


def parse_env_pairs(values: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for entry in values:
        if "=" not in entry:
            raise typer.BadParameter(f"Invalid --env value '{entry}', expected KEY=VALUE")
        key, value = entry.split("=", 1)
        if not key:
            raise typer.BadParameter("Environment variable key cannot be empty")
        parsed[key] = value
    return parsed


def _overlay_setting(workspace_path: Path, agent: str, agent_cfg: dict[str, Any]) -> Any:
    """``agents.<agent>.overlay`` with the launched workspace's config winning.

    *agent_cfg* comes from get_config(), which merges the project file of the
    *current* directory; with ``-w`` pointing at another project, that
    project's own setting must decide whether its overlay applies.
    """
    agents = load_project_config(workspace_path).get("agents")
    entry = agents.get(agent) if isinstance(agents, dict) else None
    if isinstance(entry, dict) and "overlay" in entry:
        return entry["overlay"]
    return agent_cfg.get("overlay")


def overlay_enabled(workspace_path: Path, agent: str, agent_cfg: dict[str, Any]) -> bool:
    """True when config lets *agent* use *workspace_path*'s overlay."""
    return _overlay_setting(workspace_path, agent, agent_cfg) is not False


def apply_overlay_if_enabled(
    *,
    manager: DockerManager,
    workspace_path: Path,
    agent: str,
    image: str,
    agent_cfg: dict[str, Any],
    no_overlay: bool,
    rebuild_overlay: bool,
) -> str:
    """Swap in the project overlay image unless disabled by flag or config."""
    if no_overlay or not overlay_enabled(workspace_path, agent, agent_cfg):
        return image
    try:
        return overlay.apply_overlay(manager, workspace_path, agent, image, rebuild=rebuild_overlay)
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc


def agent_init_commands(agent: str, agent_cfg: dict[str, Any]) -> list[str]:
    """Read and validate per-agent init commands from config."""
    raw_init = agent_cfg.get("init", [])
    if raw_init is None:
        return []

    if isinstance(raw_init, str):
        items = [raw_init]
    elif isinstance(raw_init, list):
        items = raw_init
    else:
        raise typer.BadParameter(
            f"Invalid agents.{agent}.init value, expected a string or list of strings.",
        )

    commands: list[str] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, str):
            raise typer.BadParameter(
                f"Invalid agents.{agent}.init[{index}] value, expected a string.",
            )
        command = item.strip()
        if not command:
            raise typer.BadParameter(
                f"Invalid agents.{agent}.init[{index}] value, cannot be empty.",
            )
        commands.append(command)
    return commands


def _check_publish_port(value: Any, *, minimum: int, source: str, index: int, entry: str) -> None:
    """Reject port numbers docker-py's syntax-only parser lets through.

    Catches YAML 1.1 sexagesimal surprises: an unquoted `3000:30` loads as the
    int 180030 and would otherwise silently publish the wrong port.
    """
    if value is None:
        return
    text = str(value)
    if text.isdigit() and not minimum <= int(text) <= 65535:
        raise typer.BadParameter(
            f"Invalid {source}[{index}] value '{entry}': "
            f"port {text} is out of range {minimum}-65535.",
        )


def publish_port_bindings(items: list[Any], *, source: str) -> dict[str, Any]:
    """Validate published-port entries and return docker-py port-bindings form.

    Entries use `docker run -p` syntax (`8000:8000`, `127.0.0.1:8080:80`,
    `6000:6000/udp`, ...); `source` names the origin in error messages
    (`agents.<agent>.ports` or `--publish`).
    """
    bindings: dict[str, Any] = {}
    for index, item in enumerate(items, start=1):
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise typer.BadParameter(
                f"Invalid {source}[{index}] value, expected a string like '8000:8000'.",
            )
        entry = str(item).strip()
        try:
            parsed = build_port_bindings([entry])
        except ValueError as exc:
            raise typer.BadParameter(
                f"Invalid {source}[{index}] value '{entry}': {exc}",
            ) from exc
        for internal, binds in parsed.items():
            container_port = internal.split("/", 1)[0]
            _check_publish_port(container_port, minimum=1, source=source, index=index, entry=entry)
            for bind in binds:
                host_port = bind[1] if isinstance(bind, tuple) else bind
                # Host port 0 is valid: the daemon assigns an ephemeral port.
                _check_publish_port(host_port, minimum=0, source=source, index=index, entry=entry)
            bindings.setdefault(internal, []).extend(binds)
    return bindings


def agent_port_bindings(agent: str, agent_cfg: dict[str, Any]) -> dict[str, Any]:
    """Read and validate per-agent published ports from config."""
    raw_ports = agent_cfg.get("ports", [])
    if raw_ports is None:
        return {}

    if isinstance(raw_ports, (str, int)) and not isinstance(raw_ports, bool):
        items: list[Any] = [raw_ports]
    elif isinstance(raw_ports, list):
        items = raw_ports
    else:
        raise typer.BadParameter(
            f"Invalid agents.{agent}.ports value, "
            "expected a string like '8000:8000' or a list of them.",
        )

    return publish_port_bindings(items, source=f"agents.{agent}.ports")


# Docker's own rule for named volumes; any other source without a path
# separator would be rejected by the daemon with a less helpful message.
_VOLUME_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_VOLUME_MODE_OPTIONS = frozenset({"ro", "rw", "z", "Z"})
_WINDOWS_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")


def _parse_volume_spec(
    entry: str,
    *,
    source: str,
    index: int,
    base_dir: Path,
    skip_targets: frozenset[str],
) -> tuple[str, str, str] | None:
    def invalid(reason: str) -> typer.BadParameter:
        return typer.BadParameter(f"Invalid {source}[{index}] value '{entry}': {reason}")

    # A Windows host path carries its own colon (C:\data:/data); elsewhere
    # `c:/data` is a one-letter named volume.
    drive = entry[:2] if os.name == "nt" and _WINDOWS_DRIVE_RE.match(entry) else ""
    parts = entry[len(drive) :].split(":")
    if len(parts) == 1:
        if drive or not entry.startswith("/"):
            raise invalid(
                "same-path shorthand requires an absolute POSIX host path; "
                "otherwise use SOURCE:TARGET[:MODE].",
            )
        host, target, mode = entry, entry, "rw"
    elif len(parts) == 2:
        host, target, mode = parts[0], parts[1], "rw"
    elif len(parts) == 3:
        host, target, mode = parts
    else:
        raise invalid("expected SOURCE:TARGET[:MODE].")
    host = drive + host
    if not host or not target:
        raise invalid("expected SOURCE:TARGET[:MODE].")

    if not target.startswith("/"):
        raise invalid("the container path must be absolute.")
    # normpath keeps a leading `//` (POSIX leaves it implementation-defined),
    # but Linux resolves it to `/`, so `//workspace` must still collide.
    target = posixpath.normpath("/" + target.lstrip("/"))
    if target == "/":
        raise invalid("cannot mount over the container root.")

    options = mode.split(",")
    if any(opt not in _VOLUME_MODE_OPTIONS for opt in options) or {"ro", "rw"} <= set(options):
        raise invalid("mode must be 'ro' or 'rw', optionally combined with 'z' or 'Z'.")
    if target in skip_targets:
        # Replaced by a later entry for the same target: its source never gets
        # mounted, so a host path missing on this machine must not block the run.
        return None

    if drive or host.startswith(("~", ".")) or "/" in host or "\\" in host:
        host_path = Path(host).expanduser()
        if not host_path.is_absolute():
            host_path = base_dir / host_path
        host_path = host_path.resolve()
        # Docker would silently create a missing bind source as a root-owned
        # directory; a typo should fail loudly instead.
        if not host_path.exists():
            raise invalid(f"host path '{host_path}' does not exist.")
        host = str(host_path)
    elif not _VOLUME_NAME_RE.fullmatch(host):
        raise invalid("the source must be a host path or a Docker named volume.")
    return host, target, mode


def parse_volume_specs(
    items: list[Any],
    *,
    source: str,
    base_dir: Path,
    skip_targets: Iterable[str] = (),
) -> list[tuple[str, str, str]]:
    """Validate `docker run -v` style entries as (source, container_path, mode).

    A single absolute POSIX host path mounts at the same container path in rw mode.
    Sources are host paths (absolute, `~`-prefixed, or relative to *base_dir*)
    or Docker named volumes; `source` names the origin in error messages
    (`agents.<agent>.volumes` or `--volume`). Entries mounted at one of
    *skip_targets* are syntax-checked but dropped without resolving the source.
    """
    skip = frozenset(skip_targets)
    volumes: list[tuple[str, str, str]] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, str) or not item.strip():
            raise typer.BadParameter(
                f"Invalid {source}[{index}] value, expected a string like '~/data:/data:ro'.",
            )
        volume = _parse_volume_spec(
            item.strip(),
            source=source,
            index=index,
            base_dir=base_dir,
            skip_targets=skip,
        )
        if volume is not None:
            volumes.append(volume)
    return volumes


def agent_custom_volumes(
    agent: str,
    agent_cfg: dict[str, Any],
    *,
    base_dir: Path,
    replaced_targets: Iterable[str] = (),
) -> list[tuple[str, str, str]]:
    """Read and validate per-agent user volumes from config.

    Entries whose container path is in *replaced_targets* (overridden by
    `--volume`) are dropped.
    """
    raw_volumes = agent_cfg.get("volumes", [])
    if raw_volumes is None:
        return []
    if isinstance(raw_volumes, str):
        items: list[Any] = [raw_volumes]
    elif isinstance(raw_volumes, list):
        items = raw_volumes
    else:
        raise typer.BadParameter(
            f"Invalid agents.{agent}.volumes value, "
            "expected a string like '~/data:/data:ro' or a list of them.",
        )
    return parse_volume_specs(
        items,
        source=f"agents.{agent}.volumes",
        base_dir=base_dir,
        skip_targets=replaced_targets,
    )


def check_custom_volume_targets(
    custom: list[tuple[str, str, str]],
    managed_targets: Iterable[str],
) -> None:
    """Reject user volumes that collide with each other or with VibePod's own mounts."""
    managed = set(managed_targets)
    seen: set[str] = set()
    for _, target, _ in custom:
        if target in managed:
            raise typer.BadParameter(
                f"Volume target '{target}' is already mounted by VibePod; pick another path.",
            )
        if target in seen:
            raise typer.BadParameter(f"Volume target '{target}' is mounted more than once.")
        seen.add(target)


def init_entrypoint(init_commands: list[str]) -> list[str]:
    """Build a shell entrypoint that runs init commands before the agent command."""
    script = "\n".join(
        [
            "set -e",
            *init_commands,
            'exec "$@"',
        ],
    )
    return ["/bin/sh", "-lc", script, "--"]


def agent_extra_volumes(agent: str, config_dir: Path) -> list[tuple[str, str, str]]:
    """Return agent-specific bind mounts as (host_path, container_path, mode)."""
    # These images drop privileges with `su`, which resets HOME to the runtime
    # user's passwd entry — so the credential dir has to be bound at every home
    # the entrypoint can land on, including the one it creates for a host uid it
    # does not already know (macOS Docker Desktop's 501, for one). ACP mode
    # cannot recover from a miss: editors have no TTY for a login flow.
    mounts: list[tuple[str, str, str]] = []
    if agent == "auggie":
        host = str(config_dir / ".augment")
        mounts = [
            (host, "/root/.augment", "rw"),
            (host, "/home/node/.augment", "rw"),
            (host, "/home/auggie/.augment", "rw"),
        ]
    elif agent == "copilot":
        host = str(config_dir / ".copilot")
        mounts = [
            (host, "/root/.copilot", "rw"),
            (host, "/home/node/.copilot", "rw"),
            (host, "/home/coder/.copilot", "rw"),
            (host, "/home/copilot/.copilot", "rw"),
        ]
    elif agent == "opencode":
        xdg_config = config_dir / ".config" / "opencode"
        xdg_data = config_dir / ".local" / "share" / "opencode"
        mounts = [
            (str(xdg_data), "/root/.local/share/opencode", "rw"),
            (str(xdg_config), "/root/.config/opencode", "rw"),
            (str(xdg_data), "/home/node/.local/share/opencode", "rw"),
            (str(xdg_config), "/home/node/.config/opencode", "rw"),
        ]
    # VibePod-owned dirs under the agent config dir: relabel them for SELinux.
    return [(host, target, bind_mode(host, mode)) for host, target, mode in mounts]


X11_CONTAINER_XAUTH_PATH = "/tmp/.vibepod-xauth"


def prepare_x11_auth(display: str, config_dir: Path) -> Path | None:
    """Write an Xauthority file whose cookies work from inside the container.

    Host cookies are keyed to the host's hostname (FamilyLocal); the container
    has a different hostname, so the X server rejects its connections with
    "Authorization required, but no authorization protocol specified".
    Rewriting the address family to FamilyWild (0xffff) makes the cookie match
    regardless of hostname.
    """
    xauth = shutil.which("xauth")
    if xauth is None:
        return None
    try:
        nlist = subprocess.run(
            [xauth, "nlist", display],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    entries = [line for line in nlist.stdout.splitlines() if line.strip()]
    if nlist.returncode != 0 or not entries:
        return None

    wild = "".join(f"ffff{line[4:]}\n" for line in entries)
    auth_file = config_dir / "Xauthority"
    try:
        fd = os.open(auth_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        os.chmod(auth_file, 0o600)
        merge = subprocess.run(
            [xauth, "-f", str(auth_file), "nmerge", "-"],
            input=wild,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if merge.returncode != 0:
        return None
    return auth_file


def x11_volumes_and_env(
    display: str,
    xauth_file: Path | None = None,
) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
    """Return X11 socket volumes and DISPLAY env for paste-image support."""
    volumes: list[tuple[str, str, str]] = [("/tmp/.X11-unix", "/tmp/.X11-unix", "rw")]
    env: dict[str, str] = {"DISPLAY": display}
    if xauth_file is not None:
        volumes.append((str(xauth_file), X11_CONTAINER_XAUTH_PATH, "ro"))
        env["XAUTHORITY"] = X11_CONTAINER_XAUTH_PATH
    return volumes, env


def host_user() -> str | None:
    """Return current user id in uid:gid format when available."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if not callable(getuid) or not callable(getgid):
        return None
    return f"{getuid()}:{getgid()}"


def host_identity_env() -> dict[str, str]:
    """Return host uid/gid env vars when the platform exposes POSIX user ids."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if not callable(getuid) or not callable(getgid):
        return {}
    return {
        "USER_UID": str(getuid()),
        "USER_GID": str(getgid()),
    }


def terminal_env_defaults() -> dict[str, str]:
    """Return host terminal-related env vars for interactive container apps."""
    keys = ("TERM", "COLORTERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "LANG")
    values = {key: value for key in keys if (value := os.environ.get(key))}
    values.setdefault("TERM", "xterm-256color")
    return values


def get_container_ip(container: Any, network: str) -> str | None:
    """Extract the container's IP address on the given Docker network."""
    try:
        network_settings = container.attrs.get("NetworkSettings")
        if not isinstance(network_settings, dict):
            return None
        networks = network_settings.get("Networks")
        if not isinstance(networks, dict):
            return None
        network_data = networks.get(network)
        if not isinstance(network_data, dict):
            return None
        ip = network_data.get("IPAddress")
        return ip if isinstance(ip, str) and ip else None
    except AttributeError:
        return None


# --- Strict network mode ---------------------------------------------------
#
# Agents join an *internal* network (no gateway, so no route out) and the proxy
# joins that network in addition to the regular one. The proxy is then the only
# way out, instead of a path the container is merely asked to take.

STRICT_NETWORK_SUFFIX = "-internal"
STRICT_NETWORK_LABEL = "vibepod.strict-network"
# Which internal network the agent depends on, so any later launch can put the
# proxy back on it.
STRICT_NETWORK_NAME_LABEL = "vibepod.strict-network.name"
# Agents reach the proxy by this name; the alias pins it on the internal network.
PROXY_NETWORK_ALIAS = "vibepod-proxy"

_ENGINE_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def strict_network_requested(config: dict[str, Any], flag: bool | None = None) -> bool:
    """Whether a launch must be confined to the internal network.

    On by default. An explicit flag wins over ``proxy.strict``. Anything but a
    boolean there is an error: guessing the meaning of ``"false"`` would decide
    a security setting by accident.
    """
    if flag is not None:
        return flag
    proxy_cfg = config.get("proxy", {})
    value = proxy_cfg.get("strict", True) if isinstance(proxy_cfg, dict) else True
    if not isinstance(value, bool):
        raise ValueError(
            f"proxy.strict (VP_PROXY_STRICT) must be true or false, got {value!r}.",
        )
    return value


def strict_network_name(network_name: str) -> str:
    """Name of the internal network that pairs with the regular agent network."""
    return f"{network_name}{STRICT_NETWORK_SUFFIX}"


def check_strict_launch(*, proxy_enabled: bool, ports: dict[str, Any] | None) -> None:
    """Reject launch settings that strict network mode cannot honor."""
    if not proxy_enabled:
        raise ValueError(
            "Strict network mode needs the VibePod proxy, which is disabled "
            "(proxy.enabled / VP_PROXY_ENABLED). Enable the proxy, or turn strict mode off "
            "with proxy.strict: false (VP_PROXY_STRICT=false).",
        )
    if ports:
        listed = ", ".join(sorted(str(key) for key in ports))
        raise ValueError(
            f"Strict network mode cannot publish ports ({listed}): an internal network has "
            "no route to the host. Remove the port mapping, or start this container without "
            "strict mode (--no-strict-network on `vp run` and `vp task create`, or "
            "VP_PROXY_STRICT=false).",
        )


def engine_forwards_internal_dns(version: str | None) -> bool | None:
    """Whether a Docker Engine release forwards DNS lookups from internal networks.

    That forwarding is CVE-2024-29018: a container without a route out can
    still leak data through lookups. Fixed in 23.0.11, 25.0.5 and 26.0.0.
    Returns None when the version cannot be read.
    """
    match = _ENGINE_VERSION_RE.match(version) if isinstance(version, str) else None
    if match is None:
        return None
    release = tuple(int(part) for part in match.groups())
    if release >= (25, 0, 5):
        return False
    return not ((23, 0, 11) <= release < (24, 0, 0))


def engine_isolates_internal_gateway(version: str | None) -> bool:
    """Whether a Docker Engine release knows gateway mode ``isolated`` (28.0+).

    A plain internal network keeps an address on the host for its bridge, so
    services listening on the host stay reachable from it. ``isolated`` drops
    that address.
    """
    match = _ENGINE_VERSION_RE.match(version) if isinstance(version, str) else None
    return match is not None and int(match.group(1)) >= 28


def _ensure_strict_network(manager: Any, internal: str) -> tuple[bool, bool]:
    """Ensure the internal network; return (isolated from host, engine can isolate)."""
    # Podman reports its own version numbers; the Docker ranges do not apply.
    can_isolate = not manager.is_podman() and engine_isolates_internal_gateway(
        manager.engine_version(),
    )
    isolated = manager.ensure_internal_network(internal, isolate_gateway=can_isolate)
    return bool(isolated), can_isolate


def prepare_strict_network(manager: Any, network_name: str, *, extra_network: str | None) -> str:
    """Create the internal network for a strict launch and return its name.

    An extra network is only accepted when it is internal too; a routed one
    would give the container a way around the proxy.
    """
    internal = strict_network_name(network_name)
    # Checked first, so a refused launch creates nothing.
    if (
        extra_network
        and extra_network != internal
        and manager.network_is_internal(extra_network) is not True
    ):
        raise ValueError(
            f"Strict network mode cannot connect to network '{extra_network}': it is not an "
            "internal network, so it would give the container a way around the proxy. "
            "Use a network created with `docker network create --internal`.",
        )
    isolated, can_isolate = _ensure_strict_network(manager, internal)
    if manager.is_podman():
        return internal
    version = manager.engine_version()
    forwards_dns = engine_forwards_internal_dns(version)
    if forwards_dns is None:
        warning(
            "Could not read the Docker Engine version, so it is unknown whether DNS lookups "
            "from internal networks are forwarded (CVE-2024-29018, fixed in 23.0.11, 25.0.5 "
            "and 26.0.0). Strict network mode still blocks direct connections.",
        )
    elif forwards_dns:
        warning(
            f"Docker Engine {version} may forward DNS lookups from internal networks "
            "(CVE-2024-29018, fixed in 23.0.11, 25.0.5 and 26.0.0). Strict network mode "
            "still blocks direct connections, but lookups can leak data; upgrade Docker.",
        )
    if not isolated and can_isolate:
        warning(
            f"Network {internal} has no gateway isolation, so services listening on the "
            "Docker host stay reachable from strict containers. If it predates Docker "
            f"Engine 28.0, remove it once no container uses it (`docker network rm {internal}`) "
            "and VibePod recreates it isolated.",
        )
    elif not isolated:
        warning(
            "Isolating an internal network from the host needs Docker Engine 28.0 or newer "
            f"(found {version or 'an unknown version'}): services listening on the Docker "
            "host stay reachable from strict containers.",
        )
    if extra_network and extra_network != internal:
        _warn_unless_gateway_isolated(manager, extra_network)
    return internal


def _warn_unless_gateway_isolated(manager: Any, network: str) -> None:
    """Warn when an extra internal network still has an address on the host."""
    probe = getattr(manager, "network_gateway_isolated", None)
    if not callable(probe) or probe(network) is not False:
        return
    warning(
        f"Network {network} has no gateway isolation, so services listening on the Docker "
        "host stay reachable from strict containers through it. On Docker Engine 28.0 or "
        "newer, recreate it with `-o com.docker.network.bridge.gateway_mode_ipv4=isolated` "
        "(and `gateway_mode_ipv6=isolated` if it has IPv6).",
    )


def _reconnect_internal_network(manager: Any, proxy: Any, internal: str) -> bool:
    """Re-attach the proxy to an existing internal network; never creates one.

    Returns False only when the network is there but could not be joined.
    """
    probe = getattr(manager, "network_is_internal", None)
    if not callable(probe):
        return True
    try:
        if probe(internal) is True:
            manager.ensure_connected(proxy, internal, aliases=[PROXY_NETWORK_ALIAS])
    except DockerClientError as exc:
        warning(
            f"Could not reconnect the proxy to {internal}; containers in strict network "
            f"mode stay offline until the next launch or `vp proxy start`: {exc}",
        )
        return False
    return True


def _running_strict_networks(manager: Any) -> set[str]:
    """Internal networks that running strict agents depend on."""
    lister = getattr(manager, "list_managed", None)
    if not callable(lister):
        return set()
    try:
        containers = lister()
    except DockerClientError as exc:
        warning(f"Could not look up running strict containers to keep them online: {exc}")
        return set()
    names = (
        (getattr(container, "labels", None) or {}).get(STRICT_NETWORK_NAME_LABEL)
        for container in containers
    )
    return {name for name in names if isinstance(name, str) and name}


def _strict_memberships(proxy: Any) -> list[str]:
    """Internal networks a proxy container is attached to, from its inspect data."""
    attrs = getattr(proxy, "attrs", None)
    settings = attrs.get("NetworkSettings") if isinstance(attrs, dict) else None
    networks = settings.get("Networks") if isinstance(settings, dict) else None
    if not isinstance(networks, dict):
        return []
    return sorted(name for name in networks if str(name).endswith(STRICT_NETWORK_SUFFIX))


def provision_proxy(
    manager: Any,
    *,
    image: str,
    db_path: Path,
    ca_dir: Path,
    network: str,
    auto_clean: bool,
    policy_schema: str = PROXY_POLICY_SCHEMA,
    strict: bool = False,
    require_restore: bool = False,
) -> Any:
    """Bring up a schema-compatible proxy, refreshing a ``:latest`` image safely.

    A freshly pulled image is validated *before* any running proxy is torn
    down, so an incompatible image never leaves the host with no proxy. Untagged
    images are swept only after the replacement is running (never before the old
    container is removed, or the in-use image cannot be reclaimed).

    With *strict*, the proxy also joins the internal network that strict
    agents are confined to. Every call also puts the proxy back on the internal
    networks of all running strict agents and on those a replaced proxy served,
    so agents started from other projects keep their way out, and a link that
    was missed once is repaired by the next launch from any project.

    A network that existing agents use but the proxy cannot rejoin is a warning;
    with *require_restore* it raises once everything else is done.
    """
    refreshed = _is_latest_tag(image) and manager.pull_if_newer(image, auto_clean=False)
    if refreshed:
        manager.require_proxy_image(image, policy_schema)
    # Read after the (slow) pull and before anything is removed: ensure_proxy
    # itself replaces a stopped proxy, so an image refresh is not the only case.
    existing = manager.find_proxy()
    restore = _strict_memberships(existing)
    if refreshed and existing:
        # Including a *running* proxy: ensure_proxy returns one as-is, so
        # leaving it would keep serving the superseded image for the life of
        # the container. remove_proxy tolerates a concurrent launch removing
        # it first.
        manager.remove_proxy(existing)
    container = manager.ensure_proxy(
        image=image,
        db_path=db_path,
        ca_dir=ca_dir,
        network=network,
        policy_schema=policy_schema,
    )
    # Existing agents first: a strict launch that cannot join its own network
    # raises, and must not strand them. They are listed only now, so one that
    # started while the proxy was being replaced is included.
    own = strict_network_name(network)
    served = {*restore, *_running_strict_networks(manager), own}
    if strict:
        served.discard(own)  # joined below, where a failure is fatal
    failed = [
        internal
        for internal in sorted(served)
        if not _reconnect_internal_network(manager, container, internal)
    ]
    if strict:
        _ensure_strict_network(manager, own)
        manager.ensure_connected(container, own, aliases=[PROXY_NETWORK_ALIAS])
    if auto_clean:
        manager.clean_untagged_images()
    if failed and require_restore:
        raise DockerClientError(
            f"The proxy is running but could not rejoin {', '.join(failed)}. Strict containers "
            "there stay offline; run `vp proxy start` again to retry.",
        )
    return container


_PROXY_URL_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
PROXY_CA_MOUNT_PATH = "/etc/vibepod-proxy-ca"
PROXY_CA_FILENAME = "mitmproxy-ca-cert.pem"
_PROXY_CA_PATH = f"{PROXY_CA_MOUNT_PATH}/{PROXY_CA_FILENAME}"
_PEM_CERTIFICATE_RE = re.compile(
    rb"-----BEGIN CERTIFICATE-----\r?\n.*?-----END CERTIFICATE-----",
    re.DOTALL,
)


def public_proxy_ca_root() -> Path:
    """Return the folder that holds the agents' copies of proxy CA certificates."""
    return get_config_root() / "proxy" / "mitmproxy-public"


def public_proxy_ca_dir(ca_dir: Path) -> Path:
    """Return the folder agents mount instead of the proxy CA dir *ca_dir*.

    It lives in the config dir, which VibePod can always write, whatever
    ``proxy.ca_dir`` points at. Each CA dir has a folder of its own, so a
    project with its own ``proxy.ca_dir`` never replaces the certificate that
    agents of another CA mount.
    """
    digest = hashlib.sha256(os.fsencode(ca_dir.resolve())).hexdigest()[:16]
    return public_proxy_ca_root() / digest


def _read_certificates(source: Path) -> bytes | None:
    try:
        data = source.read_bytes()
    except OSError:
        return None
    certificates = _PEM_CERTIFICATE_RE.findall(data)
    if not certificates:
        return None
    return b"\n".join(certificates) + b"\n"


def check_proxy_ca_dir(ca_dir: Path) -> None:
    """Raise ``ValueError`` if *ca_dir* lies in the folder of agent-mounted copies.

    Agents mount folders below :func:`public_proxy_ca_root`; a CA dir there
    could put the CA private key in a folder an agent mounts.
    """
    root = public_proxy_ca_root().resolve()
    resolved = ca_dir.resolve()
    if resolved.is_relative_to(root):
        raise ValueError(
            f"proxy.ca_dir {resolved} is inside {root}, where VibePod keeps the certificate "
            "copies that agents mount; agents could read the CA private key there. Point "
            "proxy.ca_dir at another folder.",
        )


def publish_proxy_ca(ca_dir: Path, *, timeout: float = 10.0) -> tuple[Path, bool]:
    """Copy the proxy CA certificate into a folder of its own.

    The proxy's CA dir also holds the CA private key (``mitmproxy-ca.pem``). An
    agent that can read it can forge certificates that every agent container
    trusts, so agents mount this folder instead, which holds nothing but the
    certificate. Only complete PEM certificate blocks are copied, so neither a
    key nor a half-written file reaches the copy; a proxy that is still
    creating its CA is waited for up to *timeout* seconds. The copy is
    replaced atomically, so running containers see a renewed certificate.

    Return the folder and whether it now holds the current certificate; on
    False the caller warns, and an earlier copy, if any, is left in place.
    Raise ``ValueError`` for a *ca_dir* that :func:`check_proxy_ca_dir` refuses.
    """
    check_proxy_ca_dir(ca_dir)
    public_dir = public_proxy_ca_dir(ca_dir)
    public_dir.mkdir(parents=True, exist_ok=True)
    source = ca_dir / PROXY_CA_FILENAME
    deadline = time.monotonic() + timeout
    while (content := _read_certificates(source)) is None:
        if time.monotonic() >= deadline:
            return public_dir, False
        time.sleep(0.25)
    target = public_dir / PROXY_CA_FILENAME
    try:
        if target.read_bytes() == content:
            return public_dir, True
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(dir=public_dir, prefix=f".{PROXY_CA_FILENAME}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return public_dir, True


# Everything mitmproxy keeps of its CA; removing these makes it create a new one.
PROXY_CA_FILES = (
    "mitmproxy-ca.pem",
    "mitmproxy-ca.p12",
    "mitmproxy-ca-cert.pem",
    "mitmproxy-ca-cert.cer",
    "mitmproxy-ca-cert.p12",
    "mitmproxy-dhparam.pem",
)
_PROXY_CA_CHECKED_MARKER = ".vibepod-ca-checked"


def take_proxy_ca_exposure_notice(ca_dir: Path) -> bool:
    """Return True the first time a CA from before cert-only mounts is seen.

    Earlier VibePod versions mounted *ca_dir*, private key included, into agent
    containers. A CA found there without the marker file dates from then; a CA
    dir seen without a CA gets the marker before the proxy creates one, so a
    CA made since never triggers the notice. Either way the marker is written,
    so the notice shows once; if it cannot be written, the notice repeats.
    """
    marker = ca_dir / _PROXY_CA_CHECKED_MARKER
    if marker.exists():
        return False
    exposed = (ca_dir / "mitmproxy-ca.pem").exists()
    try:
        ca_dir.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        # Without the marker the notice repeats, which beats never showing it.
        return exposed
    return exposed


def warn_if_proxy_ca_exposed(ca_dir: Path) -> None:
    """Print the one-time notice of :func:`take_proxy_ca_exposure_notice`."""
    if take_proxy_ca_exposure_notice(ca_dir):
        warning(
            f"The proxy CA in {escape(str(ca_dir))} was created by an earlier VibePod "
            "version, which also mounted its private key into agent containers. Run "
            "'vp proxy rotate-ca' while no agents are running to replace it.",
        )


def remove_proxy_ca(ca_dir: Path) -> list[Path]:
    """Delete the proxy CA and the agents' copy of its certificate.

    The proxy creates a new CA when it starts next. Return the files removed.
    """
    removed: list[Path] = []
    for path in (
        *(ca_dir / name for name in PROXY_CA_FILES),
        public_proxy_ca_dir(ca_dir) / PROXY_CA_FILENAME,
    ):
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        removed.append(path)
    ca_dir.mkdir(parents=True, exist_ok=True)
    (ca_dir / _PROXY_CA_CHECKED_MARKER).touch()
    return removed


def materialize_launch_policy(
    manager: Any,
    config: dict[str, Any],
    *,
    profile: str,
    workspace: Path,
) -> str:
    """Materialize the policy bases and this launch's record; return its id.

    Sweeps records orphaned by since-removed containers first (best effort), so
    the policy dir does not grow without bound.
    """
    from vibepod.core.proxy_filter import (
        cleanup_orphan_policies,
        materialize_container_policy,
        materialize_policy_bases,
    )
    from vibepod.core.proxy_identity import new_policy_id

    materialize_policy_bases(config, profile)
    referenced = managed_proxy_policy_ids(manager)
    if referenced is not None:
        cleanup_orphan_policies(config, referenced)
    policy_id = new_policy_id()
    materialize_container_policy(
        config,
        profile=profile,
        workspace=workspace,
        policy_id=policy_id,
    )
    return policy_id


def apply_proxy_env(merged_env: dict[str, str], policy_id: str) -> None:
    """Point the agent at the identified proxy and warn on manual overrides.

    Both cased forms of the proxy variables are inspected: ``http_proxy`` and
    friends are honored by curl/git/requests, so an override there bypasses the
    per-container filter just as ``HTTP_PROXY`` would.
    """
    from vibepod.core.proxy_identity import identified_proxy_url

    proxy_url = identified_proxy_url(policy_id)
    for key in ("HTTP_PROXY", "HTTPS_PROXY"):
        merged_env.setdefault(key, proxy_url)
    if any(merged_env.get(key, proxy_url) != proxy_url for key in _PROXY_URL_ENV_VARS):
        warning(
            "Explicit HTTP_PROXY/HTTPS_PROXY (either case) overrides the identified "
            "VibePod proxy; this launch may bypass its per-container filter policy.",
        )
    merged_env.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")
    for key in ("NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE"):
        merged_env.setdefault(key, _PROXY_CA_PATH)


def managed_proxy_policy_ids(manager: Any) -> set[str] | None:
    """Return policy IDs on all existing managed containers, or None if unknowable."""
    lister = getattr(manager, "list_managed", None)
    if not callable(lister):
        return None
    try:
        containers = lister(all_containers=True)
    except DockerClientError:
        return None
    return {
        policy_id
        for container in containers
        if isinstance(
            policy_id := (getattr(container, "labels", {}) or {}).get(
                "vibepod.proxy-policy",
            ),
            str,
        )
    }


def update_container_mapping(
    mapping_path: Path,
    ip: str,
    container_id: str,
    container_name: str,
    agent: str,
    *,
    policy_id: str | None = None,
    profile: str | None = None,
) -> bool:
    """Merge a new IP→container entry into containers.json atomically."""
    mapping: dict[str, dict[str, str]] = {}
    try:
        if mapping_path.exists():
            try:
                mapping = json.loads(mapping_path.read_text())
            except (json.JSONDecodeError, OSError):
                pass

        entry = {
            "container_id": container_id,
            "container_name": container_name,
            "agent": agent,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        if policy_id is not None:
            entry["policy_id"] = policy_id
        if profile is not None:
            entry["profile"] = profile
        mapping[ip] = entry

        tmp_path = mapping_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(mapping, indent=2))
        os.replace(tmp_path, mapping_path)
    except OSError:
        return False
    return True
