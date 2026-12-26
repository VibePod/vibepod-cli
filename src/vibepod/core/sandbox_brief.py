"""A short description of the sandbox an agent runs in, built from the launch's settings.

Agents that take an addition to their system prompt get it at each launch (see
`AgentSpec.system_prompt_args`), so that they know what is mounted, how their traffic leaves,
and to stop and say so when a task needs something outside, rather than work around it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from vibepod.core.agents import AgentSpec
from vibepod.core.proxy_filter import effective_filter_settings

# The most hosts of a filter list the description names; the rest are counted.
MAX_LISTED_HOSTS = 20


@dataclass(frozen=True)
class Mount:
    """A path the container sees from the host, and whether the agent may write to it."""

    target: str
    writable: bool


def mounts_from_volumes(volumes: Sequence[tuple[str, str, str]]) -> list[Mount]:
    """The container side of `(host, target, mode)` volumes, such as those from `-v`."""
    return [
        Mount(target, "ro" not in mode.split(","))
        for _, target, mode in volumes
        if target and not target.startswith("/vibepod/")
    ]


def brief_enabled(config: dict[str, Any], agent_cfg: dict[str, Any]) -> bool:
    """Whether the launch passes the description: `agents.<agent>.sandbox_brief` when set,
    else the top-level `sandbox_brief`, which is on unless set off."""
    value = agent_cfg.get("sandbox_brief") if isinstance(agent_cfg, dict) else None
    if value is None:
        value = config.get("sandbox_brief", True)
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "no", "off", "0", ""}
    return value is not False and value != 0


def _hosts(patterns: Sequence[str]) -> str:
    listed = ", ".join(patterns[:MAX_LISTED_HOSTS])
    rest = len(patterns) - MAX_LISTED_HOSTS
    return listed + (f" and {rest} more" if rest > 0 else "")


def describe_sandbox(
    *,
    workspace: str = "/workspace",
    workspace_writable: bool = True,
    config_mount: str | None = None,
    mounts: Sequence[Mount] = (),
    proxy: bool = True,
    strict: bool = False,
    filter_mode: str | None = "open",
    allow: Sequence[str] = (),
    deny: Sequence[str] = (),
) -> str:
    """The description for one launch, in a few short lines."""
    access = "read-write" if workspace_writable else "read-only"
    files = f"- Files: the project is mounted at {workspace} ({access})"
    if config_mount:
        files += f", and your own settings at {config_mount}"
    files += "."
    if mounts:
        files += " Also mounted: " + ", ".join(
            f"{mount.target} ({'read-write' if mount.writable else 'read-only'})"
            for mount in mounts
        )
        files += "."

    if not proxy:
        network = "- Network: traffic leaves the container directly; no proxy records it."
    else:
        if strict:
            network = (
                "- Network: all traffic goes through the VibePod proxy, which records every "
                "request; there is no other way out."
            )
        else:
            network = (
                "- Network: HTTP and HTTPS traffic goes through the VibePod proxy, which "
                "records every request."
            )
        if filter_mode == "allow":
            network += (
                f" Only these hosts are allowed: {_hosts(allow)}."
                if allow
                else " No host is allowed."
            )
        elif filter_mode == "deny" and deny:
            network += f" These hosts are blocked: {_hosts(deny)}."
        elif filter_mode in {"open", "deny"}:
            network += " No host filter is set."

    return "\n".join(
        [
            "You are running inside a VibePod container, a sandbox on the user's machine. "
            "These are its settings at launch; the user may change them.",
            files,
            network,
            "- If the task needs something outside the sandbox, such as another folder, a host "
            "that is not allowed, credentials you do not have, or access to the host itself, "
            "stop and say so in your answer instead of working around it. Do not look for or "
            "use a way out of the sandbox.",
        ],
    )


def brief_arguments(spec_args: Sequence[str] | None, text: str) -> list[str]:
    """The command-line arguments that pass `text` to an agent, or none when it has no way
    to take it."""
    return [*spec_args, text] if spec_args and text else []


def launch_brief_arguments(
    spec: AgentSpec,
    config: dict[str, Any],
    agent_cfg: dict[str, Any],
    *,
    profile: str,
    strict: bool,
    custom_volumes: Sequence[tuple[str, str, str]] = (),
) -> list[str]:
    """The arguments that give the agent this launch's description, or none when the agent
    takes no addition to its system prompt or the setting is off."""
    if not spec.system_prompt_args or not brief_enabled(config, agent_cfg):
        return []
    proxy_cfg = config.get("proxy")
    proxy_cfg = proxy_cfg if isinstance(proxy_cfg, dict) else {}
    proxy = bool(proxy_cfg.get("enabled", True))
    filter_mode: str | None = None
    allow: list[str] = []
    deny: list[str] = []
    if proxy:
        try:
            settings = effective_filter_settings(config, profile)
        except ValueError:
            # The launch reports an invalid filter itself; the description leaves it out.
            pass
        else:
            filter_mode = str(settings.get("mode") or "open")
            allow = [str(host) for host in settings.get("allow") or []]
            deny = [str(host) for host in settings.get("deny") or []]
    text = describe_sandbox(
        config_mount=spec.config_mount_path,
        mounts=mounts_from_volumes(custom_volumes),
        proxy=proxy,
        strict=strict,
        filter_mode=filter_mode,
        allow=allow,
        deny=deny,
    )
    return brief_arguments(spec.system_prompt_args, text)
