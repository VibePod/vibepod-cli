"""VibePod Dash integration.

`vp run` wires the container so the agent shows up on a
[vibepod-dash](https://github.com/VibePod/vibepod-dash) board: ``VPDASH_*`` env
is injected, the vendored reporter and hook scripts are copied into the agent's
config dir, and the CLI itself reports the container's start and stop — so
agents without lifecycle hooks still appear on the board with a state.

Everything soft-fails: an unreachable or misconfigured dashboard never blocks
a run.
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.resources
import json
import os
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vibepod.core.codex_hooks import register as register_codex_lifecycle_hooks
from vibepod.core.config import get_config_root
from vibepod.core.hooksync import sync_integration_files
from vibepod.utils.console import info, warning

ENV_URL = "VPDASH_URL"
ENV_TOKEN = "VPDASH_TOKEN"
ENV_CONTAINER_URL = "VPDASH_CONTAINER_URL"
#: Every VibePod container gets host.docker.internal mapped to the host gateway
#: (see core/docker.py), so a dashboard on the host is reachable under it even
#: though `localhost` inside the container is the container itself.
CONTAINER_HOST = "host.docker.internal"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"})
#: Hook trace log, written inside the agent config dir (host-visible via the
#: config mount) and read back by `vp doctor dash`.
HOOK_LOG_NAME = "dash-hook.log"
#: Container labels carrying the dashboard identity of a run, so `vp stop` can
#: mark the agent finished from any terminal.
AGENT_ID_LABEL = "vibepod.dash.agent-id"
AGENT_LABEL = "vibepod.dash.agent"
RUN_ID_LABEL = "vibepod.dash.run-id"
REQUEST_TIMEOUT = 3

#: agent -> list of (path relative to resources, dest relative to the
#: agent config dir). Dests follow each agent's in-container home layout, the
#: same way the herdr integration does.
BUILTIN_INTEGRATIONS: dict[str, list[tuple[str, str]]] = {
    "claude": [
        ("dash/vpdash-report.sh", "hooks/vpdash-report.sh"),
        ("dash/claude/dash-agent-state.sh", "hooks/dash-agent-state.sh"),
    ],
    "codex": [
        ("dash/vpdash-report.sh", ".codex/vpdash-report.sh"),
        ("codex/dash-agent-state.sh", ".codex/dash-agent-state.sh"),
    ],
    "copilot": [
        ("dash/vpdash-report.sh", ".copilot/hooks/vpdash-report.sh"),
        ("dash/copilot/dash-agent-state.sh", ".copilot/hooks/dash-agent-state.sh"),
    ],
}


@dataclass(frozen=True)
class DashTarget:
    """A dashboard, as seen from both sides of the container boundary."""

    #: URL the CLI itself posts to.
    host_url: str
    #: The same dashboard, addressed from inside the container.
    container_url: str
    token: str | None
    agent: str
    agent_id: str
    name: str
    #: Identifies this one run, also when the card id is pinned with
    #: ``VPDASH_AGENT_ID``; keys the at-most-once finish report.
    run_id: str = ""


def _dash_section(config: dict[str, Any]) -> dict[str, Any]:
    value = config.get("dash")
    return value if isinstance(value, dict) else {}


def dash_enabled(config: dict[str, Any]) -> bool:
    """Config gate: ``dash: false`` or ``dash: {enabled: false}`` disables."""
    value = config.get("dash", True)
    if isinstance(value, dict):
        return bool(value.get("enabled", True))
    return bool(value)


def resolve_url(config: dict[str, Any]) -> str | None:
    """Dashboard URL from the environment, else config ``dash.url``."""
    raw = os.environ.get(ENV_URL) or str(_dash_section(config).get("url", "") or "")
    raw = raw.strip().rstrip("/")
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        # A port that is not a number in range would raise later, mid-run.
        _ = urllib.parse.urlsplit(raw).port
    except ValueError:
        if raw not in _warned_urls:
            _warned_urls.add(raw)
            warning(f"dash: ignoring invalid dashboard URL '{raw}'")
        return None
    return raw


def resolve_token(config: dict[str, Any]) -> str | None:
    """Ingest token from the environment, else config ``dash.token``."""
    raw = os.environ.get(ENV_TOKEN) or str(_dash_section(config).get("token", "") or "")
    return raw.strip() or None


def container_url(url: str) -> str:
    """Rewrite a loopback dashboard URL to one the container can reach.

    ``http://localhost:8765`` on the host is the container itself from inside,
    which is the single most common way to wire this up wrong.
    """
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
        return url
    netloc = CONTAINER_HOST if parts.port is None else f"{CONTAINER_HOST}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def resolve_container_url(config: dict[str, Any], host_url: str) -> str:
    """The dashboard URL to hand the container.

    Defaults to the loopback rewrite above, which suits a dash server whose
    port is published on the host. Set ``dash.container_url`` (or
    ``VPDASH_CONTAINER_URL``) when the container reaches it some other way —
    e.g. ``http://vibepod-dash:8765`` when the dash container joins the
    VibePod network, where the host name would not resolve for the CLI's own
    reports.
    """
    raw = os.environ.get(ENV_CONTAINER_URL) or str(
        _dash_section(config).get("container_url", "") or "",
    )
    raw = raw.strip().rstrip("/")
    if not raw:
        return container_url(host_url)
    return raw if "://" in raw else f"http://{raw}"


#: Resolved host-side URLs, so the probe below runs once per process.
_host_url_cache: dict[str, str] = {}


def _resolves(hostname: str) -> bool:
    try:
        socket.getaddrinfo(hostname, None)
    except (socket.gaierror, UnicodeError):
        return False
    return True


def _answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/healthz", timeout=2):
            return True
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return False


def usable_host_url(url: str) -> str:
    """The configured URL, or a loopback equivalent when it is container-only.

    ``http://vibepod-dash:8765`` is the natural thing to configure once the
    dashboard sits on the VibePod network — but that name only resolves for
    the agents, not for the CLI reporting container start and stop from the
    host. Rather than fail, look for the same dashboard on the loopback
    address (its port is published) and use that for the CLI's own reports.
    Never guesses silently: the fallback is only adopted when it answers.
    """
    cached = _host_url_cache.get(url)
    if cached is not None:
        return cached

    resolved = url
    parts = urllib.parse.urlsplit(url)
    hostname = parts.hostname or ""
    if hostname and not _resolves(hostname):
        port = parts.port or (443 if parts.scheme == "https" else 80)
        fallback = f"http://127.0.0.1:{port}"
        if _answers(fallback):
            info(f"dash: '{hostname}' is container-only; reporting to {fallback} from the host")
            resolved = fallback
    _host_url_cache[url] = resolved
    return resolved


def new_run_id() -> str:
    """A fresh id for one run (one container's lifetime)."""
    return secrets.token_hex(8)


def agent_id(agent: str, workspace: Path, host: str, run_id: str) -> str:
    """Dashboard card id for one run of *agent* in *workspace* on *host*.

    Every run gets its own card: two sessions of the same agent in the same
    checkout must not share one, or the first to finish would mark the other
    done. The id reaches every reporter — the in-container hooks through
    ``VPDASH_AGENT_ID``, `vp stop` and `vp task` through the container's
    labels. Pin it with ``VPDASH_AGENT_ID`` to have runs share a card again.
    """
    seed = f"{host}|{agent}|{workspace}|{run_id}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def display_name(agent: str, workspace: Path) -> str:
    """Card title; the ``vp:`` prefix marks a VibePod-run agent, as herdr does."""
    return f"vp:{agent} · {workspace.name or workspace}"


def make_target(
    agent: str,
    workspace: Path,
    config: dict[str, Any],
    *,
    run_id: str | None = None,
) -> DashTarget | None:
    """Build the target for a new run, or None when no dashboard is configured.

    *run_id* defaults to a fresh one, i.e. a new card.
    """
    url = resolve_url(config)
    if url is None:
        return None
    host = os.environ.get("VPDASH_HOST") or socket.gethostname()
    run_id = run_id or new_run_id()
    return DashTarget(
        # Container side first: it is derived from what was configured, not
        # from the loopback URL the host side may fall back to.
        host_url=usable_host_url(url),
        container_url=resolve_container_url(config, url),
        token=resolve_token(config),
        agent=agent,
        agent_id=os.environ.get("VPDASH_AGENT_ID") or agent_id(agent, workspace, host, run_id),
        name=os.environ.get("VPDASH_AGENT_NAME") or display_name(agent, workspace),
        run_id=run_id,
    )


def launch_labels(target: DashTarget) -> dict[str, str]:
    """Container labels that let `vp stop` / `vp task` rebuild *target*."""
    return {
        AGENT_LABEL: target.agent,
        AGENT_ID_LABEL: target.agent_id,
        RUN_ID_LABEL: target.run_id,
    }


def container_env(target: DashTarget, config_mount_path: str) -> dict[str, str]:
    """Environment the in-container hooks need to report to *target*."""
    env = {
        ENV_URL: target.container_url,
        "VPDASH_AGENT": target.agent,
        "VPDASH_AGENT_ID": target.agent_id,
        "VPDASH_AGENT_NAME": target.name,
        "VPDASH_HOST": os.environ.get("VPDASH_HOST") or socket.gethostname(),
        "VPDASH_LOG": f"{config_mount_path.rstrip('/')}/{HOOK_LOG_NAME}",
    }
    if target.token:
        env[ENV_TOKEN] = target.token
    return env


def resource_root() -> Path:
    """Root of the packaged integration files used by dash."""
    return Path(str(importlib.resources.files("vibepod"))) / "resources"


def sync_dash_files(agent: str, config_dir: Path, config: dict[str, Any]) -> int:
    """Copy dash integration files for *agent* into its config dir.

    Built-in vendored files first, then user entries from config
    ``dash.integrations.<agent>`` (list of {source, dest}).
    """
    entries = _dash_section(config).get("integrations", {})
    custom = entries.get(agent, []) if isinstance(entries, dict) else []
    return sync_integration_files(
        label="dash",
        root=resource_root(),
        builtin=BUILTIN_INTEGRATIONS.get(agent, []),
        config_dir=config_dir,
        custom=custom or [],
        agent=agent,
    )


_DASH_MARKER = "dash-agent-state.sh"
_CLAUDE_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Notification",
    "Stop",
    "SessionEnd",
)
CODEX_HOOK_COMMAND = "/config/.codex/dash-agent-state.sh"


