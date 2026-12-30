# Controller architecture

The controllers expose desktop, browser, shell, and file resources through three independent FastAPI applications. Each runs as a source process or native executable and accepts authenticated HTTPS requests from any compatible client. A Python script, another application, or an agent can choose operations and interpret results. The controller processes do not require each other, model inference, the NOCA CLI, or OpenShell.

```mermaid
flowchart LR
    Client[HTTP client or agent] -->|HTTPS and bearer token| Computer[Computer :8000]
    Client -->|HTTPS and bearer token| Browser[Browser :8001]
    Client -->|HTTPS and bearer token| Terminal[Terminal :8002]
    Computer --> Native[Native desktop APIs]
    Browser --> CDP[Chromium CDP]
    Terminal --> Shell[Persistent shell and files]
```

## Detailed implementation guides

| Controller | Technical guide |
| --- | --- |
| Computer | [Architecture and implementation](computer-architecture.md): lifespan wiring, HTTP admission, identities, stores, native workers, planning, scheduling, input, successors, and idempotency. |
| Browser | [Architecture and implementation](browser-architecture.md): session registry, lazy connections, browser-use events, CDP/tab ownership, downloads, locks, and cleanup. |
| Terminal | [Architecture and implementation](terminal-architecture.md): persistent shell protocol, output reader, command/task ownership, cancellation, filesystem access, and shutdown. |

Each guide links the implementation files and explains the actual runtime
boundaries. The service usage guides remain the starting point for API clients.

## Independent operation

Keep the `controllers/` source tree or extracted package intact. Browser and terminal use shared `http_auth` and `service_transport` modules, but they do not call the computer service to execute their own APIs. Source processes use separate imports, lifespans, configuration, and logs. The terminal can run on a host without a graphical session; the computer needs the intended desktop; browser requirements depend on headless/graphical and CDP configuration.

