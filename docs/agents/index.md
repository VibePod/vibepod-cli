# Agents

VibePod manages each agent as a Docker or Podman container. Credentials and config are persisted on your host — at `~/.config/vibepod/agents/<agent>/` for the `default` profile — and mounted into the container on every run, so you only need to authenticate once. To keep several credential sets per agent (subscription vs. API key vs. Ollama, stored under `~/.config/vibepod/profiles/<name>/`), see [Credential Profiles](../profiles.md). Already running an agent on your host? [`vp import`](../import.md) copies that setup into a profile; `vp import <agent> --help-agent` lists exactly what it takes.

## Supported Agents

| Agent | Provider | Shortcut | Image |
|-------|----------|----------|-------|
| `claude` | Anthropic | `vp c` | `vibepod/claude:latest` |
| `gemini` | Google | `vp g` | `vibepod/gemini:latest` |
| `opencode` | OpenAI | `vp o` | `vibepod/opencode:latest` |
| `vibe` (alias: `devstral`) | Mistral | `vp d` | `vibepod/devstral:latest` |
| `auggie` | Augment Code | `vp a` | `vibepod/auggie:latest` |
| `copilot` | GitHub | `vp p` | `vibepod/copilot:latest` |
| `codex` | OpenAI | `vp x` | `vibepod/codex:latest` |
| `pi` | Earendil | `vp pi` | `vibepod/pi:latest` |
| `agy` (Antigravity) | Google | `vp n` | `vibepod/agy:latest` |
| `tau` | Hugging Face | `vp t` | `vibepod/tau:latest` |
| `jcode` | 1jehuang | `vp j` | `vibepod/jcode:latest` |
| `freebuff` | CodebuffAI | `vp fb` | `vibepod/freebuff:latest` |
| `qwen` | Qwen (Alibaba) | `vp q` | `vibepod/qwen:latest` |
| `dsh` (DeepSeek Harness) | DeepSeek | `vp ds` | `vibepod/dsh:latest` |
| `hermes` | Nous Research | `vp h` | `vibepod/hermes:latest` |
| `cline` | Cline | `vp cl` | `vibepod/cline:latest` |
| `junie` | JetBrains | `vp ju` | `vibepod/junie:latest` |
| `cursor` | Anysphere | `vp cu` | `vibepod/cursor:latest` |
| `warp` | Warp | `vp w` | `vibepod/warp:latest` |
| `aider` | Aider AI | `vp ai` | `vibepod/aider:latest` |

Alias note: `vp run devstral` resolves to `vp run vibe`, `vp run qwen-cli`
resolves to `vp run qwen`, and `vp run deepseek` / `vp run deepseek-harness`
resolve to `vp run dsh`.

## DeepSeek Harness (`dsh`) — Web UI agent

