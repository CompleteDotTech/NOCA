# Terminal controller

An independent FastAPI HTTPS service for shell commands and text-file operations.
It requires no desktop, browser, agent, or NOCA CLI. The default port is 8002.
Set `TERMINAL_PORT` for a standalone launch.
One `TerminalService` owns a persistent shell shared by all clients: Bash on
Linux/macOS and PowerShell on Windows. Commands execute with the server account's
permissions and share shell variables and working-directory state.

The [technical architecture guide](../docs/terminal-architecture.md) traces the
implementation through its source files, runtime state, execution, and cleanup.

## Install and start

Run from `NOCA/controllers/`:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export TERMINAL_USE_RELOAD=false
python terminal_controller/run_server.py
```

Before launching, configure the certificate/key, token file, and client trust
bundle using [standalone credentials and TLS](../docs/deployment.md#standalone-credentials-and-tls).
Browser and terminal share the repository requirements file; installed browser
packages do not start a browser or require one for terminal commands.

On Windows use `py -3.12 -m venv .venv`, activate with
`.\.venv\Scripts\Activate.ps1`, and set `$env:PYTHONPATH = (Get-Location).Path`
and `$env:TERMINAL_USE_RELOAD = 'false'`. The same Python entrypoint runs PowerShell.

## Configuration

`terminal_controller/config/config.toml` supplies app/terminal settings. Process
environment overrides include `TERMINAL_HOST`, `TERMINAL_PORT`,
`TERMINAL_WORKING_DIRECTORY`, `TERMINAL_ENCODING`, and `TERMINAL_LOG_LEVEL`.
The source runner and packaged launcher default to `0.0.0.0:8002`. Set
`TERMINAL_HOST=127.0.0.1` for local access only. Use `TERMINAL_PORT` to change
the HTTPS port when launching the controller directly.
Direct launches do not load `.env` automatically.

Set an explicit positive `timeout` in command requests. The timer includes
command submission and execution, excluding lock waits and shell setup.
The HTTP default is 300 seconds. Null or zero selects the 30-second fallback.
The service selects the shell in code and ignores the parsed `default_timeout`,
`max_operations`, and `shell` settings during execution. It imposes no limit on
the number of admitted operations. See [effective configuration](../docs/configuration.md#terminal-configuration).

## Direct synchronous and asynchronous commands

The following client works with the credential environment from the deployment
guide and runs a harmless echo command in either supported shell:

```python
import os
from pathlib import Path
import ssl
import httpx

trust = ssl.create_default_context(cafile=os.environ["NOCA_SERVICE_TLS_CA_FILE"])
token = Path(os.environ["NOCA_SERVICE_AUTH_TOKEN_FILE"]).read_text().strip()

import time

with httpx.Client(base_url="https://localhost:8002", verify=trust,
                  headers={"Authorization": "Bearer " + token}, timeout=45) as client:
    response = client.post("/command/execute", json={"command": "echo controller-ready", "timeout": 30})
    response.raise_for_status()
    result = response.json()
    if not result["success"]:
        raise RuntimeError(result.get("error") or result["output"])
    print(result["return_code"], result["output"], result["working_directory"])

    response = client.post("/command/execute-async", json={"command": "echo async-ready", "timeout": 30})
    response.raise_for_status()
    operation_id = response.json()["operation_id"]
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        response = client.get("/operation/" + operation_id)
        response.raise_for_status()
        operation = response.json()
        if operation["status"] in {"completed", "failed", "cancelled"}:
            print(operation)
            break
        time.sleep(0.2)
    else:
        raise TimeoutError("Inspect the operation before issuing dependent commands")
```

`/command/execute` returns the command result directly, not an operation ID.
`/command/execute-async` returns an ID for polling. Async requests still serialize
through the same shell lock; they do not provide isolated concurrent shells.
Check both HTTP status and command `success`/`return_code`.

Each command returns up to 1 MiB of combined stdout and stderr as UTF-8 text.
If it fits, `output` contains the full text and `output_tail` is null. Otherwise,
`output` contains the beginning and `output_tail` holds up to 4,096 bytes from
the end, both within the same limit. Check `output_truncated` for an omitted
middle section. The async `result` and `POST /operation/output` use the same
fields. Truncation leaves the command's exit status and shell state intact.

## Files and working directory

`POST /file/write` accepts `path`, `content`, and optional `encoding`; for example:

```json
{"path":"/absolute/existing/directory/report.txt","content":"Hello\n","encoding":"utf-8"}
```

`POST /file/read` accepts `path` and optional `encoding`. If the file or the
UTF-8 representation of its decoded text exceeds 1 MiB, the route returns
HTTP 413 without partial content.

Writes replace text contents and do not create missing parent directories.
Relative paths are resolved
against the service's tracked working directory; `~` is expanded for the server
account. `/file/exists` and `/file/is-directory` return string boolean values in
`output`. There are no dedicated file-delete or directory-create HTTP routes;
those operations require an explicit shell command.

Read the tracked directory with `GET /command/working-directory`. Set it with
`POST /command/working-directory?path=/absolute/existing/directory`; this affects
subsequent commands for every client. Bash directory changes are reported through
the completion protocol; PowerShell does not report cwd in its completion marker.

## Cancellation, shutdown, and diagnostics

`DELETE /operation/{operation_id}` immediately marks the operation `cancelled`.
It prevents a command waiting for the lock from starting. After dispatch, the
service keeps the lock and drains output until completion, shell exit, or the
original timeout. The cancelled command can still affect the target, but its
output never replaces the previous result at `POST /operation/output`.

An execution timeout terminates the shell, and a later command creates a
replacement. Detached children may survive.
Inspect effects before retrying a timed-out mutation. Records are held in memory
and expire through periodic cleanup; restart loses operation IDs and shell state.

Stop a foreground server with Ctrl-C. Shutdown requests cancellation of tracked
operations; see [native process ownership](../docs/terminal.md#shutdown-and-native-process-ownership)
for the limits of shell cleanup. Readiness of the HTTP `/health` route does not prove
that a particular command will succeed. `/openapi.json` and `/docs` describe the
running API; set `NOCA_SERVICE_AUTH_PUBLIC_DOCS=false` to protect those endpoints.

For packaged operation, launch `dist/terminal_controller` or
`dist\terminal_controller.exe` with the same environment. On Windows,
`TERMINAL_USE_HIDE_CONSOLE=1` selects hidden console behavior; source reload is
disabled when hidden. Logs use `logs/terminal_controller.log` under the runtime
base directory. See [builds](../docs/development.md), [full API and shell semantics](../docs/terminal.md),
and [deployment](../docs/deployment.md) for further details.
