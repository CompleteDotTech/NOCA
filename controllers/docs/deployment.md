# Deployment and authentication

Deploy each controller on the computer that owns its resources and connect with an HTTPS client. Source entrypoints and native executables run independently of the NOCA CLI and agent. Use the intended desktop user for computer and graphical browser operation; a standalone terminal service needs only its shell and filesystem access. A client in a container or sandbox must use a reachable target address, because its `localhost` refers to itself.

## Platform requirements

| Target | Desktop and native requirements |
| --- | --- |
| Linux | An interactive X11 desktop with valid `DISPLAY` and `XAUTHORITY` and session D-Bus/AT-SPI access, or [Hyprland on Wayland](../computer_controller/docs/hyprland.md) for visual control. Browser work requires host Chromium. |
| Windows | Interactive user desktop, appropriate process integrity and UI Automation access, per-monitor-v2 DPI awareness, and host Chromium |
| macOS | Logged-in unlocked Aqua session, Screen Recording and Accessibility permission for the actual service executable, and Chrome/Chromium |

Linux defaults to X11. Hyprland requires explicit output and workspace selections, the host tools `hyprctl`, `grim` and `wtype`, and permission to use the compositor's virtual pointer and keyboard protocols. Windows secure desktops and higher-integrity applications can restrict access. macOS development Python and the packaged executable have distinct permission identities. Moving or rebuilding a development binary can require granting permissions again.

On Linux, `run_executables.sh` connects to the existing desktop session bus before
starting controllers. It preserves a configured `DBUS_SESSION_BUS_ADDRESS` after
checking that it is reachable and owned by the current user. Otherwise, it reads
the display and bus address from that user's processes matching the selected
`DISPLAY`, preferring desktop session managers over applications, then validates
the bus using `dbus-send`. This supports both the usual
user bus and private Xfce session buses when launching through SSH or systemd.
No new session bus is created. If no matching bus is reachable, log in to the
desktop first. If multiple distinct buses match, explicitly configure the address
from the intended desktop session in the launch environment or package `.env`.
An invalid explicit address fails rather than silently selecting another session.

## Standalone credentials and TLS

