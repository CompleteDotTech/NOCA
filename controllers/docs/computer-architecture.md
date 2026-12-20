# Computer controller architecture and implementation

The computer controller combines a FastAPI web process, a supervised native
accessibility subprocess, bounded observation stores, a resource scheduler, and
native visual/input adapters. Every public mutation is normalized to an action
transaction and executed against an owned observation. The reconciler plans;
the coordinator owns execution; adapters and the semantic worker cross native
boundaries. These responsibilities are separate in the source.

Use [computer usage](computer.md) for HTTP workflows and
[physical-input ownership](../computer_controller/docs/input-controller.md) for
native event/cleanup details. This guide explains how those pieces are assembled,
with links to their implementation files.

## Source map and reading order

| Area | Files and responsibilities |
| --- | --- |
| Startup | [run_server.py](../computer_controller/run_server.py), [launcher.py](../computer_controller/launcher.py), [main.py](../computer_controller/main.py), [core/lifespan.py](../computer_controller/core/lifespan.py): source/packaged listeners, FastAPI surface, dependency construction and teardown. |
| HTTP boundary | [api/auth.py](../computer_controller/api/auth.py), [api/context.py](../computer_controller/api/context.py), [api/json_body.py](../computer_controller/api/json_body.py), [api/responses.py](../computer_controller/api/responses.py): principal, scopes, cancellation, bounded JSON, envelopes. |
| Routes | [api/read_routes.py](../computer_controller/api/read_routes.py), [api/action_routes.py](../computer_controller/api/action_routes.py): observations and canonical/convenience actions. |
| Contracts | [contracts/base.py](../computer_controller/contracts/base.py), [contracts/actions.py](../computer_controller/contracts/actions.py), [contracts/execution.py](../computer_controller/contracts/execution.py), [contracts/protocols.py](../computer_controller/contracts/protocols.py): strict types and runtime boundaries. |
| Identity/resources | [core/identities.py](../computer_controller/core/identities.py), [core/root_registry.py](../computer_controller/core/root_registry.py), [core/resource_lifecycle.py](../computer_controller/core/resource_lifecycle.py): opaque identities, native-root generations, scheduler registration. |
| Observation storage | [core/states.py](../computer_controller/core/states.py), [core/artifacts.py](../computer_controller/core/artifacts.py): semantic/visual retention, native-look ownership, temporary screenshot artifacts. |
| Observation services | [services/http_surface.py](../computer_controller/services/http_surface.py), [services/root_discovery.py](../computer_controller/services/root_discovery.py), [services/visual_capture.py](../computer_controller/services/visual_capture.py), [services/semantic.py](../computer_controller/services/semantic.py). |
| Planning | [core/reconciler.py](../computer_controller/core/reconciler.py), [services/canonical_adapters.py](../computer_controller/services/canonical_adapters.py): grounding, capability admission, normalized action plans. |
| Execution | [services/coordinator.py](../computer_controller/services/coordinator.py), [services/successors.py](../computer_controller/services/successors.py): leases, ordered actions, execution facts, cleanup, final observation. |
| Concurrency/input | [core/scheduler.py](../computer_controller/core/scheduler.py), [core/physical_input.py](../computer_controller/core/physical_input.py), [services/input_controller.py](../computer_controller/services/input_controller.py). |
| Semantic IPC | [core/semantic_worker.py](../computer_controller/core/semantic_worker.py), [contracts/workers.py](../computer_controller/contracts/workers.py): one bounded serialized worker slot, private pipe, generation checks. |
| Retry ownership | [services/idempotency.py](../computer_controller/services/idempotency.py), [core/idempotency.py](../computer_controller/core/idempotency.py), [contracts/serialization.py](../computer_controller/contracts/serialization.py). |

Start with lifespan wiring, follow a route into its application service, then
read its contract and execution/storage dependencies. Platform modules implement
those interfaces; they do not replace the web service's ownership rules.

## Process topology and lifespan wiring

`run_server.main()` configures Windows DPI awareness before geometry work,
initializes logging/console behavior, loads listener settings, and starts Uvicorn
with mandatory TLS. Source reload uses the module import string; the ordinary
path passes `main.app`. Runtime settings live in
[core/runtime.py](../computer_controller/core/runtime.py) and
[contracts/config.py](../computer_controller/contracts/config.py).

