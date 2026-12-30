# NOCA Managed Harness Task Execution

This document describes the task-execution path implemented by the `noca task` command group today.

![Implemented NOCA architecture](architecture.svg)

---

## Table of Contents

- [1. Overview](#1-overview)
- [2. Implemented Commands](#2-implemented-commands)
- [3. Transport](#3-transport)
- [4. Task Launch](#4-task-launch)
- [5. Task Control and Concurrency](#5-task-control-and-concurrency)
- [6. State and Logs](#6-state-and-logs)

---

## 1. Overview

### 1.1 Scope

This document defines the current behavior of:

- `noca sandbox create [--name <name>] [--codex] [--parser] [--lite] [--base-tag <tag>] [--agent-image <image>] [--pull-policy always|missing|never] [--skip-image-verification]`, including exact-name validation, registry login, and refresh behavior for the selected sandbox base image
- `noca task start <target> --task-id <id> [--query "..."]`
- `noca task session start|status|terminate`, `noca task view <target>`, and direct `noca task send <target> --service ... --method ... --path ...` Lite requests
- `noca task list|status|result|events|logs|pause|stop|inject|respond`
- `noca task feedback list|show`
- the local preflight that requires a sandbox-to-VM link for task starts
- the sandbox parser flag stored locally and mirrored into the sandbox agent config
- task metadata written to `~/.noca/sandboxes.yaml`
- the in-sandbox harness and Codex log paths used by managed task launches

This document does not define:

- any stdin-driven JSON task protocol
- any bridge process or control socket
- direct in-container use of the agent's `lite-*` commands; callers should use the `noca task session` and lite request commands instead

### 1.2 Terminology

| Term | Definition |
|---|---|
| **CLI** | The `noca` binary. In the implemented managed task flow, it launches and controls persisted harness tasks inside a sandbox through `openshell sandbox exec`. |
| **Managed sandbox** | An OpenShell-managed sandbox tracked in `~/.noca/sandboxes.yaml`. |

## OpenShell gateway contract

The public gateway surface is fixed to `start`, `status`, `info`, `select`, `stop`, and `destroy`. NOCA accepts exactly OpenShell `v0.1.4`.

`gateway start` creates or restarts the managed schema-2 gateway. The CLI uses mTLS user RPC authorization; OpenShell owns sandbox bearer-token bootstrap and lifecycle. TLS remains enabled and unauthenticated protected RPCs are denied. The service uses file-backed Ed25519 JWT keys with upstream session defaults, a pinned supervisor image, and an explicit Docker Unix socket. On macOS the numeric supervisor callback address comes from Docker host-network DNS and is included in server certificate SANs; Linux uses loopback. Gateway configuration preflight must pass before service startup.

For a new gateway, `start` computes all deterministic artifact contents and hashes before atomically creating a `provisioning` manifest without replacement. It then creates or verifies each planned artifact. Rerunning `start` after interruption recreates missing artifacts, accepts exact hash matches, and refuses renderer or on-disk drift without overwriting it.

The managed launchd/systemd identity is derived from the canonical gateway-state path and is stable across registration names. Before a lifecycle mutation, NOCA reconciles the exact service with its PID, executable, UID, configuration, port, and SQLite database users. Unknown database holders cause a non-mutating failure. `stop` persists `stopped` only after the job, process, listener, and database handle are gone; it does not automatically escalate to SIGKILL. Incompatible manifest schemas and unowned service identities are rejected.

Gateway ownership is always `owned`; other manifest values are invalid. `select` accepts only the exact managed name. Status, info, stop, and sandbox operations use the manifest binding instead of an arbitrary active OpenShell registration. `destroy` requires confirmation, inventories and deletes every sandbox individually across all workspaces, clears the local registry, and then removes the exact service, registration, and gateway state while retaining the pinned binary cache.

Task commands, managed log reads, router policy repairs/probes, and VM unlink cleanup carry the exact manifest gateway and endpoint. Sandbox-specific calls carry the record's workspace, defaulting explicitly to `default`. Incomplete or mismatched bindings fail before runtime resolution. Router startup is independent of gateway availability and never creates OpenShell providers or inference routes. The generated sandbox policy authorizes the fixed HTTP endpoint `http://host.openshell.internal:8090/v1`; port overrides and conflicting advertised URLs are rejected. `router probe` repairs only the owned router policy block before probing. Inventory uses `--page-size`/`--page-token`; asynchronous accepted deletions are reconciled before removing state.

OpenShell release archives and their separate official checksum manifests use fixed `v0.1.4` URLs. Exact external binaries are linked into the NOCA cache after a version probe; their targets are never overwritten or removed.
| **Linked VM** | A VM record associated with a sandbox through `noca sandbox link <sandbox> <vm>`. Its IP is written into `/app/config/config.toml` inside the sandbox as `[services].base_host`. |
| **Parser-enabled sandbox** | A sandbox whose local record has `parser_enabled: true` and whose in-sandbox `/app/config/config.toml` has `[parser].enabled = true`. |
| **Harness task** | A persisted task managed by the native agent module or Codex entrypoint inside the sandbox. |
| **Active task ID** | The task identifier stored as `active_task_id` in `~/.noca/sandboxes.yaml`. |

### 1.3 Design Summary

| Property | Current behavior |
|---|---|
| Launch mechanism | `openshell sandbox exec -n <sandbox> --no-tty --timeout 5 -- sh -lc "<nohup command>"` |
| In-sandbox entrypoint | `python3 -m noca_agent` (native); `python3 /app/run_with_harness.py` (Codex) |
| Input protocol | CLI flags only |
| Output protocol | Human-readable stdout for command status; JSON payloads are pretty-printed for read commands |
| Task tracking | Local sandbox metadata (`active_task_id`, `active_task_runs_dir`, `last_task_start_at`) plus harness state under the internal runs directory |
| Concurrency model | One active harness task per sandbox target |
| Stop mechanism | `noca task stop <target> --task-id <id>` delegates to the harness stop command |
| VM requirement | `task start` requires the sandbox to be linked to a VM first |
| Parser state | `noca sandbox create --parser` and `sandbox edit --parser/--no-parser` toggle only `[parser].enabled` in the sandbox agent config; Codex rejects parser creation and edit flags |

### 1.4 Sandbox Base Image Credentials

`noca sandbox create` prepares registry access before it invokes OpenShell. The native agent image comes from the GitHub Container Registry: the default is `ghcr.io/nvidia/noca:latest`, or `ghcr.io/nvidia/noca:<tag>` when `sandbox create --base-tag <tag>` is set; `--lite` uses the same image. `--codex` selects the locally built `noca-codex:local` image with default pull policy `never`, accepts only `noca-codex:local` as an explicit `--agent-image`, and cannot be combined with `--base-tag`, `--parser`, or `--lite`. Build the Codex image before creating a sandbox; it is not published to a container registry.

When a pull is required for a `ghcr.io` image and both `NOCA_REGISTRY_USERNAME` and `NOCA_REGISTRY_TOKEN` are set, the CLI logs Docker into `ghcr.io` through a temporary `DOCKER_CONFIG`, passing the token on stdin. A token without a username is rejected. Without them, and for every custom registry, the pull uses the operator's existing Docker credentials.

When `--pull-policy` is omitted, an untagged image or `:latest` is always refreshed, while a versioned tag or digest is pulled only if absent locally. Explicit `always` forces a pull, `missing` reuses a local hit and pulls on a miss, and `never` requires a local hit without logging in. The CLI passes a temporary `DOCKER_CONFIG` to OpenShell only when it authenticated to the registry, and removes that config after creation or failure; pulled layers remain in the local Docker cache. A rollback selects a previously validated version with `--base-tag <tag>` and creates a replacement sandbox; changing defaults does not mutate existing sandboxes. If `AWS_ENV=1`, registry login and pulling are skipped and default sandbox creation uses the already-present local image `noca-agent:latest`, including in Lite mode (Codex mode uses `nemocua/agent:latest`). Unset, `0`, and other AWS values retain the registry behavior.

`--skip-image-verification` explicitly bypasses native/Lite agent image signature verification for one creation. It also skips registry manifest-digest resolution so unsigned local images without `RepoDigests` can be used. Pair it with `--pull-policy never` to require the selected local image without pulling. Creation records `image_verification_skipped: true` in local sandbox metadata and JSON output. The default remains verification enabled; package compatibility, ownership checks and MCP runtime protection checks are unchanged.

The same AWS switch applies to VM service-package resolution. With `AWS_ENV=1`, an exact service version must be supplied through `--service-tag` or `noca_services_version`. On a cache miss, the CLI invokes `aws s3 cp --only-show-errors` for `<service_package_s3_base_uri>/noca-controllers-<platform>-v<version>.<extension>`. There is no default base URI: set `NOCA_SERVICE_PACKAGE_S3_BASE_URI` or `service_package_s3_base_uri` to an `s3://` URI. The legacy environment and config settings remain supported. This path uses the AWS credential chain exposed to the AWS CLI, normally the EC2 instance profile, and does not contact the release API.

### 1.5 VM Service Package Distribution and Authentication

Signed controller packages come from [NVIDIA/NOCA releases](https://github.com/NVIDIA/NOCA/releases). The CLI accepts controller-only tags (`services-v<version>`) and combined CLI and controller tags (`v<version>`). An unset or `latest` version selects the newest compatible published release, including prereleases, with both the target archive and its signed `.manifest.json` asset. Explicit versions accept an optional leading `v`. For an explicit version, the CLI uses a valid cached package if available. Otherwise it checks `services-v<version>` first and tries `v<version>` only if the first tag returns HTTP 404.

Public requests are anonymous. A `401`, `403`, or `404` from GitHub triggers at most one authenticated retry with `GH_TOKEN`, `GITHUB_TOKEN`, or a credential from `gh auth token --hostname github.com`. GitHub CLI is selected from known installation paths. Tokens are sent only to HTTPS `api.github.com` and `github.com` on the default HTTPS port and are stripped when a redirect leaves those origins. Asset API requests use `Accept: application/octet-stream`; compatible metadata without an API URL uses `browser_download_url`. The resolver checks an advertised GitHub `sha256:` digest when present. `service_release_api_url` or `SERVICE_RELEASE_API_URL` overrides the release API, without forwarding GitHub credentials to other hosts.

Archives from GitHub or S3 require an adjacent signed `<archive-name>.manifest.json` file. The CLI verifies its Ed25519 signature with the embedded signing key, checks artifact identity, SHA-256, and byte size, and validates the HTTPS transport manifest before publishing the pair to its private cache. Cached pairs are verified on reuse and before deployment. Missing or invalid manifests stop deployment; there is no unsigned fallback. Mirrors must preserve the original signed files. Sandbox image registry authentication is separate from service-package resolution.


### 1.6 Windows and Linux VM Service Lifecycle

The CLI controls active Windows and Linux service-package bundles through:

```bash
noca vm services status <name>
noca vm services start <name>
noca vm services stop <name>
noca vm services restart <name>
```

The bundle consists of Computer on port `8000`, Browser on `8001`, and Terminal on `8002`. The remote `active-stage.json` marker is authoritative for the package version and directory. On Windows, the scheduled task is only a launcher and is not treated as proof that detached service processes remain alive. Start registers a one-time trigger for one minute later and also calls `Start-ScheduledTask` immediately. This preserves one retry if an interactive desktop becomes available by that trigger time. Authenticated readiness success clears the pending trigger without replacing the running task. An already-running start also clears the trigger, and the retry acquires the VM lock and skips an already-live bundle. Stop unregisters the exact active-version task, canceling any pending retry before processes are terminated. Linux launches the active stage's existing `run_executables.sh` in detached background mode and has no lifecycle supervisor.

Observation verifies each listener's executable path against the expected binary beneath the active stage, then performs authenticated HTTPS checks using the stage's existing CA and final token entry. Windows obtains paths from `Win32_Process.ExecutablePath`; Linux discovers listening PIDs with `lsof` and resolves paths through `/proc/<pid>/exe`. Aggregate states are `running`, `degraded`, `partial`, `stopped`, `conflict`, `unreachable`, and `error`. `unreachable` identifies SSH connection, authentication, and timeout failures; `error` identifies non-connectivity failures such as unsupported platforms, invalid stage markers, and remote inspection errors. Computer `/health/live` determines liveness while `/health/ready` determines readiness. Browser and Terminal `/health` determine both.

Stop refuses any foreign listener, terminates only processes whose executable paths match the active bundle, and verifies that all three ports are free. Windows first stops, disables, and unregisters the exact active-version scheduled task if needed. Linux sends `SIGTERM` to exact stage binaries and escalates remaining processes to `SIGKILL` after a bounded wait. Start is idempotent when already running, refuses conflicts, reconciles an owned partial bundle, launches the exact active stage, waits for authenticated package verification, and observes the resulting processes again. Restart performs stop and start under one uninterrupted VM-side lock and does not start if stop fails. After forced Linux termination, stop waits for both owned processes and listeners to disappear. Launch assets are validated before stopping for start/restart.

All mutating lifecycle commands, installation, and credential refresh acquire the same nonblocking VM-side OS lock. Competing operations return `another service operation is in progress`; status remains unlocked. A persistent remote owner holds the lock through commands and verification. Windows scheduled launchers join their active owner or acquire the lock independently for a retry, and a second launch gate prevents overlap if the owner is terminated. Older clients that do not participate in this protocol cannot be coordinated.

Lifecycle operations never write `service-auth-token` or `service-tls`, never generate credentials, and never update the local credential registry. Existing linked sandboxes therefore keep the same authentication material. Supported service platforms are `windows`, `linux-x86_64`, and `linux-arm64`; other platforms fail explicitly before connecting.

Every lifecycle failure returns a nonzero process exit code. Text output renders an available status before the error. JSON output always emits the structured lifecycle status first and includes an `error` field on failure, even though the command still exits nonzero.

---

## 2. Implemented Commands

### 2.1 Start or Resume

```bash
noca task start <target> --task-id <id> [--query "..."]
```

Behavior:

1. Resolves the fixed OpenShell `v0.1.4` runtime bound to the managed gateway manifest and the sandbox workspace.
2. Verifies the target sandbox is linked to a VM.
3. Rejects conflicting active tasks reported by the harness.
4. Native/Codex launches use their runtime entrypoint with `--config`, `--state-dir`, and `run --query ... --mode sequential` or `resume`.
5. Native/Codex waits for the launched process to acknowledge ownership in persisted events.
6. Stores `active_task_id`, `active_task_runs_dir`, and `last_task_start_at` in `~/.noca/sandboxes.yaml`.
7. Prints a human-readable success line.

Use `--query` for a brand-new task. Omit `--query` when resuming an existing task with the same task ID.

For a new native-agent task, `--approve-tools` pre-approves all available tools, without individual approval prompts. It defaults to false. Resume retains the saved policy, so passing this flag without `--query` is rejected. Codex runs without approval prompts and rejects explicit `--approve-tools` flags, including `--approve-tools=false`.

### 2.2 Read Commands

```bash
noca task list <target>
noca task status <target> --task-id <id>
noca task result <target> --task-id <id>
noca task events <target> --task-id <id> [--after SEQ] [--limit N]
noca task logs <target> --task-id <id> [--limit N]
noca task feedback list <target> --task-id <id>
noca task feedback show <target> --task-id <id> --request-id <id>
```

Native tasks invoke `python3 -m noca_agent`; Codex invokes `/app/run_with_harness.py --config /app/config/config.toml --state-dir <runs-dir>`. Both use the shared SQLite task-store command envelope. Task logs read persisted events. Plan inspection and task destruction are unsupported for these runtimes.

`task events --after SEQ` returns events whose sequence is strictly greater than the non-negative cursor, in ascending order. An explicit `--after 0` starts at the beginning. With `--after`, a positive `--limit N` returns the first N matches; without `--after`, it retains the latest N behavior. Omitting `--limit` returns all matching events. Resume polling from the last returned sequence, since sequence numbers can have gaps. An unchanged poll returns an empty event list.

### 2.3 Control Commands

```bash
noca task pause <target> --task-id <id>
noca task stop <target> --task-id <id>
noca task inject <target> --task-id <id> --message "..."
noca task respond <target> --task-id <id> --request-id <id> --message "..."
```

`pause`, `inject`, and `respond` delegate to the harness and print a short confirmation or updated state. `stop` clears matching local active-task metadata after the runtime confirms termination.

### 2.4 Sandbox Runtime And Parser Flag

```bash
noca sandbox create --codex
noca sandbox create --parser
noca sandbox edit <sandbox> --parser
noca sandbox edit <sandbox> --no-parser
```

Behavior:

1. `create --codex` creates the OpenShell sandbox from the locally built `noca-codex:local` image, installs the embedded Codex config, configures Codex to use the `noca/general` model alias for inference, and saves `agent_runtime: codex` in `~/.noca/sandboxes.yaml`.
2. `create --parser` creates the OpenShell sandbox, rewrites `/app/config/config.toml` so `[parser].enabled = true`, then saves `parser_enabled: true` in `~/.noca/sandboxes.yaml`.
3. `edit --parser` and `edit --no-parser` rewrite the sandbox config first and update local metadata only after the rewrite is confirmed.
4. The parser rewrite changes only `[parser].enabled`; parser `model`, `base_url`, `api_key`, and `timeout` remain owned by the packaged agent config.
5. Codex rejects `--parser` at creation and parser edits after creation.
6. VM link/unlink is independent and changes the shared `[services]` settings for native, Lite, and Codex: VM connection settings—host, the required HTTPS schemes for Computer, Browser, and Terminal services, CA path, and service authentication—and the OpenShell network policy for the linked VM service endpoints and allow rules.

### 2.5 Lite Entry Points

```bash
noca task session start <target> [--session-id <id>] [--force]
noca task view <target>
noca task send <target> --service <computer|browser|terminal> --method <GET|POST|DELETE> --path <service-path> [--json '<body>'] [--param key=value]... [--timeout <seconds>]
noca task session status <target> [--session-id <id>] [--limit <n>]
noca task session terminate <target> [--status succeeded|failed|interrupted]
noca sandbox tools <target>
```

These are the Lite task entrypoints. The `task` commands require a local sandbox record with `lite: true`; all except `task session status` also require a linked VM. `sandbox tools` on a Lite sandbox returns the Lite route catalog. `sandbox create --lite` creates a native-agent sandbox (`agent_runtime: native` plus `lite: true`), so each command runs the matching `lite-*` command of the native agent through the same `openshell sandbox exec` path as other native commands:

| CLI command | Agent command | Exec timeout |
|---|---|---|
| `task session start` | `lite-start [--session-id <id>] [--force]` | 30 s |
| `task view` | `lite-view` | 90 s |
| `task send` | `lite-request --service ... --method ... --path ... [--json ...] [--param ...]... [--timeout N]` | request timeout + 30 s |
| `task session status` | `lite-status [--session-id <id>] [--limit <n>]` | 30 s |
| `task session terminate` | `lite-terminate --status <status>` | 30 s |
| `sandbox tools` | `lite-tools` | 30 s |

The agent replies with its `{"ok","data","error"}` envelope. The CLI prints `data` as pretty-printed JSON, and an agent error surfaces as `noca-agent: <code>: <message>`. If the sandbox's agent image predates Lite, the CLI reports that the image does not support Lite mode and that the sandbox should be recreated with a newer agent image.

`task session start` starts a Lite session; when `--session-id` is omitted, the agent generates the id. One session runs at a time: a start while a session is running fails with `session_running` unless `--force` is supplied, which ends the running session as `interrupted` first. Starting with an id that already exists fails with `session_exists`.

`task view` captures a screenshot in the running session, saves the PNG in the sandbox at `<state_dir>/lite/<session>/screenshots/<seq>.png`, and returns `session_id`, `seq`, `path`, `width`, `height`, `state_id`, `media_type`, and the base64 `screenshot`. The `state_id` is required by the computer routes that act on the screen (`/actions`, `/mouse/*`, `/keyboard/*`).

`task send` sends one service request in the running session. The CLI validates `--service`, `--method`, `--path`, JSON syntax, `--param key=value` syntax, and `--timeout` (1..600 seconds, default 60) before invoking OpenShell. The agent enforces a strict route allowlist: `--path` must be a route listed by `sandbox tools` for that service and method. Path parameters such as `/operation/{operation_id}` accept 1–128 letters, digits, `_`, `.`, `:`, or `-`. Queries go in `--param`; a path containing `?`, `#`, `%`, `\`, `//`, or `.`/`..` segments fails with `invalid_path`, and an unlisted route fails with `unknown_route`. The response is `session_id`, `seq`, `service`, `method`, `path`, `route`, `mutating`, `status_code`, `headers`, and `body`; HTTP error statuses are returned as data, not as command errors.

`task session status` returns the running session, or the given or most recent session, with `request_count`, `error_count`, and its recent requests (default 20, maximum 1000).

`task session terminate` ends the running session with `--status succeeded|failed|interrupted` (default `succeeded`).

`sandbox tools` returns the allowed route catalog: `{"version":2,"tools":[{name,service,method,path,mutating,available,description}]}`.

The agent stores Lite state in `<state_dir>/lite.sqlite3`, separate from `tasks.sqlite3`, with a `sessions` table and a `requests` table. Request bodies are redacted and truncated; response bodies are not stored.

```bash
# CLI call
noca task send sbx_lite --service browser --method POST --path /navigation/go_to_url --json '{"session_id":"browser-1","url":"https://example.com"}'

# OpenShell exec argv
openshell sandbox exec -n sbx_lite --no-tty --timeout 90 -- sh -c 'set -eu; if [ -f /app/runtime.env ]; then set -a; . /app/runtime.env; set +a; fi; exec "$@"' noca-native python3 -m noca_agent --config /app/config/config.toml [--mcp-registry /sandbox/.noca/mcp/servers.yaml] --state-dir /app/.noca_runs lite-request --service browser --method POST --path /navigation/go_to_url --json '{"session_id":"browser-1","url":"https://example.com"}'
```

Lite sandboxes require `agent_runtime: native` and the current native agent commands. Create Lite sandboxes with `noca sandbox create --lite`.

---

## 3. Transport

### 3.1 User to CLI

| Channel | Direction | Format | Description |
|---|---|---|---|
| `argv` | User -> CLI | shell arguments | Command, sandbox target, task ID, and flags |
| `stdin` | User -> CLI | not used | No stdin task protocol is implemented |
| `stdout` | CLI -> User | plain text or pretty JSON | Status lines and harness read payloads |
| `stderr` | CLI -> User | plain text | Errors and diagnostics |
| `exit code` | CLI -> User | integer | Success/failure of the command |

### 3.2 CLI to Sandbox

| Channel | Direction | Format | Description |
|---|---|---|---|
| `openshell sandbox exec` argv | CLI -> OpenShell | shell arguments | Executes the harness entrypoint inside the sandbox |
| sandbox stdout | Sandbox -> CLI | plain text / JSON | Harness responses |
| sandbox stderr | Sandbox -> CLI | plain text | Diagnostics from the in-sandbox process |
| process exit code | Sandbox/OpenShell -> CLI | integer | Indicates command success/failure |

### 3.3 Harness Command Shape

The CLI invokes the harness entrypoint with an internal runs directory:

```sh
# Native runtime
python3 -m noca_agent --config /app/config/config.toml \
  --mcp-registry /sandbox/.noca/mcp/servers.yaml \
  --state-dir /app/.noca_runs <command> ...
# Codex runtime
python3 /app/run_with_harness.py --config /app/config/config.toml \
  --state-dir /app/.noca_runs <command> ...
```

The runtime `--state-dir` value is an internal CLI implementation detail and is not exposed as a public NOCA flag.

---

## 4. Task Launch

### 4.1 Sequence

![NOCA native task flow showing start, status, feedback, resume and result commands](noca-message-schema.svg)

The CLI checks the VM link and existing tasks before launching the sandbox runtime. Once the runtime acknowledges startup, the CLI records the active task ID. Use `noca task status` to check progress and `noca task result` to read the outcome.

### 4.2 Success Output

On success, the CLI prints:

```text
Started harness task <task-id> in sandbox <target>
```

### 4.3 Failure Cases

The launch fails if any of the following is true:

- the sandbox record does not exist locally
- no VM is linked to the sandbox
- the harness reports a conflicting active task
- `openshell sandbox exec` fails
- the task does not become visible in harness status before timeout
- writing updated sandbox metadata fails

When the sandbox is not linked, the error message instructs the user to run:

```text
noca sandbox link <sandbox> <vm>
```

---

## 5. Task Control and Concurrency

### 5.1 Single Active Task Per Target

The implemented concurrency rule is:

- one active harness task per sandbox target
- no CLI-side queueing
- no multi-agent task-control protocol at the CLI boundary

Before a start, the CLI asks the harness for active tasks on that target. If another task is already active, the new start is rejected. If the active task ID matches the requested task ID, the command is treated as a resume path.

### 5.2 Stop and Destroy

`noca task stop` invokes the runtime stop command and waits for termination. If the stopped task matches `active_task_id`, the CLI clears `active_task_id` and `active_task_runs_dir` from local sandbox metadata.

---

## 6. State and Logs

### 6.1 Local Sandbox Registry

The managed task path stores local metadata in:

```text
~/.noca/sandboxes.yaml
```

Relevant sandbox fields include:

| Field | Meaning |
|---|---|
| `id` | Sandbox name |
| `state` | Last known sandbox state |
| `linked_vm` | Linked VM ID |
| `linked_vm_host` | Linked VM IP address |
| `agent_runtime` | Optional sandbox runtime marker; `codex` selects the Codex harness and shared SQLite task-store protocol |
| `parser_enabled` | Whether the sandbox agent config should run screenshot parser |
| `lite` | Whether the sandbox is persisted in Lite mode; Lite sandboxes use `agent_runtime: native` |
| `active_task_id` | Currently tracked harness task ID |
| `active_task_runs_dir` | Internal harness runs directory for the active task |
| `last_task_start_at` | Last time the CLI started or resumed a task |
| `last_refresh_at` | Last local refresh/update time |

Sandbox list, status, and info output derive an `interface` value from this metadata: `lite` when `lite` is true and `regular` otherwise. The same `interface` field is included in their JSON sandbox records and displayed in the full and simple TUI sandbox views. The internal lifecycle `mode` is not used for this distinction.

### 6.2 In-Sandbox Logs

Native and Codex task launches redirect stdout and stderr to `<state-dir>/<task-id>/agent.log`. The default state directory is `/app/.noca_runs`, so the default path is:

```text
/app/.noca_runs/<task-id>/agent.log
```

The standard launcher uses `>agent.log 2>&1`, so each start or resume replaces that file's previous process output. Native launches using the MCP broker pass the same destination through `secure-launch --log-file`.

`noca task logs <target> --task-id <id> [--limit N]` and the interactive `noca sandbox log <target>` viewer read persisted SQLite task events. These are separate from the raw stdout/stderr file. The interactive viewer shows the active task or all persisted tasks when idle, and labels that scope. `noca sandbox log <target> --tail N` prints recent OpenShell container logs without starting the interactive viewer.

### 6.3 VM Link State

VM linking is local-registry-backed and config-backed:

- local metadata is stored in `~/.noca/sandboxes.yaml`
- sandbox config is rewritten at `/app/config/config.toml`
- `[services].base_host` points at either:
  - `services-vm` when unlinked
  - the linked VM IP when linked

If the config rewrite fails during link or unlink, the CLI rolls back the local registry change instead of leaving partial local state behind.