Every source/executable entrypoint requires `NOCA_SERVICE_TLS_CERT_FILE` and `NOCA_SERVICE_TLS_KEY_FILE`. Set `NOCA_SERVICE_AUTH_TOKEN_FILE` to a private file containing one opaque token per line. Use the same token at the client, without including `Bearer ` in the file. For computer-only clients, token lines can additionally specify scopes as described in [computer authentication](computer.md#authentication-and-limits).

For a localhost development instance, the following Bash commands use OpenSSL 3 and Python to create a short-lived self-signed server certificate and a random token in a new private temporary directory. The certificate itself is the client's trust anchor for this example:

```bash
CONTROLLER_CREDENTIAL_DIR="$(mktemp -d)"
export CONTROLLER_CREDENTIAL_DIR
chmod 700 "$CONTROLLER_CREDENTIAL_DIR"
(
  umask 077
  openssl req -x509 -newkey rsa:3072 -noenc -sha256 -days 30 \
    -keyout "$CONTROLLER_CREDENTIAL_DIR/server-key.pem" \
    -out "$CONTROLLER_CREDENTIAL_DIR/server-cert.pem" \
    -subj '/CN=localhost' \
    -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' \
    -addext 'basicConstraints=critical,CA:FALSE' \
    -addext 'extendedKeyUsage=serverAuth'
  python - <<'TOKEN'
import os
from pathlib import Path
import secrets
path = Path(os.environ["CONTROLLER_CREDENTIAL_DIR"]) / "service-auth-token"
path.write_text(secrets.token_urlsafe(32) + "\n", encoding="utf-8")
path.chmod(0o600)
TOKEN
)
export NOCA_SERVICE_AUTH_TOKEN_FILE="$CONTROLLER_CREDENTIAL_DIR/service-auth-token"
export NOCA_SERVICE_TLS_CERT_FILE="$CONTROLLER_CREDENTIAL_DIR/server-cert.pem"
export NOCA_SERVICE_TLS_KEY_FILE="$CONTROLLER_CREDENTIAL_DIR/server-key.pem"
export NOCA_SERVICE_TLS_CA_FILE="$CONTROLLER_CREDENTIAL_DIR/server-cert.pem"
export NOCA_SERVICE_AUTH_PUBLIC_DOCS=false
```

Keep this shell's environment for a source launch, or export the resulting absolute paths in another terminal. Stop all clients and servers before deleting the development directory. For a remote deployment, use a certificate whose SANs cover the actual target DNS name/IP and give clients the issuing CA bundle. The localhost example will fail hostname verification when accessed through a different address. Do not copy the private key to clients.

On Windows, use an existing CA-issued certificate/key or generate development credentials with OpenSSL 3 using the same certificate options. Set their absolute paths in PowerShell as shown below. Restrict credential files to the service account using the host's filesystem permissions.

## Source launches

Install dependencies using the [controller README](../README.md#install-from-source). Run these commands from `controllers/` in its activated environment. Direct entrypoints do not automatically source `.env` or `config.env`.

```bash
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
# Run one command per terminal, with the TLS/token environment above:
python -m computer_controller.run_server
python browser_controller/launcher.py
TERMINAL_USE_RELOAD=false python terminal_controller/run_server.py
```

PowerShell equivalent, with your credential paths:

```powershell
$env:NOCA_SERVICE_AUTH_TOKEN_FILE = 'C:\controller-credentials\service-auth-token'
$env:NOCA_SERVICE_TLS_CERT_FILE = 'C:\controller-credentials\server-cert.pem'
$env:NOCA_SERVICE_TLS_KEY_FILE = 'C:\controller-credentials\server-key.pem'
$env:NOCA_SERVICE_TLS_CA_FILE = 'C:\controller-credentials\ca.pem'
$env:NOCA_SERVICE_AUTH_PUBLIC_DOCS = 'false'
$env:PYTHONPATH = (Get-Location).Path
$env:TERMINAL_USE_RELOAD = 'false'
# Choose one per terminal:
python -m computer_controller.run_server
python browser_controller/launcher.py
python terminal_controller/run_server.py
```

Source entrypoints and individual packaged executables support these listener settings.

| Controller | Default listener | Host variable | Port variable |
| --- | --- | --- | --- |
| Computer | `0.0.0.0:8000` | `COMPUTER_INTERACTION_HOST` | `COMPUTER_INTERACTION_PORT` |
| Browser | `0.0.0.0:8001` | `BROWSER_HOST` | `BROWSER_PORT` |
| Terminal | `0.0.0.0:8002` | `TERMINAL_HOST` | `TERMINAL_PORT` |

Set the corresponding host to `127.0.0.1` for local clients only. Run each application in its own process because browser and terminal both use service-local `core`, `models`, and `services` module names.

The source startup scripts `start.sh` and `start.bat` require the default browser port (8001). Use the individual browser launcher for a custom port.

A browser service also needs a browser connection. Set `BROWSER_EXECUTABLE_PATH` to an installed Chrome/Chromium executable, or `BROWSER_CDP_URL` to a running browser's CDP endpoint. Set `BROWSER_HEADLESS=true` for headless launch. See [browser setup](browser.md#standalone-browser-setup). Starting the terminal service does not need either browser or computer service.

Ctrl-C stops a foreground server and runs its lifespan cleanup. For unattended processes, configure an OS process manager with the same working directory, interpreter, credentials, and desktop-session environment. A service account without access to the user's desktop cannot provide computer input simply because it can bind a port.

## TLS and bearer admission

`service_transport.uvicorn_tls_kwargs` requires certificate and key paths and validates that they exist. Uvicorn loads the TLS material; invalid certificates or keys prevent startup. Clients verify the issuing CA and hostname. TLS identity and bearer authorization are separate requirements.

The token file contains nonempty token lines. Browser and terminal compare the supplied `Authorization: Bearer <token>` against these values on each request. Missing configuration returns 503, missing authorization 401, and a mismatched token 403. Computer admission uses structured error envelopes and additionally supports scoped token lines; see [computer authentication](computer.md#authentication-and-limits).

`NOCA_SERVICE_AUTH_PUBLIC_DOCS` controls access to `/docs`, `/redoc`, `/docs/oauth2-redirect`, and `/openapi.json`. Its default is false for computer and true for browser/terminal. Set it explicitly to `false` for consistent authentication across all three documentation surfaces. It does not make operational routes public.

## Packaged launchers

For custom ports, run each executable directly with the [credentials and TLS settings](#standalone-credentials-and-tls) above. The browser and terminal executables require nonblank hosts and integer ports from 1 through 65535. Point clients at the selected addresses and ports. The packaged bundle runners check ports 8000–8002. They reject custom browser and terminal ports before starting or stopping any services.

Linux archives include `noca-host-setup.sh` for privileged host prerequisite setup. Run it once with the required privilege, then use `run_executables.sh` as the desktop user. The runner prepares display/session variables, launches persistent Chromium, starts controllers, and records logs/PIDs.

On macOS, `run_executables.sh` delegates to `run_macos.sh`. It manages user launchd jobs in `gui/<uid>`, checks authenticated HTTPS endpoints, refuses conflicting listeners, and rolls back newly started jobs on failure. Jobs persist for the current login session; this does not install boot/login persistence. Package job definitions and logs live under `logs/`. An interrupted launcher can leave `logs/macos-launcher.lock`; inspect whether a launch is still active before removing that empty lock.

Windows uses `run_executables.bat`, prepares cached Chromium when needed, and starts the three executables with the configured console behavior. Prefer CLI lifecycle commands for process-ownership-aware control.

Native controller archives contain executables, configuration/transport metadata, launch helpers, and notices. Browser executables are provisioned on the host. See [development and releases](development.md) for supported package targets and builds.

### Linux bundle operation

From the extracted package directory, provision host prerequisites once, then
start the bundle with the credential environment as the desktop user:

```bash
sudo -E ./noca-host-setup.sh
./run_executables.sh
```

When the selected browser is Snap Chromium and the desktop user's home is outside
`/home`, host setup adds its parent directory (for example, `/localhome`) to Snap's
system-wide `homedirs` setting, preserving existing entries. This requires snapd
2.59 or newer. Run setup through sudo as the desktop user so `SUDO_USER` identifies
the correct account. Native browsers do not require this configuration.

The Linux runner defaults to background mode, with
`logs/<controller>.log` and `logs/<controller>.pid`. It checks for stale service
processes before starting replacements and refuses ports occupied by unrelated
programs. It also starts shared Chromium/CDP, preserving the intended
`DISPLAY`/`XAUTHORITY`. Review the display it selected before input. Use an
unlocked desktop/VNC session; SSH connectivity alone does not provide one.

Linux's script is a startup runner, not the macOS `start|status|stop` interface.
For a directly launched bundle, inspect the recorded PID's executable before
sending SIGTERM and check its log for shutdown. Use the owning process manager
for supervised services. Avoid broad process-name kills when unrelated
controller installations may be running on the host.

### macOS bundle operation

Extract into a stable directory and install Chrome/Chromium or set
`BROWSER_EXECUTABLE_PATH`. The runner uses an automation profile under
`logs/macos-browser`. Its default credential layout is:

```text
service-auth-token
service-tls/
  ca.pem
  server-cert.pem
  server-key.pem
```

Explicit `NOCA_SERVICE_AUTH_TOKEN_FILE`, `NOCA_SERVICE_TLS_CERT_FILE`,
`NOCA_SERVICE_TLS_KEY_FILE`, and `NOCA_SERVICE_TLS_CA_FILE` override those
paths. `NOCA_SERVICE_HEALTH_HOST` defaults to `localhost`; the certificate
must cover that name. The macOS runner loads the first existing `.env`,
`config.env`, or `config.env.macos` file in its package directory.

```bash
./run_executables.sh start
./run_executables.sh status
./run_executables.sh stop
```

Run without sudo in the logged-in user's Aqua session. The launchd jobs carry
selected environment variables explicitly because launchd does not inherit a
shell environment. The runner forwards browser, NOCA, and computer-listener
settings along with `TERMINAL_HOST` and the fixed `TERMINAL_PORT=8002`.
All three services must be reachable at `NOCA_SERVICE_HEALTH_HOST`. For local
clients, use `127.0.0.1` or `::1` with the default `localhost` health target.
An explicit IP target must match each listener's address family. The
`0.0.0.0` wildcard covers IPv4 and `::` covers IPv6. For IPv6 loopback, set
`COMPUTER_INTERACTION_HOST`, `BROWSER_HOST` and `TERMINAL_HOST` to `::1`.
The health target accepts either `::1` or `[::1]`. The certificate must
cover the chosen target. Stop and then start the bundle after changing a listener because
`start` reuses healthy jobs. Job definitions are `logs/<controller>.plist`, with launcher
stdout/stderr in `logs/<controller>.stdout.log` and service PID files alongside.

`status` reports authenticated service health and prints computer readiness
separately. Check `/health/ready` before desktop input even if lifecycle status
succeeds. Stop removes this package's jobs; startup rollback removes only jobs
started by that attempt. Grant Screen Recording and Accessibility to the actual
computer executable and restart it after permission changes.

### Windows bundle operation

Run `run_executables.bat` from the extracted package with the credential paths
configured. The runner starts the executables minimized, sets hidden-console
flags, and obtains cached Chromium beneath `C:\noca-browsers\chromium` when
needed. It selects that host browser through `BROWSER_EXECUTABLE_PATH`; Chromium
is not embedded in the controller executables. Keep an interactive user desktop
available for computer actions and visible browser operation.

For a single controller, run `dist\computer_controller.exe`,
`dist\browser_controller.exe`, or `dist\terminal_controller.exe` directly from
the source build layout, or the corresponding executable path in your extracted
package. All use the same mandatory TLS/token environment. Stop the process you
started through its console or owning process manager; service health and native
input permissions remain separate checks.

## Optional NOCA CLI deployment

The host CLI downloads or reuses a signed controller archive, verifies its manifest, provisions target authentication and TLS, and starts the bundle:

```bash
noca vm add local --name workstation
noca vm services status workstation
noca vm services stop workstation
noca vm services start workstation
noca vm services restart workstation
```

Use `noca vm add` for an SSH-accessible target. Local registration bypasses SSH. `--service-tag` selects an explicit release; default resolution follows host configuration. The package version and available platform assets must match the target.

Link a sandbox with `noca sandbox link <sandbox> <target>`. Linking configures service endpoints, bearer authentication, CA trust, and sandbox network policy. `vm services status` reports process ownership and authenticated health; a live computer service may still lack desktop readiness.

## Secure Linux package compatibility

The host CLI's secure Linux installer requires a signed archive containing
`credential-contract.json` with `version: 1`, `token_format: "sha256-v1"`, and
`runtime_tls: true`. This path is selected when the VM store has a protected
secret backend and the target is Linux. It checks the contract before installation
and uses systemd encrypted credentials for TLS delivery.

The Linux package builder includes that manifest. The authentication middleware
supports SHA-256 verifiers and rejects literal tokens in strict mode; the Bash
launcher loads the TLS key from systemd's credential directory. Older packages
without this support are rejected before deployment.

The CLI's credential deployment helpers require systemd 250 or newer,
`systemd-creds`, Bash, curl, GNU coreutils, and noninteractive sudo on the target.
They do not require a system Python interpreter. Source launches still require
Python, and packaged executables carry their application runtime. A valid archive
signature alone does not establish contract compatibility.

## Diagnose in layers

1. Verify that the package belongs to the intended target and its processes own the expected ports.
2. Verify CA trust and server name, then bearer admission.
3. Check computer liveness and readiness separately.
4. Discover a root, capture it, and inspect advertised capabilities before native input.
5. Create a browser session and inspect page state to verify CDP connectivity.
6. Execute a harmless terminal read command and inspect its exit status.

```bash
curl --cacert /path/to/ca.pem -H 'Authorization: Bearer <token>' \
  https://target.example:8000/health/ready
```

Inspect `logs/computer_controller.log`, `logs/browser_controller.log`, `logs/terminal_controller.log`, launcher logs, and Chromium recovery logs as appropriate. Do not interpret a process ID or healthy browser HTTP endpoint as proof that a target application accepted an action.

## Troubleshooting by symptom

| Symptom | Checks |
| --- | --- |
| Import error in a source browser/terminal launch | Activate the intended environment and put the absolute `controllers/` directory on `PYTHONPATH`; use separate processes. |
| TLS startup failure | Check absolute certificate/key paths, readable files, matching key/certificate, and valid PEM data. |
| Client certificate error | Check the client CA bundle, SAN hostname/IP, certificate dates, and the address actually used by the client. |
| Authentication failure | Check the configured token file, bearer header, and computer scopes; a successful TLS handshake does not authorize a request. |
| Linux desktop unavailable | Check the actual X11 display, readable session authority, session D-Bus/AT-SPI, and required X11 extensions. On Hyprland, verify the [session selection and permissions](../computer_controller/docs/hyprland.md). |
| macOS process live but desktop unavailable | Check the executable's Screen Recording/Accessibility grants and the unlocked Aqua session; development Python has a separate permission identity. |
| Windows capture/input refusal | Check the interactive session, target integrity level, DPI initialization, and whether the target is on a secure desktop. |
| Browser session exists but navigation fails | Check the host executable/CDP address and browser launch/recovery logs; connection is lazy. |
| Terminal HTTP succeeds but command fails | Read `success`, `return_code`, and `error`; check the shared working directory and available programs. |
| Computer refuses a previously valid state | Check expiry, root/worker generation, epochs, focus/geometry changes, and cleanup; take a fresh observation. |

Native diagnosis and fixture procedures are detailed in the platform guides
linked from [computer execution](computer.md). For remote deployment and
startup, see [SSH-accessible targets](../README_SSH.md).
