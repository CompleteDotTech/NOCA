# Browser controller

The browser controller serves HTTPS on port 8001 by default. FastAPI route modules call `BrowserUseUtil`, which wraps `browser_use.Browser`, browser-use events, and CDP. Browser executable provisioning is separate from the controller package. Browser sessions are in-memory API objects; creating one does not itself prove Chromium is connected and ready.

For source-level request flow, state ownership, concurrency, and failure handling,
see [Browser architecture and implementation](browser-architecture.md).

## Standalone browser setup

Install the shared Python dependencies and prepare TLS/token files as described in
[deployment](deployment.md). From `controllers/` in the activated environment:

```bash
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export BROWSER_EXECUTABLE_PATH=/absolute/path/to/chrome-or-chromium
export BROWSER_HEADLESS=true
python browser_controller/launcher.py
```

Examples of executable paths include `/usr/bin/chromium`,
`/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`, and
`C:\Program Files\Google\Chrome\Application\chrome.exe`. Select the actual
installed executable; package availability and paths vary by host. Quote paths
with spaces. Headless mode is optional; omit it for a visible browser.

Alternatively, start a dedicated Chromium instance and point the service at its
CDP endpoint. For example on Linux, in one terminal:

```bash
chromium --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 \
  --user-data-dir="$HOME/.noca-browser-demo" --headless=new about:blank
```

In the controller terminal, use `BROWSER_CDP_URL=http://127.0.0.1:9222` instead of
selecting a browser executable. This endpoint belongs to Chromium, not the
controller HTTPS listener. Use a dedicated automation profile. Chromium's CDP
port has different authentication from the controller; keep it reachable only by
its intended controller. Linux shared-CDP mode allocates a tab per API session
and can run the recovery launcher when that configured browser becomes unavailable.

The shipped TOML sets `disable_security=true`, `bypass_csp=true`, and Chromium
arguments including `--no-sandbox`. Review those settings for the browser you
intend to automate. Setting boolean environment overrides to `false` does not
remove separate arguments such as `--no-sandbox` from `extra_chromium_args`.
Browser service startup does not load `.env`; export configuration explicitly.

## Direct authenticated client

This example uses the single-token credential environment from the deployment
guide. It does not use the NOCA CLI or an agent. The `httpx` dependency is
included in the controller environment:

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

The example reads `result`, not a `content` field, and always releases its session.
Use the returned current-state element indices for subsequent interaction calls.

## Session lifecycle

`POST /session/initiate` accepts an optional `browser_args` list and returns a `session_id`. Browser initialization is lazy: the first operation establishes a connection or launches the configured browser. The ordered registry defaults to five sessions; creating another at capacity cleans up the oldest session. `GET /session/list` and `/session/count` inspect this registry.

Use the same session ID for a sequence of navigation and interaction calls. `POST /session/cleanup` closes that session's resources, and application shutdown cleans up the registry. A service restart loses the registry. A Lite session ID is a separate identifier; stopping Lite does not implicitly call browser session cleanup.

Each `BrowserUseUtil` has an asynchronous operation lock. Linux shared-CDP mode additionally has process-wide locks for Chromium startup and tab allocation/focus. Those locks are not a cross-process guarantee and do not exclude manual browser interaction.

## Connection and profile behavior

Configuration can select a host executable, a CDP URL, or a WebSocket URL. Environment values override the corresponding TOML fields. Linux shared-CDP mode leaves browser-profile ownership to the external Chromium process and gives each API session a dedicated tab target. It reuses that target while present and allocates a replacement when necessary.

If Linux shared Chromium is unavailable, the controller probes `/json/version`, locates `launch-persistent-chromium.sh`, starts it with the host subprocess environment, and polls for readiness. Recovery discards a stale browser object and target binding. Recovery logs are written under the configured log directory.

Outside that mode, the default profile is under `NOCA_BROWSER_ROOT/profile/default`, overridable with `BROWSER_USER_DATA_DIR`. The default download path is beneath that profile unless explicitly configured. Sessions are not separate security principals or guaranteed isolated browser profiles. Configure a dedicated automation profile and avoid assuming each API session has independent cookies or storage.

## Navigation and indexed interaction

First navigate with `/navigation/go_to_url`, then inspect `/state/get_current_state`. Element operations take the indices from browser state, for example:

```json
{"session_id":"<session-id>","index":7,"text":"search terms"}
```

Send that body to `/interaction/input_text`. The index is neither an accessibility reference from the computer service nor an absolute screen coordinate. Navigation, tab changes, and DOM changes can invalidate an index; refresh state before selecting another element.

The controller dispatches browser-use events for navigation, clicks, text entry, scrolls, dropdown selection, refresh, and tab closure. Tab operations use `target_id`. Dropdown selection takes `option_index` as a string. Scrolling takes `x` and `y` deltas; the request defaults are `0` and `500`.