def _claude_hook_entry() -> dict[str, Any]:
    return {
        "hooks": [
            {"type": "command", "command": '"$CLAUDE_CONFIG_DIR"/hooks/dash-agent-state.sh'},
        ],
    }


def register_claude_hooks(config_dir: Path) -> None:
    """Merge the dash hook into claude's settings.json, idempotently."""
    settings_path = config_dir / "settings.json"
    settings: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            warning("dash: could not parse claude settings.json, skipping hook registration")
            return
        if isinstance(loaded, dict):
            settings = loaded
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        warning("dash: claude settings.json 'hooks' is not an object, skipping")
        return
    changed = False
    for event in _CLAUDE_EVENTS:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            warning(f"dash: claude settings.json hooks['{event}'] is not a list, skipping")
            continue
        present = any(
            _DASH_MARKER in hook.get("command", "")
            for item in entries
            if isinstance(item, dict)
            for hook in item.get("hooks", [])
            if isinstance(hook, dict)
        )
        if not present:
            entries.append(_claude_hook_entry())
            changed = True
    if changed:
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")


def register_codex_hooks(config_dir: Path) -> None:
    """Register dash for Codex lifecycle events, preserving other hooks."""
    register_codex_lifecycle_hooks(config_dir, CODEX_HOOK_COMMAND, label="dash")


