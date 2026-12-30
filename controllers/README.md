# NVIDIA-Labs Open Computer Agent (NOCA) — controllers

Three independent FastAPI services expose computer, browser, and terminal operations over authenticated HTTPS. Run any controller directly from Python or as a native executable, and call it from your own HTTP client. The controllers do not require the NOCA Go CLI, an agent process, OpenShell, or a model provider. Each process owns its own state; start only the services your application needs.

| Service | Port | Responsibility |
| --- | --- | --- |
| Computer | 8000 | Window discovery, screenshots, accessibility observations, and state-bound input |
| Browser | 8001 | Chromium sessions, navigation, page interaction, tabs, and downloads |
| Terminal | 8002 | Persistent shell commands, asynchronous operation tracking, and text files |

The executables are `computer_controller`, `browser_controller`, and `terminal_controller`, with `.exe` on Windows. Logical service identifiers in configuration and `service-transport.json` are `computer_use`, `browser_use`, and `terminal_use`; all use HTTPS.

## Project structure

The main runtime and development directories are:

```text
controllers/
├── computer_controller/
│   ├── api/                 # Authenticated observation, action, and diagnostic routes
│   ├── contracts/           # Strict request/result models and module interfaces
│   ├── core/                # Identity, state stores, scheduling, and lifecycle
│   ├── services/            # Reconciliation integration, execution, capture, input
│   ├── platforms/           # Windows, Linux, and macOS native providers
│   ├── packaging/           # Computer executable specification
│   ├── schema/              # OpenAPI generation support
│   ├── scripts/             # Builds, artifact checks, and live qualification
│   ├── docs/                # Native input and platform implementation guides
│   ├── tests/               # Contract and implementation tests
│   ├── main.py              # FastAPI application
│   └── run_server.py        # Source entrypoint
├── browser_controller/
│   ├── api/                 # Session, navigation, interaction, state, download routes
│   ├── config/              # Browser TOML configuration
│   ├── core/                # Configuration, registry lifecycle, runtime helpers
│   ├── models/              # HTTP request/response models
│   ├── services/            # Browser-use and CDP integration
│   ├── main.py              # FastAPI application
│   └── launcher.py          # Source and executable entrypoint
├── terminal_controller/
│   ├── api/                 # Command, operation, and file routes
│   ├── config/              # Terminal TOML configuration
│   ├── core/                # Configuration, lifespan, runtime helpers
│   ├── models/              # HTTP request/response models
│   ├── services/            # Persistent shell and filesystem operations
│   ├── main.py              # FastAPI application
│   └── run_server.py        # Source entrypoint
├── http_auth/               # Shared browser/terminal bearer authentication
├── service_transport.py     # Required TLS settings for Uvicorn
├── service_child_env.py     # Host subprocess environment for packaged services
├── service-transport.json   # Service discovery and transport metadata
├── docs/                    # Architecture, APIs, deployment, configuration, builds
├── scripts/                 # Native builds, staging, verification, and signing
├── tests/                   # Shared service and packaging tests
├── setup.sh / setup.bat     # Source dependency and host setup
├── run_executables.sh/.bat   # All-service executable launchers
├── run_macos.sh             # macOS launchd lifecycle management
├── stop.sh / stop.bat       # Host-wide stop utilities; see scope below
└── requirements.txt         # Shared Python runtime dependencies
```

Local builds add `dist/` for executables and `build/` for build output. Running
services create `logs/` relative to their working directory. Keep browser and
terminal in separate processes: both use service-local module names such as
`core`, `models`, and `services`.

## Implementation guides

- [Architecture and request flow](docs/architecture.md): process boundaries, state ownership, and integration.
- [Computer API and execution](docs/computer.md): observations, targets, scheduling, input, outcomes, and retries.
- [Physical-input ownership and cleanup](computer_controller/docs/input-controller.md): native event sequences, held-input tracking, cancellation, and shutdown.
- [Browser API and sessions](docs/browser.md): connections, element indices, tabs, clipboard, and downloads.
- [Terminal API and operations](docs/terminal.md): command protocol, timeouts, operation records, and file access.
- [Deployment and authentication](docs/deployment.md): source launches, packaged launches, platform requirements, and diagnostics.
- [Configuration](docs/configuration.md): effective settings, defaults, and limits.
- [Development and releases](docs/development.md): tests, contract checks, native builds, and signed packages.
- [Package signing](docs/service-package-signing.md): manifest validation and trust.

