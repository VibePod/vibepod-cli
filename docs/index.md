# VibePod

**One CLI for all AI coding agents — running in Docker or Podman containers.**

VibePod (`vp`) lets you run any supported AI coding agent in an isolated Docker or Podman container, pointed at any workspace directory, with a single command. Agent credentials, config, and session logs are persisted across runs without touching your host environment.

## Why VibePod?

- **One tool, all agents** — switch between Claude, Gemini, Mistral Vibe, Codex, Pi, Agy, and more without juggling separate CLIs or global installs.
- **Isolated by default** — each agent runs in its own container. No global npm packages, no credential bleed between sessions.
- **Workspace-aware** — mount any directory as the workspace at runtime. Works with monorepos, multiple projects, and Docker Compose setups.
- **Built-in observability** — session logging and an HTTP proxy are included out of the box. Browse all agent traffic in Datasette at `localhost:8001`.

## Supported Agents

| Agent                      | Provider       | Shortcut |
| -------------------------- | -------------- | -------- |
| `claude`                   | Anthropic      | `vp c`   |
| `gemini`                   | Google         | `vp g`   |
| `opencode`                 | OpenAI         | `vp o`   |
| `vibe` (alias: `devstral`) | Mistral        | `vp d`   |
| `auggie`                   | Augment Code   | `vp a`   |
| `copilot`                  | GitHub         | `vp p`   |
| `codex`                    | OpenAI         | `vp x`   |
| `pi`                       | Earendil       | `vp pi`  |
| `agy` (Antigravity)        | Google         | `vp n`   |
| `tau`                      | Hugging Face   | `vp t`   |
| `jcode`                    | 1jehuang       | `vp j`   |
| `freebuff`                 | CodebuffAI     | `vp fb`  |
| `qwen`                     | Qwen (Alibaba) | `vp q`   |
| `dsh` (DeepSeek Harness)   | DeepSeek       | `vp ds`  |
| `hermes`   | Nous Research  | `vp h`   |
| `cline`    | Cline          | `vp cl`  |
| `junie`    | JetBrains      | `vp ju`  |
| `cursor`   | Anysphere      | `vp cu`  |
| `warp`     | Warp           | `vp w`   |

## Next Steps

- [**Quickstart**](quickstart.md) — install and run your first agent in two minutes.
- [**Snap distribution**](snap.md) — installation, permissions and publishing.
- [**Development**](development.md) — local setup, tests, and docs workflow.
- [**Agents**](agents/index.md) — per-agent setup and credential instructions.
- [**Importing an existing setup**](import.md) — bring a host Claude Code, opencode or Codex install into a profile.
- [**Configuration**](configuration.md) — full reference for global and project-level config.
- [**Model providers**](providers.md) — register a compatible hosted endpoint or local model server and route agents to it.
- [**External tools**](integrations.md) — run LiteLLM, Headroom, RTK or Graphify next to (or inside) your agents.
- [**Editor integration (ACP)**](acp.md) — run VibePod agents in ACP-capable editors (Zed & co.).
- [**CLI Reference**](cli-reference.md) — every command and flag.
