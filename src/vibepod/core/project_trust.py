"""Trust for a project's own ``.vibepod/config.yaml`` and overlay images.

A repository's committed config is written by whoever wrote the repository. Most
of its keys could hand that author the user's credentials or host files: it can
swap the images that get the credential folders (``agents.<agent>.image``,
``proxy.image``, ``logging.image``), redirect an agent's API traffic and key
(``agents.<agent>.env``, ``llm.base_url``), send the board token elsewhere
(``board.url``), mount host paths (``volumes``) or open the proxy filter. Its
overlay (``.vibepod/overlay``) builds the image an agent runs in, which is the
same as choosing that image. Those keys and the overlay apply only after the
user has trusted the project with ``vp config trust``. A handful of keys that
change none of this always apply.

Trust is stored per project directory: the SHA-256 digests of the config file's
bytes and of each overlay build context. Any edit, including one pulled from a
remote or made by an agent during a task, needs trusting again, and content
trusted in one directory is not trusted in another. The contents trusted
before in a directory stay trusted, so switching branches needs no new trust.
The clones that board tasks run in are registered with :func:`register_clone`
and use their repository's trust.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

TRUST_STORE_FILENAME = "trusted_projects.json"
# Trusted contents kept per project and kind (config, overlay), newest last.
TRUST_HISTORY = 20

# Keys a project config may set without being trusted. None of them selects an
# image, mount, environment variable, network address, credential or filter.
SAFE_TOP_LEVEL_KEYS = frozenset(
    {"version", "default_agent", "log_level", "no_color", "auto_pull", "auto_clean"},
)
SAFE_AGENT_KEYS = frozenset({"enabled", "auto_pull"})
# ``overlay: false`` only turns the project's overlay image off; turning it on
# could override a global ``false``, so that needs trust.
_SAFE_AGENT_VALUES: dict[str, tuple[Any, ...]] = {"overlay": (False,)}

# Board task clones -> the repository they were cloned from, by resolved path.
_clone_origins: dict[str, str] = {}


class TrustStoreError(Exception):
    """The trust store exists but cannot be read; it is left as it is."""


def _agent_key_is_safe(key: str, value: Any) -> bool:
    if key in SAFE_AGENT_KEYS:
        return True
    return any(value is safe for safe in _SAFE_AGENT_VALUES.get(key, ()))


def config_digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def trust_store_path(config_root: Path) -> Path:
    return config_root / TRUST_STORE_FILENAME


def _resolved(path: Path) -> str:
    return str(path.expanduser().resolve())


def register_clone(clone: Path, repository: Path) -> None:
    """Make the project in *clone* use the trust of *repository*.

    Only for clones VibePod made itself (board tasks), never for a directory a
    project names: the content still has to match what the user trusted in
    the repository.
    """
    _clone_origins[_resolved(clone)] = _resolved(repository)


def project_label(project_dir: Path) -> str:
    """Return the key *project_dir*'s trust is stored under."""
    label = _resolved(project_dir)
    return _clone_origins.get(label, label)


def _read_store(config_root: Path, *, strict: bool) -> dict[str, dict[str, Any]]:
    """Return the trusted projects; a damaged store is empty, or raises if *strict*."""
    path = trust_store_path(config_root)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        if strict:
            raise TrustStoreError(f"Could not read {path}: {exc}") from exc
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        if strict:
            raise TrustStoreError(f"{path} is not valid JSON; fix or remove it: {exc}") from exc
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        if strict:
            raise TrustStoreError(f"{path} has no 'projects' mapping; fix or remove it.")
        return {}
    return {str(label): record for label, record in projects.items() if isinstance(record, dict)}


def _save_store(config_root: Path, projects: dict[str, dict[str, Any]]) -> None:
    config_root.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=config_root, prefix=f".{TRUST_STORE_FILENAME}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"projects": dict(sorted(projects.items()))}, handle, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, trust_store_path(config_root))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


@contextlib.contextmanager
def _locked(config_root: Path) -> Iterator[None]:
    """Hold the trust store's lock, so concurrent updates do not drop each other."""
    config_root.mkdir(parents=True, exist_ok=True)
    lock_path = config_root / f".{TRUST_STORE_FILENAME}.lock"
    with open(lock_path, "a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _record(config_root: Path, project_dir: Path) -> dict[str, Any] | None:
    return _read_store(config_root, strict=False).get(project_label(project_dir))


def _digests(record: dict[str, Any] | None, kind: str) -> list[str]:
    values = record.get(kind) if record is not None else None
    return [str(value) for value in values] if isinstance(values, list) else []


def is_trusted(config_root: Path, project_dir: Path, content: bytes) -> bool:
    """Return True if *content* is a trusted config of *project_dir*."""
    return config_digest(content) in _digests(_record(config_root, project_dir), "configs")


def overlay_trusted(config_root: Path, project_dir: Path, digest: str) -> bool:
    """Return True if the overlay context with *digest* is trusted in *project_dir*."""
    return digest in _digests(_record(config_root, project_dir), "overlays")


def _added(known: list[str], new: Iterable[str]) -> list[str]:
    """Append *new* to *known*, newest last, keeping the last :data:`TRUST_HISTORY`."""
    merged = list(known)
    for digest in new:
        if digest in merged:
            merged.remove(digest)
        merged.append(digest)
    return merged[-TRUST_HISTORY:]


def trust(
    config_root: Path,
    project_dir: Path,
    config: bytes | None,
    overlays: Iterable[str] = (),
) -> None:
    """Trust *config* (the config file's bytes, if any) and *overlays* in *project_dir*.

    Contents trusted earlier in the same directory stay trusted, so switching
    between branches needs no new trust; ``untrust`` forgets them all.
    """
    label = project_label(project_dir)
    with _locked(config_root):
        projects = _read_store(config_root, strict=True)
        record = projects.get(label)
        projects[label] = {
            "configs": _added(
                _digests(record, "configs"),
                [config_digest(config)] if config is not None else [],
            ),
            "overlays": _added(_digests(record, "overlays"), overlays),
        }
        _save_store(config_root, projects)


def untrust(config_root: Path, project_dir: Path) -> bool:
    """Forget the trust of *project_dir*; return True if it had any."""
    label = project_label(project_dir)
    with _locked(config_root):
        projects = _read_store(config_root, strict=True)
        if projects.pop(label, None) is None:
            return False
        _save_store(config_root, projects)
    return True


def untrusted_keys(config: dict[str, Any]) -> list[str]:
    """Return the dotted keys of *config* that apply only once it is trusted."""
    keys: list[str] = []
    for key, value in config.items():
        if key in SAFE_TOP_LEVEL_KEYS:
            continue
        if key == "agents" and isinstance(value, dict):
            for agent, entry in value.items():
                if isinstance(entry, dict):
                    keys.extend(
                        f"agents.{agent}.{sub}"
                        for sub, sub_value in entry.items()
                        if not _agent_key_is_safe(sub, sub_value)
                    )
                else:
                    keys.append(f"agents.{agent}")
            continue
        keys.append(str(key))
    return keys


def safe_subset(config: dict[str, Any]) -> dict[str, Any]:
    """Return the part of *config* that applies without trust."""
    subset: dict[str, Any] = {}
    for key, value in config.items():
        if key in SAFE_TOP_LEVEL_KEYS:
            subset[key] = value
        elif key == "agents" and isinstance(value, dict):
            agents = {
                agent: {sub: v for sub, v in entry.items() if _agent_key_is_safe(sub, v)}
                for agent, entry in value.items()
                if isinstance(entry, dict)
            }
            subset["agents"] = {agent: entry for agent, entry in agents.items() if entry}
    return subset