`get_current_state` reports browser state and screenshot data when available. `get_page_content` provides cleaned page content. There is no separate public screenshot route in this application; use the documented state route and inspect its response.

### Request bodies and response handling

Most browser POST operations require `session_id` in their JSON body. The
following fields are additional to it:

| Operation | Additional fields |
| --- | --- |
| Navigate | `url` |
| Back, refresh, page content, current state | None |
| Click element, get dropdown options, copy/paste element text | `index` from current state |
| Input text | `index`, `text` |
| Scroll | Optional `x` and `y` integer deltas |
| Scroll to text | `text` |
| Select dropdown | `index`, `option_index` (string) |
| New tab | Optional `url` |
| Switch/close tab | `target_id` from the tab list |
| Download status/progress | `download_id` |

Session initiation accepts `{}` or `{"browser_args": ["..."]}` without a
session ID. Registry list/count use GET. Clipboard read/clear put the session ID
in the URL. Use the route table below for exact paths and methods.

Navigation and interaction routes return `{"result": ...}` with an operation-specific
type. Page content, clicks, text entry, and clipboard messages return strings.
Current state and tab-operation results return objects; download listing returns
a list, and download status/progress returns an object.
`get_current_state` additionally returns `screenshot`, which can be null. Check
HTTP status before reading `result`: missing sessions return 404, schema errors
return validation failures, and browser/provider failures return HTTP errors.
A browser timeout or lost response does not prove that a click/navigation had
no effect; inspect current state before retrying. These routes do not share the
computer service's idempotency or resource-epoch mechanism.

## Inspect state and manage tabs

`POST /state/get_current_state` returns an outer `result` object and a separate
`screenshot` field. The object contains:

| Field | Meaning |
| --- | --- |
| `url`, `title` | Current page information reported by browser-use. |
| `tabs` | Tab descriptors, including full `target_id` values. |
| `current_target_id` | Focus target from browser-use's `agent_focus`, or null when that attribute is unavailable. |
| `interactive_elements` | Text representation of indexed DOM elements, not an array of element objects. |
| `help` | Explanation of the displayed clickable indices. |
| `scroll_info` | `pixels_above`, `pixels_below`, and calculated `total_height`. |
| `viewport_height`, `tab_count` | Reported viewport height and tab count. |

There is no separate list-tabs route. Read `result.tabs` from current state.
`screenshot` contains base64 image data when available and otherwise null. Page
content uses the browser-use DOM representation cleaned into text; it is not the
raw HTML source and is not guaranteed to include all page content.

Within the authenticated client/session lifecycle in the earlier example, this
sequence creates a tab, explicitly selects it, inspects state, then closes it:

```python
def browser_post(client, route, session_id, **fields):
    response = client.post(route, json={"session_id": session_id, **fields})
    response.raise_for_status()
    return response.json()["result"]

created = browser_post(client, "/navigation/create_new_tab", session_id,
                       url="https://example.com")
target_id = created["target_id"]
try:
    switched = browser_post(client, "/navigation/switch_tab", session_id,
                            target_id=target_id)
    if switched["switched_to_target_id"] != target_id:
        raise RuntimeError("The requested browser tab was not selected")
    state = browser_post(client, "/state/get_current_state", session_id)
    print(state["url"], state["title"])
    print(state["tabs"])
    print(state["interactive_elements"])
finally:
    closed = browser_post(client, "/navigation/close_tab", session_id,
                          target_id=target_id)
    print(closed["remaining_tabs"])
```

`create_new_tab` returns `target_id`, `new_tab_url`, initial/current tab counts,
`all_tabs`, `success`, and a message. An explicit switch makes the intended target
clear across launch modes. `switch_tab` returns `switched_to_target_id`,
`current_tab`, and `available_tabs`. `close_tab` returns `closed_tab`,
`remaining_tabs`, and `remaining_tab_count`.

Use the full target ID. Switch/close accept substring matches and choose the
first matching tab; a shortened ID can be ambiguous. These operations can see
shared browser tabs, so a session's tab preference is not a tab-authorization
boundary. A failed request must be inspected before retrying creation or closing:
those operations can have taken effect before the response was lost.

### Element selection after a tab change

Read `interactive_elements`, select the intended element's displayed index, and
send that integer to click, input, or dropdown routes. A missing index returns
404; a previously valid index is not durable identity for the same DOM node.
Refresh state after navigation, tab switching, or DOM changes. The controller
has no computer-style state ID or epoch precondition for indexed browser actions.

For dropdowns, first call `/interaction/get_dropdown_options` with the current
index. Pass the chosen numeric position as a string in `option_index`, for
example `"1"`. Use that control's option list even if the provider suggests a
`text` argument. Inspect state to check the resulting selection.

