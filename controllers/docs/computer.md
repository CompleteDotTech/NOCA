# Computer controller

The computer controller serves desktop observations and state-bound mutations on HTTPS port 8000. Its API uses strict Pydantic contracts. The checked-in OpenAPI snapshot and `computer_controller/contracts/` define exact fields, enumerations, and bounds; `/openapi.json` describes the running package.

For source-level request flow, state ownership, concurrency, and failure handling,
see [Computer architecture and implementation](computer-architecture.md).

## Standalone startup

From `controllers/`, activate your Python environment, install
`computer_controller/requirements.txt`, and configure the certificate/key and
bearer-token file using [deployment](deployment.md). Start the service with:

```bash
python -m computer_controller.run_server
```

No browser controller, terminal controller, model provider, agent, or Go CLI is
required for this service. Use the interactive desktop environment and platform
permissions described in [deployment](deployment.md#platform-requirements).
`COMPUTER_INTERACTION_HOST` and `COMPUTER_INTERACTION_PORT` select the listener;
defaults are `0.0.0.0` and `8000`. Keep one computer controller per desktop input
resource because locks are process-local. See the [component README](../computer_controller/README.md)
for computer-only native build and qualification commands.

## Observation and action sequence

1. Discover roots with `GET /accessibility/roots` or windows with `GET /accessibility/windows`. Inspect capabilities and focus information.
2. For visual work, capture the chosen root with `GET /screenshot/`. For semantic work, request `POST /accessibility/snapshot` with retention enabled.
3. Keep the returned `state_id`. Keep semantic references with the snapshot that produced them, and coordinate metadata with the screenshot that produced it.
4. Submit one action or a batch using that state. A transaction must use one compatible lane: visual or semantic.
5. Inspect each action's execution and cleanup facts, any warnings, and the successor state. Observe again when the state expires, the root changes, or freshness checks refuse the request.

For a direct HTTPS client, use the deployment guide's single-token credential environment and `httpx` from the controller environment:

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

This example requires a suitable focused window. Do not select an arbitrary root when there is no focused visual window.

## Root discovery and saved observations

A root is an opaque service identity for a provider-discovered desktop, display,
application, or window; available kinds depend on the platform. Inspect each
root's `kind`, `capabilities`, focus, and ownership information rather than
assuming every root can be captured or mutated. `/accessibility/windows` filters
to windows; `/accessibility/roots` exposes the broader discovery surface. Query
filters include application, PID, and text, with bounded results. A native window
handle, title, or PID is not a substitute for `root_id`.

The registry reconciles provider discovery with process/root generations.
Disappearing, replaced, or retired native surfaces invalidate their bindings.
Discovery does not activate the selected window. Visual and semantic provider
roots should be selected for their advertised lane; do not substitute an ID
merely because two descriptors have similar titles.

Each retained state's header includes `state_id`, `lane`, `root_id`,
`root_generation`, `resource_key`, `resource_epoch`, `created_at`, `expires_at`,
and `service_instance_id`. Its store additionally binds the authenticated
principal. A state ID is neither a browser session nor a portable native handle.
It cannot be transferred between principals or carried across service restarts.

Retention is bounded by TTL, counts, bytes, and native-look availability. An
execution retention hold protects an admitted transaction's base record during
execution; it does not make the record indefinitely fresh for subsequent actions.
Resource epochs track mutations known to this service. Human input and unrelated
processes can change the UI without updating those epochs, so action preflight
also checks live native conditions.

### Visual capture and artifacts

`GET /screenshot/` accepts either `root_id` or `display_id`, never both. PNG is
the default; JPEG is also supported. Its default deadline is 10,000 ms, bounded
to 100–30,000 ms. `/screenshot/screen` reports virtual-screen and per-display
geometry in desktop pixels. Multi-display bounds may have negative origins.

On [Hyprland](../computer_controller/docs/hyprland.md#work-across-monitors),
the first configured output remains the default. Select the desktop root ID
from `/accessibility/roots` to capture multiple permitted displays and drag
across connected monitors. Padding between displays cannot receive input.

The returned `data.state` includes image disposition, geometry, backend, cursor
metadata, and its state header. Small images use base64 inline payloads; larger
images use a bounded artifact reference. Fetch an artifact through authenticated
`GET /artifacts/{artifact_id}` with the owning principal and visual-observation
scope. Artifacts follow retained-state lifetime and are not durable file links.
Inspect `media_type`, byte count, and digest metadata when consuming the payload.

Geometry supplies capture dimensions, desktop origin/bounds, display scale,
`capture_to_desktop_transform`, and a rounding rule. Optional `model_width`
adds model-dimension and model-to-capture metadata; it does not replace the
native capture bytes with a resized image. A client that resizes an image must
map its chosen point through the corresponding transform. Cursor metadata
states whether inclusion/composition was confirmed; do not assume a screenshot
always contains the system cursor.

### Semantic snapshots and progressive reads

For `POST /accessibility/snapshot`, choose an explicit root when possible:

```json
{
  "scope": {"type": "root", "root_id": "<semantic-root-id>"},
  "view": "actionable",
  "retain": true,
  "max_nodes": 1000,
  "max_depth": 25
}
```

Scope also supports `active_window` and `desktop`. Collection defaults to a
10,000 ms deadline and bounded name, description, and value lengths. Inspect
counts and truncation information: an outline is not necessarily the complete
native accessibility tree. `retain: true` returns `data.state` with actionable
references. `retain: false` returns `data.export`, whose observation ID and node
indices are export metadata, not retained state/ref authority for mutations.

Semantic fields distinguish `present`, `redacted`, `not_collected`, and
`not_supported`. Only a present field carries its value. A missing or redacted
value is not an empty string. Protected-field behavior depends on native
protection metadata; the providers do not infer it from a nearby label.

Progressive read routes operate on the retained snapshot:

| Route | Request and behavior |
| --- | --- |
| `/accessibility/search` | `state_id`, `query`, optional role/state filters; default limit 20, maximum 200; returns ranked matches and ancestor references. |
| `/accessibility/expand` | `state_id`, `ref`, depth (default 1), and `max_nodes` (default 100, maximum 200); pages through collected descendants. |
| `/accessibility/inspect` | `state_id`, `ref`, and requested `fields`; returns the node and field availability. |
| `/accessibility/read-text` | `state_id`, `ref`, `offset`, and `length` (default 4096, maximum 65536); reads the snapshot text. |

Expansion does not fetch uncollected native descendants. `refresh: true` for
expand/inspect and `source: "live"` for read-text are unavailable. Take a fresh
snapshot with appropriate bounds when you need new native data. Continuation
cursors are authenticated and bound to the principal, state, and request
semantics; keep the filters and page parameters unchanged when continuing.

## Complete semantic workflow

This example discovers a selected application's semantic root, observes it,
searches for an editable control, checks its native capability, changes its text,
and reads the successor. Use a disposable application window with a uniquely
named text field that advertises `set_text`. This operation changes that field.

Set `CONTROLLER_APP_NAME` to the application filter and `CONTROLLER_FIELD_QUERY`
to the field's searchable name/text. Use the single-token credential environment
from [deployment](deployment.md#standalone-credentials-and-tls). If discovery or
search is ambiguous, inspect the printed candidates and narrow the selection;
the example refuses to pick an arbitrary match.

```python
import os
import ssl
import uuid
from pathlib import Path
import httpx

trust = ssl.create_default_context(cafile=os.environ["NOCA_SERVICE_TLS_CA_FILE"])
token = Path(os.environ["NOCA_SERVICE_AUTH_TOKEN_FILE"]).read_text().strip()
app_name = os.environ["CONTROLLER_APP_NAME"]
field_query = os.environ["CONTROLLER_FIELD_QUERY"]

with httpx.Client(base_url="https://localhost:8000", verify=trust,
                  headers={"Authorization": "Bearer " + token}, timeout=45) as client:
    def data(method, path, **kwargs):
        response = client.request(method, path, **kwargs)
        response.raise_for_status()
        envelope = response.json()
        if not envelope["ok"]:
            raise RuntimeError(envelope)
        return envelope["data"]

    roots = data("GET", "/accessibility/windows", params={"app": app_name})["roots"]
    roots = [r for r in roots if {"semantic_observe", "semantic_action"}
             <= set(r["capabilities"])]
    if len(roots) != 1:
        print(roots)
        raise RuntimeError("Choose exactly one semantic window before continuing")

    snapshot = data("POST", "/accessibility/snapshot", json={
        "scope": {"type": "root", "root_id": roots[0]["root_id"]},
        "retain": True, "max_nodes": 1000, "max_depth": 25,
    })["state"]
    state_id = snapshot["header"]["state_id"]
    search_body = {"state_id": state_id, "query": field_query, "limit": 200}
    search = data("POST", "/accessibility/search", json=search_body)
    if not search["page"]["complete"]:
        raise RuntimeError("Narrow the query or finish paging before choosing a control")
    candidates = [m["node"] for m in search["matches"]
                  if "set_text" in m["node"]["actions"] and not m["node"]["protected"]]
    if len(candidates) != 1:
        print(candidates)
        raise RuntimeError("Choose exactly one editable semantic control")
    node = candidates[0]

    inspected = data("POST", "/accessibility/inspect", json={
        "state_id": state_id, "ref": node["ref"],
        "fields": ["name", "role", "actions", "value", "text"],
    })
    print("Before:", inspected["node"])
    request = {
        "state_id": state_id,
        "idempotency_key": str(uuid.uuid4()),
        "deadline_ms": 30000,
        "actions": [{"action": "set_text", "target": {"ref": node["ref"]},
                     "text": "Controller example"}],
    }
    transaction = data("POST", "/actions", json=request)
    result = transaction["results"][0]
    print("Execution:", result["execution"])
    print("Cleanup:", result["cleanup"])
    if result["execution"]["status"] != "dispatched":
        raise RuntimeError("Inspect the outcome before issuing another mutation")
    if result["cleanup"]["status"] not in {"not_needed", "completed"}:
        raise RuntimeError("Resolve cleanup before continuing")

    successor_id = transaction.get("final_successor_state_id")
    if not successor_id:
        raise RuntimeError("Take a fresh snapshot to inspect the application's result")
    after = data("POST", "/accessibility/search", json={
        "state_id": successor_id, "query": field_query, "limit": 200,
    })
    print("Successor matches:", after["matches"])
```

The final search is an observation for the caller to assess; dispatch and a
successor ID alone do not establish that the desired text remains in the field.
Search again within the successor rather than reusing the predecessor's `ref`.
References identify nodes in their originating snapshot. If the field's label or
searchable content changed, choose an appropriate successor query or inspect a
fresh snapshot. A provider that advertises only `set_value`, `press`, or another
operation needs a request matching that operation's schema.

For paged search, send the returned `page.next_cursor` with the same state,
query, and role/state filters until `page.complete` is true. For expansion, keep
the root reference and depth fixed across pages. Pagination retrieves collected
data; it does not extend the snapshot's lifetime or collect a new native tree.

## Targets and coordinates

| Target | Source and meaning |
| --- | --- |
| `{"point":{"space":"capture_px","x":120,"y":48}}` | Pixels in the retained screenshot, transformed using its capture geometry |
| `{"point":{"space":"desktop_px","x":120,"y":48}}` | Absolute desktop coordinates within the observed root |
| `{"region":{"space":"capture_px","x":100,"y":30,"width":40,"height":36,"anchor":"center"}}` | A region in the observed capture, grounded at its selected anchor |
| `{"focused":true}` | Keyboard target checked against the observed root's focus ownership |
| `{"ref":"<reference>"}` | A node reference from the retained semantic snapshot |

Capture pixels can differ from desktop coordinates because of scaling, root bounds, and display geometry. Client-side image crops do not create a new desktop observation. Map a crop coordinate back to the original capture before acting. Parser labels are visual annotations and cannot be substituted for semantic references.

Visual preflight validates relevant root existence, bounds, visibility, focus, hit-testing, and occlusion before dispatch. It does not automatically raise, move, resize, or focus a window to satisfy the request.

## Reconciliation and execution

`StrictReconciler` validates the authenticated context, deadline, state ownership, root generation, resource epoch, action capabilities, and target form. It normalizes keys and coordinates and produces an integrity-checked execution plan. It does not emit input.

`ActionCoordinator` holds the base state, obtains scheduler leases, and acquires a desktop input token for physical actions. It executes actions in order under the request's absolute monotonic deadline. Resource epochs advance when mutation may have been dispatched, including uncertain native results. A subsequent request cannot treat that observation as unchanged merely because the preceding call failed.

The input controller chooses a backend before dispatch and records native event attempts. The authority reserves held keys and buttons before down events, checks cancellation/deadlines during sequences, and releases held input during cleanup. It does not replay a partially dispatched action through a different backend. Unresolved cleanup affects readiness and blocks unsafe acquisition while retry cleanup runs.

Batches contain 1–20 actions. The action deadline defaults to 30,000 ms and accepts 100–120,000 ms. They are ordered execution units, not atomic application transactions: completed effects are not rolled back when a later action fails. Every `mouse_down` in a batch must have a matching `mouse_up`; use a bounded hold for keyboard holds.

For example, `POST /actions` accepts this visual click transaction after a fresh
capture of the intended window:

```json
{
  "state_id": "<observed-state-id>",
  "idempotency_key": "click-request-001",
  "deadline_ms": 30000,
  "actions": [
    {
      "action": "click",
      "target": {"point": {"space": "capture_px", "x": 120, "y": 48}},
      "button": "left",
      "count": 1
    }
  ]
}
```

Replace the example point with one grounded in that capture. For semantic work,
use a retained semantic `state_id` and a node's advertised operation, such as
`{"action":"press","target":{"ref":"<snapshot-ref>"}}`. A semantic action
does not become a physical click when the native pattern is unavailable.
For a [bounded Hyprland hold](../computer_controller/docs/hyprland.md#release-an-input-in-a-later-http-request),
`POST /holds/start` keeps one transaction active while its owner decides when
to release the button or key. Call `POST /holds/release` with the returned
handle to finish early. Input and screenshot requests can queue during the
hold. Ordinary `/actions` requests still require balanced input.

## Outcomes and retries

A successful envelope has `ok`, `request_id`, `data`, and `warnings`. Mutation data contains per-action execution, verification, cleanup, resource-epoch transitions, and successor information. An accepted transaction can still contain a refused, failed, or uncertain action. Native API acceptance is not application-level verification.

On Linux with X11, the controller uses XDamage to watch for screen updates around the last action in a visual batch. It takes the final screenshot once updates settle or the wait limit is reached. The default 350 ms limit includes up to 50 ms for setup before input. The controller reserves 100 ms for capture and spends at most half the remaining time on monitoring.

If monitoring fails or a previous X11 monitor is still busy, the controller skips the wait. Set `LINUX_VISUAL_SUCCESSOR_DELAY_MS` to `0` to disable monitoring. A slow application may still be updating, so check a fresh screenshot before repeating an uncertain action.

| Result field | Interpretation |
| --- | --- |
| `admitted`, `grounded`, `dispatched` | Separate admission, target-grounding, and dispatch facts. |
| `execution.status` | `dispatched`, `not_dispatched`, `unknown`, `refused`, `failed`, or `not_run`; inspect native-call facts as well. |
| `native_call_started`, `native_call_returned`, `provider_accepted` | Nullable execution facts; unknown is not equivalent to false. |
| `cleanup.status` | `not_needed`, `completed`, `partial`, `failed`, or `unknown`; independent of whether the action had an effect. |
| `verification` | Current admitted actions report no requested expectation verification; dispatch is not verification. |
| `resource_epochs` | Before/after values and whether possible mutation required advancement. |

Execution stops at a failed/refused/uncertain boundary or cancellation/deadline.
Remaining entries form a `not_run` suffix. `stopped_after` identifies the last
reached action, and `stop_reason` explains why a suffix was skipped. A client
must not treat an HTTP 200 or `ok: true` as success for every batch member.

One final same-lane successor capture is attempted after possible mutation; the
service does not capture after every batch member or compute semantic/visual
diffs. The successor diff status is `not_requested`. A captured successor is
returned in the transaction final-successor fields. It is also attached to the
last action result when execution reached the final planned action and that
action recorded possible mutation.
Successor capture uses the remaining transaction deadline. Its failure does not erase the action's effects; inspect warnings and take a fresh observation. Cleanup and retained-state release occur even when execution fails.

The idempotency identity binds principal, route, key, and service instance. The
service compares the normalized request body, including defaults and omission
semantics. Keep the route and normalized body
unchanged for a duplicate; changing the base state or actions changes the request.

With an `idempotency_key`, the mutation service reserves the request identity and canonical body, joins an in-progress identical request, or replays a completed result. A conflicting body is rejected. Results are bounded and expire; they are held in memory for this service instance. Owner loss produces an explicit uncertain terminal result rather than authorizing a second dispatch. Idempotency does not provide durable exactly-once execution across restarts.

### Reading a partially executed batch

Admission validates the entire transaction before execution. A malformed second
action therefore prevents the batch from starting. A valid second action can
still fail later because its target disappears, focus changes, a native call
fails, or the request deadline expires. Those execution failures do not undo
an earlier action.

For a three-action batch where the first action dispatches, the second is refused
at live preflight, and the third is skipped, the following **selected response
fields** illustrate the distinction:

```json
{
  "ok": true,
  "data": {
    "stopped_after": 1,
    "stop_reason": "refused",
    "results": [
      {"index": 0, "dispatched": true, "execution": {"status": "dispatched"}},
      {"index": 1, "dispatched": false, "execution": {"status": "refused"}},
      {"index": 2, "dispatched": false, "execution": {"status": "not_run"}}
    ]
  }
}
```

The full response also contains the other execution, cleanup, verification, and
resource fields. Read `results` in order, inspect `error` on the failing result,
and consider effects from every earlier dispatched or uncertain action. Even
`dispatched: false` needs interpretation: `execution.status: "unknown"` can mean
native submission occurred without confirmation. Check native-call facts and
resource-epoch transitions before deciding what can be retried.

Do not replay the whole batch with a fresh key just to execute its remaining
suffix. Observe the application's current state and plan the remaining work from
that state. A final successor can be returned after partial execution; its
absence is reported separately and does not erase earlier effects.

### Retrying a lost response

Generate an idempotency key once per intended transaction and retain the exact
request body with it. Reuse the same authenticated principal and HTTP route for
a retry. The key is a body field, not an HTTP header. For example, this helper
makes at most one repeat after a transport failure:

```python
def submit_with_one_transport_retry(client, transaction_body):
    if not transaction_body.get("idempotency_key"):
        raise ValueError("A stable idempotency key is required")
    for attempt in range(2):
        try:
            response = client.post("/actions", json=transaction_body)
            break
        except httpx.TransportError:
            if attempt == 1:
                raise
    response.raise_for_status()
    return response.json()
```

Use this with the `httpx` client and a prepared transaction above. This helper
assumes the same service instance and an unexpired idempotency record. It does
not turn a restart, expired record, or new key into a safe duplicate. Application
errors are returned for inspection rather than blindly repeated.

| Duplicate situation | Service behavior and client interpretation |
| --- | --- |
| Same key, route, principal, and normalized body; owner still running | Waits for that owner's result within the duplicate request's deadline. |
| Same identity; completed result retained | Returns the stored result and marks `data.replayed_result` for a completed transaction. The successor is the original observation, not a fresh capture. |
| Same identity with changed body | Rejects with `idempotency_conflict`; changing the state, deadline, or actions is a different request. |
| Duplicate stops waiting | Join timeout/cancellation does not establish that the original execution stopped. |
| Execution owner cannot publish a reliable result | Returns an owner-loss error describing uncertainty; do not assume a fresh dispatch is safe. |
| Record expired or service restarted | The previous result is no longer guaranteed; inspect the target before submitting another mutation. |

A stored rejection is also replayed. For example, reusing a refused request's key
after fixing focus does not ask the service to execute it again. First inspect
that refusal, take a new observation, and create a new transaction when the
intended operation remains necessary.

### Error handling

Errors use `ok: false`, `request_id`, and a structured `error` with `code`,
`message`, `retryable`, and typed details. `X-Request-Id` correlates the response.
Validation responses identify field locations without echoing typed text.

| Condition | Client response |
| --- | --- |
| Invalid JSON, unknown fields, invalid target, or unavailable capability | Correct the request against the running schema and capabilities. |
| Expired/stale state, replaced root, or wrong service instance | Rediscover and observe again before planning another action. |
| Focus, geometry, or occlusion refusal | Inspect the desktop and take a fresh observation; the service does not repair focus automatically. |
| Queue capacity, busy worker, or unavailable desktop | Allow recovery and inspect health/capabilities before new work. |
| Timeout, lost response, or uncertain dispatch | Inspect effects; use the same idempotency identity for a duplicate while its record remains available. |
| Unresolved input cleanup | Inspect readiness and cleanup evidence before attempting more input. |

A `retryable` error does not authorize replay of a possibly completed mutation
under a new key. Idempotency expiry or a process restart removes the previous
result guarantee. Fresh observation and application-level reconciliation are
necessary in that case.

## Semantic access

Semantic observations come from AT-SPI on Linux, UI Automation on Windows, and Accessibility on macOS. The provider enumerates a bounded tree and advertises supported actions for each node. Search, expand, inspect, and text-read operations refer to retained state. Native object references stay inside the worker process and are validated against worker generation and ownership.

Prefer advertised semantic actions when they express the intended operation. A control's visual appearance does not imply a supported accessibility pattern. Missing desktop permissions, inaccessible processes, protected values, and expired native references can limit semantic results. Use [platform guides](../computer_controller/docs/linux-atspi-semantic-provider.md) for provider-specific behavior.

## Supported surface

Observation routes cover health, capabilities, roots/windows, accessibility snapshots and reads, screen geometry, screenshots, and artifact retrieval. Mutations use `/actions`, `/accessibility/action`, mouse and keyboard routes, or bounded Hyprland holds. The convenience routes share the same coordinator.

The schema includes types whose capabilities are not admitted by the running implementation. Browser JavaScript actions, computer clipboard-write-and-paste, `type_text.replace`, zoom-point action targets, expectation-driven verification, and low-confidence requests that require verification are rejected before dispatch. Application launch/termination, window-management mutations, recording, clipboard endpoints, zoom/node-crop endpoints, and semantic wait are not registered on this HTTP surface. Do not infer runtime support from a schema union alone. Use diagnostics and advertised provider capabilities. Browser clipboard routes belong to the separate browser service.

## Route reference

| Method | Route | Purpose |
| --- | --- | --- |
| POST | `/actions` | action transaction |
| POST | `/holds/start` | Start one Hyprland key or mouse button hold for up to five seconds |
| POST | `/holds/release` | End the caller's active hold and return its transaction results |
| POST | `/accessibility/action` | accessibility action |
| POST | `/mouse/click` | mouse click |
| POST | `/mouse/moveTo` | mouse move to |
| POST | `/mouse/drag` | mouse drag |
| POST | `/mouse/scroll` | mouse scroll |
| POST | `/keyboard/type` | keyboard type |
| POST | `/keyboard/keyPress` | keyboard key press |
| POST | `/keyboard/hotkey` | keyboard hotkey |
| POST | `/keyboard/keyDownUp` | keyboard key down up |
| GET | `/accessibility/diagnostics` | accessibility diagnostics |
| GET | `/debug/inputConfig` | input config |
| GET | `/debug/validKeys` | valid keys |
| GET | `/health/live` | live |
| GET | `/health/ready` | ready |
| GET | `/accessibility/windows` | accessibility windows |
| GET | `/accessibility/roots` | accessibility roots |
| GET | `/screenshot/` | screenshot |
| GET | `/screenshot/screen` | screenshot screen |
| POST | `/accessibility/snapshot` | accessibility snapshot |
| POST | `/accessibility/search` | accessibility search |
| POST | `/accessibility/expand` | accessibility expand |
| POST | `/accessibility/inspect` | accessibility inspect |
| POST | `/accessibility/read-text` | accessibility read text |
| GET | `/artifacts/{artifact_id}` | artifact |
| GET | `/accessibility/capabilities` | accessibility capabilities |
| GET | `/screenshot/capabilities` | screenshot capabilities |

## Authentication and limits

Bearer admission derives a principal from the token. A token-file line can contain a token alone, granting all computer scopes, or a token followed by a tab and comma/space-separated scopes. Scopes are `computer.observe.visual`, `computer.observe.semantic`, `computer.act.visual`, `computer.act.semantic`, and `computer.debug`.

Mutation requests require JSON media type and pass a bounded body reader and strict schema validation. Default retained visual and semantic state TTLs are 30 seconds. State capacity, screenshot bytes, request size, scheduler queue sizes, and idempotency retention are bounded. See [configuration](configuration.md) for effective defaults.

See [physical-input ownership and cleanup](../computer_controller/docs/input-controller.md) for original-session checks, ledger transitions, native submission evidence, and cancellation/shutdown behavior.

## Source map

- `api/read_routes.py`, `api/action_routes.py`: HTTP contracts and translation.
- `services/canonical_adapters.py`: convenience-request normalization.
- `core/reconciler.py`: admission and planning.
- `services/coordinator.py`: ordered execution, outcomes, cleanup, and successors.
- `core/scheduler.py`, `core/physical_input.py`: resource and input ownership.
- `core/states.py`, `core/artifacts.py`, `core/root_registry.py`: bounded observations and identity.
- `core/semantic_worker.py`, `services/semantic.py`: semantic worker and observation lifecycle.
- `platforms/`: platform providers; `services/input_controller.py`: native event submission.
