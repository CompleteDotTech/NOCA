# Browser controller architecture and implementation

The browser controller translates authenticated FastAPI requests into browser-use
events and direct Chrome DevTools Protocol (CDP) calls. The web process owns an
in-memory session registry; each session owns a `BrowserUseUtil`, an async lock,
a lazy browser connection, selected-tab metadata, and download tracking. Chromium
can be launched through browser-use or managed externally through CDP.

Use [browser usage](browser.md) for requests and response examples. This guide
traces the implementation and links the source files that define its behavior.

## Source map

| File | Responsibility |
| --- | --- |
| [launcher.py](../browser_controller/launcher.py) | Source/executable startup, browser-profile defaults, Windows runtime setup, HTTPS listener. |
| [main.py](../browser_controller/main.py) | FastAPI application, middleware, router registration, health/debug endpoints. |
| [core/config.py](../browser_controller/core/config.py) | Process-cached TOML configuration and environment overrides. |
| [config/config.toml](../browser_controller/config/config.toml) | Shipped browser and session-capacity settings. |
| [core/lifespan.py](../browser_controller/core/lifespan.py) | Ordered session registry and application shutdown. |
| [api/session_routes.py](../browser_controller/api/session_routes.py) | Session IDs, capacity eviction, creation, cleanup, list/count. |
| [api/navigation_routes.py](../browser_controller/api/navigation_routes.py) | Navigation, refresh, scroll-to-text, and tab operations. |
| [api/interaction_routes.py](../browser_controller/api/interaction_routes.py) | Indexed interaction, dropdowns, scrolling, clipboard. |
| [api/state_routes.py](../browser_controller/api/state_routes.py) | Page content and current state/screenshot responses. |
| [api/download_routes.py](../browser_controller/api/download_routes.py) | Status, listing, and progress translation. |
| [models/schemas.py](../browser_controller/models/schemas.py) | HTTP request models. |
| [services/browser_controller.py](../browser_controller/services/browser_controller.py) | `BrowserUseUtil`, effective `BrowserOpsResult`, browser setup, events, CDP, downloads, cleanup. |
| [core/runtime.py](../browser_controller/core/runtime.py) | Console behavior, runtime context, file/stream logging. |

Most browser behavior is in `services/browser_controller.py`. The API files are
thin adapters, so changing a route description alone does not change browser
semantics. The result type actually used by `BrowserUseUtil` is defined in that
service file; it supports arbitrary output values and an error status code.

## Startup and admission

`launcher.main()` initializes multiprocessing, selects the Windows Proactor
policy when needed, prepares source/PyInstaller imports, and sets browser-root
and profile environment defaults. It imports `main.app`, loads mandatory TLS
arguments through [service_transport.py](../service_transport.py), and starts
one Uvicorn process. `BROWSER_HOST` and `BROWSER_PORT` set its HTTPS listener,
which defaults to `0.0.0.0:8001`. Startup does not open a browser connection.

`main.py` registers the five route groups above and installs
[http_auth/middleware.py](../http_auth/middleware.py). Middleware reads nonempty
literal token lines on each request and checks the bearer value using
`hmac.compare_digest`. Public schema/docs access defaults to enabled unless
explicitly disabled. Operational routes, including health, require admission.

Authentication is service-wide: it does not bind sessions to individual tokens.
The registry is shared by all admitted clients. A session ID is a lookup key,
not a separate authorization identity or isolated browser profile.

## Session registry and object state

`core/lifespan.py` holds a process-global `OrderedDict`. Registry helpers add,
remove, retrieve, and count entries. `/session/initiate` generates a numeric ID
from microsecond wall time and increments it if that ID already exists. It
constructs `BrowserUseUtil(session_id=..., browser_args=...)` and returns the ID.
No navigation/readiness probe occurs during creation.

At the configured capacity, initiation awaits cleanup of the oldest inserted
entry, removes it, then creates the new session. Registry access does not update
insertion order, so eviction is not least-recently-used. There is no separate
registry lock around the awaited cleanup and insertion sequence; do not treat
this implementation as an atomic concurrent admission queue.

