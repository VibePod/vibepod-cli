<p align="center">
  <img src="https://raw.githubusercontent.com/VibePod/vibepod-cli/main/docs/assets/icon.png" alt="VibePod icon" width="120" />
</p>

<h1 align="center">VibePod</h1>

<p align="center">
  <strong>Run coding agents in containers, and see what they send.</strong>
</p>

<p align="center">
  <a href="https://vibepod.dev/tutorials/getting-started/">Get started</a> ·
  <a href="https://vibepod.dev/docs/">Docs</a> ·
  <a href="https://vibepod.dev/news/">News</a>
</p>

<p align="center">
  <a href="https://pypi.org/project/vibepod/"><img alt="PyPI" src="https://img.shields.io/pypi/v/vibepod" /></a>
  <a href="https://github.com/VibePod/vibepod-cli/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/VibePod/vibepod-cli/actions/workflows/ci.yml/badge.svg" /></a>
  <img alt="License" src="https://img.shields.io/github/license/VibePod/vibepod-cli" />
</p>

A coding agent installed on your machine runs as you, so it can usually reach your whole home
directory. VibePod runs it in a Docker or Podman container instead, with the project you
choose mounted inside. A local proxy records the web requests it makes, so you can check
afterwards what it did.

```bash
pip install vibepod
cd ~/my-project
vp run claude
```

![VibePod dashboard showing token usage across agents](https://raw.githubusercontent.com/VibePod/vibepod-cli/main/docs/assets/dashboard.png)

## Quick start

You need Python 3.10 or newer, and Docker or Podman running.

**1. Install.** Pick one:

```bash
pip install vibepod
uv tool install vibepod
brew install vibepod/vibepod/vibepod
conda install -c conda-forge vibepod
pixi global install vibepod
```

**2. Run an agent in your project.**

```bash
cd ~/my-project
vp run claude
```

The first time, VibePod asks whether to allow this directory, downloads the agent's image,
and the agent asks you to log in. The login is kept for later runs. Quit with the agent's
own exit command.

**3. Look at what it did.**

```bash
vp logs start    # opens http://localhost:8001
vp logs stop
```

Already use Claude Code, OpenCode or Codex on this machine? `vp import` copies that setup
into VibePod. The [getting-started tutorial](https://vibepod.dev/tutorials/getting-started/)
walks through a full first session.

## Supported agents

Every agent starts the same way: `vp run <name>`.

| | | |
| --- | --- | --- |
| Claude Code `claude` | OpenAI Codex `codex` | Gemini CLI `gemini` |
| GitHub Copilot `copilot` | Cursor CLI `cursor` | OpenCode `opencode` |
| Mistral Vibe `vibe` | JetBrains Junie `junie` | Cline `cline` |
| Qwen Code `qwen` | Antigravity `agy` | Auggie `auggie` |
| Warp `warp` | Pi `pi` | Tau `tau` |
| Jcode `jcode` | Freebuff `freebuff` | DeepSeek Harness `dsh` |
| Hermes `hermes` (preview) | | |

Login notes and options for each one are in the
[agents guide](https://vibepod.dev/docs/agents/).

## What else it does

- **Skip permission prompts inside the container.** `vp run claude --ikwid` turns on the
  agent's own auto-approve mode, [where it has one](https://vibepod.dev/docs/agents/#ikwid-mode-ikwid).
- **Work from your editor.** `--acp` puts a containerized agent in the AI panel of
  [Zed, PyCharm or VS Code](https://vibepod.dev/docs/acp/).
- **Choose the model.** Send supported agents to
  [a local model server or another provider](https://vibepod.dev/docs/providers/).
- **Limit where agents connect.** [Allow or deny hosts](https://vibepod.dev/docs/configuration/#allowdeny-filtering)
  in the proxy.
- **Add your project's tools.** Commit an [overlay](https://vibepod.dev/docs/overlays/), and
  VibePod builds them into the agent's image.
- **Keep work and personal logins apart** with [profiles](https://vibepod.dev/docs/profiles/).
- **Share instructions between agents** with [skills](https://vibepod.dev/docs/skills/).

No config file is needed. When you want one,
[the configuration reference](https://vibepod.dev/docs/configuration/) covers every key.

## What the container protects, and what it doesn't

By default, an agent can't open files outside the project and its own config folder. These
limits still apply:

- **Your project is writable.** The agent can change or delete anything in it, including
  scripts and Git hooks that you later run yourself. Commit first, and review changes
  before you run them.
- **The agent can use the network.** Hosts are not restricted until you set a filter, and
  the filter only covers tools that use the proxy.
- **The agent holds its own login.** Anything running in its container can read that login.
- **Agent settings are shared between projects** that use the same profile.
- **The logs are sensitive.** They stay in `~/.config/vibepod` on your machine, but contain
  full requests, including access tokens, and what you type into sessions.
- **A container is not a virtual machine.** It shares the host's kernel.

## Contributing

Bug reports and ideas are welcome in
[issues](https://github.com/VibePod/vibepod-cli/issues). To work on the code, start with the
[development guide](https://vibepod.dev/docs/development/), or
[add an agent](https://vibepod.dev/docs/adding-an-agent/).

The agent images, proxy and dashboard live in
[their own repositories](https://github.com/VibePod).

## License

[MIT](https://github.com/VibePod/vibepod-cli/blob/main/LICENSE)