The packaged entrypoint, [launcher.py](../computer_controller/launcher.py), uses
the same `server_settings()`, DPI setup, and TLS configuration. Its `_frozen_main()`
calls `multiprocessing.freeze_support()` so the bundled executable can start the
semantic child process. It passes the app directly to Uvicorn, selects HTTP/1.1
through `h11`, and disables WebSockets. The
[PyInstaller specification](../computer_controller/packaging/computer_controller.spec)
selects this entrypoint and collects platform dependencies: Linux PyGObject and
AT-SPI introspection bindings, Windows COM/UIA modules and the per-monitor DPI
manifest, or macOS native frameworks. Linux packaging checks that the GObject
extension matches the build interpreter and that AT-SPI introspection is available.

`main.py` registers health, diagnostics, reads, and actions, installs computer
bearer middleware and exception handlers, and declares the OpenAPI surface.
Synchronous route handlers execute blocking service calls through FastAPI's
thread-pool path. The lifespan owns the dependencies placed on `app.state`.

Construction proceeds through these groups:

1. Load validated configuration and a clock. Construct/start the scheduler and
   register the current desktop and clipboard resource keys when resolvable.
   Registration does not itself expose a clipboard API.
2. Select the operating system's visual adapter and semantic-handler factory.
3. Construct the root registry with a scheduler lifecycle sink.
4. Create a temporary artifact directory/store, visual state store with artifact
   eviction callbacks, and semantic store with native-look-release callbacks.
5. Create `Slot0SemanticWorkerSupervisor`, its private-pipe client, semantic
   reader/cursor codec, and semantic observation service.
6. Assemble visual capture/preflight and planning snapshots, the reconciler,
   successor service, coordinator, idempotency store/service, and HTTP/diagnostic
   application services.
7. Start the physical-input authority and background cleanup-retry task.

```mermaid
flowchart TD
    HTTP[Authenticated HTTP] --> Reads[Observation services]
    HTTP --> Mutation[IdempotentMutationService]
    Reads --> Registry[Root registry]
    Reads --> Stores[Semantic and visual state stores]
    Reads --> Scheduler[Resource scheduler]
    Mutation --> Plan[StrictReconciler]
    Plan --> Registry
    Plan --> Stores
    Mutation --> Execute[ActionCoordinator]
    Execute --> Stores
    Execute --> Scheduler
    Execute --> Visual[Visual preflight and platform adapter]
    Execute --> Semantic[SemanticObservationService]
    Visual --> Input[Input controller and physical authority]
    Semantic --> Worker[Supervised semantic subprocess]
    Reads --> Visual
    Reads --> Semantic
    Stores --> Artifacts[Temporary screenshot artifacts]
```

The runtime creates one semantic slot, not the pool suggested by `AX_WORKER_COUNT`.
All stores, input locks, leases, and idempotency records belong to this service
process. Multiple web processes on one desktop do not share these authorities.

## HTTP admission and contract serialization

`bearer_admission()` creates a service request ID before routing. It reads literal
token lines on each request; a tab-separated scope list restricts computer
operations. After constant-time token comparison, it derives a SHA-256 token
fingerprint and a service-keyed principal hash through `OpaqueIdAuthority`.
Root/state ownership uses that principal, not a public computer-session object.

For POST/PUT/PATCH, middleware checks JSON media type and declared content length,
then reads the actual body with the configured byte bound. It caches the admitted
bytes for route dependencies. `strict_json_body()` validates those bytes with the
route model's `model_validate_json()`. Strict contracts reject unknown fields and
invalid types instead of silently accepting extra control parameters.

`contracts/base.py` defines omission through `UNSET`, separate from an explicitly
allowed null. `contracts/serialization.py` converts validated models to normalized
wire values, then RFC 8785 canonical bytes for request hashing. Field defaults,
ordered arrays, set-like fields, and omission semantics therefore affect retry
identity as well as the schema. API errors use typed error details and
`X-Request-Id`; validation responses report field locations without echoing the
request's typed text.

