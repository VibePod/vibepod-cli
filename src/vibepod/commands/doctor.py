"""Doctor subcommands — inspect agent auth state on the host."""

from __future__ import annotations

import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

import typer

from vibepod.core.agents import agent_config_dir
from vibepod.core.config import get_config
from vibepod.core.profiles import resolve_profile
from vibepod.utils.console import console, error, info, success, warning

app = typer.Typer(help="Inspect agent auth and config state")


def _format_mtime(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return "unknown"
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    age = time.time() - ts
    if age < 60:
        age_str = f"{int(age)}s ago"
    elif age < 3600:
        age_str = f"{int(age // 60)}m ago"
    elif age < 86400:
        age_str = f"{int(age // 3600)}h ago"
    else:
        age_str = f"{int(age // 86400)}d ago"
    return f"{dt.strftime('%Y-%m-%d %H:%M:%S %z')} ({age_str})"


def _format_expiry(expires_at_ms: int) -> tuple[str, bool]:
    """Return (human string, is_expired)."""
    now_ms = int(time.time() * 1000)
    delta_ms = expires_at_ms - now_ms
    dt = datetime.fromtimestamp(expires_at_ms / 1000, tz=timezone.utc).astimezone()
    when = dt.strftime("%Y-%m-%d %H:%M:%S %z")
    if delta_ms <= 0:
        return f"{when} (EXPIRED {abs(delta_ms) // 60000}m ago)", True
    minutes = delta_ms // 60000
    if minutes < 60:
        rel = f"in {minutes}m"
    elif minutes < 1440:
        rel = f"in {minutes // 60}h {minutes % 60}m"
    else:
        rel = f"in {minutes // 1440}d {(minutes % 1440) // 60}h"
    return f"{when} ({rel})", False


def _file_ownership(path: Path) -> str:
    try:
        st = path.stat()
    except OSError as exc:
        return f"<stat error: {exc}>"
    mode = stat.S_IMODE(st.st_mode)
    return f"uid={st.st_uid} gid={st.st_gid} mode={oct(mode)}"


@app.command("claude")
def claude(
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Credential profile to inspect (see `vp profile list`)"),
    ] = None,
) -> None:
    """Inspect Claude Code credential state for diagnosing auth/refresh issues."""
    try:
        active_profile = resolve_profile(profile, get_config())
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    cfg_dir = agent_config_dir("claude", active_profile)
    console.print(f"[bold]Claude config dir:[/bold] {cfg_dir} (profile: {active_profile})")

    if not cfg_dir.exists():
        error(f"Config dir does not exist: {cfg_dir}")
        raise typer.Exit(1)

    creds_path = cfg_dir / ".credentials.json"
    claude_json = cfg_dir / ".claude.json"
    creds_expired = False

    console.print()
    console.print("[bold].credentials.json[/bold]")
    if not creds_path.exists():
        warning(f"  missing: {creds_path}")
        warning("  → run `/login` inside the container to create credentials")
    else:
        console.print(f"  path:       {creds_path}")
        console.print(f"  ownership:  {_file_ownership(creds_path)}")
        console.print(f"  modified:   {_format_mtime(creds_path)}")

        try:
            data: dict[str, Any] = json.loads(creds_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            error(f"  could not parse credentials: {exc}")
            raise typer.Exit(1) from exc

        oauth = data.get("claudeAiOauth") or {}
        if not oauth:
            warning("  no 'claudeAiOauth' block — file may use a different auth scheme")
        else:
            access = oauth.get("accessToken")
            refresh = oauth.get("refreshToken")
            expires_at = oauth.get("expiresAt")
            scopes = oauth.get("scopes") or oauth.get("scope")
            subscription = oauth.get("subscriptionType") or oauth.get("subscription")

            console.print(f"  accessToken:   {'present' if access else 'MISSING'}")
            console.print(f"  refreshToken:  {'present' if refresh else 'MISSING'}")
            if scopes:
                console.print(f"  scopes:        {scopes}")
            if subscription:
                console.print(f"  subscription:  {subscription}")

            if isinstance(expires_at, (int, float)):
                pretty, creds_expired = _format_expiry(int(expires_at))
                label = "[red]" if creds_expired else "[green]"
                console.print(f"  expiresAt:     {label}{pretty}[/]")
            else:
                warning("  expiresAt missing or not numeric")

            if not refresh:
                warning(
                    "  → no refreshToken present; Claude Code cannot rotate this "
                    "session and will require re-login after expiry",
                )

    console.print()
    console.print("[bold].claude.json[/bold]")
    if claude_json.exists():
        console.print(f"  ownership:  {_file_ownership(claude_json)}")
        console.print(f"  modified:   {_format_mtime(claude_json)}")
    else:
        console.print("  not present")

    console.print()
    console.print("[bold]Stored long-lived token[/bold]")
    stored_path = cfg_dir / "oauth-token"
    stored_token_present = False
    if stored_path.exists():
        try:
            stored_value = stored_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            warning(f"  could not read: {exc}")
            stored_value = ""
        if stored_value:
            stored_token_present = True
            console.print(f"  path:       {stored_path}")
            console.print(f"  ownership:  {_file_ownership(stored_path)}")
            console.print(f"  modified:   {_format_mtime(stored_path)}")
            console.print(f"  length:     {len(stored_value)} chars")
        else:
            console.print(f"  {stored_path} is empty")
    else:
        console.print("  not present — run `vp run claude setup-token` to create one")

    console.print()
    console.print("[bold]Host environment overrides[/bold]")
    found_any = False
    for key in (
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
    ):
        value = os.environ.get(key)
        if value:
            found_any = True
            masked = f"set (len={len(value)})" if "KEY" in key or "TOKEN" in key else value
            console.print(f"  {key}: {masked}")
    if not found_any:
        console.print("  none set on host")
    console.print(
        "  [dim]note: these are host-side; the container sees its own env.[/dim]",
    )

    console.print()
    console.print("[bold]Effective auth mode on next `vp run claude`[/bold]")
    if os.environ.get("ANTHROPIC_API_KEY"):
        console.print("  [green]ANTHROPIC_API_KEY[/green] (passed from host env)")
    elif os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        console.print("  [green]CLAUDE_CODE_OAUTH_TOKEN[/green] (passed from host env)")
    elif stored_token_present:
        console.print("  [green]stored long-lived token[/green] (no refresh needed)")
    elif creds_path.exists():
        console.print(
            "  [yellow]OAuth credentials.json[/yellow] "
            "(subject to the known refresh bug — may require /login when expired)",
        )
    else:
        console.print(
            "  [red]no auth[/red] — run `vp run claude` and `/login`, "
            "or `vp run claude setup-token`",
        )

    console.print()
    console.print("[bold]Tips[/bold]")
    console.print(
        "  • If `modified` on .credentials.json never updates past the original /login time,",
    )
    console.print("    the token is not being rotated. Re-run with:")
    console.print(
        "      [cyan]vp run claude -e ANTHROPIC_LOG=debug -e DEBUG=1[/cyan]",
    )
    console.print(
        "    and look for [dim][API:auth][/dim] entries near/after expiry to confirm.",
    )
    console.print(
        "  • For headless/CI, consider `claude setup-token` + "
        "`-e CLAUDE_CODE_OAUTH_TOKEN=...` to bypass refresh entirely.",
    )

    # Exit 2 only if credentials.json is expired AND nothing else would auth:
    # no env override, no stored token. If a stored token is present, the
    # expired OAuth file doesn't matter for the next run.
    effective_auth_broken = (
        creds_expired
        and not stored_token_present
        and not os.environ.get("ANTHROPIC_API_KEY")
        and not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    )
    if effective_auth_broken:
        raise typer.Exit(2)

    success("doctor check complete")


def _elf_linkage(path: Path) -> str:
    """Describe an executable: ELF interpreter (dynamic), static, or script."""
    import struct

    try:
        data = path.read_bytes()
    except OSError as exc:
        return f"unreadable ({exc})"
    if data[:2] == b"#!":
        newline = data.find(b"\n")
        shebang = (data[2:newline] if newline != -1 else data[2:]).decode(errors="replace").strip()
        return f"script: {shebang}"
    if data[:4] != b"\x7fELF":
        return "not an ELF executable"
    if len(data) < 0x40:
        return "truncated ELF header"
    is64 = data[4] == 2
    fmt, phoff_off, phentsize_off, phnum_off = (
        ("<Q", 0x20, 0x36, 0x38) if is64 else ("<I", 0x1C, 0x2A, 0x2C)
    )
    try:
        (phoff,) = struct.unpack_from(fmt, data, phoff_off)
        (phentsize,) = struct.unpack_from("<H", data, phentsize_off)
        (phnum,) = struct.unpack_from("<H", data, phnum_off)
        for i in range(phnum):
            base = phoff + i * phentsize
            (p_type,) = struct.unpack_from("<I", data, base)
            if p_type == 3:  # PT_INTERP
                if is64:
                    (offset,) = struct.unpack_from("<Q", data, base + 0x08)
                    (size,) = struct.unpack_from("<Q", data, base + 0x20)
                else:
                    (offset,) = struct.unpack_from("<I", data, base + 0x04)
                    (size,) = struct.unpack_from("<I", data, base + 0x10)
                interp = data[offset : offset + size].rstrip(b"\x00").decode(errors="replace")
                return f"dynamic, needs {interp}"
    except struct.error as exc:
        return f"malformed ELF ({exc})"
    return "static"


def _engine_mounts_host_sockets() -> bool:
    """True when the container engine can bind-mount a host unix socket.

    Never raises: an unreachable engine returns True so the probe below reports
    the real error instead of a misleading capability skip.
    """
    try:
        from vibepod.core.docker import DockerManager

        return DockerManager().supports_host_socket_mounts()
    except Exception:  # noqa: BLE001 - diagnostics must not abort on a dead engine
        return True


def _herdr_log_relpath(agent: str) -> str | None:
    """Config-dir-relative path of the hook trace log for sh-hook agents."""
    return {
        "claude": "herdr-hook.log",
        "codex": ".codex/herdr-hook.log",
        "copilot": ".copilot/herdr-hook.log",
    }.get(agent)


def _herdr_registration(agent: str, cfg_dir: Path) -> str:
    """How the agent is wired to report Herdr state, as a table cell."""
    from vibepod.core import herdr as herdr_core

    if agent == "claude":
        settings = cfg_dir / "settings.json"
        ok = settings.is_file() and "herdr-agent-state.sh" in settings.read_text(
            encoding="utf-8",
            errors="replace",
        )
        return "settings.json" if ok else "MISSING"
    if agent == "codex":
        return _codex_registration(cfg_dir, herdr_core.CODEX_HOOK_COMMAND)
    return "auto"


def _codex_registration(cfg_dir: Path, command: str) -> str:
    """Render a Codex lifecycle-hook inspection as a diagnostic label."""
    from vibepod.core import codex_hooks

    status = codex_hooks.registration_status(cfg_dir, command)
    return {
        "missing": "MISSING hooks.json",
        "malformed": "INVALID hooks.json",
        "handler-absent": "MISSING handler",
        "registered": "hooks.json",
    }[status]


def _herdr_agent_summary(profile: str) -> None:
    """One line per supported agent: integration, injection, registration, activity."""
    from rich.table import Table

    from vibepod.constants import SUPPORTED_AGENTS
    from vibepod.core import herdr as herdr_core
    from vibepod.core.config import get_config

    config = get_config()
    herdr_cfg = config.get("herdr")
    custom = (herdr_cfg or {}).get("integrations", {}) if isinstance(herdr_cfg, dict) else {}

    table = Table(title="herdr integration per agent")
    for column in ("agent", "integration", "injected", "registration", "last activity"):
        table.add_column(column)

    for name in SUPPORTED_AGENTS:
        builtin = herdr_core.BUILTIN_INTEGRATIONS.get(name, [])
        custom_entries = custom.get(name) or []
        if builtin and custom_entries:
            integration = f"built-in +{len(custom_entries)} custom"
        elif builtin:
            integration = "built-in"
        elif custom_entries:
            integration = f"custom ({len(custom_entries)})"
        else:
            integration = "none"

        cfg_dir = agent_config_dir(name, profile)
        dests = [dest for _, dest in builtin] + [
            str(entry.get("dest")) for entry in custom_entries if isinstance(entry, dict)
        ]
        if not dests:
            injected = "n.a."
        else:
            present = sum(1 for dest in dests if (cfg_dir / dest).is_file())
            injected = "yes" if present == len(dests) else f"{present}/{len(dests)}"

        registration = _herdr_registration(name, cfg_dir) if dests else "-"

        activity = "-"
        log_rel = _herdr_log_relpath(name)
        if log_rel and (cfg_dir / log_rel).is_file():
            lines = (cfg_dir / log_rel).read_text(encoding="utf-8", errors="replace").splitlines()
            if lines:
                activity = lines[-1][:70]

        table.add_row(name, integration, injected, registration, activity)

    console.print(table)


@app.command("herdr")
def herdr_doctor(
    agent: Annotated[
        str | None,
        typer.Argument(help="Agent to inspect in depth; omit for an all-agents summary"),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Credential profile to inspect (see `vp profile list`)"),
    ] = None,
) -> None:
    """Diagnose herdr terminal-multiplexer wiring end to end.

    Run this INSIDE a herdr pane. Without an agent: passive summary of every
    agent's integration state. With an agent: checks pane env, socket,
    binary, the injected integration files, the hook trace log, performs a live
    host-side state report, and (when Docker is available) reproduces the
    exact in-container herdr call.
    """
    import subprocess

    from vibepod.constants import SUPPORTED_AGENTS
    from vibepod.core import herdr as herdr_core
    from vibepod.core.agents import effective_agent_image, get_agent_spec, resolve_agent_name
    from vibepod.core.config import get_config
    from vibepod.core.launch import host_user as _host_user

    if agent is not None:
        resolved = resolve_agent_name(agent)
        if resolved is None:
            error(f"Unknown agent '{agent}'. Supported: {', '.join(SUPPORTED_AGENTS)}")
            raise typer.Exit(1)
        agent = resolved

    try:
        active_profile = resolve_profile(profile, get_config())
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    failures = 0

    console.print("[bold]Pane environment[/bold]")
    for key in ("HERDR_ENV", "HERDR_PANE_ID", "HERDR_TAB_ID", "HERDR_WORKSPACE_ID"):
        value = os.environ.get(key)
        if value:
            console.print(f"  {key}: {value}")
        else:
            warning(f"  {key}: MISSING")
            if key in ("HERDR_ENV", "HERDR_PANE_ID"):
                failures += 1
    if os.environ.get("HERDR_ENV") != "1":
        warning("  → not inside a herdr pane; run `vp doctor herdr` from a pane")

    console.print()
    console.print("[bold]Socket[/bold]")
    sock = herdr_core.resolve_socket()
    if sock is None:
        error("  no herdr socket found (HERDR_SOCKET_PATH / ~/.config/herdr/herdr.sock)")
        failures += 1
    else:
        console.print(f"  path:      {sock}")
        console.print(f"  ownership: {_file_ownership(sock)}")

    console.print()
    console.print("[bold]Binary[/bold]")
    binary = herdr_core.resolve_binary()
    if binary is None:
        # not fatal: state reporting also works over the socket alone
        warning("  no herdr binary (HERDR_BIN_PATH unset and `herdr` not on PATH)")
    else:
        console.print(f"  path: {binary}")
        console.print(f"  linkage: {_elf_linkage(binary)}")
        try:
            proc = subprocess.run(
                [str(binary), "--version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            out = (proc.stdout or proc.stderr).strip()
            console.print(f"  version: rc={proc.returncode} {out}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            error(f"  could not execute binary: {exc}")
            failures += 1

    if agent is None:
        console.print()
        _herdr_agent_summary(active_profile)
        if failures:
            error(f"{failures} problem(s) found")
            raise typer.Exit(1)
        console.print()
        console.print("Deep-dive one agent with `vp doctor herdr <agent>`")
        return

    pane = os.environ.get("HERDR_PANE_ID", "")
    if binary is not None and pane:
        console.print()
        console.print("[bold]Host-side live report[/bold] (watch the sidebar)")
        cmd = [
            str(binary),
            "pane",
            "report-agent",
            pane,
            "--source",
            "vibepod:doctor",
            "--agent",
            agent,
            "--state",
            "working",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            out = (proc.stdout + proc.stderr).strip()
            status = success if proc.returncode == 0 else error
            status(f"  report-agent rc={proc.returncode}{' ' + out if out else ''}")
            if proc.returncode != 0:
                failures += 1
        except (OSError, subprocess.TimeoutExpired) as exc:
            error(f"  report failed: {exc}")
            failures += 1
        for probe in (["agent", "list"], ["pane", "get", pane]):
            try:
                proc = subprocess.run(
                    [str(binary), *probe],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                out = (proc.stdout + proc.stderr).strip()
                console.print(f"  herdr {' '.join(probe)} (rc={proc.returncode}):")
                for line in out.splitlines()[:15]:
                    console.print(f"    {line}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                warning(f"  herdr {' '.join(probe)} failed: {exc}")

    console.print()
    console.print(f"[bold]Injected files ({agent})[/bold]")
    cfg_dir = agent_config_dir(agent, active_profile)
    # On VM-backed engines (any engine off Linux) vp run intentionally never injects
    # these hooks, so a missing file is not a failure there. Compute once and
    # reuse for the container probe below (never raises; a dead engine reads as
    # "supported" so the real connection error is reported instead).
    socket_supported = _engine_mounts_host_sockets()
    entries = herdr_core.BUILTIN_INTEGRATIONS.get(agent, [])
    if not entries:
        console.print("  (no built-in integration for this agent)")
    for _resource, dest in entries:
        target = cfg_dir / dest
        if not target.is_file():
            if socket_supported:
                warning(f"  missing: {target} — run `vp run {agent}` inside a pane to inject")
                failures += 1
            else:
                info(
                    f"  {target} absent (expected: this engine can't mount the herdr "
                    "socket, so hooks are never injected)",
                )
        else:
            exec_ok = os.access(target, os.X_OK) if dest.endswith(".sh") else True
            console.print(f"  {target} ({'executable' if exec_ok else 'NOT EXECUTABLE'})")
            if not exec_ok:
                failures += 1
    if agent == "claude":
        settings = cfg_dir / "settings.json"
        registered = settings.is_file() and "herdr-agent-state.sh" in settings.read_text(
            encoding="utf-8",
            errors="replace",
        )
        if registered:
            console.print("  settings.json hooks: registered")
        elif socket_supported:
            warning("  settings.json hooks: NOT REGISTERED")
            failures += 1
        else:
            info("  settings.json hooks: not registered (engine can't mount the herdr socket)")
    if agent == "codex":
        registration = _herdr_registration(agent, cfg_dir)
        registered = registration == "hooks.json"
        if registered:
            console.print(f"  lifecycle registration: {registration}")
        elif socket_supported:
            warning(f"  lifecycle registration: {registration}")
            failures += 1
        else:
            info(
                f"  lifecycle registration: {registration} (engine can't mount the herdr socket)",
            )

    log_dirs = {"claude": "", "codex": ".codex", "copilot": ".copilot"}
    if agent in log_dirs:
        log_path = (
            cfg_dir / log_dirs[agent] / "herdr-hook.log"
            if log_dirs[agent]
            else cfg_dir / "herdr-hook.log"
        )
        console.print()
        console.print("[bold]Hook trace log[/bold]")
        if not log_path.is_file():
            warning(f"  {log_path} missing — hooks never fired in the container")
        else:
            console.print(f"  {log_path} (last 10 lines):")
            for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-10:]:
                console.print(f"    {line}")

    console.print()
    console.print("[bold]Container-side probe[/bold]")
    volumes, env = herdr_core.herdr_volumes_and_env()
    #: hook script dest + payload + shell line per sh-hook agent; the probe
    #: replays the exact in-container call path the agent itself would take.
    probe_payloads = {
        "claude": '{"hook_event_name":"Stop"}',
        "codex": '{"hook_event_name":"Stop","session_id":"doctor"}',
        "copilot": '{"type":"stop"}',
    }
    probe_reported = False
    if not volumes or not pane or agent not in probe_payloads:
        warning("  skipped (needs socket + pane env; sh-hook agents only)")
    elif not socket_supported:
        warning(
            "  skipped: this container engine cannot bind-mount the herdr socket "
            "(off Linux the engine runs in a VM that cannot share host sockets); "
            "vp run reports pane identity from the host instead, without live agent state",
        )
    else:
        manager = None
        image = None
        binds: dict[str, dict[str, str]] = {}
        try:
            from vibepod.core.docker import DockerManager, bind_mode, report_selinux_relabel

            manager = DockerManager()
            config = get_config()
            image = effective_agent_image(agent, config)
            spec = get_agent_spec(agent)
            binds = {host: {"bind": dest, "mode": mode} for host, dest, mode in volumes}
            binds[str(cfg_dir)] = {"bind": spec.config_mount_path, "mode": bind_mode(cfg_dir)}
            report_selinux_relabel()
            container_env = {
                **spec.extra_env,
                **env,
                **{
                    k: os.environ[k]
                    for k in ("HERDR_TAB_ID", "HERDR_WORKSPACE_ID")
                    if k in os.environ
                },
            }
            hook_dest = herdr_core.BUILTIN_INTEGRATIONS[agent][0][1]
            hook_path = f"{spec.config_mount_path}/{hook_dest}"
            payload = probe_payloads[agent]
            shell_line = f"printf '%s' '{payload}' | {hook_path}"
            output = manager.client.containers.run(
                image,
                entrypoint=["/bin/sh"],
                command=["-c", shell_line],
                volumes=binds,
                environment=container_env,
                user=_host_user(),
                network_mode="none",
                remove=True,
                stdout=True,
                stderr=True,
            )
            probe_reported = True
            text = (
                output.decode("utf-8", errors="replace").strip()
                if isinstance(output, bytes)
                else str(output).strip()
            )
            detail = f": {text}" if text else ""
            success(f"  in-container hook run finished{detail}")
            log_dir = {"claude": "", "codex": ".codex", "copilot": ".copilot"}[agent]
            probe_log = (
                cfg_dir / log_dir / "herdr-hook.log" if log_dir else cfg_dir / "herdr-hook.log"
            )
            if probe_log.is_file():
                lines = probe_log.read_text(encoding="utf-8", errors="replace").splitlines()
                console.print("  probe trace (newest log lines):")
                for line in lines[-2:]:
                    console.print(f"    {line}")
        except Exception as exc:  # noqa: BLE001 - diagnostic probe reports any failure verbatim
            error(f"  in-container probe failed: {exc}")
            failures += 1
            if manager is not None and image is not None:
                try:
                    inventory = manager.client.containers.run(
                        image,
                        entrypoint=["/bin/sh"],
                        command=[
                            "-c",
                            "ls -la /usr/local/bin/herdr 2>&1; "
                            "ls /lib64/ld-linux-* /lib/ld-linux-* /lib/ld-musl-* 2>&1; "
                            "command -v node ldd 2>&1",
                        ],
                        volumes=binds,
                        network_mode="none",
                        remove=True,
                        stdout=True,
                        stderr=True,
                    )
                    console.print("  image inventory (mounted file, loaders, node):")
                    text = (
                        inventory.decode("utf-8", errors="replace")
                        if isinstance(inventory, bytes)
                        else str(inventory)
                    )
                    for line in text.strip().splitlines():
                        console.print(f"    {line}")
                except Exception as inv_exc:  # noqa: BLE001
                    warning(f"  image inventory failed: {inv_exc}")

    if pane:
        console.print()
        sources = ["vibepod:doctor"]
        if probe_reported:
            # the container probe replays the real hook, which reports with
            # source "vibepod"; only then may doctor release that source
            sources.append("vibepod")
        released = []
        for source in sources:
            # legacy vp:-label too: older injected scripts reported it as the id
            for label in (agent, herdr_core.agent_label(agent)):
                if herdr_core.release_agent(agent, pane=pane, source=source, label=label):
                    released.append(f"{source}/{label}")
        if released:
            console.print(f"Released doctor-reported agent state ({', '.join(released)})")

    console.print()
    if failures:
        error(f"{failures} problem(s) found")
        raise typer.Exit(1)
    success(
        "herdr wiring looks healthy — if the sidebar stays empty, the reports reach "
        "herdr but it does not surface them; check `herdr agent list` output above",
    )


def _dash_agent_summary(profile: str, config: dict[str, Any]) -> None:
    """One line per supported agent: integration, injection, registration, activity."""
    from rich.table import Table

    from vibepod.constants import SUPPORTED_AGENTS
    from vibepod.core import dash as dash_core

    dash_cfg = config.get("dash")
    custom = (dash_cfg or {}).get("integrations", {}) if isinstance(dash_cfg, dict) else {}

    table = Table(title="dash integration per agent")
    for column in ("agent", "integration", "injected", "registration", "last activity"):
        table.add_column(column)

    for name in SUPPORTED_AGENTS:
        builtin = dash_core.BUILTIN_INTEGRATIONS.get(name, [])
        custom_entries = custom.get(name) or []
        if builtin and custom_entries:
            integration = f"built-in +{len(custom_entries)} custom"
        elif builtin:
            integration = "built-in"
        elif custom_entries:
            integration = f"custom ({len(custom_entries)})"
        else:
            # Still visible on the board: `vp run` reports start and stop itself.
            integration = "start/stop only"

        cfg_dir = agent_config_dir(name, profile)
        dests = [dest for _, dest in builtin] + [
            str(entry.get("dest")) for entry in custom_entries if isinstance(entry, dict)
        ]
        if not dests:
            injected = "n.a."
        else:
            present = sum(1 for dest in dests if (cfg_dir / dest).is_file())
            injected = "yes" if present == len(dests) else f"{present}/{len(dests)}"

        registration = _dash_registration(name, cfg_dir) if dests else "-"

        activity = "-"
        log_path = cfg_dir / dash_core.HOOK_LOG_NAME
        if log_path.is_file():
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if lines:
                activity = lines[-1][:70]

        table.add_row(name, integration, injected, registration, activity)

    console.print(table)


def _dash_registration(agent: str, cfg_dir: Path) -> str:
    """How the agent is wired to call the hook, as a table cell."""
    from vibepod.core import dash as dash_core

    marker = "dash-agent-state.sh"
    if agent == "claude":
        settings = cfg_dir / "settings.json"
        ok = settings.is_file() and marker in settings.read_text(
            encoding="utf-8",
            errors="replace",
        )
        return "settings.json" if ok else "MISSING"
    if agent == "codex":
        return _codex_registration(cfg_dir, dash_core.CODEX_HOOK_COMMAND)
    return "auto"


def _dash_reachable(url: str) -> tuple[bool, str, bool]:
    """GET {url}/healthz; (ok, detail, hostname-does-not-resolve)."""
    import http.client
    import urllib.error
    import urllib.request

    from vibepod.core import dash as dash_core

    try:
        with urllib.request.urlopen(f"{url}/healthz", timeout=5) as response:
            body = response.read(200).decode("utf-8", errors="replace").strip()
            return True, f"HTTP {response.status} {body}", False
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}", False
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc), dash_core.is_name_resolution_error(exc)
    except (http.client.HTTPException, ValueError) as exc:
        return False, f"{type(exc).__name__}: {exc}", False


@app.command("dash")
def dash_doctor(
    agent: Annotated[
        str | None,
        typer.Argument(help="Agent to inspect in depth; omit for an all-agents summary"),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Credential profile to inspect (see `vp profile list`)"),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option("-w", "--workspace", help="Workspace the probe reports for"),
    ] = Path("."),
) -> None:
    """Diagnose VibePod Dash reporting end to end.

    Without an agent: resolved configuration, a reachability check and a
    per-agent summary. With an agent: the injected files, their registration,
    the hook trace log, a live host-side report and — when a container runtime
    is available — the exact in-container hook call, which is what proves the
    dashboard URL is reachable from inside the container.
    """
    from vibepod.constants import SUPPORTED_AGENTS
    from vibepod.core import dash as dash_core
    from vibepod.core.agents import effective_agent_image, get_agent_spec, resolve_agent_name
    from vibepod.core.config import get_config
    from vibepod.core.launch import host_user as _host_user

    if agent is not None:
        resolved = resolve_agent_name(agent)
        if resolved is None:
            error(f"Unknown agent '{agent}'. Supported: {', '.join(SUPPORTED_AGENTS)}")
            raise typer.Exit(1)
        agent = resolved

    config = get_config()
    try:
        active_profile = resolve_profile(profile, config)
    except ValueError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc

    workspace_path = workspace.expanduser().resolve()
    failures = 0

    console.print("[bold]Configuration[/bold]")
    if not dash_core.dash_enabled(config):
        warning("  disabled by config (dash: false)")
    url = dash_core.resolve_url(config)
    if url is None:
        error("  no dashboard URL (set VPDASH_URL or dash.url in the config)")
        console.print("  see https://github.com/VibePod/vibepod-dash to run one")
        raise typer.Exit(1)
    host_url = dash_core.usable_host_url(url)
    console.print(f"  configured:    {url}")
    if host_url != url:
        console.print(f"  host URL:      {host_url} (fell back: '{url}' is container-only)")
    else:
        console.print(f"  host URL:      {host_url}")
    console.print(f"  container URL: {dash_core.resolve_container_url(config, url)}")
    console.print(f"  token:         {'set' if dash_core.resolve_token(config) else 'not set'}")

    console.print()
    console.print("[bold]Reachability from this host[/bold]")
    ok, detail, unresolvable = _dash_reachable(host_url)
    if ok:
        success(f"  {detail}")
    else:
        error(f"  {detail}")
        if unresolvable:
            warning(
                "  → this looks like a container-network name. dash.url is the URL the "
                "CLI itself posts to; put the container-side name in dash.container_url.",
            )
        failures += 1

    if agent is None:
        console.print()
        _dash_agent_summary(active_profile, config)
        console.print()
        if failures:
            error(f"{failures} problem(s) found")
            raise typer.Exit(1)
        console.print("Deep-dive one agent with `vp doctor dash <agent>`")
        return

    # A fixed run id: repeated probes land on one card instead of a new one each.
    target = dash_core.make_target(agent, workspace_path, config, run_id="doctor")
    assert target is not None  # a URL was resolved above
    cfg_dir = agent_config_dir(agent, active_profile)
    spec = get_agent_spec(agent)

    console.print()
    console.print(f"[bold]Injected files[/bold] ({cfg_dir})")
    entries = dash_core.BUILTIN_INTEGRATIONS.get(agent, [])
    if not entries:
        warning(f"  no built-in hook for {agent}; it reports container start/stop only")
    for _, dest_rel in entries:
        dest = cfg_dir / dest_rel
        if dest.is_file():
            console.print(f"  {dest_rel}: {_format_mtime(dest)}")
        else:
            warning(f"  {dest_rel}: MISSING (run `vp run {agent}` once to inject it)")

    if entries:
        console.print()
        console.print("[bold]Registration[/bold]")
        console.print(f"  {_dash_registration(agent, cfg_dir)}")

    console.print()
    console.print("[bold]Hook trace log[/bold]")
    log_path = cfg_dir / dash_core.HOOK_LOG_NAME
    if not log_path.is_file():
        warning(f"  {log_path} missing — hooks never fired in the container")
    else:
        console.print(f"  {log_path} (last 10 lines):")
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-10:]:
            console.print(f"    {line}")

    console.print()
    console.print("[bold]Host-side live report[/bold] (watch the board)")
    if dash_core.report(
        target,
        "idle",
        event="doctor",
        message="probe from vp doctor dash",
        cwd=workspace_path,
    ):
        success(f"  reported '{target.name}' as idle")
    else:
        failures += 1

    console.print()
    console.print("[bold]Container-side probe[/bold]")
    #: hook payload per sh-hook agent; the probe replays the exact call the
    #: agent itself would make, which is what exercises the container URL.
    probe_payloads = {
        "claude": '{"hook_event_name":"Stop"}',
        "codex": '{"hook_event_name":"Stop","session_id":"doctor"}',
        "copilot": '{"type":"stop"}',
    }
    if agent not in probe_payloads:
        warning("  skipped (sh-hook agents only)")
    else:
        try:
            from vibepod.core.docker import DockerManager

            manager = DockerManager()
            image = effective_agent_image(agent, config)
            # The probe must sit on the network a real run uses: a
            # container_url like http://vibepod-dash:8765 only resolves there.
            network_name = str(config.get("network", "vibepod-network"))
            manager.ensure_network(network_name)
            hook_dest = dash_core.BUILTIN_INTEGRATIONS[agent][1][1]
            hook_path = f"{spec.config_mount_path}/{hook_dest}"
            payload = probe_payloads[agent]
            shell_line = f"printf '%s' '{payload}' | {hook_path}"
            output = manager.client.containers.run(
                image,
                entrypoint=["/bin/sh"],
                command=["-c", f"{shell_line}; echo rc=$?"],
                volumes={str(cfg_dir): {"bind": spec.config_mount_path, "mode": "rw"}},
                environment={
                    **spec.extra_env,
                    **dash_core.container_env(target, spec.config_mount_path),
                },
                user=_host_user(),
                network=network_name,
                extra_hosts={"host.docker.internal": "host-gateway"},
                remove=True,
                stdout=True,
                stderr=True,
            )
            text = output.decode("utf-8", errors="replace").strip()
            console.print(f"  {text or '(no output)'}")
            console.print("  (check the log above for the reporter's own trace line)")
        except Exception as exc:  # noqa: BLE001 - the probe is best-effort
            warning(f"  skipped: {exc}")

    console.print()
    if failures:
        error(f"{failures} problem(s) found")
        raise typer.Exit(1)
    success(
        "dash wiring looks healthy — if a card stays stale, the agent is not "
        "firing hooks; check the trace log above",
    )