dsh is Web-UI-first: `vp run dsh` starts the harness's browser UI and prints
its URL (default `http://127.0.0.1:3080`, published loopback-only on the
host). The terminal stays attached to the container logs; Ctrl+C stops it.
Sessions, profiles, plugins, and credentials persist in the agent config dir
(`~/.config/vibepod/agents/dsh/`, mounted as the container's home).

![DeepSeek Harness Web UI served by `vp run dsh`](../assets/dsh.png)

> **Developer preview:** upstream warns of compatibility-breaking changes.
> The default `vibepod/dsh` image pins an exact harness (npm) version — the
> `:latest` docker tag refers to the image build, not the harness inside.
> VibePod prints a preview notice on every run.

**First-run setup (one time):** the Web UI needs a workspace and a model
before the first session; both persist in the agent config dir.

1. Open the printed URL and click the workspace path in the top bar (or
   **Choose workspace**). Navigate to `/workspace` — the project mount — via
   the root breadcrumb or the path editor, and select it. Don't use the
   new-folder input: `/workspace` already exists, and the input only accepts a
   single folder name. Every project is mounted at `/workspace`, so this
   registration carries over to all of them.
2. Configure a model under **Settings → Models** (see below).

**Auth:** enter a DeepSeek API key in the Web UI (Settings → Models) — it
persists across restarts — or pass it from the host:

```bash
vp run dsh -e DEEPSEEK_API_KEY=$DEEPSEEK_API_KEY
```

**Other providers:** no DeepSeek account is required. Any OpenAI-compatible
endpoint works — in **Settings → Models** pick the `openai` provider, set a
custom base URL (e.g. a local [Ollama](https://ollama.com/) server), fill in
any non-empty token if the endpoint doesn't check one, and enter the model
name manually.

**Headless one-shot** (uses dsh's `headless` profile, no server, prints the
final answer):

```bash
vp task create dsh "summarize this repository"
```

**Changing the host port:** override the published port in your config; the
container-side port stays `3081` (the image's internal forwarder):

```yaml
agents:
  dsh:
    ports:
      - "127.0.0.1:3090:3081"
```

For a one-off run, the [`-p/--publish` flag](../configuration.md#publishing-ports)
replaces the configured list instead:

```bash
vp run dsh -p 127.0.0.1:3090:3081
```

A host port of `0` (e.g. `127.0.0.1:0:3081`) lets the Docker daemon pick a
free port — useful for running dsh in several projects at once; the printed
Web UI URL shows the assigned port.

dsh's browser-trust fence expects the canonical authority; on a non-default
host port also pass `vp run dsh -- --trusted-host 127.0.0.1:3090` (with the
actual port when the daemon assigned one).

**Customizing:** dsh composes profiles from patch layers. Edit
`~/.config/vibepod/agents/dsh/.dsh/cordis.patch.yml` on the host — changes
hot-reload into the running server.

## Per-project state and the shared `/workspace` path

For ordinary interactive and task launches, every project is mounted at
`/workspace`, and an agent's config dir is shared
by all projects (per agent and [profile](../profiles.md), not per project).
Agents that key per-project state by the working directory path therefore
see every project as the same project.

### Claude: memory and sessions

Claude Code stores [auto memory](https://code.claude.com/docs/en/memory#storage-location)
and session transcripts under `<config dir>/projects/<project>/`, where
`<project>` is derived from the repository path. In a VibePod container that is
always `projects/-workspace` (on the host:
`~/.config/vibepod/agents/claude/projects/-workspace/` for the default profile).
Named profiles use
`~/.config/vibepod/profiles/<profile>/agents/claude/projects/-workspace/`
(see [profile layout](../profiles.md#layout)). Use your `VP_CONFIG_DIR` root
instead of `~/.config/vibepod` if configured. So, by default:

- memories saved in one project are loaded in every other project, and
- `claude --continue` can resume the latest conversation from another project,
  while `claude --resume` opens a picker with sessions from all projects.

`vp run claude --acp` is not affected: the editor's session cwd is the host
path, so the key differs per project.

There are two independent fixes. Use either one, or both.
The workspace-memory example below is for non-ACP launches; in ACP mode use
the workspace's absolute host path instead of `/workspace`.

**Keep memory in the repository** with Claude Code's `autoMemoryDirectory`
setting, in the project's `.claude/settings.json` (or
`.claude/settings.local.json` to keep it out of the shared file):

```json
{
  "autoMemoryDirectory": "/workspace/.claude/memory"
}
```

Merge this key into the existing JSON object, preserving your other settings;
do not replace the file with the example. Claude Code reads this setting from
user, project, local, managed policy, and `--settings` scopes. A user-scope
setting pointing at `/workspace/.claude/memory` also applies to every ordinary
VibePod Claude launch using that config directory.

The value must be an absolute path or start with `~/`; relative paths such as
`.claude/memory` are not supported. For ordinary launches use the container path
`/workspace/...`; for ACP launches use the absolute host workspace path described
above. Claude Code applies the project-scope
value under the same workspace-trust rule as hooks, and ignores a
repository-supplied value while `permissions.blockReadsOutsideWorkingDirectories`
is on. The memory then lives
with the code and survives a reset of the agent config dir. Session transcripts
stay in the config dir.

!!! warning "Memory in the workspace gets committed"
    `.claude/memory/` is an ordinary directory in your repo. Unless you add
    `.claude/memory/` to `.gitignore`, `git add -A` commits whatever Claude
    remembered, including notes about you and your preferences. Commit it on
    purpose (shared team memory) or ignore it.

For private memory, add this entry to the repository's `.gitignore`:

```gitignore
/.claude/memory/
```

Ignoring the directory does not untrack memory files already committed; remove
those files from Git's index separately if you want to stop sharing them.

To check the setup, start `vp run claude` from the project directory, trust the
workspace, and open `/memory`. Confirm that the auto memory folder is
`/workspace/.claude/memory` and that auto memory is enabled. Ask Claude to
remember a project-specific fact,
then check `.claude/memory/` on the host. Exit and start a new session to check
recall. Repeat in a second repository with the same setting and profile to
confirm that each repository has its own memory files. Changing the directory
does not migrate existing notes; see the migration guidance below.

**Give each project its own key** with
[`CLAUDE_CODE_PROJECT_DIR_NAME`](https://code.claude.com/docs/en/sessions#name-the-project-directory-yourself)
(Claude Code ≥ 2.1.234). It moves both memory and transcripts to
`projects/<name>/` in the config dir, so nothing is written to the repo. Set it
in the project's `.vibepod/config.yaml`:

```yaml
# .vibepod/config.yaml
agents:
  claude:
    env:
      CLAUDE_CODE_PROJECT_DIR_NAME: my-project   # 1-64 letters, digits, - or _
```

VibePod already sets `CLAUDE_CONFIG_DIR=/claude`, which Claude Code requires
for the custom key to take effect. Avoid Windows device names such as `con`;
Claude ignores invalid names and falls back to the derived path. Set the key
through VibePod's environment configuration, as above, rather than the `env`
object in Claude's settings: Claude reads this key before loading settings.

Launch from the project directory so VibePod reads its `.vibepod/config.yaml`.
`--workspace` selects the mount but does not change where VibePod loads project
configuration. To launch from elsewhere, pass the key explicitly:

```bash
vp run claude -w /path/to/my-project -e CLAUDE_CODE_PROJECT_DIR_NAME=my-project
```

Pick a unique name per project within each profile. Existing memory is not
moved automatically. Copy only that project's notes from
`projects/-workspace/memory/` to `projects/my-project/memory/` under the active
profile's Claude config directory:

- Default profile: `~/.config/vibepod/agents/claude/`.
- Named profile: `~/.config/vibepod/profiles/<profile>/agents/claude/`.

For workspace memory, copy the selected notes into `.claude/memory/` instead.
Use your `VP_CONFIG_DIR` root if configured.

This is intentionally documentation-only: VibePod adds no `agents.claude.memory`
option and sets neither option for you. `autoMemoryDirectory` would mean writing
to your repository's `.claude/settings.json`, and whether to commit memory is
your call. A per-project key set by default would leave existing memory and
sessions behind under `-workspace`.

The custom key separates the default project scope, but is not an access
boundary: Claude's session picker can still show all project directories with
`Ctrl+A`, and `--resume <session-id>` can open a session stored under another key.

### Other agents

The table below covers ordinary interactive and task launches at `/workspace`.
ACP launches instead use the absolute host workspace path as their container
working directory, separating cwd-based state across projects. Several agents
also key per-project state by cwd:

| Agent | Shared across projects at `/workspace` | Per-project workaround |
|-------|----------------------------------------|------------------------|
| `codex` | `codex resume --last` / the resume picker (sessions are filtered by cwd); folder trust in `config.toml` `[projects."/workspace"]` | `CODEX_HOME` (moves auth too) |
| `gemini` | `--resume` chats, checkpoints, shell history, project memory (`~/.gemini/tmp/<project_hash>/`); trusted folders | `GEMINI_CLI_HOME` (moves auth too) |
| `qwen` | `--resume` / `--continue` sessions (`~/.qwen/projects/-workspace/`); shell history (`~/.qwen/tmp/<project_hash>/`); trusted folders (`trustedFolders.json`) | `QWEN_RUNTIME_DIR` isolates conversations, logs and todos only; `QWEN_HOME` isolates global state (moves auth too) |
| `copilot` | trusted folders and saved tool approvals; `--continue` likely (unverified) | `COPILOT_HOME` (moves auth too) |
| `auggie` | `--continue` / `--resume` / `session list` | `--augment-cache-dir` flag |
| `opencode` | only non-git projects (sessions are keyed by the repo's root commit) | `git init`, or `XDG_DATA_HOME` |

Set the env var in the project's `.vibepod/config.yaml` under
`agents.<agent>.env`, as in the Claude example above. Point it at a
per-project path inside the agent's config dir, for example
`QWEN_RUNTIME_DIR: /qwen/runtime/my-project` (qwen's config dir is mounted at `/qwen`).
[Qwen's runtime directory](https://github.com/QwenLM/qwen-code-docs/blob/main/website/content/en/users/configuration/settings.md#environment-variables-table)
does not relocate folder trust or shell history; use a separate `QWEN_HOME`
for those too. [Gemini's project state](https://github.com/google-gemini/gemini-cli/blob/main/docs/reference/commands.md)
uses a hash of the project root, not a literal `workspace` directory.
Variables that move the whole home also move credentials, so you have to log
in again for that project. Launch from the project directory to load these
project env settings, or pass them explicitly with `vp run -e KEY=value`.

## First run & authentication

Start any agent for the first time with `vp run <agent>`. The container will prompt you to authenticate (browser OAuth, API key entry, or device flow depending on the provider). Once authenticated, credentials are written to the persisted config directory and reused on subsequent runs.

## Auto-pulling the latest image

VibePod automatically pulls the latest image for an agent before every run and shows pull progress while layers download. This ensures you always start with the most up-to-date container without manual intervention.

To disable auto-pull globally:

```yaml
auto_pull: false
```

Or for a specific agent only:

```yaml
agents:
  vibe:
    auto_pull: false
```

Per-agent `auto_pull` takes precedence over the global setting. For example, you can disable it globally but keep it on for a specific agent:

```yaml
auto_pull: false          # skip pull by default
agents:
  claude:
    auto_pull: true       # except claude — always pull
```

You can also force a one-off pull via the CLI flag regardless of config:

```bash
vp run claude --pull
```

The resolution order is: `--pull` flag > per-agent `auto_pull` > global `auto_pull`.

## Overriding the image

You can point VibePod at a custom image via an environment variable:

```bash
VP_IMAGE_CLAUDE=myorg/my-claude:dev vp run claude
```

Or permanently via your [global config](../configuration.md):

```yaml
agents:
  claude:
    image: myorg/my-claude:dev
```

## Image customization workflows

VibePod has a fixed set of supported agent IDs (`claude`, `gemini`, `opencode`, `vibe`, `auggie`, `copilot`, `codex`, `pi`, `agy`, `tau`, `jcode`, `freebuff`, `qwen`, `dsh`, `hermes`, `cline`, `junie`, `cursor`, `warp`, `aider`). The CLI also supports the aliases `devstral` (→ `vibe`), `qwen-cli` (→ `qwen`), and `deepseek` / `deepseek-harness` (→ `dsh`). Image customization means changing the image used for one of those IDs.

### 1. Extend an existing image for an agent

Example: add tools to the default Claude image.

1. Create a Dockerfile that extends the current base image.

```dockerfile
# Dockerfile.claude
FROM vibepod/claude:latest

# Add project-specific utilities.
RUN apt-get update \
  && apt-get install -y --no-install-recommends ripgrep jq \
  && rm -rf /var/lib/apt/lists/*
```

2. Build and tag the derived image.

```bash
docker build -f Dockerfile.claude -t myorg/claude-container:with-tools .
```

3. Run with the new image (one-off) or set it in config (persistent).

```bash
# one-off
VP_IMAGE_CLAUDE=myorg/claude-container:with-tools vp run claude
```

```yaml
# ~/.config/vibepod/config.yaml (or .vibepod/config.yaml)
agents:
  claude:
    image: myorg/claude-container:with-tools
```

### 2. Add a new image for an agent

Example: point `opencode` at a newly published internal image.

1. Build/publish your image to a registry (for example `registry.example.com/team/opencode:2026-03-01`).
2. Attach that image to the target agent in config.

```yaml
agents:
  opencode:
    image: registry.example.com/team/opencode:2026-03-01
```

3. Start the agent.

```bash
vp run opencode
```

You can also test quickly without editing config:

```bash
VP_IMAGE_OPENCODE=registry.example.com/team/opencode:2026-03-01 vp run opencode
```

## Passing environment variables

Use `-e` / `--env` to inject variables at runtime:

```bash
vp run claude -e MY_VAR=value -e ANOTHER=123
```

Persistent per-agent env vars can also be set in config:

```yaml
agents:
  claude:
    env:
      MY_VAR: value
```

## Passing arguments to the agent

Any extra arguments after the agent name are appended to the agent command inside the container:

```bash
vp run <agent> <agent-args>
```

Use `--` before agent flags so VibePod does not parse them as its own options:

```bash
vp run <agent> -- <agent-flag> <value>
```

For concrete syntax, check the agent's own CLI help. For example, Claude and
Codex both accept model flags, but their exact flag names and values differ.

## Init scripts before startup

Use `agents.<agent>.init` to run shell commands in the container before the agent launches. This is useful for installing extra tools in a custom image workflow.

```yaml
agents:
  codex:
    init:
      - apt-get update
      - apt-get install -y ripgrep jq
```

The `init` commands run on every `vp run` for that agent and must be idempotent.

## IKWID mode (`--ikwid`)

Use `--ikwid` to enable each agent's built-in auto-approval / permission-skip mode when supported.

| Agent | `--ikwid` appended args |
|-------|--------------------------|
| `claude` | `--dangerously-skip-permissions` |
| `gemini` | `--approval-mode=yolo` |
| `vibe` | `--auto-approve` |
| `copilot` | `--yolo` |
| `codex` | `--dangerously-bypass-approvals-and-sandbox` |
| `pi` | `--approve` |
| `agy` | `--dangerously-skip-permissions` |
| `opencode` | Not supported |
| `auggie` | Not supported |
| `tau` | Not supported |
| `jcode` | Not supported |
| `freebuff` | Not supported |
| `qwen` | `--approval-mode=yolo` |
| `dsh` | Not supported |
| `hermes` | `--yolo` |
| `cline` | `--auto-approve true` |
| `junie` | `--brave` |
| `cursor` | `--force` |
| `warp` | `--auto-approve` |
| `aider` | `--yes-always` |

Example:

```bash
vp run codex --ikwid
```

## Pasting images (`--paste-images`)

Agents that accept pasted screenshots need access to your clipboard, which lives
on the host X server. Use `--paste-images` to forward it:

```bash
vp run claude --paste-images
```

VibePod mounts the X11 socket (`/tmp/.X11-unix`), passes your `DISPLAY`, and
prepares an X authority cookie for the container. Host cookies are bound to the
host's hostname, which the container does not share, so VibePod rewrites the
cookie to the wildcard address family and mounts it read-only at
`/tmp/.vibepod-xauth`. Without that rewrite the X server answers with
"Authorization required, but no authorization protocol specified".

Requirements and caveats:

- `DISPLAY` must be set; otherwise VibePod warns and starts without forwarding.
- The `xauth` binary must be available on the host, otherwise the cookie cannot
  be prepared and clipboard access may be rejected.
- X11 only (including XWayland). There is no Wayland-native or macOS clipboard
  forwarding.
- Forwarding the X socket lets the container talk to your X server; only use it
  with agents you trust.

## Detached mode

Use `-d` / `--detach` to start an agent container in the background without attaching your terminal. The agent process starts immediately inside the container — `-d` only controls whether VibePod attaches your terminal to it.

### Basic usage

```bash
vp run claude -d
# ✓ Started vibepod-claude-a1b2c3d4
```

The command prints the container name and returns immediately. You can also find it later with:

```bash
vp list --running
```

### Interacting with a detached container

The agent is already running inside the container. You can exec into it to inspect state, install extra tools, or interact with the agent alongside its running process:

```bash
docker exec -it vibepod-claude-a1b2c3d4 bash
```

Use the container name printed by `vp run -d` or shown in `vp list`.

!!! tip
    If you need to run setup commands **before** the agent launches, use [`agents.<agent>.init`](#init-scripts-before-startup) or [extend the base image](#image-customization-workflows) instead — these run inside the container before the agent process starts.

### Managing detached containers

Check running agents:

```bash
vp list              # shows running + configured agents
vp list --running    # shows only running agents
vp list --json       # machine-readable output
```

Each row shows the container's credential [profile](../profiles.md) and, when
the container was launched with `--provider`, the injected provider names
(comma-separated for multiple) in the `PROVIDER` column.

When the current project has [overlays](../overlays/index.md), `vp list` adds a
**Project Overlays** table naming the overlay image each agent resolves to and
whether it is already built.

Stop a specific agent, a single container, or all agents:

```bash
vp stop claude                       # stop every container for the `claude` agent
vp stop vibepod-claude-a1b2c3d4      # stop one specific container (from `vp list`)
vp stop claude -f                    # force stop immediately
vp stop --all                        # stop every VibePod container
```

The argument is resolved as an agent name/shortcut first; anything else is looked up as a container name or ID. Only VibePod-managed containers can be stopped this way.

### Caveats

- **`auto_remove` (default: `true`)** — By default, containers are automatically removed when they stop. This means you cannot restart a stopped detached container; you need to `vp run` again. Set `auto_remove: false` in your [configuration](../configuration.md) if you want stopped containers to persist.
- **Session logging** — Sessions started with `--detach` are not recorded in the VibePod session log since VibePod does not capture the interactive I/O. If you need session logging, run without `--detach`.

## Task mode (headless)

Run an agent non-interactively as a background task. Claude calls this "headless mode"; codex and auggie expose equivalent flags. VibePod wraps them in a uniform `vp task` command.

```bash
vp task create claude "Summarize the README"
# ✓ Task started: 9f1e8a20b4c14e2f89d7f6a1c3e42b99
#   container: vibepod-claude-abcdef12
#   follow:    vp task logs 9f1e8a20b4c1 --follow
```

The command starts a detached container, writes a row to `~/.config/vibepod/tasks.db`, and returns a task id. The container is **not** auto-removed, so you can inspect logs and exit status after it finishes.

Task mode applies a finite timeout by default: **2 hours**. Override it per task with `--timeout 30m`, `--timeout 4h`, or another `s`/`m`/`h` duration. Use `--timeout none` only when you explicitly want an unlimited background task.

### Supported agents (v1)

| Agent | Invocation inside container |
|-------|------------------------------|
| `claude` | `claude -p "<prompt>"` |
| `codex` | `codex exec "<prompt>"` |
| `auggie` | `auggie --print "<prompt>"` |
| `tau` | `tau -p "<prompt>"` |
| `jcode` | `jcode run "<prompt>"` |
| `qwen` | `qwen -p "<prompt>"` |
| `dsh` | `dsh --profile headless "<prompt>"` |
| `hermes` | `hermes -z "<prompt>"` |
| `pi` | `pi --mode json -- "<prompt>"` |
| `cline` | `cline --act "<prompt>"` |
| `junie` | `junie --task "<prompt>"` |
| `cursor` | `cursor-agent --trust -p "<prompt>"` |
| `aider` | `aider --yes-always --message "<prompt>"` |

Other agents error with a clear message; support can be added by setting `headless_prefix` (or `headless_command` for agents whose one-shot invocation differs from their interactive command) on their `AgentSpec`.

### Managing tasks

```bash
vp task list                     # recent tasks + container status
vp task list --agent claude      # filter
vp task list --json              # machine-readable

vp task logs <id>                # dump captured stdout/stderr
vp task logs <id> --follow       # stream

vp task status <id>              # state, exit code, timestamps
vp task cancel <id>              # gracefully stop a running task, keeping logs
vp task rm <id>                  # remove task + its (stopped) container
vp task rm <id> -f               # kill running container before removing
vp task rm --all                 # remove all stopped/finished tasks
vp task rm --all -f              # kill running task containers and remove all tasks
```

Task ids can be abbreviated to any unique prefix (e.g., the first 12 chars shown by `vp task list`).

### Passing agent flags

Anything after `--` is forwarded to the agent's command after the prompt, matching the CLI's documented form (`claude -p "..." --allowedTools ...`):

```bash
vp task create claude "review staged changes" -- --output-format json
vp task create --timeout 30m claude "run the fast audit"
vp task create --timeout none claude "wait for the external job"
```

### Auto-approval for automation

Headless tasks typically need to run without permission prompts. Pass `--ikwid` to apply the agent's documented auto-approve flag (e.g., `--dangerously-skip-permissions` for Claude):

```bash
vp task create claude "fix the failing test in auth.py" --ikwid
```

### Codex task authentication

`codex exec` reuses saved Codex login state from the mounted config directory when available. For automation and smoke tests, pass `CODEX_API_KEY` explicitly:

```bash
vp task create -e CODEX_API_KEY="$OPENAI_API_KEY" --ikwid codex \
  "Print exactly TASK_OK_CODEX and exit."
```

For compatibility, Codex task mode also maps an explicitly supplied `OPENAI_API_KEY` to `CODEX_API_KEY` when `CODEX_API_KEY` is not already set.

### Caveats

- **No `--resume` in v1.** Task mode starts a fresh session every time. Use the agent's own resume flag via passthrough (`-- --resume <session_id>` for Claude) if you need continuity.
- **LLM config model flag is skipped in task mode.** `llm.base_url` / `llm.api_key` / `llm.model` are still injected as env vars for agents that map them (Junie, for example, takes models only from its own settings), but the `--model`-style CLI flag is not appended — different agents place it differently relative to subcommands. Pass an explicit model via `--`.
- **Default timeout: 2 hours.** On timeout, VibePod gracefully stops the container and records the task as failed. Pass `--timeout none` to opt out for one task.
- **Task containers are not auto-removed.** Run `vp task rm <id>` when you're done inspecting one task, or `vp task rm --all -f` to clean up every recorded task and its container.

## Reattaching a terminal

Closing the terminal window that runs `vp run` does **not** stop the container — the agent keeps running in the background under Docker. This is by design: the container's lifecycle is tied to Docker, not to your shell. Use it as a feature when you want to keep a long-running session alive across terminal restarts.

To rejoin a running container:

```bash
vp list --running       # find the container name
vp attach <container>   # reattach your terminal
```

If exactly one managed container is running you can omit the name:

```bash
vp attach
```

`vp attach` only works for containers that are already running and managed by VibePod. When you are done, close the terminal to leave it running, or stop it explicitly with `vp stop <container>`, `vp stop <agent>`, or `vp stop --all`.

## Resume hints after a session ends

Several agents print their own resume instruction when they exit — Claude, for
example:

```text
Resume this session with:
claude --resume 39bf1a93-ea1f-4b0a-a894-0a662e5a1d4e
```

When VibePod recognizes such a hint in the session output (supported for
Claude, Codex, Pi, Copilot, Jcode, Freebuff, Hermes, Cline, Junie, Cursor, and Warp), it
prints the equivalent VibePod command after the agent exits:

```text
Resume this session with:
  vp run claude -- --resume 39bf1a93-ea1f-4b0a-a894-0a662e5a1d4e
```

The suggested command wraps the agent's own resume arguments in passthrough
form (after `--`), so it works because each agent's session state lives in the
persisted config mount. If no hint is recognized, exiting behaves as before and
nothing extra is printed.

## Connecting to a Docker Compose network

When your workspace contains a `docker-compose.yml` or `compose.yml`, VibePod detects it and offers to connect the agent container to an existing network so it can reach your running services.

You can also specify the network explicitly:

```bash
vp run claude --network my-compose-network
```

## Individual agents

### Claude (Anthropic)

```bash
vp run claude   # or: vp c
```

Credentials are stored in `~/.config/vibepod/agents/claude/`. On first run, Claude's interactive setup will guide you through API key configuration.

#### Long-lived token (recommended)

Claude Code has a known upstream bug where OAuth access tokens (~8 h TTL) are not automatically refreshed from disk, forcing users to run `/login` roughly once per day. See [Why this workaround exists](#why-this-workaround-exists) below for the full bug history and links.

VibePod works around this by storing a ~1-year long-lived token on the host and injecting it as `CLAUDE_CODE_OAUTH_TOKEN` on every run. This sidesteps the refresh path entirely.

!!! info "This is an official authentication method"
    `claude setup-token` and the `CLAUDE_CODE_OAUTH_TOKEN` environment variable are both documented by Anthropic as a supported authentication path for CI pipelines, scripts, and other environments where an interactive browser login isn't available. See the [official Claude Code authentication docs](https://code.claude.com/docs/en/authentication#long-lived-tokens) and the [`claude-code-action` setup guide](https://github.com/anthropics/claude-code-action/blob/main/docs/setup.md). VibePod just automates the storage and injection.

**One-time setup:**

```bash
vp run claude setup-token
```

This starts the container with `claude setup-token`, which opens Anthropic's OAuth flow in your browser. After you authorise, the container prints a token. VibePod then prompts you to paste it and saves it to:

```text
~/.config/vibepod/agents/claude/oauth-token   (mode 0600)
```

**Subsequent runs:**

```bash
vp run claude
```

VibePod detects the stored token and injects `CLAUDE_CODE_OAUTH_TOKEN` automatically. Look for `Using stored Claude OAuth token` in the startup output to confirm.

**Precedence** (first match wins):

1. `-e ANTHROPIC_API_KEY=...` or `-e CLAUDE_CODE_OAUTH_TOKEN=...` passed on the CLI
2. `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` set in your per-agent `env:` config
3. Stored `oauth-token` file
4. Interactive OAuth via `.credentials.json` (subject to the refresh bug)

**Verifying the token is stored:**

```bash
vp doctor claude
```

Shows credentials state, stored-token presence and mtime, and which auth mode the next run will use. You can also inspect the file directly:

```bash
ls -l ~/.config/vibepod/agents/claude/oauth-token
# or to view contents (treat as a secret — do not share):
nano ~/.config/vibepod/agents/claude/oauth-token
```

**Verifying the token works:**

```bash
vp run claude -p "say ok"
```

`-p` runs Claude Code in headless mode — one API call, one response. If you see "ok", the token is valid.

**Caveats:**

- The long-lived token is **inference-only** — it cannot establish [Remote Control](https://code.claude.com/docs/en/remote-control) sessions (steering a container from claude.ai/code or the mobile app).
- `claude setup-token` requires a **Pro, Max, Team, or Enterprise** plan. Console (pay-per-token) accounts should use `ANTHROPIC_API_KEY` instead.
- The token rotates roughly once a year. When it expires, just run `vp run claude setup-token` again.

#### Using an API key instead

If you're on a Console (pay-per-token) account, set `ANTHROPIC_API_KEY` and skip the setup-token flow entirely:

```bash
vp run claude -e ANTHROPIC_API_KEY=sk-ant-...
```

Or permanently in config:

```yaml
agents:
  claude:
    env:
      ANTHROPIC_API_KEY: sk-ant-...
```

#### Diagnostics

`vp doctor claude` is the first tool to reach for when auth misbehaves. It reports:

- `.credentials.json` — file owner/mode, `expiresAt`, presence of `refreshToken`, scopes, subscription type
- `.claude.json` — mtime cross-check
- Stored long-lived token state
- Which host env vars (`ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_CONFIG_DIR`) are set
- **Effective auth mode** — what the next `vp run claude` will actually use

Exit codes: `0` healthy, `1` config dir missing, `2` OAuth token expired (useful in scripts).

#### Why this workaround exists

The root cause is in Claude Code itself, not in VibePod. The OAuth `refreshToken` is stored in `.credentials.json` but never used: the access token is loaded from disk, sent as-is until it 401s, and nothing is written back when a refresh would have succeeded. The bug affects native Linux, WSL, macOS, and every container-based deployment equally.

Community forensics ([#33995 comment](https://github.com/anthropics/claude-code/issues/33995#issuecomment-2718892341)):

> Set `expiresAt` in `~/.claude/.credentials.json` to `Date.now()` to force expiry. Send a message — Claude processes it successfully, meaning the in-memory token refresh worked. Check `~/.claude/.credentials.json` afterward — file was never written. Conclusion: `refreshOAuthToken` succeeds and returns new tokens, but the credential store's `update()` is never called (or silently fails) after a successful refresh. The new token lives only in memory. Next session launch reads the stale expired token from disk and requires re-login.

The community-validated workaround ([#24317 comment](https://github.com/anthropics/claude-code/issues/24317#issuecomment-2664923815)) is exactly what VibePod implements:

> I worked around this using `claude setup-token` and then feeding it in as the `CLAUDE_CODE_OAUTH_TOKEN` environment variable. It skips all the "OAuth tokens invalidating each other", but has the downside that it doesn't allow `/usage`.

`claude setup-token` itself is an **officially supported** Claude Code authentication path, documented for exactly this kind of non-interactive deployment. See Anthropic's [authentication guide](https://code.claude.com/docs/en/authentication#long-lived-tokens) and the [`claude-code-action` setup guide](https://github.com/anthropics/claude-code-action/blob/main/docs/setup.md) — the same mechanism used by Anthropic's own GitHub Action.

**Upstream tracking issues — core bug (access-token not refreshed from disk):**

| # | Status | Summary |
|---|---|---|
| [#50743](https://github.com/anthropics/claude-code/issues/50743) | open · `has repro` · `area:auth` | Newest and cleanest repro on headless Linux — `refreshToken` ignored |
| [#42904](https://github.com/anthropics/claude-code/issues/42904) | closed as duplicate | Canonical "daily re-login required for subscription users" report |
| [#40985](https://github.com/anthropics/claude-code/issues/40985) | open · `stale` | "Auth tokens expire too frequently" — confirms ~8 h TTL |
| [#33995](https://github.com/anthropics/claude-code/issues/33995) | closed not-planned | Best technical forensics (quoted above); proves write-back is the broken step |
| [#21765](https://github.com/anthropics/claude-code/issues/21765) | closed not-planned | First clear statement: "Claude Code doesn't use refresh tokens to get new access tokens" |
| [#12447](https://github.com/anthropics/claude-code/issues/12447) | open | OAuth expiry disrupts autonomous workflows; refresh token handling needed |
| [#37402](https://github.com/anthropics/claude-code/issues/37402) | open | `--print` / automation mode also affected |

**Multi-session race condition** (why a shared `.credentials.json` across simultaneous sessions makes things worse):

| # | Status | Summary |
|---|---|---|
| [#24317](https://github.com/anthropics/claude-code/issues/24317) | open · `has repro` · 18 comments | Canonical thread; documents refresh-token rotation and single-use semantics |
| [#48786](https://github.com/anthropics/claude-code/issues/48786) | closed as dup of #24317 | Independent reproduction |
| [#27933](https://github.com/anthropics/claude-code/issues/27933) | closed | Early race-condition report |
| [#45129](https://github.com/anthropics/claude-code/issues/45129) | closed as dup | Agent worktree subprocesses hit this constantly |

**Container / headless specifically:**

| # | Status | Summary |
|---|---|---|
| [#22066](https://github.com/anthropics/claude-code/issues/22066) | closed as duplicate | OAuth authentication not persisting in Docker |
| [#34917](https://github.com/anthropics/claude-code/issues/34917) | closed | OAuth "Redirect URI not supported" in headless/Docker |
| [#34141](https://github.com/anthropics/claude-code/issues/34141) | closed | Claude Code ignores `ANTHROPIC_API_KEY` when OAuth redirect fails in devcontainers |
| [#7100](https://github.com/anthropics/claude-code/issues/7100) | closed not-planned | Request for official headless-auth documentation |
| [#22992](https://github.com/anthropics/claude-code/issues/22992) | open | Feature request: RFC 8628 device-code flow for headless |

**Proxy / Cloudflare interaction** (relevant if you run vibepod behind the built-in mitmproxy):

| # | Status | Summary |
|---|---|---|
| [#47754](https://github.com/anthropics/claude-code/issues/47754) | open · `area:auth` · `platform:linux` | Cloudflare WAF blocks OAuth token refresh from headless Linux servers |
| [#33269](https://github.com/anthropics/claude-code/issues/33269) | open | Cloudflare challenge race during `auth login` / `setup-token` |

**Anthropic's posture:** most reports are auto-closed as duplicates by a bot; the core issues (#21765, #33995) were closed as "not planned." A changelog line for Claude Code v2.1.44 mentioned "Fixed auth refresh errors" but users report the same behaviour on every later version (v2.1.62, 2.1.74, 2.1.116 observed). No committed fix has landed as of this writing.

### Gemini (Google)

```bash
vp run gemini   # or: vp g
```

### OpenCode (OpenAI)

```bash
vp run opencode   # or: vp o
```

Credentials and settings are persisted to `~/.config/vibepod/agents/opencode/` on the host and mounted at `/config` inside the container. In addition, the XDG data and config directories (`/root/.local/share/opencode` and `/root/.config/opencode`) are bind-mounted from the host so that authentication state is preserved across container restarts.

### Mistral Vibe

```bash
vp run vibe   # or: vp d
vp run devstral   # alias of vibe
```

The canonical agent ID is `vibe`; `devstral` remains a compatibility alias.
Existing `agents.devstral` configuration is accepted (use `agents.vibe` for new
configuration). The published image remains `vibepod/devstral:latest`, and the
existing `agents/devstral` storage directory is retained for credentials and
sessions. `VP_IMAGE_VIBE` takes precedence over the legacy `VP_IMAGE_DEVSTRAL`.

!!! note
    Vibe runs under your host user (uid:gid) and requires the `linux/amd64` platform. On Apple Silicon, Docker's Rosetta emulation is used automatically.

### Auggie (Augment Code)

```bash
vp run auggie   # or: vp a
```

### Copilot (GitHub)

```bash
vp run copilot   # or: vp p
```

### Codex (OpenAI)

```bash
vp run codex   # or: vp x
```

For browser OAuth login, run:

```bash
vp run codex login
```

Codex binds its OAuth callback server to `127.0.0.1:1455` inside the container.
During `codex login`, VibePod publishes the expected host callback port and enables
a small container forwarder so the host browser can complete the redirect back to
Codex.

Device-code and API-key flows do not need the browser callback, so they skip the
forwarder:

```bash
vp run codex login --device-auth
vp run codex login --with-api-key
```

### Pi (Earendil)

```bash
vp run pi   # or: vp pi
```

Pi runs the Pi coding agent from Earendil in the same isolated VibePod container workflow. Credentials and configuration are persisted under `~/.config/vibepod/agents/pi/`.

Pi has a per-project **trust/approval system**: before loading project-local extensions and settings, it asks you to trust the project once. Inside VibePod:

- Interactive: run `/trust` to save the decision. It is written to `PI_CODING_AGENT_DIR` (`/config/.pi/agent/trust.json`), which lives inside the persisted config mount, so the trust survives container restarts.
- `--ikwid`: appends `--approve`, trusting project-local files for that run (see [IKWID mode](#ikwid-mode---ikwid)).
- Without a saved decision, Pi falls back to `defaultProjectTrust` in `/config/.pi/agent/settings.json` (`ask` | `always` | `never`). It applies to interactive sessions too, so `always` turns off the prompt everywhere. With `ask`, non-interactive modes (`-p`, `--mode json`, `--mode rpc`) treat the project as untrusted and skip its project-local files.

`vp task create pi "<prompt>"` runs `pi --mode json -- "<prompt>"`, so `vp task logs` shows the session header and then one JSON event per line, including the final assistant message. Like other headless agents, a task needs the project trusted beforehand (`/trust` in `vp run pi`) or `--ikwid` for that run. Arguments after `--` go before Pi's own `--`, so a prompt starting with `-` stays a prompt. With `--provider`, a task needs a model: either a single provider with a default model, or `-- --model <provider>/<model>`.

In JSON mode Pi exits 0 even when the model call fails or is aborted, so a task can show as completed with an error in its last `message_end` event. Check `vp task logs` when the result matters.

#### Local models (Ollama, LM Studio, Lemonade, llama.cpp)

Pi supports custom OpenAI-compatible providers through a
[`models.json`](https://pi.dev/docs/latest/models) file in its agent directory.
Inside the container that directory is `PI_CODING_AGENT_DIR`
(`/config/.pi/agent/`), which is part of the persisted config mount — so you
create the file **on the host** and it is picked up on every run:

```bash
vp config path
# Global:  ~/.config/vibepod/config.yaml
```

The agent directory lives next to that config file:

```text
~/.config/vibepod/agents/pi/.pi/agent/models.json
```

Point each provider's `baseUrl` at `host.docker.internal` so the container can
reach the server running on your host (VibePod maps this hostname on Linux,
macOS, and Windows automatically):

```json
{
  "providers": {
    "ollama": {
      "baseUrl": "http://host.docker.internal:11434/v1",
      "api": "openai-completions",
      "apiKey": "ollama",
      "models": [
        { "id": "qwen3.6:35b" },
        { "id": "gemma4:12b" }
      ]
    },
    "lmstudio": {
      "baseUrl": "http://host.docker.internal:1234/v1",
      "api": "openai-completions",
      "apiKey": "lmstudio",
      "models": [
        { "id": "poolside/laguna-s-2.1" }
      ]
    },
    "lemonade": {
      "baseUrl": "http://host.docker.internal:13305/v1",
      "api": "openai-completions",
      "apiKey": "lemonade",
      "models": [
        { "id": "Devstral-Small-2507-GGUF:latest" }
      ]
    }
  }
}
```

The `api` / `baseUrl` / `models` fields are documented in Pi's
[models](https://pi.dev/docs/latest/models) and
[llama.cpp](https://pi.dev/docs/latest/llama-cpp) guides. The `apiKey` value is
arbitrary for local servers that don't check it. Each model `id` must match an
identifier your server actually exposes (`GET /v1/models` lists them) — the
ids above are examples, replace them with the models you have installed.
Start Pi as usual
(`vp run pi`) and pick the model with the `/model` command — providers from
`models.json` appear alongside the built-in ones, and the file is re-read
every time you open `/model`, so you can edit it mid-session.

Note that adding `models.json` does **not** change which model Pi starts
with: the startup model comes from the `defaultModel` setting in
`/config/.pi/agent/settings.json` (on the host:
`~/.config/vibepod/agents/pi/.pi/agent/settings.json`). Select the local
model via `/model`, or set `defaultModel` explicitly, so an existing
configuration does not silently keep sending requests to a remote metered
provider.

!!! note "Linux: expose the server to Docker"
    On Linux, `host.docker.internal` resolves to the Docker bridge gateway
    (typically `172.17.0.1`), so a server bound to `127.0.0.1` — the default
    for Ollama, LM Studio, and Lemonade — refuses connections from the
    container. Bind it to the bridge gateway IP (preferred when only VibePod
    needs access) or to `0.0.0.0`, e.g.:

    ```bash
    OLLAMA_HOST=0.0.0.0 ollama serve
    LEMONADE_HOST=0.0.0.0 lemonade-server serve
    ```

    In LM Studio, enable **Serve on Local Network** in the server settings,
    and turn on **Require Authentication** there (then use the generated API
    token as the provider's `apiKey` in `models.json`). Ollama and Lemonade
    have no built-in authentication, so when binding those to `0.0.0.0`
    restrict access with firewall rules instead.
    For systemd-managed services, set the variable via
    `sudo systemctl edit <service>` and restart. See
    [Using OSS models](../llm.md#quick-start-with-ollama) for the full
    Ollama systemd walkthrough and the security implications of binding to
    `0.0.0.0`.

    On macOS and Windows (Docker Desktop), `host.docker.internal` reaches the
    host's loopback interface directly, so the default `127.0.0.1` binding
    works without changes.

### Agy / Antigravity (Google)

```bash
vp run agy   # or: vp n
```

Agy runs Google's Antigravity CLI in the same isolated VibePod container
workflow. Credentials and configuration are persisted under
`~/.config/vibepod/agents/agy/` and mounted at `/home/agy` inside the container.

Use `--ikwid` to append Agy's permission-skip flag:

```bash
vp run agy --ikwid
```

### Tau (Hugging Face)

```bash
vp run tau   # or: vp t
```

Tau is Hugging Face's minimalist, Pi-inspired terminal coding agent, written in
Python. It is the first non-Node agent in the VibePod matrix. Credentials and
configuration are persisted under `~/.config/vibepod/agents/tau/`, mounted at
`/config` inside the container, where Tau finds them as `~/.tau/`:

| Path in container | Contents |
|---|---|
| `/config/.tau/credentials.json` | Provider credentials written by `/login` (mode `0600`) |
| `/config/.tau/providers.json` | Default provider, per-provider settings, scoped models |
| `/config/.tau/catalog.toml` | Your own providers and models, overlaid on Tau's built-in catalog |
| `/config/.tau/sessions/` | Durable JSONL session history (resume and branching) |

**Authentication.** Start Tau and run the `/login` slash command:

```text
/login              # pick a provider interactively
/login openai
/login openai-codex # OpenAI Codex subscription auth
/model              # choose a model
```

Tau supports OpenAI, Anthropic, the Codex subscription, OpenRouter, Hugging
Face, and any custom OpenAI-compatible endpoint. Saved credentials take
precedence over environment variables and survive container restarts because
they live in the persisted mount.

API keys can also be injected instead of using `/login`:

```yaml
agents:
  tau:
    env:
      OPENAI_API_KEY: sk-...
      HF_TOKEN: hf_...
```

Or per run: `vp run tau -e OPENAI_API_KEY=sk-...`.

**Custom models.** Drop a `catalog.toml` into
`~/.config/vibepod/agents/tau/.tau/catalog.toml` on the host to add providers
and models; it is overlaid on Tau's bundled catalog (scalar fields replace,
`models` merge with your entries first). Tau deliberately ignores project-level
`.tau/catalog.toml`, so a repository cannot redirect your model traffic.

**Proxy and TLS.** Tau uses `httpx`, not Node. VibePod's proxy env applies as
usual: `HTTP_PROXY`/`HTTPS_PROXY` route traffic through `vibepod-proxy`, and
`SSL_CERT_FILE` points at the mounted mitmproxy CA, which `httpx` honors for its
verification context. Streaming responses pass through unchanged.

**Non-interactive mode.** Tau's print mode works with both `vp run` and task
mode:

```bash
vp run tau -p "explain this repo"
vp task create tau "Summarize the README"
```

**Skills.** Tau scans `~/.agents/skills/`, so skills installed via `vp skills`
are mounted at `/config/.agents/skills/<id>` and picked up automatically.

Tau has no auto-approval flag, so `--ikwid` is not supported for it.

### Jcode (1jehuang)

```bash
vp run jcode   # or: vp j
```

Jcode is a resource-focused terminal coding agent written in Rust, distributed
as a single static binary. It supports Anthropic, OpenAI (including the Codex
subscription), Gemini, GitHub Copilot, OpenRouter, Azure, Ollama, LM Studio,
and custom OpenAI-compatible endpoints. Credentials and configuration are
persisted under `~/.config/vibepod/agents/jcode/`, mounted at `/config` inside
the container, where Jcode finds them as `~/.jcode/` and `~/.config/jcode/`:

| Path in container | Contents |
|---|---|
| `/config/.jcode/config.toml` | Main configuration (display, providers, timeouts) |
| `/config/.jcode/auth.json` | Claude/account credentials written by `jcode login` (OpenAI tokens go to `openai-auth.json`) |
| `/config/.jcode/mcp.json` | Global MCP server configuration |
| `/config/.jcode/sessions/` | Session history (resume with `jcode --resume <name>`) |
| `/config/.config/jcode/` | Provider env files for custom endpoints (API keys) |

**Authentication.** Run `jcode login` inside the container:

```bash
vp run jcode -- login --provider claude                # Anthropic OAuth / subscription
vp run jcode -- login --provider anthropic-api         # Anthropic API key
vp run jcode -- login --provider openai --no-browser   # headless: prints the auth URL
```

OAuth-style providers support `--no-browser` (alias `--headless`) so the auth
URL is printed instead of a browser being launched — open the URL on the host,
then paste the callback URL (or code) back into the container prompt, since the
container's localhost callback listener is not reachable from the host browser.
Saved credentials survive container restarts because they live in the
persisted mount.

API keys can also be injected instead of `jcode login`:

```yaml
agents:
  jcode:
    env:
      ANTHROPIC_API_KEY: sk-ant-...
      OPENAI_API_KEY: sk-...
```

Or per run: `vp run jcode -e ANTHROPIC_API_KEY=sk-ant-...`.

**Proxy and TLS.** Jcode's HTTP client (reqwest with rustls) honors
`HTTP_PROXY`/`HTTPS_PROXY` and loads extra CA certificates from
`SSL_CERT_FILE`, both of which VibePod sets when the proxy is enabled, so
traffic routes through `vibepod-proxy` with the mounted mitmproxy CA.

**Non-interactive mode.** Jcode's `run` subcommand works with both `vp run`
and task mode:

```bash
vp run jcode run "explain this repo"
vp task create jcode "Summarize the README"
```

**Skills.** Jcode scans `~/.agents/skills/`, so skills installed via
`vp skills` are mounted at `/config/.agents/skills/<id>` and picked up
automatically.

VibePod sets `JCODE_NO_AUTO_UPDATE=1` so the pinned binary in the image is
never self-updated at runtime. Jcode has no auto-approval flag (its safety
system asks for permission in-session), so `--ikwid` is not supported for it.

### Freebuff (CodebuffAI)

```bash
vp run freebuff   # or: vp fb
```

Freebuff is a free AI coding agent built on the Codebuff platform. Its npm
package is a thin Node launcher that downloads a compiled glibc binary on
first run, so the `vibepod/freebuff` image is glibc-based (Debian Node), not
Alpine. Credentials and configuration are persisted under
`~/.config/vibepod/agents/freebuff/`, mounted at `/freebuff` inside the
container, where the image symlinks `~/.config/manicode` to `/freebuff`:

| Path in container | Contents |
|---|---|
| `/freebuff/settings.json` | Freebuff settings |
| `/freebuff/analytics-id.json` | Analytics ID |
| `/freebuff/projects/<cwd>/chats/<ts>/log.jsonl` | Chat history |

**Authentication.** Freebuff authenticates through its own interactive login
flow:

```bash
vp run freebuff login
```

On first run without a saved session, Freebuff prints "Not authenticated" and
prompts you to press ENTER to log in. Saved credentials survive container
restarts because they live in the persisted mount.

**Resuming a session.** Pass `--continue` (optionally with a conversation id)
through the CLI:

```bash
vp run freebuff -- --continue
vp run freebuff -- --continue <conversation-id>
```

Use `--` so VibePod does not parse the agent's own flags.

**Headless / task mode.** Freebuff has no non-interactive print mode, so
`vp task create freebuff ...` is not supported.

**Skills.** Freebuff scans `~/.agents/skills/`, so skills installed via
`vp skills` are mounted at `/config/.agents/skills/<id>` and picked up
automatically.

**IKWID mode.** Freebuff is a managed TUI with no auto-approval or
permission-skip flag, so `--ikwid` is not supported for it.

### Qwen Code (Qwen)

```bash
vp run qwen   # or: vp q
vp run qwen-cli   # alias of qwen
```

Qwen Code is Alibaba's open-source terminal coding agent (npm
`@qwen-code/qwen-code`, binary `qwen`, Node 22+). It is Claude-Code-inspired
and supports OpenAI-, Anthropic- and Gemini-compatible endpoints, Qwen models,
and any custom provider. Credentials and configuration are persisted under
`~/.config/vibepod/agents/qwen/`, mounted at `/qwen` inside the container,
where the image symlinks `~/.qwen` to `/qwen`:

| Path in container | Contents |
|---|---|
| `/qwen/settings.json` | Settings, model providers, auth selection |
| `/qwen/.env` | Env-file overrides (API keys, base URLs) |
| `/qwen/skills/` | Personal skills (`SKILL.md` folders) |
| `/qwen/` | Memory, session history, commands |

**Authentication.** Run Qwen Code and use its `/auth` command to connect an
Alibaba Cloud Coding Plan, a third-party API key, or a custom endpoint:

```bash
vp run qwen
# then inside the session: /auth
```

Saved credentials survive container restarts because they live in the
persisted mount. API keys can also be injected instead of `/auth`:

```yaml
agents:
  qwen:
    env:
      OPENAI_API_KEY: sk-...
      OPENAI_BASE_URL: https://dashscope.aliyuncs.com/compatible-mode/v1
      OPENAI_MODEL: qwen3-coder-plus
```

Or per run: `vp run qwen -e OPENAI_API_KEY=sk-...`. Qwen Code honors the
standard `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` (alias
`QWEN_MODEL`), `ANTHROPIC_*` and `GEMINI_API_KEY` env vars for its provider
protocols.

**Non-interactive mode.** Qwen Code's headless mode works with both `vp run`
and task mode:

```bash
vp run qwen -p "explain this repo"
vp task create qwen "Summarize the README"
```

**Skills.** Qwen Code scans personal `~/.qwen/skills/` (symlinked to
`/qwen/skills/`), so skills installed via `vp skills` are mounted at
`/qwen/skills/<id>` and picked up automatically. Project-level skills in
`<workspace>/.qwen/skills/` work without extra setup because the workspace is
already mounted.

**IKWID mode.** Qwen Code auto-approves all tool calls in YOLO mode, which
`--ikwid` enables via `--approval-mode=yolo`:

```bash
vp run qwen --ikwid
vp task create qwen "fix the failing test" --ikwid
```

### Cline

```bash
vp run cline   # or: vp cl
```

![Cline CLI started by `vp run cline` in Act mode with auto-approve enabled](../assets/cline.png)

Cline CLI is the terminal edition of the Cline coding agent and shares its
agent core (plan/act modes, MCP servers, rules, skills, checkpoints) with the
VS Code extension. The image installs the npm package `cline`, which ships a
self-contained binary per platform, pins one release and disables the CLI's
background self-update. State is persisted under
`~/.config/vibepod/agents/cline/`, mounted at `/config` inside the container
(`HOME=/config`):

| Path in container | Contents |
|---|---|
| `/config/.cline/data/settings/providers.json` | Provider API keys, OAuth tokens and model selection |
| `/config/.cline/data/settings/global-settings.json`, `cline_mcp_settings.json` | Global settings and MCP servers |
| `/config/.cline/data/sessions/` | Session history (resume with `cline --id <session-id>`) |
| `/config/.cline/rules/`, `/config/.cline/skills/`, `/config/.cline/hooks/` | Global rules, skills and hooks |

**Authentication.** Seed a provider and model once; the settings persist in
the config mount:

```bash
vp run cline -- auth --provider anthropic --apikey sk-ant-... --modelid claude-sonnet-4-6
```

`vp run cline -- auth` opens the interactive setup (Sign in with Cline,
ChatGPT subscription, or your own API key). API keys can also be injected per
provider through the environment, for example `ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, `OPENROUTER_API_KEY` or `CLINE_API_KEY`:

```yaml
agents:
  cline:
    env:
      ANTHROPIC_API_KEY: sk-ant-...
```

Cline picks its provider from the saved settings or `-P/--provider`, not from
VibePod's global `llm` settings, and `--provider` launches are rejected for it
(see [Model providers](../providers.md)).

**Non-interactive mode.** A prompt without `-i` runs a single turn and exits,
with both `vp run` and task mode. Task mode passes `--act`, because without an
explicit mode flag Cline reuses the plan/act mode last selected in the TUI and
a task left in plan mode would never edit files:

```bash
vp run cline -- "explain this repo"
vp task create cline "Summarize the README"
```

**IKWID mode.** Cline auto-approves tool calls by default, but the TUI
remembers a disabled auto-approval toggle; `--ikwid` adds
`--auto-approve true`, which forces auto-approval for every tool for that run:

```bash
vp run cline --ikwid
vp task create cline "fix the failing test" --ikwid
```

**Editor integration.** `cline --acp` is a built-in ACP server, so
`vp run cline --acp` works in any ACP editor — see the [ACP docs](../acp.md).
Configure a provider with `vp run cline -- auth` first; the adapter reuses
those settings.

**Skills.** Cline scans `~/.agents/skills/` (as well as `~/.cline/skills/`),
so skills installed via `vp skills` are mounted at
`/config/.agents/skills/<id>` and picked up automatically.

**Proxy and TLS.** The Cline binary honors `HTTP_PROXY`/`HTTPS_PROXY` and
`NODE_EXTRA_CA_CERTS`, which VibePod sets when the proxy is enabled; the
image also appends the mounted mitmproxy CA to the system bundle, which the
CLI merges into its trust store on every launch. Routing of Cline's API
traffic through the proxy still needs verification against the published
image.

### Junie (JetBrains)

```bash
vp run junie   # or: vp ju
```

![Junie started by `vp run junie` in Brave mode](../assets/junie.png)

Junie is JetBrains' LLM-agnostic coding agent. The image ships the official
Linux release bundle (launcher, JetBrains Runtime and application jar) under
`/opt/junie`. All state lives under `$JUNIE_HOME`, which VibePod points at
`/config/.junie` on the persisted mount
(`~/.config/vibepod/agents/junie/.junie/` on the host):

| Path in container | Contents |
|---|---|
| `/config/.junie/settings.json` | CLI settings (selected model, UI preferences) |
| `/config/.junie/secure_credentials.json` | Junie account tokens and BYOK API keys (there is no Secret Service in the container, so Junie uses this file) |
| `/config/.junie/config.json` | User-level configuration |
| `/config/.junie/mcp/mcp.json` | Global MCP server configuration |
| `/config/.junie/skills/` | User-level skills |
| `/config/.junie/sessions/` | Session history (resume with `junie --session-id <id>`) |

**Authentication.** Start `vp run junie` and log in with your JetBrains
account from the TUI, or use an API key. Generate a Junie API key on
[junie.jetbrains.com/cli](https://junie.jetbrains.com/cli) and pass it as an
environment variable. This also works in task mode, where there is no TUI. In
your [global config](../configuration.md):

```yaml
agents:
  junie:
    env:
      JUNIE_API_KEY: ...
```

Keep the key out of a committed project `.vibepod/config.yaml`; note that
`vp config init junie` copies this `env`, key included, into the project config.
Or per run, from a variable you already exported:
`vp run junie -e JUNIE_API_KEY="$JUNIE_API_KEY"`. For bring-your-own-key, Junie
reads `JUNIE_ANTHROPIC_API_KEY`, `JUNIE_OPENAI_API_KEY`, `JUNIE_GOOGLE_API_KEY`,
`JUNIE_GROK_API_KEY` and `JUNIE_OPENROUTER_API_KEY`, plus
`JUNIE_LITELLM_URL`/`JUNIE_LITELLM_API_KEY` for a LiteLLM proxy. Select the
provider with `JUNIE_LLM_PROVIDER` (or `--provider`) and the model with
`JUNIE_MODEL` (or `--model`). VibePod's global `llm` settings are not mapped for
Junie, because `--model` only accepts names from Junie's built-in list or from
custom model profiles.

**Proxy and TLS.** Junie honors `HTTP_PROXY`/`HTTPS_PROXY`, but its bundled
Java runtime ignores `SSL_CERT_FILE`. When the VibePod proxy is enabled, the
image entrypoint imports the mounted mitmproxy CA into the runtime's trust
store before starting Junie, so HTTPS calls pass through `vibepod-proxy`.

**Non-interactive mode.** `--task` runs a single task and exits, both with
`vp run` and task mode:

```bash
vp run junie -- --task "explain this repo"
vp task create junie "Summarize the README"
```

**Auto-approval.** `--ikwid` appends `--brave` (Brave Mode), which Junie
documents for interactive sessions. Non-interactive runs accept the flag and
ignore it, so `vp task create junie "Fix the failing test" --ikwid` starts, but
`--ikwid` does not change how a task handles approvals.

**Skills.** Junie reads user-level skills from `$JUNIE_HOME/skills/`, so skills
installed via `vp skills` are mounted at `/config/.junie/skills/<id>`, or under
the absolute `JUNIE_HOME` set in `agents.junie.env` or with `-e`. They are not
mounted when that `JUNIE_HOME` is inside the workspace, where the mount points
would end up in the project. Junie reads `.agents/skills/` only inside the
project (`<workspace>/.agents/skills/`), not in the home directory.

Only `/config` is persisted. A `JUNIE_HOME` outside it loses credentials and
session history when the container is replaced, unless you mount a volume at
that path.

**ACP.** `vp run junie --acp` starts `junie --acp=true`.

VibePod sets `JUNIE_SKIP_UPDATE_CHECK=true` so the release pinned in the image
does not update itself at runtime.

### Cursor CLI (Anysphere)

```bash
vp run cursor   # or: vp cu
```

![Cursor CLI started by `vp run cursor`, waiting for the first login](../assets/cursor.png)

Cursor CLI (`cursor-agent`) is the terminal agent from the makers of the Cursor
editor. It is closed source and ships as a self-contained package (bundled
Node.js runtime) from `downloads.cursor.com`; the image pins one release and
tracks new ones from Cursor's installer script. Models are served through your
Cursor account (`--model`, `/model` or `cursor-agent models`), so VibePod's
global `llm` settings do not apply to it. State is persisted under
`~/.config/vibepod/agents/cursor/`, mounted at `/config` inside the container
(`HOME=/config`):

| Path in container | Contents |
|---|---|
| `/config/.cursor/cli-config.json` | CLI settings (permissions, approval mode, model, release channel) |
| `/config/.config/cursor/auth.json` | Login tokens written by `cursor-agent login` |
| `/config/.cursor/projects/`, `/config/.cursor/chats/` | Per-workspace trust, chat history (resume with `cursor-agent --resume=<id>`) |
| `/config/.cursor/mcp.json`, `/config/.cursor/skills/` | Global MCP servers and personal skills |

**Authentication.** Log in once; the CLI prints a `cursor.com/loginDeepControl`
URL and polls for completion, so opening it in the host browser is enough (no
callback port is involved):

```bash
vp run cursor -e NO_OPEN_BROWSER=1 -- login
```

Or use an API key from the Cursor dashboard instead:

```yaml
agents:
  cursor:
    env:
      CURSOR_API_KEY: key_...
```

Or per run: `vp run cursor -e CURSOR_API_KEY=key_...`.

**Proxy and TLS.** VibePod enables Node's environment proxy support with
`NODE_USE_ENV_PROXY=1`. When the proxy is enabled, VibePod also supplies
`HTTP_PROXY`/`HTTPS_PROXY` and `NODE_EXTRA_CA_CERTS` pointing at the mounted
mitmproxy CA. Routing of Cursor's API traffic through the proxy still needs
verification against the published image.

**Non-interactive mode.** Print mode works with both `vp run` and task mode.
It refuses a workspace it has not been told to trust, so task mode always
passes `--trust`, with or without `--ikwid`: a detached task cannot answer
Cursor's workspace-trust prompt (interactive runs ask once per workspace and
remember the answer in the config mount). `--trust` only marks the workspace as
trusted; it does not skip command approvals, which is what `--ikwid` is for:

```bash
vp run cursor -- --trust -p "explain this repo"
vp task create cursor "Summarize the README"
```

**IKWID mode.** `--ikwid` adds `--force` (alias `--yolo`), which runs every
command not explicitly denied:

```bash
vp run cursor --ikwid
vp task create cursor "fix the failing test" --ikwid
```

**Editor integration.** `cursor-agent acp` is a built-in ACP server, so
`vp run cursor --acp` works in any ACP editor — see the [ACP docs](../acp.md).
Log in with `vp run cursor -- login` first; the adapter reuses those
credentials.

**Skills.** Cursor scans `~/.agents/skills/` (as well as `~/.cursor/skills/`
and `~/.claude/skills/`), so skills installed via `vp skills` are mounted at
`/config/.agents/skills/<id>` and picked up automatically.

The image pins Cursor's release channel to `static` in `cli-config.json` on
every start. That is the CLI's only switch for its background self-update,
which would otherwise download each new ~550 MB package into the config mount
while the image keeps running its own pinned copy.

### Warp Agent CLI (Warp)

```bash
vp run warp   # or: vp w
```

![Warp Agent CLI started by `vp run warp`, signed in, with the workspace's `AGENTS.md` and a skill loaded](../assets/warp.png)

The Warp Agent CLI (`warp`) runs the agent from the Warp terminal app in any
terminal. It is closed source and ships as a single binary from
`releases.warp.dev`; the image pins one build and tracks new ones from Warp's
download endpoint. Models are served through your Warp account (`/model`), and
its bring-your-own-key support (`/api-keys`) takes OpenAI, Anthropic and Google
keys but no custom endpoint, so VibePod's global `llm` settings and
`--provider` do not apply to it. State is persisted under
`~/.config/vibepod/agents/warp/`, mounted at `/config` inside the container
(`HOME=/config`):

| Path in container | Contents |
|---|---|
| `/config/.config/warp-terminal/cli/settings.toml` | CLI settings and execution profiles (permissions, command denylist) |
| `/config/.local/state/warp-terminal/` | Conversation database and logs (`warp-cli/warp.log`) |
| `/config/.local/share/keyrings/` | Keyring holding the login, provider API keys and MCP credentials |
| `/config/.agents/skills/`, `/config/.agents/AGENTS.md` | Personal skills and global rules |

**Authentication.** Start the agent and follow the device login: the CLI shows
a verification link and a code, and opening the link in the host browser is
enough (no callback port is involved). The login is remembered across runs:

```bash
vp run warp
```

Or use a Warp API key instead, which skips the login:

```yaml
agents:
  warp:
    env:
      WARP_API_KEY: <your-api-key>
```

Or per run: `vp run warp -e WARP_API_KEY=<your-api-key>`.

**Keyring.** Warp stores its login only in the Secret Service keyring and has
no file fallback, and a container has neither a session bus nor a keyring. The
image therefore starts a private D-Bus session bus and a GNOME keyring (secrets
component only) before the agent, unlocked automatically, with its files on
the config mount. That keyring is protected by the permissions of the config
directory, like the credential files other agents keep there. Set
`VP_WARP_KEYRING=0` to run without it; Warp then asks for the login on every
start unless `WARP_API_KEY` is set.

**Proxy and TLS.** Warp honours `HTTP_PROXY`/`HTTPS_PROXY` and `SSL_CERT_FILE`
natively, which VibePod supplies when the proxy is enabled. Besides its own
API, Warp sends telemetry to RudderStack and Sentry on start; both show up in
the proxy log and can be blocked with the proxy filter.

**IKWID mode.** `--ikwid` adds `--auto-approve`, which starts every new
conversation with auto-approve on. By default that also bypasses Warp's command
denylist; set `auto_approve_bypasses_command_denylist = false` under
`[agents.warp_agent.other]` in `settings.toml` to keep the denylist in force:

```bash
vp run warp --ikwid
```

**Interactive only.** The Warp Agent CLI takes no prompt argument and has no
print mode or ACP server, so task mode (`vp task create warp`) and
`vp run warp --acp` are not available.

**Skills.** Warp scans `~/.agents/skills/`, so skills installed via
`vp skills` are mounted at `/config/.agents/skills/<id>` and picked up
automatically.

VibePod sets `WARP_TUI_DISABLE_AUTOUPDATE=1`. The background self-update would
otherwise stage each new ~250 MB build into the config mount while the image
keeps running its own pinned copy.

### Aider (Aider AI)

```bash
vp run aider   # or: vp ai
```

The default image is `vibepod/aider:latest`, built from
[`docker/aider`](https://github.com/VibePod/vibepod-agents/tree/main/docker/aider)
in vibepod-agents. To try a local build of that image, tag it `:local`, which
VibePod does not pull automatically:

```bash
docker build -t vibepod/aider:local docker/aider
VP_IMAGE_AIDER=vibepod/aider:local vp run aider
```

Aider is an open-source pair-programming agent written in Python. The image
installs one pinned `aider-chat` release from PyPI, together with git, and
tracks new releases there. Aider talks to the model providers directly with
your API keys; it has no account of its own. State is persisted under
`~/.config/vibepod/agents/aider/`, mounted at `/config` inside the container
(`HOME=/config`):

| Path in container | Contents |
|---|---|
| `/config/.env` | API keys and other settings Aider loads on start |
| `/config/.aider.conf.yml` | Personal config file: any command-line option, in YAML |
| `/config/.aider.model.settings.yml`, `/config/.aider.model.metadata.json` | Custom model settings and context-window/price metadata |
| `/config/.aider/` | OpenRouter key from the browser login (`oauth-keys.env`), analytics id, model metadata caches |
| `/config/.gitconfig` | Optional git identity for Aider's commits |

The same config, `.env` and model files in the repository root or working
directory are read from the mounted workspace as well.

**API keys and models.** Pass the key of your provider as an environment
variable, or put it into `~/.config/vibepod/agents/aider/.env` on the host.
Without `--model`, Aider picks a default from the first key it finds
(Anthropic, DeepSeek, OpenAI, Gemini, Vertex AI, OpenRouter):

```yaml
agents:
  aider:
    env:
      ANTHROPIC_API_KEY: sk-ant-...
```

Or per run: `vp run aider -e OPENAI_API_KEY=sk-... -- --model gpt-4o`.

Without any key, Aider offers to log in to OpenRouter in the browser. That
login waits for a callback on `localhost` inside the container, which the
browser on the host cannot reach, so it does not complete; use an API key.

**OpenAI-compatible endpoints and local models.** Set `OPENAI_API_BASE` and
`OPENAI_API_KEY` and prefix the model with `openai/`
(`-- --model openai/<name>`); for Ollama set `OLLAMA_API_BASE` and use
`ollama_chat/<model>`. See [local models](../llm.md) for reaching a server on
the host. VibePod's global `llm` settings and `--provider` do not apply to
Aider.

**Chat history stays in the project.** Aider writes `.aider.chat.history.md`,
`.aider.input.history` and its repository map cache `.aider.tags.cache.v4` to
the git root of the project, which is the mounted workspace, exactly as a host
install does. VibePod leaves them there: the history belongs to the project,
`-- --restore-chat-history` reloads the chat of the project you are in, and a
single file on the config mount would mix the history of every project. Until
they are ignored, Aider offers on every start to add `.aider*` (and `.env`, if
the project has one) to `.gitignore`; `-- --no-gitignore` skips that.

**Git commits.** Aider commits each change it makes (`--auto-commits`), and
before editing a file with uncommitted changes it commits those first
(`--dirty-commits`). Commits are made with `--no-verify`, so pre-commit hooks
do not run unless you pass `--git-commit-verify`, and the message carries a
`Co-authored-by: aider (<model>)` trailer. They use the identity from the
repository's own git config or from `~/.config/vibepod/agents/aider/.gitconfig`;
your host's global git config is not mounted. Without either, the image falls
back to `VibePod <vibepod@users.noreply.github.com>`, which keeps Aider from
writing its placeholder identity into the repository's `.git/config`. Turn
commits off with `-- --no-auto-commits` or `auto-commits: false` in
`.aider.conf.yml`. In a directory that is not a git repository Aider offers to
create one; `-- --no-git` skips that.

**IKWID mode.** `--ikwid` adds `--yes-always`, which answers every
confirmation with yes (adding files to the chat, creating files, editing files
outside the chat). Shell commands the model suggests always need an explicit
yes, so with `--yes-always` they are never run; Aider has no mode that runs
them unattended.

```bash
vp run aider --ikwid
```

**Task mode.** `vp task create aider "<prompt>"` runs
`aider --yes-always --message "<prompt>"`: Aider sends the one message, applies
and commits the edits, and exits. A task cannot answer confirmations, so
`--yes-always` is always passed and `--ikwid` adds nothing. That also means a
task adds `.aider*` to the project's `.gitignore` unless it is ignored already,
and creates a repository in a directory that has none; pass `-- --no-gitignore`
or `-- --no-git` to prevent either. A prompt that is a single word starting
with `-` is read as an option. Name the files to work on after `--`, for
example `vp task create aider "add type hints" -- src/app.py`.

**Network, proxy and TLS.** Aider and the libraries it uses (litellm, httpx,
requests) honour `HTTP_PROXY`/`HTTPS_PROXY` and the CA bundles VibePod sets
(`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`), so everything goes through the proxy.
Besides the provider APIs, litellm downloads its model price and
context-window list from `raw.githubusercontent.com` on every start, Aider
fetches the same list at most once a day into `~/.aider/caches`, and OpenRouter
models load `openrouter.ai/api/v1/models`. When the proxy filter blocks these,
Aider falls back to the copy bundled with the image. On first use, the `/web`
command downloads pandoc from GitHub into `~/bin` on the config mount to turn
pages into Markdown; if that fails, it adds the page as HTML.

VibePod sets `AIDER_CHECK_UPDATE=false` and `AIDER_ANALYTICS=false`. The
version check would offer a pip self-upgrade of the pinned image, and the
analytics opt-in question Aider shows to some users would block tasks, where
`--yes-always` would answer it with yes on your behalf. Set either to `true` under `agents.aider.env` to
turn it back on.

**Resume.** Aider prints no resume hint and keeps no session store; reload the
previous chat of the project with `vp run aider -- --restore-chat-history`.

**Not available.** Aider ships no ACP server, so `vp run aider --acp` is not
available, and it has no `SKILL.md` discovery, so `vp skills` installs are not
mounted for it.

## Hermes Agent (`hermes`) — developer preview

Hermes is Nous Research's self-improving agent: it keeps cross-session memory,
writes its own skills, and is not primarily a coding TUI. VibePod runs its
interactive CLI; the `gateway` daemon, cron jobs and messaging bridges are out
of scope.

`vp run hermes` starts the classic Python REPL. The Ink TUI is available with
`vp run hermes -- --tui`.

![Hermes Agent started by `vp run hermes`, listing its tools and skills](../assets/hermes.png)

> The default `vibepod/hermes` image is built on the official
> `nousresearch/hermes-agent` image and pins one of its CalVer release tags
> (`v2026.9.7`). Upstream no longer publishes to PyPI, so the image tracks the
> Docker release line instead. Hermes is pre-1.0, so `vp run` and `vp task`
> print a developer-preview warning.

**First run.** Hermes has no usable provider until it is given credentials. Run
`hermes setup` once inside the container — it persists to the mounted config at
`~/.config/vibepod/agents/hermes/`, which is the container's `/opt/data` state
volume. Configure OpenAI-compatible endpoints through Hermes's own provider
setup too.

**Global LLM wiring is not supported.** Set `llm.enabled: false` in your
VibePod configuration when running Hermes. Interactive, task, and ACP launches
reject enabled global LLM wiring before starting a container, rather than
silently using a different provider or model. The pinned Hermes runtime
prioritizes saved provider settings, does not use `OPENAI_BASE_URL` for its
main custom-provider endpoint, and restricts API keys by endpoint host. Its
ACP adapter also has no provider/model launch flags. Hermes-native provider
setup remains supported; VibePod does not rewrite Hermes's saved settings.

**Rootless Podman** needs Podman 4.3 or newer. The pinned Hermes image must
boot as root and then drop to its own `hermes` user (UID 10000); it exits if
started directly as an arbitrary UID. On a rootless Podman engine VibePod
therefore launches Hermes with `--userns=keep-id:uid=10000,gid=10000` and
`--user 0:0` instead of the plain `keep-id` used for other agents: the image
bootstraps as namespace root, and the `hermes` user it drops to is your host
user, so files written to the workspace and config directory stay owned by
you on the host. An explicit `HERMES_UID`/`HERMES_GID` (or `PUID`/`PGID`)
other than `10000` is rejected there, since Hermes would drop to a UID
outside that mapping.

**Headless one-shot:**

```bash
vp task create hermes "summarize this repository"
```

**Write sandbox.** Hermes restricts its `write_file`/`patch` tools to the
directory prefixes in `HERMES_WRITE_SAFE_ROOT`. The official image ships
`/opt/data` alone, which would leave the project mount read-only, so VibePod
sets `/opt/data:/workspace`. With `--acp` the workspace host path is appended
too, because editors send absolute host paths. To widen it further, extend the
value rather than replacing it — VibePod appends to whatever you set:

```yaml
agents:
  hermes:
    env:
      HERMES_WRITE_SAFE_ROOT: "/opt/data:/workspace:/extra/path"
```

**Editor integration.** Hermes ships its own ACP adapter as the separate
`hermes-acp` console script, which the official image already provides, so
`vp run hermes --acp` works in any ACP editor — see the [ACP docs](../acp.md).

**Skills.** Hermes scans `~/.agents/skills/` only when `skills.external_dirs`
is set in its `config.yaml` — there is no environment-variable override — so
the image seeds that key on every start. Skills installed via `vp skills` are
then mounted at `/opt/data/.agents/skills/<id>` and picked up automatically.
Editing `external_dirs` yourself disables the seeding; VibePod never
overwrites a value you set.

**IKWID mode.** Hermes auto-approves tool calls in YOLO mode, which `--ikwid`
enables via `--yolo`:

```bash
vp run hermes --ikwid
vp task create hermes "fix the failing test" --ikwid
```
