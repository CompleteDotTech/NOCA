# Terminal controller architecture and implementation

The terminal controller is one FastAPI process owning one persistent shell,
one output-reader thread, and an in-memory operation registry. Synchronous and
asynchronous commands use the same shell and lock. File operations call Python's
filesystem APIs directly. There is no shell per token, request, or operation.
Use the [terminal guide](terminal.md) for startup and client examples; this guide
explains the implementation and the files involved in changing it.

## Source map

| File | Responsibility and useful entry points |
| --- | --- |
| [run_server.py](../terminal_controller/run_server.py) | Source Uvicorn startup; configured host/port, reload, console behavior, TLS. |
| [launcher.py](../terminal_controller/launcher.py) | Packaged startup, multiprocessing initialization, executable import paths, HTTPS listener. |
| [main.py](../terminal_controller/main.py) | FastAPI application, bearer middleware, routers, health/configuration endpoints. |
| [core/config.py](../terminal_controller/core/config.py) | TOML loading and environment overrides. |
| [core/lifespan.py](../terminal_controller/core/lifespan.py) | Singleton construction, directory/encoding configuration, periodic record cleanup. |
| [api/command_routes.py](../terminal_controller/api/command_routes.py) | Synchronous/async commands and working-directory routes. |
| [api/operation_routes.py](../terminal_controller/api/operation_routes.py) | Polling, listing, cancellation, output/state inspection, record cleanup. |
| [api/file_routes.py](../terminal_controller/api/file_routes.py) | Read/write and path predicate translation. |
| [models/schemas.py](../terminal_controller/models/schemas.py) | Public defaults and response fields. |
| [services/terminal_service.py](../terminal_controller/services/terminal_service.py) | `TerminalService`, `AsyncOperation`, shell protocol, task registry, file access. |
| [core/runtime.py](../terminal_controller/core/runtime.py) | Logging and Windows console helpers. |
| [service_child_env.py](../service_child_env.py) | Host library environment for Unix shell children of packaged services. |

## Startup and process topology

`run_server.py` prepares service-local imports and logging, reads configuration,
and starts Uvicorn with `main:app`. Source reload defaults to enabled;
`TERMINAL_USE_RELOAD=false` disables it. Hidden-console mode disables reload.
On Windows this entrypoint selects the Proactor event-loop policy.

`launcher.py` calls `multiprocessing.freeze_support()`, prepares bundle imports,
and passes the application object directly to Uvicorn. It starts a single server
process. Both entrypoints honor `TERMINAL_HOST` and `TERMINAL_PORT`, default
to `0.0.0.0:8002` with the shipped configuration, and
require certificate/key files through [service_transport.py](../service_transport.py).

The lifespan constructs `TerminalService`, whose constructor immediately creates
the shell and reader thread using the process working directory. It then applies
the configured directory through `set_working_directory()`, sets file encoding,
and schedules `cleanup_operations()`. Directory configuration marks the shell
for adjustment before its next command.

```mermaid
flowchart TD
    HTTP[HTTPS request] --> Auth[Bearer middleware]
    Auth --> Command[Command routes]
    Auth --> File[File routes]
    Auth --> Operation[Operation routes]
    Command --> Service[Singleton TerminalService]
    Service --> Lock[Async command lock]
    Lock --> Shell[Persistent Bash or PowerShell]
    Shell --> Reader[Daemon reader thread]
    Reader --> Output[Bounded command output]
    Output --> Service
    File --> Files[Python filesystem calls]
    Operation --> Records[Operation records and tasks]
    Records --> Service
```

The daemon thread reads output; it does not execute commands independently.
Command coroutines and operation tasks run in the web process's event loop.
A second web worker would create another singleton and registry. Their shell
state and operation IDs would not be coordinated.

## Authentication and state ownership

[http_auth/middleware.py](../http_auth/middleware.py) reloads literal token lines
on requests and uses `hmac.compare_digest` for bearer comparison. Missing token
configuration returns 503, missing bearer authorization 401, and an invalid token
403. Public docs/schema access is separately configurable.
[http_auth/openapi.py](../http_auth/openapi.py) declares bearer authentication in
the API schema.

Admission is service-wide. Tokens do not partition shell state, paths, operation
records, or cancellation authority. Commands and files use the controller's host
permissions; `TerminalService` adds no filesystem-root confinement or per-command
OS identity.