### Technical architecture

For source-level implementation details, use these guides alongside the API guides:

- [Computer architecture](docs/computer-architecture.md): dependency wiring, state/identity, semantic IPC, reconciliation, leases, native dispatch, cleanup, and retries.
- [Browser architecture](docs/browser-architecture.md): browser-use/CDP integration, profile construction, sessions/tabs, concurrency, clipboard, downloads, and recovery.
- [Terminal architecture](docs/terminal-architecture.md): shell subprocesses, completion markers, output collection, async records, cancellation, files, and shutdown.

Each guide includes a linked source map, request flow, ownership rules, failure
behavior, and relevant tests.

## Requirements

Use Python 3.12 to match source CI; controller dependencies require Python 3.11 or newer. The agent has a separate environment and requires Python 3.12. Keep the `controllers/` directory intact: it contains shared authentication and TLS modules used by the individual services.

| Service | Runtime requirements |
| --- | --- |
| Computer | Linux with X11 or [opt-in Hyprland on Wayland](computer_controller/docs/hyprland.md), Aqua with Screen Recording/Accessibility on macOS, or an interactive Windows desktop. Hyprland supports visual operations only. |
| Browser | Compatible Chrome/Chromium, either launched by the service or reached through CDP. Headless mode is configurable. |
| Terminal | Bash on Linux/macOS or PowerShell on Windows. No graphical desktop or browser is needed to run this service alone. |
| All services | Server certificate/key, bearer-token file, and a client trust bundle covering the certificate. |

## Install from source