| `BrowserUseUtil` field | Meaning |
| --- | --- |
| `lock` | Serializes most foreground operations for this API session. |
| `browser` | Browser-use object; absent until lazy initialization, reset by cleanup/recovery. |
| `session_id` | Registry and download-correlation identity. |
| `session_target_id` | Selected/owned CDP target in Linux shared-CDP mode. |
| `browser_args` | Session-specific Chromium arguments appended during construction. |
| `downloads_path` | Optional object-level path, followed by effective configuration processing. |
| `active_downloads` | Controller download records and internal completion-task references. |

`/session/list` reports registry metadata, not a live browser probe. In particular,
`has_browser` only tests whether the object exists. Its `has_context` probe does
not establish a browser-use context lifecycle because this service does not
maintain a separate `context` field.

## Lazy browser construction

Most methods acquire `self.lock` and call `_ensure_browser()`. That method:

1. Checks Linux shared-CDP availability and performs recovery when needed.
2. Discards the cached browser and selected target if that recovery relaunched
   Chromium.
3. Builds profile arguments when `self.browser` is absent.
4. Creates `BrowserProfile`, constructs `Browser`, assigns it to the session, and
   awaits `browser.start()`.
5. Ensures the session's selected tab in Linux shared-CDP mode.

```mermaid
sequenceDiagram
    participant Client
    participant Route
    participant Registry
    participant Session as BrowserUseUtil
    participant Browser as browser-use
    participant Chromium
    Client->>Route: session_id and operation fields
    Route->>Registry: get_session(session_id)
    Registry-->>Route: BrowserUseUtil or missing
    Route->>Session: Operation
    Session->>Session: Session lock and ensure browser
    opt No cached browser
        Session->>Browser: Construct profile and start
        Browser->>Chromium: Launch or connect through CDP
    end
    Session->>Browser: Event dispatch or direct state/CDP call
    Browser->>Chromium: Native browser protocol
    Browser-->>Session: Result or exception
    Session-->>Route: BrowserOpsResult
    Route-->>Client: result/screenshot or HTTP error
```

The config singleton reads TOML and supported environment overrides once.
`_ensure_browser()` then builds the actual browser profile. These are distinct
steps: a parsed setting is not necessarily passed to browser-use.

Default profile storage is under `NOCA_BROWSER_ROOT/profile/default`, and the
default downloads folder is beneath that profile. Effective config overrides
include executable, CDP/WSS connection, headless/security flags, download path,
and extra Chromium arguments. Session arguments are appended. `extra_chromium_args`
maps to the profile's `args` field.

`keep_alive` begins as false and is not copied from `BrowserConfig`; likewise,
`profile_directory` exists in the configuration model/mapping but is not copied
into the effective argument dictionary. Linux shared-CDP construction removes
`user_data_dir`, `executable_path`, and `chromium_sandbox` to leave profile/process
ownership with external Chromium. Without CDP or an explicit executable, Linux
searches common host Chromium/Chrome paths before browser-use resolution.

