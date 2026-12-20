# Physical-input ownership and cleanup

The computer controller accepts state-bound HTTP mutations through the action
coordinator. `services/input_controller.py` owns native pointer and keyboard
submission; `core/physical_input.py` owns per-desktop exclusion, execution
ownership, held-input tracking, cancellation, cleanup, and shutdown. HTTP routers
normalize requests; they do not submit native events themselves.

## Runtime data flow

```text
HTTP request -> canonical action transaction -> idempotency service
  -> StrictReconciler: validated, integrity-checked execution plan
  -> ActionCoordinator: retained base state and ordered execution
  -> ResourceScheduler: resource lease and desktop physical-input token
  -> platform visual adapter: preflight, coordinates, command translation
  -> input controller: explicit native events using the original session
  -> physical-input authority: held-input release and cleanup evidence
```

The scheduler retains the original `PhysicalInputSession` behind the granted
physical token. Platform adapters resolve that session through the scheduler;
a valid-looking token alone is insufficient. Resource-epoch accounting and
successor capture remain coordinator responsibilities. Semantic provider actions
use their native accessibility interfaces and do not fall back to this physical
input path.

`services/input_runner.py` also provides an internal operation wrapper. It
resolves the desktop, shares the caller's cancellation state and absolute
deadline, monitors disconnects, and delivers cleanup evidence once. Public
mutation routes use the coordinator and scheduler path above.

## Desktop identity

The authority uses one resource identity for the interactive desktop:

- Linux uses the current X11 `DISPLAY` by default. In [Hyprland mode](hyprland.md)
  the `WAYLAND_DISPLAY` socket identifies the shared pointer and keyboard.
- Windows: the current process's interactive Windows session ID.
- macOS: `SECURITYSESSIONID`, or the current user ID when it is absent.

The Linux path never invents `DISPLAY=:1`, changes `DISPLAY`, or modifies
`.Xauthority`. If an identity cannot be resolved, acquisition and readiness
fail before native dispatch.

The resource key is opaque. It is used only to select the correct per-desktop
state; it is not a window, target, or screen coordinate.

## Acquisition and non-transferable ownership

`PhysicalInputAcquire` contains:

- a lease identifier;
- a desktop resource key;
- an internal execution owner;
- one absolute monotonic deadline.

`PhysicalInputAuthority.acquire()` observes cancellation while queued and
never admits an expired request.

The returned `PhysicalInputSession` is the actual authority:

- it cannot be shallow- or deep-copied;
- its public token cannot reconstruct it;
- a different authority cannot validate it;
- another owner cannot release it;
- a stale or released handle cannot be reused.

The scheduler validates token, lease, and execution owner when resolving the
original handle for physical dispatch. Serialization applies to the whole desktop
resource, even when two actions target different windows.

## Backend selection and submission facts

| Production visual adapter | Native execution path |
| --- | --- |
| Windows | `WindowsSendInputExecutor`, ordered Win32 `INPUT` records |
| Linux/X11 | XTest pointer and keyboard operations on the current display |
| Linux/Hyprland | [Virtual devices](../platforms/linux/wayland_devices.py) for pointer gestures and timed key holds, plus `wtype` for text, key presses and shortcuts |
| macOS | `MacQuartzInputExecutor`, Quartz events posted to the HID event tap |

The input module also contains generic sequence helpers and a PyAutoGUI backend.
Those internal helpers do not define the public platform adapters' capabilities.
The production adapters select and validate their native path before submission;
they do not switch backends, retry, or replay an action after dispatch starts.

Each backend event reports one internal submission state:

| State | Meaning |
| --- | --- |
| `submitted` | The native call returned and reports acceptance. |
| `not_submitted` | The backend can establish that no event was accepted. |
| `unknown` | Submission may have begun before failure; acceptance cannot be established. |

These facts describe native submission, not whether an application processed a
click or accepted text. Platform adapters translate them into execution evidence;
clients inspect the final successor or make another observation to check effects.

## Explicit event sequences

- Click: move, button down, button up.
- Double-click: move, down/up, requested interval, down/up.
- Drag: move to start, button down, interpolated motion, button up.
- Key press: key down, key up.
- Hotkey: key downs in caller order, key ups in reverse order.
- Bounded hold: down, cancellation-aware wait, up.
- Typing: explicit native text/key events for each text unit.

