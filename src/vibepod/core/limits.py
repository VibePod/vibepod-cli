"""Resource limits, hardening and the OCI runtime for agent containers.

`resources` caps memory, CPUs and processes so one agent can't use up the host.
`hardened` drops the capabilities the image entrypoints don't need and blocks privilege
escalation. `runtime` picks another OCI runtime, such as gVisor's `runsc`. All three are
set globally and per agent (`agents.<agent>.resources`, `.hardened`, `.runtime`); the
`vp run` and `vp task` flags win over both.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Defaults that leave room for builds and browser tests; see docs/configuration.md.
DEFAULT_MEMORY = "16g"
DEFAULT_PIDS = 1024

# What the entrypoints need once every other capability is dropped: switching to the
# agent's user (gosu, su-exec), fixing the ownership and modes of mounted folders, and
# signalling the agent's own processes.
HARDENED_CAPABILITIES = (
    "CHOWN",
    "DAC_OVERRIDE",
    "FOWNER",
    "FSETID",
    "KILL",
    "SETGID",
    "SETUID",
)

_MEMORY = re.compile(r"^\d+(?:[bkmg]|[kmg]b)?$", re.IGNORECASE)
_CAPABILITY = re.compile(r"^(?:CAP_)?[A-Z_]+$")
_OFF = {"", "0", "none", "off", "false", "no", "unlimited"}


@dataclass(frozen=True)
class ContainerLimits:
    """What `run_agent` passes to the engine for one launch."""

    memory: str | None = DEFAULT_MEMORY
    cpus: float | None = None
    pids: int | None = DEFAULT_PIDS
    hardened: bool = False
    cap_add: tuple[str, ...] = field(default_factory=tuple)
    runtime: str | None = None

    def host_options(self) -> dict[str, Any]:
        """Keyword arguments for docker-py's host config and `containers.run`."""
        options: dict[str, Any] = {}
        if self.memory:
            options["mem_limit"] = self.memory
        if self.cpus:
            options["nano_cpus"] = int(self.cpus * 1_000_000_000)
        if self.pids:
            options["pids_limit"] = self.pids
        if self.hardened:
            options["cap_drop"] = ["ALL"]
            options["cap_add"] = sorted({*HARDENED_CAPABILITIES, *self.cap_add})
            options["security_opt"] = ["no-new-privileges:true"]
        elif self.cap_add:
            options["cap_add"] = sorted(self.cap_add)
        if self.runtime:
            options["runtime"] = self.runtime
        return options

    def without_cgroup_limits(self) -> ContainerLimits:
        """The same launch without memory, CPU and process limits."""
        return ContainerLimits(
            memory=None,
            cpus=None,
            pids=None,
            hardened=self.hardened,
            cap_add=self.cap_add,
            runtime=self.runtime,
        )

    def summary(self) -> str:
        """One line for the launch output, such as `memory 16g, 1024 processes`."""
        parts = [
            f"memory {self.memory}" if self.memory else "no memory limit",
            f"{self.cpus:g} CPUs" if self.cpus else None,
            f"{self.pids} processes" if self.pids else "no process limit",
            "hardened" if self.hardened else None,
            f"runtime {self.runtime}" if self.runtime else None,
        ]
        return ", ".join(part for part in parts if part)


def _pick(key: str, agent_cfg: dict[str, Any], config: dict[str, Any], default: Any) -> Any:
    """The agent's `resources.<key>` when set, else the global one, else `default`."""
    for source in (agent_cfg, config):
        resources = source.get("resources") if isinstance(source, dict) else None
        if isinstance(resources, dict) and key in resources and resources[key] is not None:
            return resources[key]
    return default


def parse_memory(value: Any) -> str | None:
    """A memory limit such as `16g` or `512m`; none for 0, `none` or an empty value."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"Invalid memory limit: {value!r}")
    text = str(value).strip().lower()
    if text in _OFF:
        return None
    if not _MEMORY.match(text):
        raise ValueError(f"Invalid memory limit '{value}'. Use a size such as 16g or 512m.")
    return text[:-1] if text.endswith("b") and len(text) > 1 and text[-2] in "kmg" else text


def parse_cpus(value: Any) -> float | None:
    """A number of CPUs, such as 4 or 1.5; none for 0 or `none`."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"Invalid CPU limit: {value!r}")
    text = str(value).strip().lower()
    if text in _OFF:
        return None
    try:
        cpus = float(text)
    except ValueError:
        raise ValueError(f"Invalid CPU limit '{value}'. Use a number such as 4 or 1.5.") from None
    if not cpus > 0 or cpus > 1024:
        raise ValueError(f"Invalid CPU limit '{value}'. Use a number such as 4 or 1.5.")
    return cpus


def parse_pids(value: Any) -> int | None:
    """A process limit; none for 0, -1 or `none`."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"Invalid process limit: {value!r}")
    text = str(value).strip().lower()
    if text in _OFF or text == "-1":
        return None
    if not text.isdigit():
        raise ValueError(f"Invalid process limit '{value}'. Use a whole number such as 1024.")
    return int(text)


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def resolve_limits(
    config: dict[str, Any],
    agent_cfg: dict[str, Any],
    *,
    memory: str | None = None,
    cpus: str | None = None,
    pids: str | None = None,
    runtime: str | None = None,
) -> ContainerLimits:
    """The launch's limits: flags first, then the agent's settings, then the global ones,
    then the defaults. Raises ValueError for a value it can't use."""
    agent_cfg = agent_cfg if isinstance(agent_cfg, dict) else {}
    hardened_value = agent_cfg.get("hardened")
    if hardened_value is None:
        hardened_value = config.get("hardened", False)
    raw_caps = agent_cfg.get("cap_add") or []
    if isinstance(raw_caps, str):
        raw_caps = [raw_caps]
    caps: list[str] = []
    for cap in raw_caps if isinstance(raw_caps, list) else []:
        name = str(cap).strip().upper()
        if not _CAPABILITY.match(name):
            raise ValueError(f"Invalid capability '{cap}' in agents.*.cap_add")
        caps.append(name.removeprefix("CAP_"))
    runtime_value = runtime
    if runtime_value is None:
        runtime_value = agent_cfg.get("runtime") or config.get("runtime") or None
    runtime_text = str(runtime_value).strip() if runtime_value else None
    if runtime_text and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", runtime_text):
        raise ValueError(f"Invalid runtime name '{runtime_value}'")
    if memory is None:
        memory = _pick("memory", agent_cfg, config, DEFAULT_MEMORY)
    if cpus is None:
        cpus = _pick("cpus", agent_cfg, config, "none")
    if pids is None:
        pids = _pick("pids", agent_cfg, config, DEFAULT_PIDS)
    return ContainerLimits(
        memory=parse_memory(memory),
        cpus=parse_cpus(cpus),
        pids=parse_pids(pids),
        hardened=_flag(hardened_value),
        cap_add=tuple(caps),
        runtime=runtime_text or None,
    )