See [standalone installation](../README.md#install-from-source), [TLS and startup](deployment.md), and the direct examples in the [computer](computer.md), [browser](browser.md), and [terminal](terminal.md) guides.

## Repository boundaries

| Directory | Responsibility |
| --- | --- |
| `computer_controller/api/` | Authentication, strict HTTP parsing, observation and action routes |
| `computer_controller/contracts/` | Pydantic requests, outcomes, adapter interfaces, state and scheduling contracts |
| `computer_controller/core/` | Lifecycle wiring, identities, bounded stores, reconciliation, scheduling, semantic worker, physical-input authority |
| `computer_controller/services/` | Observation, execution coordination, idempotency, capture, preflight, diagnostics, and input translation |
| `computer_controller/platforms/` | Linux, Windows, and macOS visual and semantic adapters |
| `browser_controller/` | Session routes and `BrowserUseUtil`, wrapping browser-use events and CDP |
| `terminal_controller/` | Command/file/operation routes and the persistent `TerminalService` |
| `http_auth/` | Browser and terminal bearer authentication |
| `service_transport.py` | Mandatory TLS arguments for Uvicorn |
| `service_child_env.py` | Host subprocess environment outside PyInstaller library-path overrides |
| `scripts/` | Build, stage, inspect, archive, and sign packages |

Browser and terminal launchers establish service-local import paths; run them as separate processes. The computer service uses package-qualified imports and a FastAPI lifespan that constructs its stores, scheduler, adapters, and application services.

## Computer state ownership

The computer service distinguishes visual observations from semantic observations. Both receive service-instance-scoped identities. State binds to the authenticated principal, a root identity and generation, and the resource epoch at observation. A retained state is a bounded snapshot, not a live handle that follows arbitrary UI changes.

Root discovery reconciles native descriptors into opaque root IDs. A root may represent a desktop, display, or window, depending on provider capabilities. A retired or replaced root cannot silently inherit an actionable state. State stores enforce expiry, capacity, ownership, and actionability; retention holds keep an accepted transaction's base state available during execution. Screenshot artifacts are temporary files whose lifetime follows the visual state store.

Semantic providers hold native objects inside a supervised subprocess. The parent uses a private pipe and one serialized worker slot. Requests and native references carry generation information so worker replacement invalidates stale bindings. The configured worker-count field does not instantiate a pool in the current lifespan.

## Mutation ownership

All convenience routes normalize to the same action transaction. The mutation service handles optional idempotency, the reconciler creates a checked plan, and the coordinator owns execution and cleanup. Resource leases prevent conflicting service operations; the physical-input authority additionally serializes pointer and keyboard sequences for the interactive desktop.

These authorities are process-local. They do not exclude a human, another controller process, or browser/terminal operations that independently change the same applications. Preflight and fresh observations remain necessary. Running multiple computer-service processes against one desktop does not create a distributed input lock.

## Computer request lifecycle

The HTTP application assembles services once during its lifespan. Each mutation
gets an authenticated principal, request/cancellation context, and absolute
monotonic deadline. Convenience routes first translate their bodies into the
canonical action transaction; the originating route remains part of idempotency
identity. Strict JSON/schema validation and scope checks precede dispatch.

```mermaid
sequenceDiagram
    participant Client
    participant HTTP as HTTP and normalization
    participant Mutation as Mutation service
    participant Plan as Reconciler
    participant Execute as Coordinator
    participant Store as State stores
    participant Schedule as Scheduler and input authority
    participant Native as Platform adapter or semantic worker
    Client->>HTTP: State ID, target, actions, optional idempotency key
    HTTP->>Mutation: Canonical transaction and authenticated context
    alt Retained identical request
        Mutation-->>HTTP: Join or replay existing result
    else New execution
        Mutation->>Plan: Validate state and create execution plan
        Plan->>Store: Hydrate owned observation
        Plan-->>Mutation: Accepted plan or typed refusal
        opt Plan accepted
            Mutation->>Execute: Execute with original deadline
            Execute->>Store: Hold base-state retention
            Execute->>Schedule: Acquire aggregate resource lease
            opt Physical input required
                Execute->>Schedule: Acquire original desktop input session
            end
            loop Ordered actions until a stopping boundary
                Execute->>Native: Live preflight and dispatch
                Native-->>Execute: Native execution and cleanup facts
                Execute->>Schedule: Account for possible mutation
            end
            opt Possible mutation and capture budget remains
                Execute->>Native: Capture final same-lane successor
                Execute->>Store: Publish successor and predecessor relation
            end
            Execute->>Schedule: Release input, then resource lease
            Execute->>Store: Release retention hold
            Execute-->>Mutation: Results, cleanup, successor, warnings
        end
        Mutation->>Mutation: Store keyed terminal result when applicable
        Mutation-->>HTTP: Completed transaction or rejection
    end
    HTTP-->>Client: Service envelope and request ID
```

The reconciler creates authority-checked instructions; it does not send native
input. The coordinator validates plan integrity before acquiring execution
resources. Lease grant rechecks epochs, because the UI resource may have changed
while the request waited. Native preflight then checks conditions such as target
existence, geometry, focus, or supported semantic actions at the execution boundary.

The whole batch shares its original deadline. Queueing, native calls, and final
successor capture consume that budget. The coordinator does not replenish it at
each stage. Cleanup has its own bounded release behavior so an expired mutation
still attempts to release held input. Native calls that cannot be interrupted
retain uncertain ownership until their result/release settles.

### Acquisition and release responsibilities

| Resource | Acquired or retained by | Release and failure behavior |
| --- | --- | --- |
| Idempotency reservation | Mutation service, before reconciliation for keyed requests | Publishes the terminal response; owner loss becomes an uncertain stored result. It does not grant a desktop lease. |
| Base observation | State store; coordinator obtains a retention hold | Coordinator releases the hold after resource cleanup, including failure paths. Ordinary TTL/capacity rules still apply to later requests. |
| Aggregate resource lease | Scheduler, requested by coordinator | Released after input release; conflicting queued work remains subject to lifecycle/epoch checks. |
| Desktop physical-input session | Physical authority, bound by scheduler to lease and execution owner | Original handle is required. Unresolved native/release work remains tracked and can block new input ownership. |
| Native semantic look | Semantic worker/provider, linked to retained semantic state | Store lifecycle releases the look; provider eviction or worker replacement can invalidate it sooner. |
| Successor observation | Capture/semantic service under the current execution lease | Published to the same lane's store; publication or capture failure becomes a warning without reversing mutation. |
| Screenshot artifact | Artifact store, owned by visual state and principal | Removed with state/artifact lifecycle; retrieval requires a live authorized binding. |

The coordinator's finalizer attempts physical-input release, then lease release,
then base-retention release. A failure in one step is recorded while subsequent
steps are still attempted. Final cleanup evidence is combined with the last
reached action's result. This order prevents a successful action result from
silently hiding a failed release.

### Failure boundaries

| Boundary | What may already have happened | Response/recovery meaning |
| --- | --- | --- |
| Request validation or reconciliation | No native action from this request | Correct the request or obtain a new observation. |
| Waiting for lease/input ownership | State was retained, but actions may not have started | Deadline, cancellation, stale epoch, or resource unavailability can refuse execution. Release any acquired resources. |
| Native preflight | Earlier actions in the batch may have completed | Refuse this action if live conditions fail; later actions are skipped. |
| Native dispatch | Input or semantic mutation may have reached the application | Preserve accepted, rejected, and unknown facts separately; never replay through another backend. |
| Successor capture | Application effects may already exist | Return execution evidence and a successor warning; the caller observes again. |
| Cleanup | Keys/buttons or native calls may remain unresolved | Keep authority state, report uncertainty, and block unsafe acquisition as required. |
| Response delivery | Execution and result storage may have completed | A client disconnect is not proof of no effect; use retained idempotency identity or inspect target state. |

A successful envelope means the service returned a transaction result. Its
per-action statuses determine how far the batch progressed. Semantic verification
of an expected application condition and computed before/after diffs are not
implemented by this execution path. See the [computer workflow](computer.md#complete-semantic-workflow)
and [batch outcomes](computer.md#reading-a-partially-executed-batch).

## Resource scheduling and semantic workers

The scheduler normalizes and sorts resource claims before granting the complete
lease. Read claims can coexist; a write claim excludes conflicting readers and
writers. It checks resource registration/lifecycle and expected epoch when the
lease is granted, so waiting does not silently make a stale plan valid. Pending
work is bounded globally, per owner, and per resource. Fairness accounts for
owner ordering and earlier conflicting claims; it is not a distributed ordering
service for all target applications.

A physical action additionally needs desktop input ownership. Holding a window
resource lease alone does not permit pointer/keyboard dispatch. The scheduler
binds the physical token to its lease and execution owner, retains the actual
non-copyable input session, and validates it when an adapter resolves the token.
The coordinator releases input, resource leases, and state retention even when
execution or successor capture fails. See [physical input](../computer_controller/docs/input-controller.md).

Semantic worker serialization and resource scheduling solve different problems.
The worker contains native accessibility objects and executes bounded provider
requests over a private pipe. The scheduler determines which service operations
may access a live resource. A worker slot is not a substitute for a lease.

Native look ownership includes the provider generation, worker slot, worker
generation, look ID, and opaque element token. Restart invalidates that binding;
providers do not recover a target by matching its title or approximate location.
Each platform provider retains at most eight looks, so native-look eviction can
prevent mutation before a public snapshot's TTL elapses. Cached snapshot data
and live native actionability are separate properties.

## Retention, failures, and privacy

Root records, semantic snapshots, visual snapshots, screenshot artifacts,
idempotency records, and browser sessions have different owners and limits.
Increasing one limit does not extend another object's lifetime. In particular,
a root ID identifies a resource while a state ID identifies an observation of
that resource at one generation/epoch. A browser session does not pin computer
observations or allocate a terminal shell.

Semantic reads reveal only the collected snapshot data and field-availability
metadata. Protected values are redacted according to native provider metadata.
The computer diagnostics boundary excludes typed text, UI content, bearer
material, native handles, and local user paths from routine execution traces;
it reports bounded categories, timing, and aggregate resource/cleanup counts.
This does not make screenshots or command/browser responses nonsensitive: those
are authenticated resource data returned to the caller.

Worker failure invalidates native looks; web-process failure loses all in-memory
authorities. Neither reverses application mutations. Cleanup uncertainty is
retained while the process can still manage it, and unavailable successor capture
is reported independently from execution. Clients recover by inspecting outcomes,
rediscovering roots, and making fresh observations.

## Browser and terminal state

Browser sessions live in an in-memory ordered registry. A session owns a browser-use connection and, in Linux shared-CDP mode, a dedicated tab target. Its IDs and DOM indices are separate from computer root IDs, semantic references, and Lite session IDs.

The terminal service owns one persistent shell, an output reader thread, a command lock, and in-memory operation records. Asynchronous API calls queue work on the same shell. They do not allocate isolated per-client shells. Commands share shell environment and working-directory state.

Restarting a service loses its in-memory sessions, operations, retained observations, and idempotency results. Desktop changes, files, and externally managed browser state may survive. Clients must rediscover resources after a restart and assess uncertain effects before retrying mutations.

## Browser and terminal request lifecycles

For a browser request, middleware admits the bearer token, the route resolves
`session_id` in the shared registry, and `BrowserUseUtil` establishes its lazy
connection before performing the operation. Most interactive operations use the
session's async lock. Linux shared-CDP startup and tab selection additionally use
process-wide locks. Download polling and background completion have their own
paths; there is no global transaction spanning a click, download, and later file
retrieval.

The route returns the operation's output directly under `result`, which can be
text, an object, or a list. State adds a separate screenshot field. Session
creation/health can succeed before the browser connects; page inspection is the
next useful readiness check. Browser recovery can replace a session's selected
target without preserving its page or DOM indices. See [browser tab lifecycle](browser.md#inspect-state-and-manage-tabs).

For synchronous terminal execution, the route awaits the singleton service's
command lock, then submits command text and a completion marker to the persistent
shell. A reader thread fills a bounded buffer for that command. The coroutine returns on the
marker, shell exit, or command timeout. The async route creates an operation
record and schedules the same command path; it does not allocate another shell.
File routes call Python filesystem operations independently of that lock.

The terminal's shared working directory and shell environment survive successful
commands. A shell replacement loses shell-local variables while files remain.
Cancelling an async task and timing out a native command take different cleanup
paths, described in [terminal timeout behavior](terminal.md#timeout-cancellation-and-shell-state).

Browser and terminal authentication controls admission to their whole service;
their registry/shell state is shared across admitted tokens. A browser session ID
or terminal operation ID is not a separate authorization principal. Computer
state ownership, by contrast, is bound to its authenticated principal. Do not
assume that all three services implement the same isolation model.

## Service shutdown and restart

Computer shutdown stops the cleanup-retry task, closes mutation/idempotency
ownership, then closes the visual adapter, semantic state/worker, visual state,
and artifacts before scheduler and physical-authority shutdown. Scheduler/input
shutdown share an absolute shutdown deadline. Native-release uncertainty is
reported rather than discarded as a successful release.

Browser shutdown iterates registered sessions and attempts cleanup, then clears
the registry. In shared-CDP mode this does not stop externally managed Chromium.
Terminal shutdown cancels its periodic operation cleanup and requests cancellation
of tracked tasks. Its lifespan does not explicitly close the shell or await every
command task; shell closing is implemented in the service destructor and session
replacement/timeout paths. Treat orderly native-shell termination as something
to verify, not as a consequence of the HTTP shutdown message. Abrupt process
termination can bypass these lifespans.

| State after a web-process restart | Client action |
| --- | --- |
| Computer roots/states and keyed mutation results are no longer valid | Rediscover and observe; inspect possible effects before recreating a transaction. |
| Browser session registry is empty | Create a session and inspect current browser/profile state; persistent cookies/files may remain. |
| Terminal operation records and shell variables are lost | Re-establish intended environment/directory and inspect files or detached processes. |
| External applications, shared Chromium, and target files may continue | Treat their state as independent of controller process health. |

## Optional host and sandbox integration

The Go CLI selects a signed package, verifies its manifest and archive, installs it on the target, provisions credentials and certificates, and starts the controller processes. Linking writes endpoint and trust configuration into the sandbox and updates its network policy. Controller traffic then goes directly from sandbox to target; it does not travel through the model router.

The router handles inference separately. The host MCP relay handles registered MCP calls and artifact transfers separately. A terminal path names a target file; a task workspace path names a sandbox file. The native NOCA integration offers a host-mediated transfer workflow. Standalone clients can use their own file transport; these HTTP APIs do not provide a general binary upload/download service.

## Availability and evidence

Computer `/health/live` indicates process liveness; `/health/ready` evaluates readiness for desktop work. Browser and terminal `/health` indicate service availability and do not prove that a browser tab, external program, or interactive desktop is usable.

Computer responses preserve dispatch, cleanup, and successor evidence. Browser routes translate service failures to HTTP errors and return route-specific result data. Terminal command responses include `success`, `return_code`, `output`, and `error`. Clients must interpret the service-specific body rather than applying one success rule to every controller.

See [computer](computer.md), [browser](browser.md), [terminal](terminal.md), and [deployment](deployment.md) for operational details.