[api/context.py](../computer_controller/api/context.py) supplies scope checks and
`RequestCancellation`, whose checkpoints consult a thread event and the original
monotonic deadline. Ordinary actions call the mutation service synchronously.
[Hyprland holds](../computer_controller/services/holds.py) run a single
transaction in a worker and watch for disconnection while waiting for the press.
After the start response, an owner release or the bounded timeout ends the hold.
The worker owns cleanup throughout. An HTTP client timeout alone does not
establish that native input stopped.

## Identities, roots, and resource lifetime

`OpaqueIdAuthority` mints typed, HMAC-authenticated identities using a process
secret and service instance. Principal-bound IDs cannot be manufactured by
copying a native handle or another principal's identifier. Restart creates a new
identity authority; persisted client IDs are not portable to that instance.

`RootDiscoveryService` converts provider discovery into registry reconciliation.
The registry tracks provider/native surface identity, process and root generation,
principal, parent relationships, and lifecycle. Public descriptors expose useful
metadata while native locators remain internal bindings. Query matching/ranking
is in `BoundedRootRegistry._matches_query()` and `_rank()`.

Missing transient roots retire immediately; durable roots can enter `retiring`
for a bounded reconciliation grace before retirement. Provider generation or
native identity replacement invalidates bindings. A non-active root is not safe
for an action merely because a similarly titled window exists.

[core/resource_lifecycle.py](../computer_controller/core/resource_lifecycle.py)
connects registry lifecycle changes to scheduler registration/suspension/retirement.
[core/resource_keys.py](../computer_controller/core/resource_keys.py) constructs
canonical desktop/display/process/window resource keys. Resource keys identify
what the scheduler protects; root IDs identify what the principal discovered.
Neither is an observation ID.

## State stores, actionability, and artifact ownership

`SemanticStateStore` and `VisualStateStore` specialize `BoundedStateStore`.
Insertion validates identity/lane, state structure, timestamps, ownership,
lineage, and byte/count capacities before publishing a record. Semantic records
also validate tree topology and native-look bindings. Store time limits use
monotonic expiry while public headers contain wall-clock timestamps.

A lookup distinguishes readable data from live actionability. A semantic snapshot
can still be readable after its native look becomes unavailable; it cannot then
supply mutation authority. The reconciler additionally checks current root,
worker generation, capabilities, and epochs. A store lookup alone is not full
mutation admission.

Retention holds protect the base record used by an admitted execution. Expiry or
eviction can be deferred for that holder while ordinary requests no longer get
the same access. Release finishes pending eviction and related callbacks. Stores
keep bounded missing-state/tombstone and predecessor/successor information; they
are not durable databases.

Visual state eviction invokes `BaseArtifactStore.delete_state_artifacts()`.
Semantic eviction releases the provider look through the semantic service. The
artifact store uses a service-specific temporary directory with count/byte and
staging limits. [services/http_artifacts.py](../computer_controller/services/http_artifacts.py)
checks artifact ownership and visual scope before returning image bytes.
Artifacts are base screenshot payloads, not general target file access.

## Observation pipelines

### Visual observation

`read_routes.py` translates screenshot/geometry query fields and calls the HTTP
application service in `services/http_surface.py`. Its capture path refreshes
roots, resolves the chosen visual root/display, and obtains a read lease with
`IGNORE_FOR_READ`. It records the lease's current resource epoch for the capture.

`VisualCaptureService.capture()` validates admission and advertised capture
capability, calls the adapter with the same deadline, checks cancellation around
native work, and validates returned backend, geometry, media, size, and rounding
metadata. It computes a digest, chooses inline base64 or artifact storage, then
publishes a `VisualStateRecord` with root/focus geometry and epoch. Artifact
allocation is undone if later capture publication fails. The HTTP layer releases
the read lease on success and failure.

`model_width` adds model-size/transform metadata; it does not resize the returned
capture bytes. [core/visual_transforms.py](../computer_controller/core/visual_transforms.py)
centralizes coordinate mapping and rounding. Mutation grounding must preserve
those transforms instead of assuming capture pixels equal desktop pixels.

### Semantic observation and cached reads

`SemanticObservationService.observe()` validates the root/request, bounds the
effective deadline, acquires a read lease, and sends an observation request to
the native worker. [core/semantic.py](../computer_controller/core/semantic.py)
normalizes bounded native nodes into retained records or non-retained export
summaries, including protected-field status, topology, counts, and truncation.