```bash
git clone https://github.com/NVIDIA/NOCA.git
cd NOCA/controllers
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

On Windows, create the environment with `py -3.12 -m venv .venv` and activate it with `.\.venv\Scripts\Activate.ps1` in PowerShell. Install the same requirements file. It selects platform-specific dependencies, including browser-use 0.11.11 on Linux and 0.9.1 on other platforms. A requirements install resolves version ranges; [development](docs/development.md) gives the hash-locked test environment.

For a computer-only environment, install `computer_controller/requirements.txt` instead. Browser and terminal currently use the shared `requirements.txt`; installing those dependencies does not start the other services. Linux semantic observation needs AT-SPI and PyGObject available to the selected Python interpreter; see the [Linux semantic guide](computer_controller/docs/linux-atspi-semantic-provider.md).

The convenience scripts `./setup.sh` and `setup.bat` create `venv`, install Python dependencies, and provision/check host prerequisites and browser components. On Unix, `SKIP_SYSTEM_DEPENDENCIES=1` skips OS package setup and `SKIP_PLAYWRIGHT_BROWSER_INSTALL=1` skips the Playwright browser download. These scripts do not supply your TLS certificate or bearer token. The API's browser runtime uses browser-use/CDP; a host Chrome/Chromium executable can be selected explicitly.

## Configure TLS and start individual services

Follow [standalone credentials and TLS](docs/deployment.md#standalone-credentials-and-tls) to prepare credentials, including a complete localhost development example. Export these variables in each service terminal, using absolute paths:

```bash
export NOCA_SERVICE_AUTH_TOKEN_FILE=/absolute/path/service-auth-token
export NOCA_SERVICE_TLS_CERT_FILE=/absolute/path/server-cert.pem
export NOCA_SERVICE_TLS_KEY_FILE=/absolute/path/server-key.pem
export NOCA_SERVICE_TLS_CA_FILE=/absolute/path/ca.pem
export NOCA_SERVICE_AUTH_PUBLIC_DOCS=false
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
```

Run from `controllers/` in the activated environment. Each command below starts one foreground server; use a separate terminal for each service you want:

```bash
python -m computer_controller.run_server
```

```bash
export BROWSER_EXECUTABLE_PATH=/absolute/path/to/chrome-or-chromium
python browser_controller/launcher.py
```

```bash
TERMINAL_USE_RELOAD=false python terminal_controller/run_server.py
```

PowerShell environment syntax and launcher details are in [deployment](docs/deployment.md#source-launches). The `PYTHONPATH` setting lets browser and terminal import shared controller modules. Direct entrypoints read the process environment and their configuration models; creating a `.env` file alone does not load it into these commands.

Stop a foreground server with Ctrl-C. Browser shutdown cleans up registered browser sessions; terminal shutdown requests cancellation of tracked operations (see [shell shutdown limits](docs/terminal.md#shutdown-and-native-process-ownership)); computer shutdown releases owned input. Abrupt termination cannot establish that application effects or detached commands have been undone.

## Runtime configuration

| Service | Configuration source | Common settings |
| --- | --- | --- |
| Computer | Validated environment settings and entrypoint options | `COMPUTER_INTERACTION_HOST`, `COMPUTER_INTERACTION_PORT`, state TTL/capacity limits |
| Browser | `browser_controller/config/config.toml` and supported environment overrides | `BROWSER_HOST`, `BROWSER_PORT`, `BROWSER_EXECUTABLE_PATH`, `BROWSER_CDP_URL`, `BROWSER_HEADLESS`, `MAX_SESSIONS` |
| Terminal | `terminal_controller/config/config.toml` and supported environment overrides | `TERMINAL_HOST`, `TERMINAL_PORT`, `TERMINAL_WORKING_DIRECTORY`, `TERMINAL_USE_RELOAD` |

For a visible Linux desktop, preserve its actual `DISPLAY`, `XAUTHORITY`, and
session D-Bus environment. For browser automation, select an installed executable
or an existing CDP endpoint and a dedicated automation profile. Browser session
IDs do not guarantee separate profiles; terminal clients share one shell.
The [configuration reference](docs/configuration.md) distinguishes effective
settings from parsed fields that do not control execution.

## Direct HTTP use

Start with the individual READMEs for complete authenticated examples:

- [Computer](computer_controller/README.md): inspect readiness, discover a root, capture state, and submit state-bound input.
- [Browser](browser_controller/README.md): create a session, navigate, inspect content/state, and clean up.
- [Terminal](terminal_controller/README.md): execute commands synchronously or asynchronously and read/write text files.

All examples trust the configured server certificate and send a bearer token. The services have different response envelopes: computer uses `ok/data`, browser returns route-specific values such as `session_id` or `result`, and terminal returns command fields such as `success`, `output`, and `return_code`.

Interactive documentation is served at `https://localhost:8000/docs`, `:8001/docs`, and `:8002/docs`, with schemas at `/openapi.json`. Computer docs require authentication by default; browser and terminal default to public documentation. Setting `NOCA_SERVICE_AUTH_PUBLIC_DOCS=false` makes all three consistent. Fetch protected schemas with an authenticated client; a browser address-bar request does not add a bearer header.

## Native executables and remote hosts

Native packages contain `computer_controller`, `browser_controller`, and `terminal_controller` (`.exe` on Windows), shared launch helpers, configuration, and notices. A target running these binaries does not need the Python source environment. Chrome/Chromium remains a separately provisioned runtime.

