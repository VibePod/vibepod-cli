"""Configuration loading and merging."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console
from rich.markup import escape

from vibepod.constants import (
    CONFIG_DIR,
    DEFAULT_ALIASES,
    DEFAULT_IMAGES,
    LEGACY_AGENT_IDS,
    PROJECT_CONFIG_FILE,
)
from vibepod.core import project_trust
from vibepod.utils.console import visible


def get_config_root() -> Path:
    """Return effective config directory, honoring VP_CONFIG_DIR."""
    custom = os.environ.get("VP_CONFIG_DIR")
    if custom:
        return Path(custom).expanduser().resolve()
    return Path(CONFIG_DIR)


def _default_config() -> dict[str, Any]:
    config_root = get_config_root()
    return {
        "version": 1,
        "default_agent": "claude",
        "auto_pull": True,
        "auto_clean": True,
        "auto_remove": True,
        "network": "vibepod-network",
        "log_level": "info",
        "no_color": False,
        "selinux_relabel": False,
        "agents": {
            "claude": {
                "enabled": True,
                "image": DEFAULT_IMAGES["claude"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "gemini": {
                "enabled": True,
                "image": DEFAULT_IMAGES["gemini"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "opencode": {
                "enabled": True,
                "image": DEFAULT_IMAGES["opencode"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "vibe": {
                "enabled": True,
                "image": DEFAULT_IMAGES["vibe"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "auggie": {
                "enabled": True,
                "image": DEFAULT_IMAGES["auggie"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "copilot": {
                "enabled": True,
                "image": DEFAULT_IMAGES["copilot"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "codex": {
                "enabled": True,
                "image": DEFAULT_IMAGES["codex"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "pi": {
                "enabled": True,
                "image": DEFAULT_IMAGES["pi"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "agy": {
                "enabled": True,
                "image": DEFAULT_IMAGES["agy"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "tau": {
                "enabled": True,
                "image": DEFAULT_IMAGES["tau"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "jcode": {
                "enabled": True,
                "image": DEFAULT_IMAGES["jcode"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "freebuff": {
                "enabled": True,
                "image": DEFAULT_IMAGES["freebuff"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "qwen": {
                "enabled": True,
                "image": DEFAULT_IMAGES["qwen"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "dsh": {
                "enabled": True,
                "image": DEFAULT_IMAGES["dsh"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                # dsh's Web UI: host 127.0.0.1:3080 -> the image's socat forwarder
                # on 3081 -> the loopback-bound server on 3080. Loopback-only on
                # the host so the UI is never LAN-exposed; override
                # agents.dsh.ports in config.yaml on collision.
                "ports": ["127.0.0.1:3080:3081"],
                "init": [],
            },
            "hermes": {
                "enabled": True,
                "image": DEFAULT_IMAGES["hermes"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "cline": {
                "enabled": True,
                "image": DEFAULT_IMAGES["cline"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "junie": {
                "enabled": True,
                "image": DEFAULT_IMAGES["junie"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "cursor": {
                "enabled": True,
                "image": DEFAULT_IMAGES["cursor"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
            "warp": {
                "enabled": True,
                "image": DEFAULT_IMAGES["warp"],
                "auto_pull": None,
                "env": {},
                "volumes": [],
                "ports": [],
                "init": [],
            },
        },
        "logging": {
            "enabled": True,
            "image": DEFAULT_IMAGES["datasette"],
            "db_path": str(config_root / "logs.db"),
            "ui_port": 8001,
        },
        "proxy": {
            "enabled": True,
            # Strict network mode: agents join an internal network whose only
            # way out is the proxy (see core/launch.py). On unless turned off.
            "strict": True,
            "image": DEFAULT_IMAGES["proxy"],
            "db_path": str(config_root / "proxy" / "proxy.db"),
            "ca_dir": str(config_root / "proxy" / "mitmproxy"),
            "ca_path": str(config_root / "proxy" / "mitmproxy" / "mitmproxy-ca-cert.pem"),
            "filter": {
                "mode": "open",
                "allow": [],
                "deny": [],
            },
        },
        "llm": {
            "enabled": False,
            "base_url": "",
            "api_key": "",
            "model": "",
        },
        # vibepod-board connection for `vp board work`.
        "board": {
            "url": "",
            "token": "",
            # Push branches when the board asks (`vp board work --no-push` turns it off).
            "push": True,
            # Block a task whose remote cannot be fetched (`--require-fetch`).
            "require_fetch": False,
        },
        "aliases": DEFAULT_ALIASES.copy(),
    }


def ensure_config_dirs() -> None:
    """Ensure expected config directories exist."""
    config_root = get_config_root()
    config_root.mkdir(parents=True, exist_ok=True)
    (config_root / "agents").mkdir(parents=True, exist_ok=True)


def _merge_agent_config(legacy: Any, current: Any) -> Any:
    if isinstance(legacy, dict) and isinstance(current, dict):
        return deep_merge(legacy, current)
    return current


def _merge_integration_entries(legacy: Any, current: Any) -> Any:
    if isinstance(legacy, list) and isinstance(current, list):
        return [*legacy, *(entry for entry in current if entry not in legacy)]
    return current


def _migrate_legacy_agent_keys(mapping: dict[str, Any], merge: Callable[[Any, Any], Any]) -> None:
    """Move entries keyed by a legacy agent id onto the canonical id, in place.

    The canonical entry wins on conflicts; a legacy entry alone is kept as is.
    """
    for legacy_id, canonical_id in LEGACY_AGENT_IDS.items():
        if legacy_id not in mapping:
            continue
        legacy = mapping.pop(legacy_id)
        if canonical_id in mapping:
            mapping[canonical_id] = merge(legacy, mapping[canonical_id])
        else:
            mapping[canonical_id] = legacy


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return _parse_yaml(path.read_text(encoding="utf-8"))


def _parse_yaml(content: str) -> dict[str, Any]:
    if not content.strip():
        return {}
    loaded = yaml.safe_load(content)
    if not isinstance(loaded, dict):
        return {}
    # Normalize each layer before merging so project overrides retain precedence.
    agents = loaded.get("agents")
    if isinstance(agents, dict):
        _migrate_legacy_agent_keys(agents, _merge_agent_config)
    herdr = loaded.get("herdr")
    integrations = herdr.get("integrations") if isinstance(herdr, dict) else None
    if isinstance(integrations, dict):
        _migrate_legacy_agent_keys(integrations, _merge_integration_entries)
    return loaded


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep merge dictionaries into a new dictionary."""
    merged: dict[str, Any] = base.copy()
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(value, dict) and isinstance(existing, dict):
            merged[key] = deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def _true_false_or_raw(raw: str) -> bool | str:
    """Parse "true"/"false"; hand anything else back for the reader to reject.

    Used where a typo must not decide a security setting: reading ``1`` or
    ``yes`` as false would quietly turn the setting off.
    """
    return {"true": True, "false": False}.get(raw.strip().lower(), raw)


