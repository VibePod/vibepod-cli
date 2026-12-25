"""Logs subcommands."""

from __future__ import annotations

import ipaddress
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from vibepod.constants import EXIT_DOCKER_NOT_RUNNING
from vibepod.core.config import get_config
from vibepod.core.docker import (
    DockerClientError,
    DockerManager,
    _is_latest_tag,
    published_bindings,
)
from vibepod.utils.console import error, info, success, warning

app = typer.Typer(help="View logs and traffic UI")


_HEALTH_TIMEOUT = 30
_HEALTH_INTERVAL = 0.5


_DEFAULT_UI_HOST = "127.0.0.1"


def _ui_host(value: object) -> str:
    """Return the address to publish Datasette on, as Docker takes it.

    Docker binds ports to IP addresses only, so a name other than
    ``localhost`` is refused rather than handed to Docker. Empty means the
    default, ``127.0.0.1``.
    """
    text = str(value).strip() if value is not None else ""
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if not text:
        return _DEFAULT_UI_HOST
    if text.lower() == "localhost":
        return _DEFAULT_UI_HOST
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        error(
            f"Invalid Datasette host {escape(repr(value))}: use an IP address such as "
            "127.0.0.1, or 0.0.0.0 for all interfaces.",
        )
        raise typer.Exit(2) from None


def _ui_base_url(host: str, port: int) -> str:
    """Return the URL to open for Datasette published on *host*:*port*."""
    address = ipaddress.ip_address(host)
    if address.is_unspecified or host == _DEFAULT_UI_HOST:
        return f"http://localhost:{port}"
    if address.version == 6:
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


def _wait_for_datasette(base_url: str) -> bool:
    url = f"{base_url}/"
    deadline = time.monotonic() + _HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as _resp:  # noqa: S310
                pass
            return True
        except urllib.error.HTTPError:
            return True  # server responded — healthy enough
        except (urllib.error.URLError, OSError):
            time.sleep(_HEALTH_INTERVAL)
    return False


@app.command("start")
def logs_start(
    port: Annotated[int | None, typer.Option("--port", help="Datasette host port")] = None,
    no_open: Annotated[bool, typer.Option("--no-open", help="Do not open browser")] = False,
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help="Host address to publish Datasette on (default 127.0.0.1; 0.0.0.0 for all)",
        ),
    ] = None,
) -> None:
    """Start or reuse Datasette for session and proxy logs."""
    config = get_config()
    log_cfg = config.get("logging", {})
    proxy_cfg = config.get("proxy", {})

    datasette_image = str(log_cfg.get("image", "vibepod/datasette:latest"))
    datasette_port = port if port is not None else int(log_cfg.get("ui_port", 8001))
    datasette_host = _ui_host(host if host is not None else log_cfg.get("ui_host"))
    base_url = _ui_base_url(datasette_host, datasette_port)
    logs_db_path = Path(str(log_cfg.get("db_path", "~/.config/vibepod/logs.db"))).expanduser()
    proxy_db_path = Path(
        str(proxy_cfg.get("db_path", "~/.config/vibepod/proxy/proxy.db")),
    ).expanduser()

    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    if _is_latest_tag(datasette_image):
        info("Checking for datasette image updates…")
        if manager.pull_if_newer(datasette_image):
            info("New image available — restarting datasette")
            existing = manager.find_datasette()
            if existing:
                existing.remove(force=True)
        if bool(config.get("auto_clean", True)):
            # Swept here, not during the pull: only after the old container is
            # gone can Docker drop the image it was holding.
            manager.clean_untagged_images()

    if not _is_loopback(datasette_host):
        warning(
            f"Datasette is published on {datasette_host}: anyone who can reach that address "
            "can read the recorded sessions and proxy traffic.",
        )
    info(f"Starting Datasette on {base_url}")
    manager.ensure_datasette(
        image=datasette_image,
        logs_db_path=logs_db_path,
        proxy_db_path=proxy_db_path,
        port=datasette_port,
        host=datasette_host,
    )

    if _wait_for_datasette(base_url):
        success("Datasette is ready")
        if not no_open:
            webbrowser.open(f"{base_url}/-/dashboards")
    else:
        warning("Datasette did not become healthy in time — opening browser anyway")
        if not no_open:
            webbrowser.open(f"{base_url}/-/dashboards")


@app.command("stop")
def logs_stop(
    force: Annotated[bool, typer.Option("-f", "--force", help="Force stop")] = False,
) -> None:
    """Stop the Datasette container."""
    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    existing = manager.find_datasette()
    if not existing:
        warning("Datasette is not running")
        return

    existing.stop(timeout=0 if force else 10)
    success("Datasette stopped")


@app.command("status")
def logs_status() -> None:
    """Show Datasette container status."""
    try:
        manager = DockerManager()
    except DockerClientError as exc:
        error(str(exc))
        raise typer.Exit(EXIT_DOCKER_NOT_RUNNING) from exc

    existing = manager.find_datasette()
    if not existing:
        info("Datasette is not running")
        return

    existing.reload()
    info(f"Datasette container: {existing.name} ({existing.status})")
    bindings = published_bindings(existing, "8001/tcp")
    for address, host_port in bindings:
        shown = f"[{address}]" if ":" in address else address
        info(f"Published on {shown}:{host_port}")
    exposed = [address for address, _ in bindings if not _is_loopback(address)]
    if exposed:
        warning(
            f"Datasette is published on {', '.join(exposed)}: anyone who can reach that "
            "address can read the recorded sessions and proxy traffic. Run `vp logs start` "
            "to publish it on 127.0.0.1 only.",
        )


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


@app.command("ui", hidden=True)
def logs_ui(
    port: Annotated[int | None, typer.Option("--port", help="Datasette host port")] = None,
    no_open: Annotated[bool, typer.Option("--no-open", help="Do not open browser")] = False,
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help="Host address to publish Datasette on (default 127.0.0.1; 0.0.0.0 for all)",
        ),
    ] = None,
) -> None:
    """Alias for `vp logs start`."""
    logs_start(port=port, no_open=no_open, host=host)
