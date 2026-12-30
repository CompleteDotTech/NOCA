# Browser controller

An independent FastAPI service for Chrome/Chromium automation through browser-use
and CDP. It manages sessions, navigation, indexed page interaction, tabs,
clipboard operations, page text/screenshots, and download tracking over HTTPS.
The default port is 8001. Set `BROWSER_PORT` for a standalone launch.
A direct HTTP client can use it without an agent, model provider, or NOCA CLI.

The [technical architecture guide](../docs/browser-architecture.md) traces the
implementation through its source files, runtime state, execution, and cleanup.

## Install and start

Run from `NOCA/controllers/`, not this subdirectory:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export BROWSER_EXECUTABLE_PATH=/absolute/path/to/chrome-or-chromium
python browser_controller/launcher.py
```

Before the last command, export certificate, key, and token-file paths using
[standalone credentials and TLS](../docs/deployment.md#standalone-credentials-and-tls).
On Windows use `py -3.12`, `.\.venv\Scripts\Activate.ps1`, and PowerShell's
`$env:PYTHONPATH = (Get-Location).Path`; the Python launch command is the same.
The source and packaged launchers default to `0.0.0.0:8001`. Set
`BROWSER_HOST=127.0.0.1` for local access only. Use `BROWSER_PORT` to change
the HTTPS port when launching the controller directly.

Use an installed Chrome/Chromium executable or set `BROWSER_CDP_URL` to an existing
CDP endpoint instead. `BROWSER_HEADLESS=true` enables headless browser launch.
The HTTP service starts before a browser connection is established: the first
session operation initializes the browser. A successful `/health` response or
session creation does not establish navigation readiness.

## Configuration

The source configuration is `browser_controller/config/config.toml`.
Supported environment overrides take precedence over TOML. Direct launches do
not source `.env` automatically.

| Setting | Effect |
| --- | --- |
| `BROWSER_EXECUTABLE_PATH` | Browser executable to launch |
| `BROWSER_CDP_URL`, `BROWSER_WSS_URL` | Connect to an existing browser |
| `BROWSER_HEADLESS` | Headless launch; boolean override uses `true` |
| `BROWSER_DISABLE_SECURITY`, `BROWSER_BYPASS_CSP` | Browser security settings; shipped TOML enables both |
| `BROWSER_USER_DATA_DIR` | Automation profile; external Chromium owns the profile in Linux shared-CDP mode |
| `BROWSER_DOWNLOADS_PATH` | Target-side download directory |
| `MAX_SESSIONS` | Session registry capacity, default 5; oldest session is cleaned up at capacity |
| `NOCA_BROWSER_ROOT` | Launcher profile/cache root |

`BROWSER_KEEP_ALIVE` is parsed but is not copied into the effective browser
profile arguments. See [configuration](../docs/configuration.md#browser-configuration)
for exact defaults and [browser setup](../docs/browser.md#standalone-browser-setup)
for executable/CDP examples. Sessions do not guarantee independent profiles,
cookies, or download directories.

## Direct API example

With the credential environment configured, run this Python client. It creates
a session, navigates, reads page text and state, and releases the session:

```python
import os
from pathlib import Path
import ssl
import httpx

trust = ssl.create_default_context(cafile=os.environ["NOCA_SERVICE_TLS_CA_FILE"])
token = Path(os.environ["NOCA_SERVICE_AUTH_TOKEN_FILE"]).read_text().strip()

with httpx.Client(base_url="https://localhost:8001", verify=trust,
                  headers={"Authorization": "Bearer " + token}, timeout=60) as client:
    response = client.post("/session/initiate", json={})
    response.raise_for_status()
    session_id = response.json()["session_id"]
    try:
        response = client.post("/navigation/go_to_url", json={
            "session_id": session_id, "url": "https://example.com",
        })
        response.raise_for_status()
        response = client.post("/state/get_page_content", json={"session_id": session_id})
        response.raise_for_status()
        print(response.json()["result"])
        response = client.post("/state/get_current_state", json={"session_id": session_id})
        response.raise_for_status()
        state = response.json()
        print(state["result"])
        print("Screenshot available:", state.get("screenshot") is not None)
    finally:
        response = client.post("/session/cleanup", json={"session_id": session_id})
        response.raise_for_status()
```

Use indices from the current state for `/interaction/click_element` and
`/interaction/input_text`. Refresh state after navigation or DOM changes.
`get_current_state` returns `result` and a base64 `screenshot` or null;
`get_page_content` returns page text in `result`. There is no standalone
screenshot HTTP route. A controller session ID is independent of an agent task
or Lite session ID.

## API surface and lifecycle

| Routes | Purpose |
| --- | --- |
| `/session/initiate`, `/session/cleanup`, `/session/list`, `/session/count` | Create, release, and inspect sessions |
| `/navigation/*` | Navigate, refresh, scroll to text, and manage tabs |
| `/interaction/*` | Click/type/scroll, dropdowns, and browser clipboard |
| `/state/get_page_content`, `/state/get_current_state` | Read page text, indexed state, and screenshot |
| `/download/get_status`, `/download/get_all`, `/download/get_progress` | Track target-side downloads |

See the [complete route table and execution details](../docs/browser.md).
Schemas are served at `https://localhost:8001/openapi.json`, with interactive
API docs at `/docs`. Set `NOCA_SERVICE_AUTH_PUBLIC_DOCS=false` to require
bearer authentication for those documentation endpoints too.

Stop a foreground process with Ctrl-C. Application shutdown cleans up its
sessions; all registry entries are lost on restart. Linux shared-CDP ownership
and recovery differ from service-launched browser ownership; see the implementation
guide before assuming cleanup terminates an externally managed browser.

## Executable operation and logs

After building/extracting the native package, run `dist/browser_controller`
(or `dist\browser_controller.exe`) with the same credential environment and
browser configuration. Keep the package layout intact. On Windows,
`BROWSER_USE_HIDE_CONSOLE=1` selects hidden console behavior. Logs are written
to `logs/browser_controller.log` under the runtime base directory.

[Build and package instructions](../docs/development.md) cover the common native
builder. The [bundle runners](../docs/deployment.md#packaged-launchers) are useful
when you want all three services; they are not required for this server alone.