| Service field | Owner and lifetime |
| --- | --- |
| `_process` | Persistent shell, replaced after exit or timeout. |
| `_reader_thread` | Reads from one shell and feeds the current command's output buffer. |
| `_command_lock` | Serializes `run_command()`, including background operations. |
| `_working_directory`, `_shell_directory_stale` | Shared tracked directory and pending shell-directory adjustment. |
| `_last_output`, `_last_output_tail` | Last normally assembled command output and its optional ending. A non-null tail indicates truncation. |
| `_active_operations` | UUID-to-operation records, including finished records awaiting cleanup. |
| `_background_tasks` | UUID-to-asyncio-task mapping for async execution/cancellation. |
| `_operation_count` | Activity counter, not an admission limit. |

`AsyncOperation` records command text, creation-time directory, timeout, status,
timestamps, and result. The service tracks submission internally to handle
cancellation. It runs the command without restoring the captured directory.

## Command execution and directory handling

`POST /command/execute` validates `CommandRequest`, resolves the singleton through
`get_terminal_service()`, and awaits `run_command()`. That method holds
`_command_lock` around `_run_command()`.

```mermaid
sequenceDiagram
    participant Client
    participant Route as Command route
    participant Service as TerminalService
    participant Shell
    participant Reader as Reader thread
    Client->>Route: CommandRequest
    Route->>Service: run_command(command, timeout, directory)
    Service->>Service: Lock; ensure shell; resolve directory
    Service->>Shell: Command plus unique completion marker
    loop Until marker, shell exit, or timeout
        Shell->>Reader: Combined stdout/stderr
        Reader->>Reader: Retain beginning and end, scan for marker
    end
    alt Command completed or shell exited
        Reader-->>Service: Signal completion
        Service->>Service: Store output
    else Timeout
        Service->>Service: Close shell and discard partial output
    end
    Service->>Service: Release lock
    Service-->>Route: TerminalResponse
    Route-->>Client: Command outcome
```

`_ensure_session()` detects shell or reader exit, closes the pipes, and starts a new
shell and reader. If the tracked directory was removed, initialization falls
back to the user's home directory. A new shell loses shell-local variables and
functions; target files remain.

A synchronous request's `working_directory` expands `~` and resolves relative to
the tracked directory. `_run_command()` validates existence and search access,
then submits a quoted `cd` or PowerShell `Set-Location -LiteralPath`, records the
directory, and waits briefly before the command. The directory change has no
independent completion-marker verification.

The separate setter uses `os.path.abspath`, so its relative paths resolve against
the web process's directory. It marks `_shell_directory_stale` without acquiring
`_command_lock`. The async submission route invokes that setter before creating
an operation. Directory selection is therefore shared mutable state; it is not
an isolated environment captured for each queued operation.

## Shell protocol

### Bash

`_initialize_session()` starts `/bin/bash --noprofile --norc` with stdin/stdout
pipes, merged stderr, and `shell=False`. `host_child_environment()` removes
`BASH_ENV` and `ENV`. In a frozen bundle it restores `LD_LIBRARY_PATH`/`LIBPATH`
from their `_ORIG` values and removes `_PYI_*` bootloader variables, allowing host
programs to load their own libraries.

Each command is followed by `printf` of a UUID-derived marker, `$?`, and `$PWD`.
The marker ends collection and reports shell directory changes caused by `cd`.
Shell variables, functions, and exports otherwise persist across commands.

### PowerShell

Windows starts `powershell -NoExit -NoProfile -Command -` with UTF-8 pipes and
`CREATE_NO_WINDOW` when available. It initializes console/output encodings. Each
command travels as base64 UTF-8 inside an ASCII wrapper and is evaluated with
`Invoke-Expression`. The wrapper resets `$LASTEXITCODE`, derives a numeric result
from native exit status and `$?`, and emits the completion marker. Its exception
handler emits failure. PowerShell markers do not report the working directory.

### Output assembly and concurrency

The reader thread reads up to 64 KiB at a time from the shell's combined
stdout and stderr. It feeds each chunk directly into the current command's
`_CommandOutput` buffer. Large input writes run off the event loop so the
reader can drain output during submission. The command coroutine awaits
completion without polling for chunks.

The reader scans until the completion marker, shell exit, or timeout. A marker
can cross read boundaries or share an unterminated final line. Up to 1 MiB of
normalized UTF-8 text fits in `output` with `output_tail` set to null. For
longer results, `output` holds the beginning and `output_tail` holds up to
4,096 bytes from the end. Together they fit within 1 MiB and preserve complete
characters. The controller sets `output_truncated=true` for the omitted middle.

The command result, async `result`, and `/operation/output` all expose these
fields. The total size of retained records has no fixed limit. Status zero
makes `success=true`.
Shell exit before the marker can supply a process return code. There is no
separate stderr channel, PTY protocol, or byte-preserving command-output stream.

