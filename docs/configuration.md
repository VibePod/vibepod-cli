# Configuration

VibePod merges configuration from four sources in order, with each layer overriding the previous:

1. **Built-in defaults**
2. **Global config** — `~/.config/vibepod/config.yaml`
3. **Project config** — `.vibepod/config.yaml` in the current directory
4. **Environment variables** — override specific keys at runtime

Run `vp config path` to print the exact paths in use, and `vp config show` to print the fully merged result.

## Full reference

```yaml
# Config format version (always 1)
version: 1

# Agent to run when no argument is given to `vp run`
# Alias `devstral` resolves to `vibe`.
default_agent: claude

# Pull the latest image before every run (default: true)
# Can be overridden per agent with agents.<agent>.auto_pull
auto_pull: true

# Remove untagged vibepod images after a pull (default: true)
# When a pull retags `latest`, the previous image stays behind untagged
# (`vibepod/claude   <none>`) and such images accumulate over time. With
# auto_clean every pull sweeps the whole `vibepod/` namespace, so leftovers
# from earlier pulls are cleared too. Tagged images, images of other
# namespaces, and images still used by a container are never removed — an
# image held by a container is picked up by a later sweep instead.
auto_clean: true

# Remove the container automatically when it stops (default: true)
auto_remove: true

# Primary Docker network created and used by VibePod
network: vibepod-network

# Log level: debug | info | warning | error
log_level: info

# Disable colour output
no_color: false

# Relabel VibePod's own bind mounts for SELinux (default: false)
# Only has an effect on an SELinux-enforcing Linux host. Adds the `z` option to
# the workspace and ~/.config/vibepod mounts so containers may access them.
# This PERMANENTLY changes the SELinux label of those host directories; see
# SELinux in the quickstart before enabling it.
selinux_relabel: false

# Mount .git/config, .git/hooks and .git/info read-only in the workspace
# (default: true, global config only). See Git metadata below.
protect_git: true

agents:
  claude:
    enabled: true
    image: vibepod/claude:latest
    auto_pull: null # Per-agent override: true/false, or null to use global auto_pull
    env: {} # Extra environment variables passed to the container
    volumes: [] # Extra mounts, `docker run -v` syntax (see Mounting volumes)
    ports: [] # Ports to publish on the host, `docker run -p` syntax
    init: [] # Optional shell commands run before agent startup
    overlay: true # Set false to ignore the project's .vibepod/overlay/ (see Project overlays)
    # acp_command: ACP adapter command for `vp run <agent> --acp` (editor
    # integration via the Agent Client Protocol). Defaults exist for claude,
    # gemini, qwen, codex, opencode, copilot, auggie, jcode, vibe, hermes
    # and junie;
    # override with a list, or a string parsed with shell quoting rules. Not
    # present by default — just add the key to override.
    # acp_command: ["npx", "-y", "@agentclientprotocol/claude-agent-acp"]

  gemini:
    enabled: true
    image: vibepod/gemini:latest
    env: {}
    volumes: []
    ports: []
    init: []

  opencode:
    enabled: true
    image: vibepod/opencode:latest
    env: {}
    volumes: []
    ports: []
    init: []

  vibe:
    enabled: true
    image: vibepod/devstral:latest
    env: {}
    volumes: []
    ports: []
    init: []

  auggie:
    enabled: true
    image: vibepod/auggie:latest
    env: {}
    volumes: []
    ports: []
    init: []

  copilot:
    enabled: true
    image: vibepod/copilot:latest
    env: {}
    volumes: []
    ports: []
    init: []

  codex:
    enabled: true
    image: vibepod/codex:latest
    env: {}
    volumes: []
    ports: []
    init: []

  pi:
    enabled: true
    image: vibepod/pi:latest
    env: {}
    volumes: []
    ports: []
    init: []

  agy:
    enabled: true
    image: vibepod/agy:latest
    env: {}
    volumes: []
    ports: []
    init: []

  tau:
    enabled: true
    image: vibepod/tau:latest
    env: {}
    volumes: []
    ports: []
    init: []

  jcode:
    enabled: true
    image: vibepod/jcode:latest
    env: {}
    volumes: []
    init: []

  freebuff:
    enabled: true
    image: vibepod/freebuff:latest
    env: {}
    volumes: []
    ports: []
    init: []

  qwen:
    enabled: true
    image: vibepod/qwen:latest
    env: {}
    volumes: []
    ports: []
    init: []

  dsh:
    enabled: true
    image: vibepod/dsh:latest
    env: {}
    volumes: []
    ports:
      - "127.0.0.1:3080:3081" # Web UI; container side must stay 3081
    init: []

  hermes:
    enabled: true
    image: vibepod/hermes:latest
    env: {}
    volumes: []
    ports: []
    init: []

  cline:
    enabled: true
    image: vibepod/cline:latest
    env: {}
    volumes: []
    ports: []
    init: []

  junie:
    enabled: true
    image: vibepod/junie:latest
    env: {}
    volumes: []
    ports: []
    init: []

  cursor:
    enabled: true
    image: vibepod/cursor:latest
    env: {}
    volumes: []
    ports: []
    init: []

  warp:
    enabled: true
    image: vibepod/warp:latest
    env: {}
    volumes: []
    ports: []
    init: []

# Connect agents to a local or remote LLM server (Ollama, vLLM, etc.)
llm:
  enabled: false
  base_url: "" # Server endpoint URL
  api_key: "" # Auth token (set to "ollama" for Ollama)
  model: "" # Model name passed to the agent

# vibepod-board connection for `vp board work` (see Board automation)
board:
  url: "" # Board URL, such as http://localhost:3000
  token: "" # Project-scoped board API token; never passed to agents
  push: true # Push branches when the board asks; false is --no-push
  require_fetch: false # Block a task whose remote cannot be fetched; true is --require-fetch

logging:
  enabled: true
  image: vibepod/datasette:latest
  db_path: ~/.config/vibepod/logs.db
  ui_port: 8001 # Port for the Datasette UI

proxy:
  enabled: true
  strict: true # agents join an internal network, the proxy is the only way out
  image: vibepod/proxy:latest
  db_path: ~/.config/vibepod/proxy/proxy.db
  ca_dir: ~/.config/vibepod/proxy/mitmproxy
  ca_path: ~/.config/vibepod/proxy/mitmproxy/mitmproxy-ca-cert.pem
  filter:
    mode: open # open | allow | deny
    allow: []
    deny: []
```