A retained observation transfers native-look ownership to the store. A
non-retained observation exports data without granting state/ref mutation
authority. Exception paths release native ownership that was not transferred,
and release the resource lease.

`CachedSemanticReader.search/expand/inspect/read_text` operate on collected state.
Search ranks matches and returns ancestor references; expansion pages through
retained descendants; inspect reports field availability; text reads slice stored
text. Live refresh/read options are refused. `SemanticCursorCodec` authenticates
continuations and binds them to service, principal, state, and query/reference
semantics. Pagination does not trigger further native tree collection.

## Semantic subprocess protocol

`Slot0SemanticWorkerSupervisor` serializes one in-flight request with a bounded
pending count and condition variable. It checks deadlines and worker generation
before and after queue wait. There is no additional multi-worker scheduler in the
lifespan. `PipeSemanticWorkerClient` creates a daemon child and a private duplex
multiprocessing pipe; the handler factory constructs native provider objects in
that child.

The parent sends contract wire data and waits for a response through the request's
remaining deadline plus configured transport grace. The child dispatches the
provider command and returns an `AxResponseEnvelope`. The supervisor checks
request ID, command, and generation. Transport/protocol failures trigger worker
replacement; close terminates the child and escalates to kill if required.
Old native looks become unusable because their generation no longer matches.

Failure during semantic dispatch reports that the native call may have started.
Worker replacement does not justify repeating a mutation. A provider action is
bound to exact worker-local objects/patterns and native-look ownership, not fuzzy
re-resolution by title, position, or role. Platform providers retain at most eight
looks, independently of public snapshot count/TTL limits.

## Mutation normalization and reconciliation

`api/action_routes.py` sends `/actions` directly to `IdempotentMutationService`.
Convenience routes first use `canonical_action_transaction()` from
`services/canonical_adapters.py`. They share execution but retain the originating
route in idempotency identity.

`/holds/start` reserves one slot per controller, then submits one balanced
click or timed key action through the same service. A worker-local signal
lets the Hyprland executor pause between the confirmed down event and the
release. The response includes a short-lived handle only while the press is
active. `/holds/release` checks both principal and handle, signals that worker
and awaits its final result without taking another input lease. Neither route
accepts an idempotency key. Shutdown cancels and drains the active hold before
closing the mutation service.

`StrictReconciler.reconcile()` checks the context and hydrates the owned base
state, then validates active root identity/generation, lane, scope, state
resource binding, actionability, provider availability, and worker generation.
It rejects unavailable capabilities before dispatch, checks requested timing
against remaining budget, normalizes keys/coordinates, and grounds semantic refs
or visual targets.

For each action it creates an `ActionExecutionPlan` with normalized action,
provider/path, preconditions, resource claims, physical-input requirement, and
successor policy. All actions share a compatible base lane. Mouse-down/up
pairing is checked across the batch. Only the final planned action requests a
successor, with diff computation disabled.

The resulting `TransactionExecutionPlan` includes an admission-integrity
projection. `_validate_accepted_plan()` in the coordinator checks its consistency
before execution. Passing a structurally similar dictionary is not permission to
bypass admission, substitute a different target, or change resource claims.

## Resource scheduling and execution

`BoundedResourceScheduler.acquire()` normalizes/sorts claims and grants the whole
lease together. It validates registered lifecycle bindings, queue limits, and
read/write compatibility. Read leases can coexist; writes exclude conflicting
readers/writers. Pending-owner order and earlier conflicting claims influence
grant eligibility. Expected epochs are checked at grant, so time spent waiting
cannot make a stale plan silently valid.

`ActionCoordinator.execute()` then follows this ownership sequence:

1. Validate plan and cancellation identity.
2. Hold base-state retention.
3. Acquire and validate the aggregate resource lease and its epochs.
4. Acquire a desktop physical token for visual input and resolve the current
   execution binding.
5. Execute each action under the original deadline, perform live preflight, and
   retain native execution/cleanup facts.
6. Advance epochs for possible mutation and stop at a failed, refused, uncertain,
   cancelled, or expired boundary.
7. Attempt the final same-lane successor when mutation may have happened.
8. Finalize adapter/input cleanup, release scheduler ownership, and release
   retention, preserving failure evidence.