### Correctable interaction errors

The controller can return an `X-NOCA-Browser-Rejection` header alongside the
usual HTTP status and JSON `detail`. The following combinations indicate that
the controller did not dispatch the requested action.

| Interaction route | HTTP | Header value | Next step |
|---|---|---|---|
| `click_element`, `input_text`, `select_dropdown_option`, `copy_element_text`, `paste_text` | 404 | `element_not_found` | Read state and locate the element again. |
| `copy_element_text` | 422 | `no_copyable_text` | The clipboard still holds its previous contents. Check the field value in state or a screenshot. |
| `select_dropdown_option` | 422 | `invalid_option_index` | Check the current options and supply the index as a string. |

Browser setup can still change tab focus. A missing session also returns 404.
Looking up options may focus or click a custom combobox, so a subsequent 422
can follow page events. Without a matching header, route and status, inspect
the outcome before repeating a potentially mutating request.

### Shared-CDP recovery and cleanup

On Linux with a CDP URL, an operation checks Chromium availability and establishes
or reuses the session's selected tab. If that target no longer exists, the service
allocates `about:blank` and records the replacement ID. After Chromium recovery,
it discards the stale connection and target binding. The API session can survive
while its page state changes; rediscover tabs, navigate as needed, and obtain new
element indices rather than assuming the interrupted page was restored.

Recovery requires the configured CDP endpoint and a discoverable
`launch-persistent-chromium.sh`. If that launcher is absent or Chromium cannot
become ready, the operation fails. Inspect `chromium-recovery.log` under
`NOCA_LOG_DIR` or the package's default log directory.

`/session/cleanup` removes the registry entry after attempting resource cleanup.
In Linux shared-CDP mode, it attempts to close the currently recorded session tab
and leaves Chromium running. Creating or switching tabs changes that recorded
ID; cleanup does not track and close every tab ever visited by the session. Close
extra tabs explicitly when their lifecycle matters. Outside shared-CDP mode it
calls `browser.stop()`. Profile directories and downloaded files persist.

Cleanup clears download tracking but does not explicitly cancel/join every
background download task. A successful cleanup response is not proof that an
external browser process, file transfer, or every tab has stopped. Repeating
cleanup after the registry entry is removed returns 404. Registry capacity
removes the oldest created session; using a session does not make it newest.

## Clipboard operations

The clipboard routes use the selected browser tab's CDP connection. They bring
the page forward, grant clipboard permissions for HTTP(S) origins, and wait for
page focus before evaluating the clipboard operation. Missing focus, unsupported
origins, browser policy, or JavaScript exceptions can produce an HTTP error.
These calls may affect the browser/system clipboard; they are not private
per-session clipboard storage.

| Route | Implemented behavior |
| --- | --- |
| `POST /interaction/copy_element_text` | Resolves `index`, reads the element's descendant text, writes it to `navigator.clipboard`, and checks readback. No element returns 404; empty text returns 422. |
| `POST /interaction/paste_text` | Clicks the indexed element, requires the active element to be `INPUT` or `TEXTAREA`, reads clipboard text, replaces `.value`, emits bubbling `input`/`change` events, and checks the assigned value. |
| `GET /interaction/clipboard/{session_id}` | Returns a human-readable string such as `Clipboard content: 'example'` or `Clipboard is empty` under `result`. |
| `DELETE /interaction/clipboard/{session_id}` | Writes an empty string and checks readback; success returns `Clipboard cleared`. |

Paste replaces the entire field value; it does not emulate a native paste
shortcut, insert at the caret, or support arbitrary contenteditable controls.
Framework-specific input handling can still require checking the page after the
operation. Copy/paste success messages include a text preview. To enter known
text into an indexed control, `/interaction/input_text` avoids depending on
clipboard state. There is no standalone HTTP route to write arbitrary clipboard
text in this browser service.

## Downloads and polling

Click handling recognizes likely downloads from a `download` attribute or common
file extensions in a link. For that path, the click response is text:

```json
{"result":"Clicked element with index 7 - Download initiated (ID: download_<session>_<number>)"}
```

There is no top-level `download_id` in that response. You can keep the ID shown
in the message, or call `/download/get_all` and inspect returned records. Ordinary
clicks can also report a downloaded path without allocating that tracked ID. The
implementation checks browser download records and, for ordinary-click timeout
recovery, completed files in the configured directory, excluding partial files.
It does not guarantee that every server-initiated download produces the same
record shape.