## Environment variables

These variables override the corresponding config keys without editing any file:

| Variable               | Config key          | Example                                  |
| ---------------------- | ------------------- | ---------------------------------------- |
| `VP_DEFAULT_AGENT`     | `default_agent`     | `VP_DEFAULT_AGENT=vibe`                  |
| `VP_AUTO_PULL`         | `auto_pull`         | `VP_AUTO_PULL=true`                      |
| `VP_AUTO_CLEAN`        | `auto_clean`        | `VP_AUTO_CLEAN=false`                    |
| `VP_LOG_LEVEL`         | `log_level`         | `VP_LOG_LEVEL=debug`                     |
| `VP_NO_COLOR`          | `no_color`          | `VP_NO_COLOR=true`                       |
| `VP_SELINUX_RELABEL`   | `selinux_relabel`   | `VP_SELINUX_RELABEL=true`                |
| `VP_DATASETTE_PORT`    | `logging.ui_port`   | `VP_DATASETTE_PORT=9001`                 |
| `VP_PROXY_ENABLED`     | `proxy.enabled`     | `VP_PROXY_ENABLED=false`                 |
| `VP_PROXY_STRICT`      | `proxy.strict`      | `VP_PROXY_STRICT=false`                  |
| `VP_PROXY_FILTER_MODE` | `proxy.filter.mode` | `VP_PROXY_FILTER_MODE=allow`             |
| `VP_LLM_ENABLED`       | `llm.enabled`       | `VP_LLM_ENABLED=true`                    |
| `VP_LLM_BASE_URL`      | `llm.base_url`      | `VP_LLM_BASE_URL=http://localhost:11434` |
| `VP_LLM_API_KEY`       | `llm.api_key`       | `VP_LLM_API_KEY=ollama`                  |
| `VP_LLM_MODEL`         | `llm.model`         | `VP_LLM_MODEL=qwen3:14b`                 |
| `VP_BOARD_URL`         | `board.url`         | `VP_BOARD_URL=http://localhost:3000`     |
| `VP_BOARD_TOKEN`       | `board.token`       | `VP_BOARD_TOKEN=vbp_...`                 |
| `VP_CONFIG_DIR`        | _(config root)_     | `VP_CONFIG_DIR=/custom/path`             |
| `VP_PROFILE`           | `profile`           | `VP_PROFILE=work`                        |