Visual preflight is coordinated through
[services/visual_preflight.py](../computer_controller/services/visual_preflight.py).
It checks the admitted root/geometry/focus/occlusion conditions through the native
adapter. [services/visual_commands.py](../computer_controller/services/visual_commands.py)
translates normalized actions to typed pointer/keyboard commands. Preflight does
not automatically focus or move a window to satisfy a request.

Semantic actions go through `SemanticObservationService.dispatch()` with a live
write-lease proof and exact native-look binding. Provider calls use native
accessibility interfaces and report start/return/acceptance/readback facts. There
is no physical-input fallback when a semantic pattern is missing.

Epoch advancement validates the active lease, resource, request/transaction, and
action index. An already-recorded advancement for that resource/action returns
its existing transition and rejects a conflicting dispatch state. Possible or
uncertain mutation advances the epoch; a known pre-dispatch refusal does not.
Epochs account for this process's mutations, not external human/other-process
activity, so live preflight remains necessary.

A Hyprland display capture reads both the display epoch and the desktop epoch
under one lease. The controller keeps the latter in the internal state record
and validates it on the next action. This prevents an earlier display capture
from authorizing input after a combined desktop action. A combined capture
already uses the desktop epoch in its header.

## Physical input authority and native platforms

The scheduler retains the original `PhysicalInputSession` behind its physical
token. Adapters resolve the session against lease and execution owner. A copied
public token cannot reconstruct the authority. `services/input_controller.py`
is the native pointer/keyboard submission boundary.

Before a down event the authority reserves a held-input ledger entry. Native
submission settles that entry as confirmed, definitely not submitted, or
uncertain. Cleanup waits behind in-flight native dispatch, uses the owning
backend, and releases buttons, non-modifier keys, then modifiers in reverse
acquisition order. Unresolved work blocks new input ownership and is retried by
the lifecycle task. Cancellation does not discard the ledger or replay the action.

| Platform | Visual/native files | Semantic file and detailed guides |
| --- | --- | --- |
| Linux | [visual.py](../computer_controller/platforms/linux/visual.py) adapts [X11](../computer_controller/platforms/linux/x11.py) with XTest or [Hyprland](../computer_controller/platforms/linux/hyprland.py) with grim, [Wayland virtual devices](../computer_controller/platforms/linux/wayland_devices.py) and wtype. See the [X11](../computer_controller/docs/linux-visual-adapter.md) and [Hyprland](../computer_controller/docs/hyprland.md) guides. | [AT-SPI](../computer_controller/docs/linux-atspi-semantic-provider.md) is disabled in scoped Hyprland sessions because it can enumerate the entire desktop. |
| Windows | [visual.py](../computer_controller/platforms/windows/visual.py), [native.py](../computer_controller/platforms/windows/native.py): Win32 geometry/capture and SendInput. | [semantic.py](../computer_controller/platforms/windows/semantic.py): UIA through COM; [visual guide](../computer_controller/docs/windows-visual-adapter.md), [semantic guide](../computer_controller/docs/windows-uia-semantic-provider.md). |
| macOS | [visual.py](../computer_controller/platforms/macos/visual.py), [native.py](../computer_controller/platforms/macos/native.py): ScreenCaptureKit/Quartz and permission probes. | [semantic.py](../computer_controller/platforms/macos/semantic.py): Accessibility; [visual guide](../computer_controller/docs/macos-visual-adapter.md), [semantic guide](../computer_controller/docs/macos-semantic-provider.md). |

The [physical-input guide](../computer_controller/docs/input-controller.md)
explains explicit event sequences, Unicode handling, bounded evidence, cleanup
workers, and shutdown constraints. Platform capability declarations reflect
native availability; schema unions alone do not advertise implementation.

## Outcomes, successors, and retry ownership

[contracts/outcomes.py](../computer_controller/contracts/outcomes.py) separates
admission, grounding, dispatch, native-call facts, verification, cleanup, epoch
transitions, and successor evidence. HTTP success can contain an unsuccessful
action. Skipped actions form a `not_run` suffix; completed application effects
are not rolled back when a later action stops the batch.