def details(**fields: Any) -> dict[str, str]:
    """Build a report's ``data`` block, dropping whatever is unset.

    This is where the context only VibePod has — the workspace it mounted, the
    image it resolved, the profile, the container it can be attached to, the
    task id — reaches the board, which shows it on the agent's card.
    """
    out: dict[str, str] = {}
    for key, value in fields.items():
        if value is None or value == "":
            continue
        out[key] = str(value)
    return out


def report(
    target: DashTarget,
    state: str,
    *,
    event: str | None = None,
    message: str | None = None,
    cwd: Path | str | None = None,
    data: dict[str, str] | None = None,
    quiet: bool = False,
) -> bool:
    """POST one state report to the dashboard. Never raises."""
    payload: dict[str, Any] = {
        "agent": target.agent,
        "agent_id": target.agent_id,
        "state": state,
        "host": os.environ.get("VPDASH_HOST") or socket.gethostname(),
    }
    if data:
        payload["data"] = data
    if target.name:
        payload["name"] = target.name
    if event:
        payload["event"] = event
    if message:
        payload["message"] = message
    if cwd:
        payload["cwd"] = str(cwd)

    headers = {"Content-Type": "application/json"}
    if target.token:
        headers["Authorization"] = f"Bearer {target.token}"
    request = urllib.request.Request(
        f"{target.host_url}/api/v1/events",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT):
            return True
    # HTTPException: something answered, but not with HTTP (a wrong port).
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        if not quiet:
            _warn_once(target.host_url, state, exc)
        return False


#: Host URLs already complained about, so a run that reports start and stop
#: does not print the same failure twice.
_warned_urls: set[str] = set()


def reset_state() -> None:
    """Drop the warn-once and host-URL caches (tests, long-lived processes)."""
    _warned_urls.clear()
    _host_url_cache.clear()