The `profile` key selects the active [credential profile](profiles.md); the
`--profile` flag on `vp run`, `vp task create`, and `vp doctor claude` takes
precedence over both the variable and the config key.

### Image overrides

Each agent image can be overridden individually:

| Variable                 | Agent                               |
| ------------------------ | ----------------------------------- |
| `VP_IMAGE_CLAUDE`        | claude                              |
| `VP_IMAGE_GEMINI`        | gemini                              |
| `VP_IMAGE_OPENCODE`      | opencode                            |
| `VP_IMAGE_VIBE`          | vibe                                |
| `VP_IMAGE_DEVSTRAL`      | vibe (legacy; `VP_IMAGE_VIBE` wins)   |
| `VP_IMAGE_AUGGIE`        | auggie                              |
| `VP_IMAGE_COPILOT`       | copilot                             |
| `VP_IMAGE_CODEX`         | codex                               |
| `VP_IMAGE_PI`            | pi                                  |
| `VP_IMAGE_AGY`           | agy                                 |
| `VP_IMAGE_TAU`           | tau                                 |
| `VP_IMAGE_JCODE`         | jcode                               |
| `VP_IMAGE_FREEBUFF`      | freebuff                            |
| `VP_IMAGE_QWEN`          | qwen                                |
| `VP_IMAGE_DSH`           | dsh                                 |
| `VP_IMAGE_HERMES`        | hermes                              |
| `VP_IMAGE_CLINE`         | cline                               |
| `VP_IMAGE_JUNIE`         | junie                               |
| `VP_IMAGE_CURSOR`        | cursor                              |
| `VP_IMAGE_WARP`          | warp                                |
| `VP_DATASETTE_IMAGE`     | datasette (logs UI)                 |
| `VP_PROXY_IMAGE`         | proxy                               |
| `VP_SKILLS_ENGINE_IMAGE` | skills-engine (used by `vp skills`) |

Set `VP_IMAGE_NAMESPACE` to change the prefix for all default images at once:

```bash
VP_IMAGE_NAMESPACE=myorg vp run claude
# pulls myorg/claude:latest
```

