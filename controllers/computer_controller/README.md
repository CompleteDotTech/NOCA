# Computer controller

The computer controller is an independent HTTPS API for window discovery,
screenshots, accessibility observations, and state-bound mouse/keyboard input.
Run it as a Python process or the `computer_controller` executable. Any client
that implements the HTTP contract can use it; no agent, model, or Go CLI is required.

The [technical architecture guide](../docs/computer-architecture.md) traces the
implementation through its source files, runtime state, execution, and cleanup.

## Run from source

From `NOCA/controllers/`, create and activate a Python environment (Python 3.12 matches CI). Install the computer-only dependencies, then start the module:

```bash
python -m pip install -r computer_controller/requirements.txt
# Export certificate/key/token paths before starting:
python -m computer_controller.run_server
```

The service defaults to `https://127.0.0.1:8000` for local access through the
host binding `0.0.0.0:8000`. Override the port for standalone launches with:

```bash
COMPUTER_INTERACTION_PORT=18003 python -m computer_controller.run_server
```

Prepare TLS and `NOCA_SERVICE_AUTH_TOKEN_FILE` using the [standalone credential example](../docs/deployment.md#standalone-credentials-and-tls). Configure `NOCA_SERVICE_TLS_CA_FILE` for the example clients. The server token file contains literal tokens; a tab-separated scope list can restrict computer access.
`NOCA_SERVICE_TLS_CERT_FILE` and `NOCA_SERVICE_TLS_KEY_FILE` are mandatory
for both source and executable launches; startup fails when either file is
missing or invalid. HTTPS clients must trust the CA that issued the configured
server certificate.

For example, query liveness with a bearer token and the issuing CA:

```bash
curl --cacert /path/to/ca.pem \
  -H 'Authorization: Bearer <token>' \
  https://127.0.0.1:8000/health/live
```

Production exposes authenticated health, diagnostics, accessibility observation,
screenshots, artifacts, `/actions`, and mouse/keyboard convenience routes.
Actions require a `state_id` obtained from an observation and an explicit target.
Use authenticated `/docs` or `/openapi.json` for the live contract.
Public documentation access defaults to disabled; `NOCA_SERVICE_AUTH_PUBLIC_DOCS=true` enables it explicitly. Generate or check its
OpenAPI snapshot with:

```bash
python -m computer_controller.scripts.generate_openapi
python -m computer_controller.scripts.generate_openapi --check
```

## Direct observation and input

For [Hyprland](docs/hyprland.md), start with `GET /screenshot/` on the selected
display. The window-based example below requires a window provider.

Run with the credential environment from the deployment guide. This example uses
a single unscoped token file and an already focused, writable application window:

```python
import os
from pathlib import Path
import ssl
import httpx

trust = ssl.create_default_context(cafile=os.environ["NOCA_SERVICE_TLS_CA_FILE"])
token = Path(os.environ["NOCA_SERVICE_AUTH_TOKEN_FILE"]).read_text().strip()

with httpx.Client(base_url="https://localhost:8000", verify=trust,
                  headers={"Authorization": "Bearer " + token}, timeout=45) as client:
    ready = client.get("/health/ready")
    ready.raise_for_status()
    response = client.get("/accessibility/windows")
    response.raise_for_status()
    roots = response.json()["data"]["roots"]
    root = next(r for r in roots if r["focused"] and "visual_observe" in r["capabilities"])
    response = client.get("/screenshot/", params={"root_id": root["root_id"]})
    response.raise_for_status()
    state = response.json()["data"]["state"]
    response = client.post("/keyboard/type", json={
        "state_id": state["header"]["state_id"],
        "target": {"focused": True},
        "text": "Hello",
    })
    response.raise_for_status()
    print(response.json())
```

Stop after the screenshot if you only want observation. Choose a suitable window
before typing; no focused visual root means the example cannot select a target.
States are owned by the authenticated principal and service instance, expire,
and carry root/resource versions. Inspect per-action execution, cleanup, and
successor fields; HTTP success alone is not proof of application success.
Semantic requests instead use references from retained accessibility snapshots.
See [computer API and execution](../docs/computer.md) for target forms, batches,
idempotency, error handling, and the complete route table.

## Platform configuration

- Linux uses X11 by default with a valid `DISPLAY` and `XAUTHORITY`. AT-SPI
  semantic observation additionally needs session D-Bus, the accessibility bus,
  and PyGObject/AT-SPI bindings visible to this Python environment.
- On Hyprland, [select permitted outputs and workspaces](docs/hyprland.md) to enable
  visual capture and input in the current Wayland session.
- macOS requires an unlocked Aqua session and Screen Recording/Accessibility
  grants for the interpreter or executable actually running the service.
- Windows requires the interactive desktop. The entrypoint establishes DPI
  awareness; higher-integrity applications and secure desktops can restrict access.

| Platform | Visual capture and input | Semantic observations and actions |
| --- | --- | --- |
| Linux with X11 | [X11 adapter](docs/linux-visual-adapter.md) | [AT-SPI provider](docs/linux-atspi-semantic-provider.md) |
| Linux with Hyprland | [Wayland display adapter](docs/hyprland.md) | Unavailable |
| Windows | [Win32/SendInput adapter](docs/windows-visual-adapter.md) | [UI Automation provider](docs/windows-uia-semantic-provider.md) |
| macOS | [ScreenCaptureKit/Quartz adapter](docs/macos-visual-adapter.md) | [Accessibility provider](docs/macos-semantic-provider.md) |

See [physical-input ownership and cleanup](docs/input-controller.md) for event
sequences, held-input tracking, cancellation, and shutdown, and the
[configuration reference](../docs/configuration.md#computer-runtime) for state
TTLs, capacities, and effective environment names. Stop a foreground server with
Ctrl-C to allow cleanup of held input.

## Test

```bash
python -m pip install -r computer_controller/requirements-test.txt
python -m unittest discover -s computer_controller/tests -p "test*.py" -v
```

## Build

Linux builds need a C compiler, pkg-config, Cairo and GObject introspection
development headers (Debian/Ubuntu: `build-essential pkg-config libcairo2-dev
libgirepository1.0-dev python3-dev gir1.2-atspi-2.0`; Fedora/RHEL:
`gcc pkgconf-pkg-config cairo-devel gobject-introspection-devel at-spi2-core`).
The build requirements compile PyGObject for the selected Python interpreter.

```bash
python -m pip install -r computer_controller/requirements-build.txt
bash computer_controller/scripts/build.sh
```

The independent artifact is `dist/computer_controller`.

Verify the built artifact with CA-verified HTTPS:

```bash
python -m computer_controller.scripts.verify_artifact dist --smoke \
  --tls-cert-file /path/to/server-cert.pem \
  --tls-key-file /path/to/server-key.pem \
  --tls-ca-file /path/to/ca.pem
```

Windows visual-adapter runtime behavior and qualification requirements are
documented in [docs/windows-visual-adapter.md](./docs/windows-visual-adapter.md).

For a running Linux desktop service, verify HTTPS, authentication, readiness,
discovery and screenshots, then exercise mouse/keyboard and accessibility in a
disposable GTK window:

```bash
python -m computer_controller.scripts.smoke_live_service \
  --token-file /path/to/service-auth-token --ca-file /path/to/ca.pem \
  --desktop-input
```

Run this in the desktop user's X11/D-Bus session. The fixture requires GTK 3
Python bindings (`gir1.2-gtk-3.0`, `python3-gi`) and `xdotool`. Omit
`--desktop-input` for read-only checks.

## Desktop ownership

Run one computer controller per desktop input resource. Input locks are process-local; separate controller processes and human input are not coordinated. Changing the listener port does not isolate the underlying desktop.

The all-service runners fix the port at 8000. For a standalone launch, use
`computer_controller/run_service.sh` or its Windows counterpart with the
service dependencies installed in the active Python environment.