def _apply_env(config: dict[str, Any]) -> dict[str, Any]:
    mappings: dict[str, tuple[str, Any]] = {
        "VP_DEFAULT_AGENT": ("default_agent", str),
        "VP_AUTO_PULL": ("auto_pull", lambda x: x.lower() == "true"),
        "VP_AUTO_CLEAN": ("auto_clean", lambda x: x.lower() == "true"),
        "VP_LOG_LEVEL": ("log_level", str),
        "VP_NO_COLOR": ("no_color", lambda x: x.lower() == "true"),
        "VP_SELINUX_RELABEL": ("selinux_relabel", lambda x: x.lower() == "true"),
        "VP_DATASETTE_PORT": ("logging.ui_port", int),
        "VP_PROXY_ENABLED": ("proxy.enabled", lambda x: x.lower() == "true"),
        "VP_PROXY_STRICT": ("proxy.strict", _true_false_or_raw),
        "VP_PROXY_FILTER_MODE": ("proxy.filter.mode", str),
        "VP_LLM_ENABLED": ("llm.enabled", lambda x: x.lower() == "true"),
        "VP_LLM_BASE_URL": ("llm.base_url", str),
        "VP_LLM_API_KEY": ("llm.api_key", str),
        "VP_LLM_MODEL": ("llm.model", str),
        "VP_BOARD_URL": ("board.url", str),
        "VP_BOARD_TOKEN": ("board.token", str),
    }

    for env_key, (config_path, converter) in mappings.items():
        raw = os.environ.get(env_key)
        if raw is None:
            continue
        keys = config_path.split(".")
        target: dict[str, Any] = config
        for part in keys[:-1]:
            if part not in target or not isinstance(target[part], dict):
                target[part] = {}
            target = target[part]
        target[keys[-1]] = converter(raw)

    return config


def get_global_config_path() -> Path:
    return get_config_root() / "config.yaml"


def get_project_config_path(cwd: Path | None = None) -> Path:
    base = cwd or Path.cwd()
    return base / PROJECT_CONFIG_FILE


_stderr_console = Console(stderr=True)
_untrusted_notices: set[tuple[str, str]] = set()


def _shown(text: str) -> str:
    """Return a key name or path from a project, safe to print with markup."""
    return escape(visible(text, multiline=False))


def _load_project_yaml(path: Path) -> dict[str, Any]:
    """Load a project config; untrusted, only the keys that are safe without trust.

    The file is read once, so the content that is checked is the content that
    applies. The notice goes to stderr once per file content and process:
    ``--json`` output and the ACP stream stay clean.
    """
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return {}
    loaded = _parse_yaml(content.decode("utf-8"))
    project_dir = path.parent.parent
    if not loaded or project_trust.is_trusted(get_config_root(), project_dir, content):
        return loaded
    dropped = project_trust.untrusted_keys(loaded)
    if dropped:
        notice = (str(path), project_trust.config_digest(content))
        if notice not in _untrusted_notices:
            _untrusted_notices.add(notice)
            shown = ", ".join(dropped[:6]) + (
                f" and {len(dropped) - 6} more" if len(dropped) > 6 else ""
            )
            _stderr_console.print(
                f"[yellow]Not applying {_shown(shown)} from {_shown(str(path))}: this "
                "project config is not trusted. Review it, then run "
                f"`vp config trust {_shown(str(project_dir))}`.[/yellow]",
                highlight=False,
                soft_wrap=True,
            )
    return project_trust.safe_subset(loaded)


def load_project_config(workspace: Path) -> dict[str, Any]:
    """Return the project config committed in *workspace*, without merging.

    get_config merges the project file of the *current* directory; use this
    when the relevant project lives elsewhere (e.g. ``vp run -w /other``).
    Like get_config, it leaves out the keys that need trust until the file is
    trusted (see ``vibepod.core.project_trust``).
    """
    return _load_project_yaml(workspace / PROJECT_CONFIG_FILE)


def get_config() -> dict[str, Any]:
    """Return merged effective config."""
    ensure_config_dirs()
    config = _default_config()
    config = deep_merge(config, _load_yaml(get_global_config_path()))

    project_path = get_project_config_path()
    if project_path.exists():
        config = deep_merge(config, _load_project_yaml(project_path))

    config = _apply_env(config)
    return config


def get_config_value(key: str, default: Any = None) -> Any:
    """Read a config value by dot notation."""
    value: Any = get_config()
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value