## Async operation lifecycle

`start_async_command()` allocates a UUID, saves a `pending` operation, creates
`_run_async_command()` as an asyncio task, and stores the task mapping. The task
sets `running` before waiting for the command lock. A command result becomes
`completed` or `failed`; `finally` stamps completion and removes the task mapping.
The operation record stays until cleanup.

The submit response uses `started`; tracked statuses are `pending`, `running`,
`completed`, `failed`, and `cancelled`. Polling returns command text and the nested
result. Listing includes completed records still retained. Polling computes
`elapsed_time` as current wall time minus `started_at`, even after completion.
For completed commands, subtract the stored timestamps. For a cancelled
operation, `completed_at` records cancellation and the shell may still be busy.

`cancel_operation()` immediately records `cancelled`. If the task is waiting
for the command lock, cancellation prevents submission. Once submission has
started, the service holds the lock and drains output until completion, shell
exit, or the original timeout. The cancelled result stays in the record and
the command's output never replaces `/operation/output`. Normal completion
preserves shell state, including any changes the command made.

## Timeouts and shutdown

| Event | Implementation behavior |
| --- | --- |
| HTTP timeout omitted | `CommandRequest` defaults to 300 seconds. |
| Null or zero timeout reaches the service | `timeout or 30` selects 30 seconds. |
| Waiting for the command lock | Execution timer has not started; no separate queue-wait deadline. |
| Execution timeout | Closes the shell and discards partial output. A later command starts another shell. |
| Task cancellation | Prevents queued commands from starting. A dispatched command can still run and affect the target. |
| Client disconnect/HTTP timeout | No service-specific disconnect monitor or guaranteed command cancellation. |
| `/operation/cleanup` | Deletes records with completion timestamps; does not reset the shell. |

The execution timer includes command submission and the wait for completion.
It excludes waiting for the lock and preparing the shell and directory.
`_close_session()` terminates the shell, waits up to two seconds, kills/waits if
necessary, joins the reader with a timeout, and closes pipes. This can extend
response time beyond the command's configured timeout. There is no contained
process-tree termination; detached children can survive. The timeout return does
not include partially accumulated output or take the normal `_last_output` path.

Periodic cleanup sleeps for `operation_cleanup_interval` and removes records
older than that interval after completion. It does not cap active record count.
Parsed `max_operations`, `shell`, and `default_timeout` settings do not control
execution; see [configuration](configuration.md#terminal-configuration).

The lifespan cancels/awaits periodic cleanup and requests cancellation of command
tasks. It does not explicitly close the shell or await every command task.
`_close_session()` also runs through `__del__`, but object destruction is not a
deterministic lifespan shutdown guarantee.

## Filesystem implementation

`read_file()`, `write_file()`, `exists()`, and `is_directory()` use
`_resolve_filesystem_path()`: expand `~`, then prepend the tracked directory for
relative paths. No shell interpolation or command lock is involved. Files,
commands, and directory setters are not one serialized transaction.

Reads preserve newline sequences and check the 1 MiB limit on both the raw
file and the UTF-8 representation of the decoded text. If either exceeds the
limit, `/file/read` returns HTTP 413 with an error in `detail` and no file
content. Other read failures return HTTP 404.

Writes encode text before opening the destination so that invalid encoding
cannot truncate the file. Successful writes replace contents without creating
parents or using atomic temporary-file
rename. Predicates return `"True"`/`"False"` strings. Request models default file
encoding to UTF-8; null allows the service's configured encoding to apply.

Write failures return HTTP 400. Path predicates can return HTTP 200 with
`success=false` and `return_code=1`. The async-command route's broad exception
handler also wraps its own invalid-directory HTTP exception as 500.

## Diagnostics and tests

`/health` reports web-service health without a shell round trip.
`/operation/output` reads the last assembled output, tail, and truncation flag.
`/operation/state` puts its small state
dictionary in a string. Neither streams per-operation progress. The service logs
commands, directories, and exception details, and polling returns command text.
It does not implement the computer service's redacted diagnostic contracts.

[tests/test_terminal_file_operations.py](../tests/test_terminal_file_operations.py)
covers exact file round trips, invalid encoding, filesystem predicates, shell
persistence/exit, timeout replacement, directory handling, serialization, and
packaged child environments. Admission and TLS are covered by
[test_service_auth.py](../tests/test_service_auth.py) and
[test_service_transport.py](../tests/test_service_transport.py).

When changing execution, review marker parsing, reader ownership, cancellation,
and shared-directory behavior together. Verify the next command as well as the
current command. Native PowerShell qualification is separate from Unix-shell
checks.