def is_name_resolution_error(exc: BaseException) -> bool:
    """True when *exc* means the hostname itself could not be resolved."""
    return isinstance(exc, socket.gaierror) or isinstance(
        getattr(exc, "reason", None),
        socket.gaierror,
    )


def _warn_once(host_url: str, state: str, exc: BaseException) -> None:
    if host_url in _warned_urls:
        return
    _warned_urls.add(host_url)
    warning(f"dash: could not report '{state}' to {host_url}: {exc}")
    if getattr(exc, "code", None) in (401, 403):
        warning(
            "dash: the dashboard rejected the token. Set dash.token (or VPDASH_TOKEN) to "
            "its ingest token — the server prints it on start, e.g. "
            "`docker compose logs dash | grep 'ingest token'`.",
        )
    if is_name_resolution_error(exc):
        # A container-network name in dash.url that usable_host_url() could
        # not find a published loopback equivalent for.
        warning(
            f"dash: '{urllib.parse.urlsplit(host_url).hostname}' does not resolve on this "
            "host and nothing answered on the same port locally. Publish the dashboard's "
            "port, or set dash.url to a URL the CLI can reach and keep the "
            "container-side name in dash.container_url.",
        )


def apply_dash_if_enabled(
    agent: str,
    config_dir: Path,
    workspace: Path,
    config: dict[str, Any],
    *,
    config_mount_path: str,
    no_dash: bool,
) -> tuple[DashTarget | None, dict[str, str]]:
    """Wire the dash integration for this run. Never raises.

    Returns ``(target, env)``; both empty when no dashboard is configured, the
    config disables it, or ``--no-dash`` was passed.
    """
    if no_dash or not dash_enabled(config):
        return None, {}
    target = make_target(agent, workspace, config)
    if target is None:
        return None, {}
    try:
        synced = sync_dash_files(agent, config_dir, config)
        if agent == "claude":
            register_claude_hooks(config_dir)
        elif agent == "codex":
            register_codex_hooks(config_dir)
    except Exception as exc:  # noqa: BLE001 - dash problems must never block a run
        warning(f"dash: could not prepare integration files: {exc}")
        return target, container_env(target, config_mount_path)
    detail = f"{synced} hook file(s)" if synced else "start/stop reports only"
    info(f"dash: reporting {target.name} to {target.host_url} ({detail})")
    return target, container_env(target, config_mount_path)


def target_from_labels(labels: dict[str, str], config: dict[str, Any]) -> DashTarget | None:
    """Rebuild a target from a container's labels, for `vp stop`.

    The name is left empty: the dashboard keeps the one it already has rather
    than being renamed by a bare stop report.
    """
    agent = labels.get(AGENT_LABEL)
    dash_agent_id = labels.get(AGENT_ID_LABEL)
    if not agent or not dash_agent_id:
        return None
    url = resolve_url(config)
    if url is None or not dash_enabled(config):
        return None
    return DashTarget(
        host_url=usable_host_url(url),
        container_url=resolve_container_url(config, url),
        token=resolve_token(config),
        agent=agent,
        agent_id=dash_agent_id,
        name="",
        run_id=labels.get(RUN_ID_LABEL, ""),
    )


#: Finish markers older than this are pruned; a run never lasts that long.
_FINISH_MARKER_MAX_AGE = 30 * 24 * 60 * 60


def _finish_marker_dir() -> Path:
    return get_config_root() / "dash" / "finished"


def claim_finish(target: DashTarget) -> bool:
    """True the first time a run's finish is claimed, False ever after.

    A run can end through several paths at once — the task exit watcher, the
    lazy `vp task list` sync, `vp task cancel`, `vp stop`, the timeout
    watcher, the foreground `vp run` — each in its own process. The claim is
    an exclusively created marker file, atomic on every host OS, so exactly
    one of them reports. Never raises: when the marker cannot be written the
    finish is reported anyway rather than lost.
    """
    key = target.run_id or target.agent_id
    try:
        directory = _finish_marker_dir()
        directory.mkdir(parents=True, exist_ok=True)
        _prune_finish_markers(directory)
        fd = os.open(directory / key, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    except OSError:
        return True
    os.close(fd)
    return True


def _prune_finish_markers(directory: Path) -> None:
    cutoff = time.time() - _FINISH_MARKER_MAX_AGE
    for marker in directory.iterdir():
        try:
            if marker.stat().st_mtime < cutoff:
                marker.unlink()
        except OSError:
            continue


def report_finished(target: DashTarget, state: str, **kwargs: Any) -> bool:
    """Report a run's final *state* unless another path already did.

    Returns True only when this call sent the report.
    """
    if not claim_finish(target):
        return False
    return report(target, state, **kwargs)