For end-to-end examples (extending a base image and assigning a brand-new image to an agent), see [Agents > Image customization workflows](agents/index.md#image-customization-workflows).

## Project-level config

Use `vp config init` in your repository to create `.vibepod/config.yaml` automatically when it does not already exist:

```bash
vp config init
```

If `.vibepod/config.yaml` already exists, this command exits without modifying it; run `vp config init --force` to replace the file.

This writes a minimal starter file:

```yaml
version: 1
```

To copy a full agent block into the project config, pass the agent name:

```bash
vp config init claude
```

This adds `agents.claude` to `.vibepod/config.yaml` (creating the file if needed). If `agents.claude` is already present, the command exits without modifying the file.

Then add only the keys you want to override. Project config is merged on top of global config and defaults.

```yaml
# .vibepod/config.yaml
default_agent: opencode
agents:
  opencode:
    env:
      OPENAI_BASE_URL: https://my-internal-proxy/v1
    init:
      - apt-get update
      - apt-get install -y ripgrep
```

`agents.<agent>.init` runs inside the container before the agent process starts. Commands run with `/bin/sh -lc` and `set -e` (startup stops on the first failed command).

Commit this file to share project defaults with your team.

## Publishing ports

By default no user-defined ports are published, so anything the agent starts inside the container — a dev server, web UI, or debugger — is unreachable from the host. `agents.<agent>.ports` publishes container ports on the host using the same syntax as `docker run -p`:

```yaml
# .vibepod/config.yaml
agents:
  claude:
    ports:
      - "8000:8000" # host:container
      - "127.0.0.1:9229:9229" # bind to a specific host interface
      - "6000:6000/udp" # UDP
      - "3000" # container port on a random host port
```

Published ports are not available in [strict network mode](#strict-network-mode).

!!! warning "Always quote port entries"
    YAML 1.1 parses unquoted `host:container` pairs as base-60 numbers:
    `- 22:22` loads as the integer `1342` and would publish the wrong port.
    Out-of-range results (e.g. `3000:30` → `180030`) are rejected at startup,
    but in-range ones are not detectable — quote every entry.

Like other agent keys, a project-level `ports` list replaces the global one for that agent. The list applies to both `vp run` and `vp task` containers; note that two containers cannot publish the same host port at the same time, so a fixed host port limits you to one such container per agent.

For a one-off override, `vp run` (and the agent alias commands) accept a repeatable `-p/--publish` flag with the same syntax. When given, it replaces the resolved config list for that run — the last level of the defaults → global → project → CLI chain:

```bash
vp run claude -p 127.0.0.1:3090:3081 -p 6000:6000/udp
```

## Mounting volumes

Custom volumes expose extra host files or persistent caches to an agent. Set `agents.<agent>.volumes` in the global config (`~/.config/vibepod/config.yaml`) or the project's `.vibepod/config.yaml`. The list applies to both `vp run` and `vp task` containers for that agent. A project-level list replaces the global list; `volumes: []` clears it for a project.

### Add volumes step by step

1. From your workspace directory, create the host directories to share. Bind sources must exist before launch:

    ```bash
    mkdir -p .vibepod data output
    printf 'example input\n' > data/sample.txt
    ```

2. Add this complete example to `.vibepod/config.yaml`. If you already have a config, merge these settings into it. Replace `claude` with your agent's configuration key when using another agent:

    ```yaml
    version: 1
    agents:
      claude:
        volumes:
          - "./data:/datasets:ro"
          - "./output:/results:rw"
          - "pip-cache:/root/.cache/pip:rw"
    ```

3. Inspect the merged settings and launch the agent from that workspace:

    ```bash
    vp config show
    vp run claude
    ```

4. Ask the agent to read `/datasets/sample.txt` and write a result to `/results/result.txt`. The input is read-only through `/datasets`; the result appears in the host's `output/result.txt`. The runtime creates the named volume `pip-cache` on first use and reuses it on later launches. Its contents persist when the agent container is removed. Choose a cache target that matches the cache location your agent or tool actually uses.

Mounts are set when a container is created. Restart `vp run` or create a new task container to apply changes to an existing session.

### Mount syntax and options

Each entry is a quoted string in `SOURCE:TARGET[:MODE]` format:

- **SOURCE** is an existing host file or directory, or a runtime-managed named volume. Host paths may be absolute (`/srv/datasets`), start with `~` (`~/datasets`), or be relative (`./data`, `../shared-lib`). Config paths resolve against the workspace, **not** the `.vibepod` directory. Use `./data` for a local directory: a bare name such as `data` or `pip-cache` means a named volume. Volume names must start with a letter or digit and contain only letters, digits, `_`, `.`, or `-`. VibePod rejects missing host paths rather than letting the runtime create them.
- **TARGET** must be an absolute Linux container path, regardless of host platform. It cannot be `/` or an exact path VibePod already mounts, such as `/workspace`, the agent's config directory, or `/etc/vibepod-proxy-ca`. Other managed targets depend on enabled features. Nested mounts such as `/workspace/data` are allowed, but hide the underlying contents at that path while mounted. Duplicate targets in the final custom list are rejected; paths are normalized before collision checks.
- **MODE** is `rw` (read-write, the default) or `ro` (read-only). Supported additional options are `z` and `Z` for SELinux relabeling, combined with commas, for example `ro,z` or `rw,Z`. Other runtime options such as `cached`, `delegated`, or `U` are not accepted; neither are `ro` and `rw` together. VibePod never relabels these volumes itself, even with `selinux_relabel` enabled: add `z` (shared) or `Z` (private) only when the path is not also used by host services — see [SELinux](quickstart.md#selinux).
- **Same-path shorthand**: a single absolute POSIX host path, such as `"/srv/datasets"`, is shorthand for `/srv/datasets:/srv/datasets` with read-write access. Relative paths, `~` paths, and named volumes require an explicit target; use an explicit mapping to set a mode.

### One-off mounts

`vp run` (and agent alias commands) accept a repeatable `-v/--volume` flag with the same syntax, including the same-path shorthand. The flag **adds** to the configured list; a flag entry replaces only the configured entry at the same container path. Relative flag paths resolve against the current directory:

```bash
vp run claude -v "./alternate-data:/datasets:ro" -v "~/shared:/shared:ro"
```

With the configuration above, this replaces `/datasets` and adds `/shared`, while keeping `/results` and the pip cache. Create both host directories before running the command. For `vp task` containers, use the configuration list.

To mount a host directory at the same path in the container, pass only the absolute host path:

```bash
# Same path on the host and in the container:
vp run claude --volume /my/path
# Equivalent explicit mapping:
vp run claude --volume /my/path:/my/path
```

To make the workspace itself available at its host path as well as at `/workspace`, use `--workspace-system-path` instead of a volume; see [Workspace at its host path](cli-reference.md#workspace-at-its-host-path).

### Permissions, security, and platform behavior

- A read-write bind mount lets the agent change or delete host files directly. Prefer `ro` for reference data and grant write access only where needed. Read-only mounts still expose their contents; avoid mounting credentials or other secrets unless required for the task. `ro` applies only to that mount: in the example, `data` is also reachable through the writable `/workspace/data` path. For data that must be protected from writes, use a source outside the workspace and ensure it has no other writable mount.
- Mount mode does not grant filesystem permissions. The container's runtime user needs permission to read the source and, for `rw`, write to it. For permission errors, check host ownership and permissions as well as mount mode. VibePod uses `keep-id` with rootless Podman; see [Using Podman](quickstart.md#using-podman-instead-of-docker). Named volumes also need permissions suitable for the tool using them.
- On SELinux hosts, `z` requests a shared label for multiple containers; `Z` requests a private label for one container. Relabeling changes host labels: use it only on directories intended for container access and avoid system directories. A private label can interfere with concurrent containers sharing the source.
- With Docker Desktop or a Podman machine, bind sources must be accessible to the runtime's VM. Check its file-sharing settings if an existing host path fails to mount. With a remote runtime, VibePod checks source existence locally, but the runtime mounts paths on its own host; it does not upload local files.
- On native Windows, drive-qualified sources are supported. Use YAML single quotes to preserve backslashes, for example `'C:\Users\me\datasets:/datasets:ro'`. Inside WSL, use paths visible in WSL, such as `/mnt/c/Users/me/datasets`. Container targets remain Linux paths.

!!! warning "Review project volume settings before launch"
    A committed `.vibepod/config.yaml` can request mounts of sensitive host paths
    such as `~/.ssh`. Review its `volumes` settings before running an agent in
    a project you did not write, including settings inherited from global config.

## Git metadata

Your workspace is your own working copy, and git on your machine runs programs
that the repository names: hooks, `core.fsmonitor`, `core.pager`, filters. If
an agent could write `.git/config`, a shell prompt or editor that calls
`git status` would run its command on the host.

`vp run` and `vp task` therefore mount `.git/config`, `.git/hooks` and
`.git/info` read-only, for submodules and linked worktrees too, and make sure
the agent cannot swap the `.git` directory for its own. Once
`extensions.worktreeConfig` is set, as `git sparse-checkout` does, git also
reads `config.worktree` files; these are read-only as well, and VibePod creates
missing ones empty so that the agent cannot create them. The same goes for the
files this configuration includes (`include.path`, `includeIf`) where they are
in the workspace, at any depth; every `includeIf` counts, whatever its
condition, since the agent can switch branches. The `.git` file in
each submodule's working tree, which tells git where the submodule's metadata
is, is read-only too, and the directories that lead to it cannot be renamed or
removed. A submodule that keeps its metadata in a `.git` directory of its own
gets the same protection as the workspace. VibePod finds submodules in the
index, as `git status` does, with `git ls-files` and the repository's
fsmonitor and hooks turned off. The agent can still create a `commondir` file
in a git directory, which would send git on the host to a configuration of its
choosing. VibePod renames such a file to `commondir.removed-by-vibepod` before
each launch, with a warning, and when the agent's container exits: a small
background process, started after the container is created and before it
starts, waits for it for as long as it runs, and an attached `vp run` also does
it as it ends. If that process cannot be started, the container is removed
without having started and the launch fails. While the agent runs, git on the
host in that workspace can still be redirected. Commits, branches,
stashes, fetches and `git worktree add` work as usual. What changes for the
agent:

- `git config`, `git remote add`, `git branch -m` and `git sparse-checkout`
  fail with "could not write config file". For a commit identity the agent can
  use `git config --global`, which stays in its container.
- `git push -u` and `git checkout -b x origin/x` do their work but do not record
  the upstream branch.
- Tools that install git hooks (husky, pre-commit) fail in the container; run
  them on the host.
- Files that the git configuration includes from the working tree cannot be
  changed, not even by `git checkout` or `git pull`.
- Submodules cannot be moved or removed (`git mv`, `git rm`), and moving a file
  into or out of a directory that leads to a submodule fails with "Invalid
  cross-device link" (`mv` copies instead).

A writable volume of your own (`--volume`, `agents.<agent>.volumes`) that holds
these read-only files or lies among them, such as the workspace itself or a
directory above it, would make them writable at its own path. VibePod does not
launch with one; mount it read-only instead.

For a session that needs any of this, launch with `VP_PROTECT_GIT=false`, or set
`protect_git: false` in the global config. In `.vibepod/config.yaml` the setting
is ignored, since agents can write that file.

This covers the repository's own git metadata. Agents can still write other
files that host tools run, such as `package.json` scripts, `.vscode/tasks.json`
or a hooks directory inside the working tree that `core.hooksPath` points to.
Look at those before you use them.

An agent can also create a repository of its own anywhere in the workspace:
git on the host uses a `.git` file or directory in a subdirectory when it runs
there. If the agent also adds a submodule entry for that directory to the
index, which it has to be able to write, `git status` in the top directory runs
git there too, since it looks into every submodule. A repository nested in the
workspace that is not a submodule of it, such as an ignored clone, is not
protected either.

## Session and task records

Interactive runs (`vp run`) write a row to the `sessions` table in the logging
database (`logging.db_path`, default `~/.config/vibepod/logs.db`, viewable in
the Datasette UI via `vp logs start`). Background tasks (`vp task create`)
write a row to the `tasks` table in `tasks.db` in the config directory;
inspect it with `vp task list --json` or `vp task status <id> --json`.

Besides the full image reference, each record tracks image provenance for
traceability and auditing:

| Column | Content |
|---|---|
| `image_tag` | The tag (or digest) portion of the image reference, e.g. `0.18.0` |
| `image_hash` | The image ID reported by the container engine (`sha256:…`) |
| `agent_version` | The agent's own version, read from the image label `vibepod.agent.version` (falling back to `org.opencontainers.image.version`) |

All three columns are best-effort and nullable: an untagged reference stores
`image_tag` as `NULL`, and images without version labels store `agent_version`
as `NULL`. Databases created by older VibePod versions are migrated
automatically on first use.

## The built-in proxy

VibePod starts a `vibepod-proxy` container alongside every agent. It acts as an HTTP(S) MITM proxy and logs all outbound requests to a SQLite database viewable in the Datasette UI (`vp logs start`).

The proxy is reachable inside the Docker network as `http://vibepod-proxy:8080`. It is not published on a host port.

[Strict network mode](#strict-network-mode), on by default, needs the proxy, so
turn both off together. To disable the proxy globally:

```yaml
proxy:
  enabled: false
  strict: false
```

Or at runtime:

```bash
VP_PROXY_ENABLED=false VP_PROXY_STRICT=false vp run claude
```

!!! note "Podman users"
    The proxy relies on container-name DNS resolution over the `vibepod-network`
    network. If you use Podman with the CNI backend, install the `dnsname`
    plugin (e.g. `podman-plugins` on Fedora, `golang-github-containernetworking-plugin-dnsname`
    on Debian/Ubuntu) and recreate the network. See [Quickstart — Using Podman](quickstart.md#using-podman-instead-of-docker) for full instructions.

### Allow/deny filtering

Filtering is opt-in; the default mode `open` passes and logs everything
(today's behavior). In `allow` mode only listed hosts pass; in `deny` mode
everything passes except listed hosts. Patterns: `example.com` matches that
host exactly, `*.example.com` matches subdomains (not the apex).

```bash
vp proxy filter status
vp proxy filter mode allow
vp proxy filter allow add api.anthropic.com
vp proxy filter allow add "*.github.com"
vp proxy filter deny add example.com
vp proxy filter mode open        # back to no filtering; lists are kept
```

One shared proxy evaluates a separate policy for every VibePod agent container.
Each launch receives an opaque policy identity and is also bound to its source
container after startup. This prevents a later launch from replacing the rules
of an already-running agent. Unidentified clients continue to use the global
filter.

Profile changes apply immediately to every running container using that
profile—no proxy restart is needed. Project filter settings and
`VP_PROXY_FILTER_MODE` are captured when each container starts, so changing
either affects new launches only. The effective profile and live mode are shown
by `vp list` in the `PROFILE` and `PROXY MODE` columns and in its JSON rows as
`profile` and `proxy_mode`.

Blocked requests return `403` (HTTPS tunnels are refused at `CONNECT`) and are
logged with `blocked = 1` in the proxy database. Invalid policy configuration
is rejected instead of silently falling back to `open`; an identified launch
whose policy files are missing or malformed fails closed.

The `vp proxy filter` commands act on the **active profile**. For the
`default` profile they write the global config; for a named profile they write
`profiles/<name>/filter.yaml` (seeded from the global settings on first
write), so switching profiles also switches the filter mode and lists. Pass
`--profile <name>` to manage another profile's filter without switching.

A project-level `.vibepod/config.yaml` filter section or
`VP_PROXY_FILTER_MODE` takes precedence over the global values (for a profile
with its own `filter.yaml`, only `VP_PROXY_FILTER_MODE` still overrides the
mode). Project and environment overrides are launch-specific and never replace
the shared global fallback.

Custom proxy images must implement per-source policies, stream gRPC/Connect
bodies like VibePod proxy 0.6.0, and expose these OCI image labels:

```dockerfile
LABEL io.vibepod.proxy.policy-schema="2"
LABEL io.vibepod.proxy.version="0.6.0"
```

VibePod checks the configured image—and an already-running proxy—before
launching a proxied agent. An image with a missing or different schema label,
or a missing version label or one below 0.6.0, is rejected with an upgrade
error.

!!! warning "Filtering is not a network sandbox"
    The filter controls requests that use the injected proxy. A container can
    override its proxy environment or attempt a direct connection unless a
    separate network-control layer prevents that. VibePod warns when explicit
    `HTTP_PROXY` or `HTTPS_PROXY` values bypass its identified proxy URL.
    [Strict network mode](#strict-network-mode) is that layer.

### Strict network mode

Strict network mode is on by default. Without it the proxy is only a path
the container is asked to take: `HTTP_PROXY` points at it, but
`curl --noproxy '*' https://example.com` or any tool that ignores proxy
variables still connects directly. Strict network mode removes the direct
route, so the allow/deny filter and the request log cover everything that
leaves the container.

Turning it off is an explicit choice, for good or for one launch:

```yaml
proxy:
  strict: false
```

```bash
vp run claude --no-strict-network
vp task create claude "summarize the diff" --no-strict-network
VP_PROXY_STRICT=false vp board work
```

`--strict-network` turns it back on for one launch when the config disables
it. `vp board work` follows the config key and the environment variable.

Strict mode needs the proxy: with `proxy.enabled: false` the launch is
refused until strict mode is turned off as well. Launches that strict mode
cannot honor stop with an error rather than quietly running unconfined.
`proxy.strict` and `VP_PROXY_STRICT` accept only `true` or `false`;
any other value stops the launch instead of being read as "off".

How it works:

- VibePod creates a second network, `<network>-internal`
  (`vibepod-network-internal` by default), as a Docker *internal* network.
  Containers on it get no route to the outside. On Docker Engine 28.0 or
  newer the network is also created with gateway mode `isolated`, so it has
  no address on the host either.
- The agent container joins only that network.
- The proxy joins both networks: it receives agent traffic on the internal
  one and reaches the internet over the regular one.

`vp list` marks such containers with `strict` in the `NETWORK` column (JSON
key `network`), and they carry the label `vibepod.strict-network=true`.

What changes for the agent:

- **Published ports are refused.** An internal network cannot publish ports,
  so a launch with `agents.<agent>.ports`, `--publish`, or an agent web UI
  (such as `dsh`, which publishes one by default) stops with an error instead
  of starting without them. `codex login` needs
  its callback port: log in once with
  `vp run codex --no-strict-network login`.
- **Only HTTP(S) leaves the container.** Git over SSH, database connections
  and other raw TCP or UDP traffic have no route. Use HTTPS remotes.
- **Tools that ignore proxy variables fail** instead of bypassing the proxy.
- **Host services go through the proxy.** A local model server on
  `host.docker.internal` is reached by the proxy, not by the agent, and in
  `allow` mode needs an allow-list entry.
- **Extra networks must be internal too.** `--network <name>` is refused
  unless that network was created with `docker network create --internal`,
  and the compose-network prompt is skipped. A routed network would give the
  container a way around the proxy. VibePod also warns when such a network
  still has an address on the host: create it with
  `-o com.docker.network.bridge.gateway_mode_ipv4=isolated` (and
  `gateway_mode_ipv6=isolated` if it has IPv6) on Docker Engine 28.0 or newer.
  Attach only networks whose services you trust: one that also has a routed
  network could relay traffic past the proxy, and VibePod cannot detect that.
- **External names do not resolve inside the container.** The proxy resolves
  them. Tools that look a host up before connecting through the proxy fail.

Limits:

- An allowed host can still carry data out. Strict mode decides *where*
  traffic may go, not *what* it contains: keep the allow-list short.
- Containers in strict mode share one internal network and can reach each
  other on it.
- Before Docker Engine 28.0 an internal network keeps a gateway address on
  the host, so services listening on all host interfaces stay reachable from
  the container. A proxy or DNS server running on the host would be a way
  out. VibePod warns on such an engine, and when the network was created
  before an upgrade and is not isolated yet. A network with IPv6 counts as
  isolated only when both its IPv4 and IPv6 gateways are.
- Docker Engine before 23.0.11, and 24.0 to 25.0.4, can forward DNS lookups
  from internal networks (CVE-2024-29018), which leaves lookups as a way to
  leak data. VibePod warns when it starts a strict container on such an
  engine.
- The container still shares the host kernel; this is network confinement,
  not a virtual machine.
- A project `.vibepod/config.yaml` can set `proxy.strict: false` like any
  other key. Force strict mode per launch (`--strict-network`,
  `VP_PROXY_STRICT=true`) when the project itself is not trusted.

!!! note "Podman"
    Strict network mode has been developed against Docker's internal
    networks and is not yet verified on Podman.
