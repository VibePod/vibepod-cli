"""Main Typer application for VibePod."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from vibepod.commands import (
    attach,
    board,
    config,
    doctor,
    import_cmd,
    list_cmd,
    logs,
    profile,
    provider,
    proxy,
    run,
    skills,
    stop,
    task,
    update,
)
from vibepod.compat import install_python314_http_client_flush_patch
from vibepod.constants import AGENT_SHORTCUTS, LEGACY_AGENT_IDS, SUPPORTED_AGENTS

install_python314_http_client_flush_patch()

app = typer.Typer(
    name="vp",
    help="VibePod - One CLI for all AI coding agents",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _context_args(ctx: typer.Context) -> list[str]:
    return list(ctx.args) if ctx.args else []


def run_command(
    ctx: typer.Context,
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
    provider_names: Annotated[
        list[str] | None,
        typer.Option("--provider", help="Temporarily use a global provider"),
    ] = None,
    remote_control: Annotated[
        bool,
        typer.Option(
            "--remote-control",
            help="Codex: control this session from the ChatGPT app (experimental)",
        ),
    ] = False,
    pair: Annotated[
        bool,
        typer.Option(
            "--pair",
            help="Codex: also print a code to pair a new phone (implies --remote-control)",
        ),
    ] = False,
) -> None:
    """Start an agent container."""
    run.run(
        agent=agent,
        workspace=workspace,
        pull=pull,
        no_overlay=no_overlay,
        rebuild_overlay=rebuild_overlay,
        no_herdr=no_herdr,
        detach=detach,
        env=env,
        publish=publish,
        volume=volume,
        name=name,
        network=network,
        paste_images=paste_images,
        ikwid=ikwid,
        acp=acp,
        profile=profile,
        workspace_system_path=workspace_system_path,
        strict_network=strict_network,
        provider_names=provider_names,
        remote_control=remote_control,
        pair=pair,
        passthrough_args=_context_args(ctx),
    )


app.command(
    name="run",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)(run_command)
app.command(name="import")(import_cmd.import_config)
app.command(name="stop")(stop.stop)
app.command(name="attach")(attach.attach)
app.command(name="list")(list_cmd.list_agents)
app.command(name="version")(update.version)

app.add_typer(logs.app, name="logs")
app.add_typer(config.app, name="config")
app.add_typer(profile.app, name="profile")
app.add_typer(provider.app, name="provider")
app.add_typer(proxy.app, name="proxy")
app.add_typer(doctor.app, name="doctor")
app.add_typer(skills.app, name="skills")
app.add_typer(task.app, name="task")
app.add_typer(board.app, name="board")


def _register_run_alias(command_name: str, agent_name: str) -> None:
    def _alias(
        ctx: typer.Context,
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
            typer.Option(
                "--network",
                help="Additional Docker network to connect the container to",
            ),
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
                help="Also mount the workspace at its absolute host path "
                "(/workspace stays mounted)",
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
        provider_names: Annotated[
            list[str] | None,
            typer.Option("--provider", help="Temporarily use a global provider"),
        ] = None,
        remote_control: Annotated[
            bool,
            typer.Option(
                "--remote-control",
                help="Codex: control this session from the ChatGPT app (experimental)",
            ),
        ] = False,
        pair: Annotated[
            bool,
            typer.Option(
                "--pair",
                help="Codex: also print a code to pair a new phone (implies --remote-control)",
            ),
        ] = False,
    ) -> None:
        run.run(
            agent=agent_name,
            workspace=workspace,
            pull=pull,
            no_overlay=no_overlay,
            rebuild_overlay=rebuild_overlay,
            no_herdr=no_herdr,
            detach=detach,
            env=env,
            publish=publish,
            volume=volume,
            name=name,
            network=network,
            paste_images=paste_images,
            ikwid=ikwid,
            acp=acp,
            profile=profile,
            workspace_system_path=workspace_system_path,
            strict_network=strict_network,
            provider_names=provider_names,
            remote_control=remote_control,
            pair=pair,
            passthrough_args=_context_args(ctx),
        )

    _alias.__name__ = f"alias_{command_name}"
    _alias.__doc__ = f"Alias for `vp run {agent_name}`."
    app.command(
        command_name,
        hidden=True,
        context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    )(_alias)


@app.command("ui", hidden=True)
def alias_ui() -> None:
    """Alias for `vp logs start`."""
    logs.logs_start()


for shortcut, agent in AGENT_SHORTCUTS.items():
    _register_run_alias(shortcut, agent)

for agent in SUPPORTED_AGENTS:
    _register_run_alias(agent, agent)

# Former agent ids keep their top-level command so existing scripts still work.
for legacy, agent in LEGACY_AGENT_IDS.items():
    _register_run_alias(legacy, agent)


def main() -> None:
    """CLI entrypoint."""
    app()


if __name__ == "__main__":
    main()