You can launch an individual executable with the same TLS/token environment, or use the bundle runners for all services. On Linux, `noca-host-setup.sh` provisions host prerequisites and `run_executables.sh` starts the bundle as the desktop user; on macOS the runner delegates to `run_macos.sh`; Windows uses `run_executables.bat`. See [packaged launchers](docs/deployment.md#packaged-launchers), [SSH setup](README_SSH.md), and [native builds](docs/development.md#native-artifacts).

### Build locally

Build on the intended operating system and architecture. From `controllers/`,
after preparing the native toolchain and dependencies described in
[development](docs/development.md#local-native-builds):

```bash
# Linux/macOS, using the environment created above:
NOCA_BUILD_VENV="$PWD/.venv" ./scripts/build_executables.sh
```

```batch
rem Windows, using the venv created by setup.bat:
scripts\build_executables.bat
```

The builders produce all three executables under `dist/` and run native security
checks. For a computer-only build, see its [README](computer_controller/README.md#build).
Published packages target Linux AMD64/ARM64, Windows AMD64, and macOS ARM64.
Controller-only release tags use `services-v<version>`; CLI releases use
`v<version>`. Local/manual build artifacts are unsigned; the optional CLI installer
requires a trusted signed manifest. Individual binaries can run directly with
the configured TLS and token files.

### Start a bundle

Run from the extracted package directory with credentials configured:

```bash
# Linux: privileged prerequisite installation, then launch as the desktop user.
sudo -E ./noca-host-setup.sh
./run_executables.sh
```

```bash
# macOS: run as the logged-in Aqua user, without sudo.
./run_executables.sh start
./run_executables.sh status
```

```batch
rem Windows: run in the intended interactive desktop session.
run_executables.bat
```

Linux starts the bundle in the background and records controller PIDs/logs.
macOS manages package-specific launchd jobs for the current login session.
Windows starts minimized executables with hidden-console settings. Browser
binaries are provisioned separately on the host. Confirm authenticated health
after launch; a listening port does not establish desktop or browser readiness.

## Status, logs, and troubleshooting

Check each service with its CA and bearer credentials:

```bash
curl --cacert /path/to/ca.pem -H 'Authorization: Bearer <token>' \
  https://localhost:8000/health/ready
curl --cacert /path/to/ca.pem -H 'Authorization: Bearer <token>' \
  https://localhost:8001/health
curl --cacert /path/to/ca.pem -H 'Authorization: Bearer <token>' \
  https://localhost:8002/health
```

Computer `/health/live` checks process liveness; `/health/ready` evaluates desktop,
provider, and input-cleanup readiness. Browser health does not establish CDP
connectivity: create a session and inspect page state. Terminal health does not
execute a command: run a harmless command and inspect `success`/`return_code`.

Services log to `logs/computer_controller.log`, `logs/browser_controller.log`,
and `logs/terminal_controller.log` under their working directory. The Linux
bundle runner also writes `logs/<controller>.pid`. macOS launchd output goes to
`logs/<controller>.stdout.log`, with `.plist` and `.pid` files alongside.

| Symptom | First checks |
| --- | --- |
| Source import failure | Correct virtual environment, dependencies, `controllers/` working directory, and `PYTHONPATH` |
| Port already in use | Identify its listening process before restarting or terminating anything |
| TLS/authentication error | Certificate/key paths, certificate SAN and client CA, token file, bearer header, computer scopes |
| Linux desktop unavailable | On X11, check session authority, session bus, native extensions and AT-SPI. On Hyprland, check the [selected output, visible workspace and tools](computer_controller/docs/hyprland.md). |
| macOS desktop unavailable | Screen Recording/Accessibility grants for the running executable and unlocked Aqua session |
| Windows input refusal | Interactive session, DPI initialization, target integrity level, secure desktop restrictions |
| Browser navigation fails | Host executable or CDP endpoint, browser configuration, launch/recovery logs |
| Terminal command fails | Response body, shared working directory, shell environment, available programs |

See [deployment troubleshooting](docs/deployment.md#troubleshooting-by-symptom)
for details and [SSH setup](README_SSH.md) for remote source deployment.

## Stopping and restarting services

### Foreground and managed processes

Use Ctrl-C in each foreground source/executable console to allow lifespan
cleanup. For a service managed by an OS process manager, stop it through that
manager so it does not immediately restart.

For the macOS bundle, use its launcher from the same package directory:

```bash
./run_executables.sh stop
```

Restart with `./run_executables.sh start`. On Linux, `run_executables.sh` is a
startup runner and does not implement the macOS `stop` subcommand.

### Background processes on Linux/macOS

For a directly launched background process, inspect its PID and executable.
For example, from a Linux bundle directory:

```bash
controller_pid="$(cat logs/computer_controller.pid)"
ps -p "$controller_pid" -o pid=,ppid=,args=
```

After confirming that the PID belongs to this installation, request shutdown:

```bash
kill -TERM "$controller_pid"
```

Repeat with `browser_controller.pid` or `terminal_controller.pid` as needed.
PID files can outlive their process, so do not treat a recorded number as proof
of ownership. To inspect default listeners, use:

```bash
lsof -nP -iTCP:8000 -iTCP:8001 -iTCP:8002 -sTCP:LISTEN
```

Allow cleanup to finish and check the process/log again. If the same confirmed
process remains stuck, `kill -KILL "$controller_pid"` forces termination and
skips cleanup. After stopping, rerun the original source command or bundle runner.

### Background processes on Windows

Inspect the controller executable paths and PIDs in PowerShell:

```powershell
Get-CimInstance Win32_Process |
  Where-Object { $_.Name -in @('computer_controller.exe', 'browser_controller.exe', 'terminal_controller.exe') } |
  Select-Object ProcessId, ParentProcessId, ExecutablePath, CommandLine
```

For Python source processes, identify the appropriate `python.exe` command line
in Task Manager or `Get-CimInstance Win32_Process`. Use Ctrl-C if its console is
available. For a background process, replace the example PID below with the
confirmed PID and request termination of that process tree:

```powershell
taskkill /PID 12345 /T
```

If it cannot stop, `taskkill /PID 12345 /T /F` forces termination. This does not
guarantee application cleanup or rollback. Check that the intended listeners
have exited before restarting with the original command or `run_executables.bat`.

### All-service stop utilities

The source tree includes `./stop.sh` and `stop.bat`. Their matching is broader
than a single installation: `stop.sh` sends SIGTERM based on default ports,
Python/Uvicorn command patterns, and PID files; `stop.bat` requires administrator
privileges and forcibly terminates processes listening on ports 8000–8002,
including their child processes. Use these utilities only on a dedicated host
where those matches belong to the controllers. Use the launcher or confirmed
PIDs when other Python applications or controller installations share the host.

Controller shutdown does not imply that an externally managed Chromium process
or detached terminal command stopped. Manage those through their own owner.
Restart loses retained observations, browser sessions, operation records, and
idempotency results; clients must obtain fresh identifiers and inspect uncertain
effects before retrying actions.

## Optional NOCA CLI integration

The Go CLI can download signed packages, provision TLS/authentication, register a target, and connect an agent sandbox to the services:

```bash
noca vm add local --name workstation
noca vm services status workstation
noca sandbox link my-sandbox workstation
```

Use `noca vm add` for an SSH-accessible target. Registration and sandbox linking are orchestration features; direct HTTP clients do not need them. The [deployment guide](docs/deployment.md#secure-linux-package-compatibility) describes the secure Linux installer compatibility boundary.

## Observe before computer input

Computer mutations require an observation's `state_id` and a target. Discover a window with `GET /accessibility/windows`, capture it through `GET /screenshot/?root_id=...`, and use the returned `data.state.header.state_id`. For example:

```json
{
  "state_id": "<observed-state-id>",
  "target": {"focused": true},
  "text": "Hello"
}
```

Send this body to `POST /keyboard/type` only after observing the focused window. Inspect execution, cleanup, and successor fields in the response. A successful HTTP envelope does not establish application-level success. See [computer requests](docs/computer.md) for the complete sequence.

## Source tests

Run from `controllers/`, using a separate environment from the agent:

```bash
uv venv --python 3.12 .venv
uv pip sync --python .venv/bin/python --require-hashes requirements-test.lock
.venv/bin/python -m unittest discover -s tests -p 'test*.py'
.venv/bin/python -m unittest discover -s computer_controller/tests -p 'test*.py'
.venv/bin/python -m computer_controller.scripts.generate_openapi --check
.venv/bin/python scripts/check-licenses.py
```

On Windows use `.venv/Scripts/python.exe`. On macOS put OpenSSL 3 on `PATH` for the signing tests. Source tests exercise contracts and simulated adapters; platform qualification additionally needs an interactive desktop and the relevant OS permissions.

## License and external materials

NVIDIA-authored code uses [Apache-2.0](LICENSE); see [NOTICE](NOTICE) and [third-party notices](THIRD_PARTY_NOTICES.md). Dependencies retain their own terms. Setup and deployment retrieve packages, browser components, and other external materials from their configured sources. Review those materials' licenses and integrity for your deployment. Browser executables are provisioned on the host and are not included in controller archives.

NOTICE AND DISCLAIMER: This software automatically retrieves, accesses or interacts with external materials.  Those retrieved materials are not distributed with this software and are governed solely by separate terms, conditions and licenses.  You are solely responsible for finding, reviewing and complying with all applicable terms, conditions, and licenses, and for verifying the security, integrity and suitability of any retrieved materials for your specific use case. This software is provided "AS IS", without warranty of any kind. The author makes no representations or warranties regarding any retrieved materials, and assumes no liability for any losses, damages, liabilities or legal consequences from your use or inability to use this software or any retrieved materials. Use this software and the retrieved materials at your own risk.