The controller does not use compound PyAutoGUI calls such as `click`, `dragTo`,
`hotkey`, or `write`, and does not change its global pause/failsafe settings.
Every loop and event boundary must preserve the session checkpoint. An opaque
native call already in progress cannot necessarily be interrupted.

Windows plans UTF-16 `KEYEVENTF_UNICODE` down/up records. No-delay operations can
use one ordered `INPUT` array; timing requirements split at explicit boundaries.
Accepted-prefix accounting distinguishes a partial submission from a complete
one. A Unicode text unit is not a persistent public key hold.

Hyprland keeps the same virtual pointer for an entire drag or matching
`mouse_down` and `mouse_up` actions in a batch. The input authority reserves
release callbacks before presses. Interrupted gestures skip the follow-up
capture while cleanup is pending. The release uses the original connection
even if the display has disappeared. A broken connection is closed and the
outcome remains uncertain.

For [two-request holds](hyprland.md#release-an-input-in-a-later-http-request),
the original worker keeps the same physical-input session. A mouse hold pauses
inside one click. A key hold pauses inside one timed key action. The timeout
includes waiting for the compositor to acknowledge the press. Cursor or focus
rechecks run under that deadline. Only the worker can send the release event.

The X11 adapter resolves keyboard input through the active X11 keymap and rejects
unsupported text before the first event. Pointer coordinates are transformed to
X11 root coordinates; scroll uses XTest buttons 4/5 and 6/7. Individual calls are
synchronized, and failure after `fake_input` begins is uncertain.

macOS uses one Quartz Unicode down/up pair per Unicode scalar, retaining the
complete UTF-16 representation of non-BMP scalars. Isolated surrogates fail during
planning; control characters use named virtual-key events. Cursor readback and
interpolated points use nearest-half-away-from-zero rounding. Cleanup reads the
current cursor or uses the last successfully submitted pointer point.

Native evidence is bounded. For example, the macOS executor records all attempts
through 10,000 events; beyond that it retains ordinals 0–9998 and the latest
attempt, sets `emitted_events_truncated`, and keeps the total attempt count.
Evidence capacity does not imply that an application observed every attempted
event. See the platform guides for their submission and evidence accounting.

## Held-input ledger

Down processing is ordered:

1. Reserve the key or button in the session ledger.
2. Enter an owner-scoped native-dispatch context.
3. Mark the reservation confirmed after `submitted`.
4. Remove the reservation after `not_submitted`.
5. Preserve it as uncertain after `unknown`.

Up processing removes a record only after confirmed submission. A rejected,
failed, or unknown up remains a cleanup candidate.

Cleanup cannot release a pending reservation while native dispatch is active.
The native result and ledger transition settle before the dispatch context
closes; a late native completion automatically starts requested cleanup.

## Cleanup

One finalizer handles normal completion, exception, deadline, cancellation,
disconnect, and shutdown.

Cleanup order is:

1. Mouse buttons.
2. Non-modifier keys.
3. Modifiers in reverse acquisition order.

Cleanup uses the backend instance that owns the held record. It does not
replay the original action and does not cross to a different backend.
Authority locks protect only ledger transitions. Potentially blocking native
release callbacks run one at a time in isolated daemon workers outside those
locks. The coordinator waits for each completion before starting the next,
even when the original caller's cleanup deadline has elapsed. Normal
finalization receives a five-second cleanup budget; shutdown uses its original
caller-supplied absolute deadline.

`CleanupResult` records:

- status;
- whether cleanup was attempted;
- confirmed button releases;
- confirmed diagnostic key releases;
- completion timestamp;
- a bounded error category.

If every release is not confirmed, or a release callback is still running,
the held record and cleanup uncertainty remain in the desktop state. A retry
never duplicates an in-flight callback. New acquisition is blocked until the
background reaper confirms release.

## Cancellation and shutdown

The session checks, before every native event and drag/typing iteration:

- original-handle validity;
- absolute deadline;
- request cancellation;
- service shutdown.

Shutdown:

1. Stops new acquisitions.
2. Cancels active sessions.
3. Starts paired cleanup outside the authority lock.
4. Waits only within its original absolute deadline.
5. Returns partial or unknown evidence for stalled cleanup or ownership.
6. Preserves unresolved state rather than reporting success.

The caller's operation deadline is also the maximum held-input age. The
lifecycle reaper cancels an expired owner, rejects further down/reserve calls,
and starts paired cleanup even if the operation has not returned. Health
probes only read state and never emit input.

## Readiness and deployment

`GET /health/live` reports process liveness. `GET /health/ready` combines:

- resolvable desktop identity;
- advertised visual capture, geometry, cursor, root-enumeration, and preflight methods;
- advertised pointer, keyboard, and held-input-release methods;
- an accepting physical-input authority with no unresolved cleanup;
- root-registry readiness;
- a ready semantic worker when the runtime requires semantic service readiness.

Platform capability probes supply availability and permission information. A
ready response does not prove that a specific application's focus, integrity,
accessibility controls, or input handling will satisfy the next action. Health
checks do not emit input. Inspect the response's component statuses and
`cleanup_unknown` when readiness fails.

The lifecycle runs a cleanup retry task. During shutdown it closes mutation
admission and stores, releases scheduler/input ownership within bounded waits,
and closes provider resources. Unresolved final input cleanup is logged.

All input authority is process-local. Run one active computer-controller process
per interactive desktop. These locks cannot arbitrate with a human or another
program sending native input. A service restart does not prove that an uncertain
native operation had no effect.

## Platform guides

- [Windows visual adapter](windows-visual-adapter.md): DPI awareness, virtual-desktop normalization, SendInput accounting, and integrity/session constraints.
- [Linux visual adapter](linux-visual-adapter.md): X11 authorization, RandR/XFixes/XTest/EWMH requirements, capture, pointer units, and cleanup.
- [macOS visual adapter](macos-visual-adapter.md): ScreenCaptureKit, Quartz, display transforms, permissions, and Unicode evidence.

## Sensitive-data rules

Logs, errors, cleanup records, diagnostics, audits, and test fixtures must not
contain:

- typed text or characters;
- owner or token identifiers;
- held key values;
- bearer material;
- UI content;
- native handles;
- local user paths.

Allowed logging is limited to bounded backend names, exception categories,
cleanup status, and aggregate lock/queue/held counts.

## Tests

`computer_controller/tests/test_physical_input_authority.py` covers:

- per-desktop serialization and separate-desktop overlap;
- non-copyable and foreign-session rejection;
- acquisition deadline and queued cancellation;
- cleanup ordering and unresolved-cleanup recovery;
- maximum-held-age cancellation and cleanup;
- deadline-bounded release and shutdown with blocked callbacks;
- click/click, click/drag, drag/hotkey, and typing/scroll serialization;
- request-disconnect cancellation without deadline reset;
- explicit click, drag, hotkey, and typing sequences;
- definite rejection versus unknown submission;
- same-backend cleanup and no replay;
- Windows accepted-count and Unicode behavior;
- XTest synchronization failures;
- complete XTest pointer/keyboard translation and real-pointer readback;
- Quartz drag failures;
- platform selection order;
- typed-content/owner redaction;
- AST-based native-input bypass prevention.

Passing deterministic tests does not prove real native event acceptance.
Live platform qualification must separately exercise actual native acceptance,
focus, display scaling, permissions, and post-failure input release.

## Extension rules

1. Keep native pointer/keyboard submission in `input_controller.py`.
2. Require a valid original session handle and owner-bound lease for every sequence.
3. Complete backend selection before the first event and never replay uncertain input.
4. Reserve down ownership before native submission; retain unknown ownership.
5. Remove ownership only after confirmed up submission.
6. Check cancellation and deadlines at every event and loop boundary.
7. Use the owning backend and required release order during cleanup.
8. Keep typed content and ownership identifiers out of diagnostics.
9. Define public fields in `contracts/` and update the OpenAPI snapshot and relevant conformance tests when changing behavior.

See [computer execution](../../docs/computer.md) for the public observation/action
sequence, outcomes, retries, and supported capabilities.
