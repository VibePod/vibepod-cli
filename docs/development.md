# Development

This page covers local setup and common commands for contributing to VibePod.
To add support for a new agent, see [Adding an agent](adding-an-agent.md).

## Prerequisites

- Python 3.10+
- Docker (running)

## Install development dependencies

Clone the repository, then install in editable mode with development and docs extras:

```bash
pip install -e ".[dev,docs]"
```

## Run tests and checks

```bash
pytest
ruff check .
mypy src
```

`pytest -m integration` runs the tests that need a container runtime (Docker,
or Podman through `DOCKER_HOST`); CI runs them on both. They include an
isolation probe (`tests/integration/test_isolation_probe.py`) that starts a
container the way `vp run` starts an agent and checks from inside what it can
see and reach. It checks that only the workspace and config dir come from the
host, that no container engine socket is mounted, that the host's environment
doesn't leak in, and that strict network mode leaves no direct way out. A change
that moves one of these boundaries fails there with a message naming it.

## Work on documentation

Serve docs locally with live reload:

```bash
mkdocs serve
```

Build the static docs site:

```bash
mkdocs build
```