The shipped security flags/arguments are described in
[configuration](configuration.md#browser-configuration). Boolean overrides do
not remove independent Chromium command-line arguments. Browser-use versions
are platform-selected in [requirements.txt](../requirements.txt); changes must
be checked against both the profile and event interfaces used here.

Assignment of `self.browser` precedes `await browser.start()`. An initialization
exception is surfaced by the operation, but there is no general atomic rollback
of every partially initialized browser object. Cleanup/recreation and shared-CDP
recovery are explicit paths, not a promise that every subsequent call retries
initialization from scratch.

## Linux shared-CDP recovery and tab ownership

`_is_linux_shared_cdp_mode()` requires Linux plus a configured CDP URL. The browser
service probes `<cdp_url>/json/version` in a thread. If unavailable, it acquires
the process-global Chromium-start lock and probes again before launching recovery.

`_persistent_chromium_launcher()` looks for an executable `BROWSER_CDP_LAUNCHER`,
then `launch-persistent-chromium.sh` under the executable/source working root or
its browser subdirectory. Recovery starts that launcher in a new process session,
passes debug address/port arguments, restores the host child environment, and
writes `chromium-recovery.log` beneath `NOCA_LOG_DIR` or the default logs root.
It polls readiness up to 30 times with one-second sleeps. This is a local recovery
attempt, not a remote Chromium orchestration protocol for arbitrary CDP hosts.

`_ensure_session_tab_focus()` uses the global tab lock, obtains current tabs,
reuses `session_target_id` if present, or creates `about:blank` with
`Target.createTarget`. It then focuses that CDP session and records its target.
Missing tabs or recovered Chromium can therefore change the selected target and
lose the previous page. DOM indices from before recovery cannot be assumed valid.

Tab creation, switching, and closure live in the same service file:

- `create_new_tab()` sends `Target.createTarget`; in shared mode it records and
  focuses the new target. The previous target is not automatically closed.
- `switch_tab()` resolves the first available target containing the supplied
  string, then focuses it. Full IDs avoid ambiguous substring matches.
- `close_tab()` resolves similarly and dispatches `CloseTabEvent`; closing the
  tracked shared-mode target clears `session_target_id`. The next ensured
  operation can allocate another blank tab.

The session tracks one selected target, not an exclusive inventory of every tab
it has ever created. Switching to another visible target is not blocked by an
ownership authorization check. Shared cookies/profile state and other targets
remain properties of the external browser.

## Locks and concurrent work

| Lock or path | Coverage |
| --- | --- |
| Per-session `lock` | Most navigation, interaction, state, clipboard, tab, and cleanup methods. |
| Global Chromium-start lock | Double-checked Linux recovery launch within this web process. |
| Global tab lock | Shared target allocation/focus and selected tab operations. |
| Download status/list/progress | Call `_ensure_browser()` without taking the per-session lock. |
| Background download tasks | Execute after the initiating click has returned and released its lock. |

The locks are process-local. They do not coordinate with another web worker,
manual browser use, or unrelated CDP clients. The tab lock protects selection
operations, not every subsequent browser event across all sessions. Requests
spanning navigation, inspection, interaction, and download retrieval are separate
operations rather than one transaction.

## Event translation, state, and indexed interaction

Navigation dispatches `NavigateToUrlEvent`, `GoBackEvent`, or `RefreshEvent` and
awaits the event result with errors enabled. Indexed methods resolve the current
DOM entry through `get_dom_element_by_index()`. Missing elements produce explicit
404 results. There is no retained observation ID or epoch check binding a later
index to a previous state response.

Text input dispatches `TypeTextEvent`. Dropdown selection rejects nonnumeric
labels before the options lookup, which may click or focus an ARIA combobox.
For an ASCII decimal index it requests options, accepts dictionary or JSON-string
representations, resolves the index to its text, and dispatches
`SelectDropdownOptionEvent(text=...)`. Invalid options or missing indices
produce 422 results. After lookup, only a well-formed list from a direct native
select can establish a [correctable index error](browser.md#correctable-interaction-errors).
`scroll()` dispatches vertical
then horizontal `ScrollEvent`s; it uses the supplied signed values and the
`scroll_y or 500` fallback. Explicit zero/null values are not a general no-op
contract: zero vertical input selects the fallback, and null can fail the
numeric direction comparison.

`get_page_content()` takes the DOM's `llm_representation()`, applies `cleantext`,
and strips markup through BeautifulSoup/lxml. `get_current_state()` requests a
browser summary including screenshot and returns an object with URL/title, tab
metadata, indexed interactive text, and scroll/viewport information. The
screenshot is separate base64 data or null. `current_target_id` reads
`agent_focus` when available, so a null field does not by itself prove no CDP
session exists. An internal `screenshot()` method exists, but no separate public
screenshot route is registered.

## Clipboard implementation

`_clipboard_evaluate()` locates the focused CDP client, calls `Page.bringToFront`,
queries origin, grants clipboard permissions for HTTP(S) origins, and polls
`document.hasFocus()` up to 20 times with 50 ms sleeps. Evaluation uses
`awaitPromise`, `returnByValue`, and `userGesture`; JavaScript exception details
become operation failures.

Copy reads indexed-element descendant text, writes `navigator.clipboard`, and
compares readback. Clear also checks readback. Paste first clicks the target,
then requires an active `INPUT` or `TEXTAREA`, reads the clipboard, assigns
`el.value`, dispatches input/change events, and checks that value. It does not
send an OS paste shortcut or implement arbitrary contenteditable editing.
These browser operations have their own permissions/focus behavior, separate
from the computer service's native input authority.

## Download execution and result sources

`click_element()` chooses between ordinary click and an anticipated-download
path. A `download` attribute or selected file extensions in a link's URL trigger
the anticipated path. This is a heuristic, not proof that the target will download.

That path allocates `download_<session>_<monotonic-ms>`, snapshots browser-use's
completed file list, starts `_perform_download_click()`, and records a second
completion task under `_task`. The response is a descriptive string containing
the download ID. A returned event `path` completes tracking immediately;
otherwise `_monitor_download_completion()` polls `browser.downloaded_files`
every two seconds for up to 300 seconds. No observed file becomes failure.
If several new files appear, selection from the set difference does not establish
which was newest or causally associated with this click.

Ordinary clicks snapshot download-directory filenames and modification times.
If awaiting the click event times out, `_new_downloads()` can identify a changed
file while excluding `.crdownload`, `.part`, and `.tmp`. An observed file yields
a download result instead of replaying the click. This filesystem fallback is
not the same monitoring mechanism as the anticipated-download path, and shared
directories can contain unrelated writes.

Status/list/progress combine three sources:

| Source | Identity and evidence |
| --- | --- |
| browser-use download watchdog | Native download ID, URL/name metadata, active status; percentage can be `"unknown"`. |
| `browser.downloaded_files` | Synthetic `session_download_<index>` for a completed-path list entry. Progress can inspect path existence/size. |
| `active_downloads` | Controller ID, element metadata, monotonic timestamps, completion/failure and tracked path. |

List merges these records, preferring detailed controller records for matching
paths and omitting internal task objects. Fields differ by source: `id` versus
`download_id`, and `path` versus `file_path`, for example. These are runtime
tracking records, not a durable download queue or binary-transfer service.

## Cleanup, errors, and observability

`cleanup()` acquires the session lock. In shared-CDP mode it attempts to close the
currently tracked target while leaving Chromium running. Otherwise it calls
`browser.stop()`. It catches/logs stop failures, clears browser/target references,
and clears download records; persistent profile files are preserved.
It does not explicitly cancel/await stored download completion tasks before
clearing them. Cleanup therefore does not prove every background download task,
previously created tab, or external browser has stopped.

The cleanup route removes the registry entry after cleanup; application shutdown
attempts cleanup for every entry and clears the registry. `__del__` also attempts
async cleanup, but explicit route/lifespan cleanup is the understandable lifecycle
boundary; object finalization is not a reliable asynchronous shutdown mechanism.

Routes resolve sessions, call the service, raise HTTP errors for a nonempty
`BrowserOpsResult.error`, and otherwise return `result.output` under `result`.
The default internal `status_code=500` is used on errors; it does not make a
successful result an HTTP 500. Output may be text, a dictionary, or a list.
State routes additionally return `screenshot`. There is no computer-style
idempotency, execution-fact envelope, or rollback on a lost response.

The service logs configuration paths, state summaries, URLs, and errors. Text
operation responses can include the supplied or copied text. It does not apply
the computer controller's redacted diagnostics schema. Health and the diagnostic
`/test`/`/test-browser` endpoints do not establish Chromium readiness.

## Tests and change boundaries

[tests/test_browser_endpoint_fixes.py](../tests/test_browser_endpoint_fixes.py)
exercises the browser wrapper and routes with controlled browser/CDP doubles.
Shared auth and TLS checks are in
[test_service_auth.py](../tests/test_service_auth.py) and
[test_service_transport.py](../tests/test_service_transport.py).

When changing the browser-use integration, check profile argument mapping,
event result shape, indexed-element lookup, focused CDP session access, tab
selection, download watchdog/file-list access, and cleanup together. Native
qualification must additionally cover actual Chromium versions, shared-profile
behavior, clipboard permissions, downloads, and recovery after browser exit.