`BasicSuccessorService.capture()` uses remaining transaction budget and the
existing lease to capture one final same-lane state. It publishes a relation to
the held predecessor. Diff status is `not_requested`; no semantic or visual diff
is computed. Failed successor capture adds warnings without erasing mutation.
A captured successor is returned at transaction level; attachment to the final
action requires reaching that planned action and recording possible mutation
there. Relation publication can also fail independently of retaining the successor.

For a keyed request, `IdempotentMutationService.submit()` reserves principal,
route, key, service instance, and the canonical body hash before execution.
The bounded store returns ownership, join, replay, or conflict. The owner marks
the reservation running after successful reconciliation and stores the terminal
coordinator response. Duplicates join that owner or replay its retained result.
The store indexes by key within this service instance, then compares principal,
route, and body hash. Reusing a retained key with different bindings is a conflict,
not a new independent reservation under that same key.

Owner loss, shutdown, or inability to preserve a full terminal result becomes a
bounded uncertain result rather than authorizing a second native dispatch.
Records expire and are memory-resident; a restart does not provide durable
exactly-once execution. Request deadlines, record TTL, state TTL, and native-look
lifetime are distinct limits.

## Failure boundaries and shutdown

| Boundary | Retained evidence and consequence |
| --- | --- |
| Auth/schema/capability admission | Typed HTTP refusal before native dispatch. |
| Stale state or epoch while queued | Refusal; client must observe/reconcile again. |
| Native call fails after possible dispatch | Uncertain execution and epoch accounting; no alternate-backend replay. |
| Semantic worker transport failure | Worker generation changes; native looks are invalid, mutation can remain uncertain. |
| Successor capture fails | Execution remains recorded, with unavailable-successor warning. |
| Native release is incomplete | Cleanup evidence persists; readiness/input acquisition can remain blocked. |
| Process restart | In-memory roots, states, leases, and idempotency records are lost; external effects may remain. |

Lifespan shutdown stops the cleanup-retry loop, shuts down mutation/idempotency
ownership, establishes a shutdown deadline, closes the visual adapter, semantic
store/worker, visual store/artifacts, and temporary directory, then shuts down the
scheduler and physical authority. Scheduler/input shutdown use that common
absolute deadline. Earlier provider close calls are not each independently
wrapped in a deadline timeout; the total lifespan is not a hard wall-clock bound.
Unresolved final input cleanup is logged.

## Health, diagnostics, and tests

[services/http_health.py](../computer_controller/services/http_health.py) assembles
liveness/readiness. Readiness checks desktop identity, required visual methods,
physical authority, root registry, and semantic worker availability on supported
platforms. [services/http_diagnostics.py](../computer_controller/services/http_diagnostics.py)
reports capabilities, worker/state information, input configuration, and valid
keys through [api/diagnostic_routes.py](../computer_controller/api/diagnostic_routes.py).
These probes do not prove an application accepted a future input sequence.

Computer execution diagnostics use bounded categories and redacted facts rather
than typed text, tokens, native handles, screenshots, or arbitrary native exception
messages. User-requested observations still contain authenticated UI data.

| Implementation boundary | Focused source tests |
| --- | --- |
| Identity/root lifecycle | [test_identities_and_root_registry.py](../computer_controller/tests/test_identities_and_root_registry.py) |
| Scheduler and epochs | [test_resource_scheduler.py](../computer_controller/tests/test_resource_scheduler.py) |
| Semantic collection/worker/reads | [test_semantic_pipeline.py](../computer_controller/tests/test_semantic_pipeline.py) |
| Visual capture | [test_visual_capture.py](../computer_controller/tests/test_visual_capture.py) |
| Execution/failure cleanup | [test_coordinator.py](../computer_controller/tests/test_coordinator.py), [test_coordinator_faults.py](../computer_controller/tests/test_coordinator_faults.py) |
| Input ownership | [test_physical_input_authority.py](../computer_controller/tests/test_physical_input_authority.py) |
| Duplicate requests | [test_idempotency.py](../computer_controller/tests/test_idempotency.py) |
| HTTP surface | [test_http_surface.py](../computer_controller/tests/test_http_surface.py) |

Changes to a public field require reviewing the executable contract, normalization,
capability admission, coordinator validation, fixtures, and OpenAPI together.
Source tests use controlled native dependencies; actual desktop permissions,
geometry, focus, and post-failure release require native platform qualification.