| Route | `result` shape |
| --- | --- |
| `/download/get_all` | List combining browser watchdog records, completed browser files, and controller-tracked downloads. Each record carries `id` and `status`, with additional source-specific fields. |
| `/download/get_status` | An object for the requested `download_id`. Completed browser-file records include `id`, `path`, `file_name`, `status`, and `automatic`; controller records can instead include timing and element information. |
| `/download/get_progress` | An object. Watchdog progress can be the string `"unknown"`; completed browser-file records report 100 and file metadata. Controller-tracked records use `download_id` and may return `file_path` rather than `path`. |

Statuses include `started`, `in_progress`, `completed`, and `failed`. A completed
browser-file record can look like:

```json
{
  "result": {
    "id": "session_download_0",
    "path": "/target/downloads/report.pdf",
    "status": "completed",
    "automatic": true,
    "file_name": "report.pdf"
  }
}
```

`session_download_0` identifies an entry in this browser object's completed-file
list. Treat it as session-local, not a durable identifier across restart or
recovery. A controller-tracked download without an immediately returned path is
checked every two seconds for up to five minutes; if no file is observed, its
status becomes failed. This internal monitor is separate from an HTTP client's
request timeout or polling deadline.

After identifying the intended ID, use bounded polling with the authenticated
client and existing session:

```python
import time

def wait_for_download(client, session_id, download_id, timeout=320):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = browser_post(client, "/download/get_status", session_id,
                              download_id=download_id)
        if record["status"] == "failed":
            raise RuntimeError(record.get("error", "Download failed"))
        if record["status"] == "completed":
            target_path = record.get("path") or record.get("file_path")
            if not target_path:
                raise RuntimeError("Completed record did not provide a target path")
            return target_path
        time.sleep(2)
    raise TimeoutError("Polling stopped; inspect the browser before retrying the click")
```

A polling timeout does not cancel a transfer. Keep the session until the download
is assessed; cleanup clears tracking. Files are on the target computer and are
not streamed by these routes. Use your file transport, or the optional sandbox
artifact-transfer workflow, to retrieve them. Shared directories and overlapping
downloads can weaken file attribution; sequence downloads when exact association
between a click and a file matters.

## HTTP behavior

Session lookup failures return HTTP 404. Route handlers translate `BrowserOpsResult.error` into HTTP errors and otherwise return route-specific dictionaries, commonly under `result`. Current state is a JSON object inside `result`; do not JSON-decode it a second time or expect the computer service's `ok/data` envelope.

`/health` reports that the service is running. It does not launch or probe every browser session. Authentication, CA trust, browser connection readiness, page state, and download completion are separate checks.

## Route reference

| Method | Route | Purpose |
| --- | --- | --- |
| POST | `/download/get_status` | Get the status of a specific download. |
| POST | `/download/get_all` | Get all downloads for a session. |
| POST | `/download/get_progress` | Get the progress of a specific download. |
| POST | `/interaction/click_element` | Click on an element by its index. |
| POST | `/interaction/input_text` | Input text into an element by its index. |
| POST | `/interaction/scroll` | Scroll the page by specified amount. |
| POST | `/interaction/get_dropdown_options` | Get dropdown options for an element by its index. |
| POST | `/interaction/select_dropdown_option` | Select a dropdown option by index. |
| POST | `/interaction/copy_element_text` | Copy text content from an element to clipboard. |
| POST | `/interaction/paste_text` | Paste previously copied text to an element. |
| GET | `/interaction/clipboard/{session_id}` | Get current clipboard content. |
| DELETE | `/interaction/clipboard/{session_id}` | Clear the clipboard content. |
| POST | `/navigation/go_to_url` | Navigate to a specific URL. |
| POST | `/navigation/go_back` | Navigate back in browser history. |
| POST | `/navigation/refresh` | Refresh the current page. |
| POST | `/navigation/scroll_to_text` | Scroll to specific text on the page. |
| POST | `/navigation/create_new_tab` | Create a new tab within the current browser session. |
| POST | `/navigation/switch_tab` | Switch to a specific tab by target ID. |
| POST | `/navigation/close_tab` | Close a specific tab by target ID. |
| POST | `/session/initiate` | Initiate a new browser session with optional browser arguments. |
| POST | `/session/cleanup` | Clean up a specific browser session. |
| GET | `/session/list` | List all active sessions. |
| GET | `/session/count` | Get the number of active sessions. |
| POST | `/state/get_page_content` | Get the content of the current page. |
| POST | `/state/get_current_state` | Get the current state of the browser including URL, title, and screenshot. |

Application routes additionally include `GET /`, `GET /health`, `GET /test`, and `POST /test-browser`; the test routes report API reachability and do not execute a browser operation. `/docs` and `/openapi.json` expose the running schema according to the public-docs setting.

## Source map

`api/` owns route translation, `core/lifespan.py` owns the session registry, `core/config.py` loads configuration, and `services/browser_controller.py` owns connection, interaction, download, and cleanup behavior. See [configuration](configuration.md) and [deployment](deployment.md).
