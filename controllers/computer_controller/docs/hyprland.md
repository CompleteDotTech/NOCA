# Hyprland on Wayland

One computer controller can serve multiple monitors and workspaces in a
Hyprland session. Configure which workspace IDs each output may show. The
controller exposes an output only while a permitted workspace is visible
on it. Choose a single display or explicitly request a combined desktop.

For a local app menu entry, desktop notifications and a tray menu for the
standalone agent's tool approvals, see the
[optional desktop launcher](../../../examples/hyprland-desktop/README.md).

## Start the controller

Run the computer controller as the desktop user in the intended Hyprland
session. The agent can run elsewhere. It needs the controller's reachable
HTTPS URL, a trusted CA and a bearer token with the appropriate scopes.
Keep the desktop sockets and server private key on the desktop host.

1. Follow [Run from source](../README.md#run-from-source) to install the Python
   dependencies. Prepare [standalone credentials and TLS](../../docs/deployment.md#standalone-credentials-and-tls)
   before launching the server. For observation, give the token
   `computer.observe.visual`. Add `computer.act.visual` for input. Put a tab
   between the token and its comma-separated scopes in the server's token file.
2. Install `hyprctl`, `grim` and `wtype` on the host. The tested environment
   used Hyprland 0.57.2, grim 1.5.0 and wtype 0.5. Use the session's existing
   `XDG_RUNTIME_DIR`, `WAYLAND_DISPLAY`, `HYPRLAND_INSTANCE_SIGNATURE` and
   Wayland session type. The compositor must allow screencopy, virtual pointer
   and virtual keyboard access.
3. Inspect `hyprctl -j monitors` locally. Use each output's `name` and the
   positive numeric IDs of the workspaces to allow. The currently visible
   workspace is `activeWorkspace.id`.
4. From `controllers/` with the environment activated, substitute your own
   monitors and workspaces in this local-only example.

   ```bash
   export COMPUTER_INTERACTION_HOST=127.0.0.1
   export NOCA_HYPRLAND_TARGETS='{"DP-1":[1,3],"HDMI-A-1":[2]}'
   python -m computer_controller.run_server
   ```

Here, the agent can use DP-1 when it shows workspace 1 or 3 and HDMI-A-1
when it shows workspace 2. The **first configured output** is the default
for an unqualified screenshot. If DP-1 becomes unavailable, the default
request fails. The caller can still request HDMI-A-1 explicitly.

For one fixed pair, use `NOCA_HYPRLAND_OUTPUT=DP-1` and
`NOCA_HYPRLAND_WORKSPACE=1` in place of the JSON variable. Mixing formats,
an incomplete pair, duplicate output names, or invalid workspace lists
disable the provider. The JSON object accepts up to 64 outputs with up to
256 distinct positive integer IDs per output. Restart to edit the allowlist.
Switching between permitted targets needs no restart. Unset all three
variables to use the default provider in an [X11 session](linux-visual-adapter.md).

For a remote agent, configure a reachable private listener and a certificate
valid for the address the agent uses.

## Select a display

Use authenticated requests from the [computer API](../../docs/computer.md).
`GET /health/ready` checks for an available output, host tools, one seat and
both input protocols without creating a virtual device. A missing input
protocol makes readiness fail. Screenshots can still work for an authorized
observer. The compositor can deny an operation even after a successful probe.

| Goal | HTTP request | NOCA agent tool |
| --- | --- | --- |
| Inspect capture and input capabilities | `GET /screenshot/capabilities` | `computer(action="capabilities")` |
| List visible permitted displays and geometry | `GET /screenshot/screen` | `computer(action="screen")` |
| Capture the configured default | `GET /screenshot/` | `computer(action="screenshot")` |
| Capture another allowed display | `GET /screenshot/?display_id=HDMI-A-1` | `computer(action="screenshot", display_id="HDMI-A-1")` |
| Find display and desktop root IDs | `GET /accessibility/roots` | `accessibility(command="roots")` |
| Capture all visible permitted displays | `GET /screenshot/?root_id=<desktop-root-id>` | `computer(action="screenshot", root_id=desktop_root_id)` |

A display capture has one pixel per logical layout unit. Use the returned
`state.header.state_id` and `capture_px` coordinates for actions on that
image. The controller accounts for rotation, fractional scale and negative
desktop origins. A single-display screenshot only authorizes points on
that display.

## Work across monitors

When at least two permitted displays are visible, select the
`linux-hyprland` root with `kind="desktop"` from `data.roots`. Use its
`root_id` alone in the screenshot request. Supplying both a root and a
display is invalid. The combined image has no individual `display_id`.

NOCA captures each permitted output separately and places it at its
logical offset. Gaps and excluded monitors appear black. These pixels
cannot receive clicks or be crossed by a drag, even with one motion step.
The frames are sequential. If NOCA observes a change in focus, cursor
position or layout while composing them, it discards the image. Keep the
pointer still and retry the screenshot. The canvas is limited to
67,108,864 pixels, with an encoded image limit of 64 MiB.

Use `capture_px` relative to the combined image's top left. For example,
with an origin of `(-720, -320)`, a drag from `(1120, 620)` to `(520, 620)`
travels from `(400, 300)` to `(-200, 300)` on the desktop. Use endpoints
and a continuous path on visible permitted displays. For an L-shaped
layout, route around a gap with intermediate `move_pointer` actions in
one button-down batch. After input, use a fresh observation or a verified
successor. A dispatched action invalidates older screenshots for input
across the shared desktop, including those of other displays.

## Drag, hold and type

Send the following example to `POST /actions` using a fresh screenshot of a
disposable test app. Choose start and end points inside the observed image.

```json
{
  "state_id": "state_replace_with_observed_id",
  "actions": [
    {
      "action": "drag",
      "from": {"point": {"space": "capture_px", "x": 400, "y": 300}},
      "to": {"point": {"space": "capture_px", "x": 480, "y": 330}},
      "steps": 5,
      "duration_ms": 340
    }
  ]
}
```

- A drag keeps one virtual pointer connected from press through release.
  You can also submit `mouse_down`, one or more `move_pointer` actions and
  a matching `mouse_up` in **one batch**. Unmatched presses are rejected
  before dispatch. Use this form for motion while a button is down.
- For keyboard input, focus the intended app and capture again. Use
  `{"action":"hold_key","target":{"focused":true},"key":"a","duration_ms":130}`
  as a single timed action. Text, named key presses and modifier shortcuts
  use the same focused target. Hold times are best effort.
- Scope loss, pointer drift or cancellation can interrupt a gesture. NOCA
  attempts to release held inputs before taking any further screenshots.
  Check each action's execution and cleanup results and inspect the app
  before retrying uncertain input.

## Release an input in a later HTTP request

Direct HTTPS clients with `computer.act.visual` can start one bounded
hold per controller. Use the same bearer credential for both requests.
The agent's `computer_action` tool continues to use balanced batches and
timed key holds. Use the two-request API when a client can decide when
to release within a few seconds.

Send a fresh screenshot's state ID to `POST /holds/start`.

```json
{
  "state_id": "state_replace_with_observed_id",
  "hold": {
    "action": "mouse_down",
    "target": {"point": {"space": "capture_px", "x": 400, "y": 300}},
    "button": "left"
  },
  "timeout_ms": 2000
}
```

For a key, replace `hold` with
`{"action":"hold_key","target":{"focused":true},"key":"a"}`.
The timeout defaults to 2,000 ms and accepts 100–5,000 ms. It starts
before the native press. Delivery and cleanup timing are best effort.

Check for `data.status == "holding"`. Only a confirmed press returns a
`hold_id` and estimated `remaining_ms`. Keep the handle private. Send it
in the JSON body of `POST /holds/release` before expiry.

```json
{"hold_id":"hold_0123456789abcdefghijklmnopqrstuv"}
```

Replace the example handle with the exact value from the start response.
Release returns the original transaction results, including cleanup.
A button hold is recorded as one extended `click` and a key as `hold_key`.
If the start request returns transaction results directly, inspect them
before taking any further action. No handle is active in that case.

The original transaction retains exclusive input authority. Screenshot
and input requests can queue until it ends. Release
cannot move the pointer, change the held input or extend its lifetime.
A second start returns a conflict. An expired, used or foreign handle
cannot release another hold. Loss of the target, cursor drift for a button,
focus loss for a key, expiry and controller shutdown trigger cleanup.
If the response is lost, allow the timeout to elapse and inspect the app
before trying again.

## Desktop isolation

**Use a disposable desktop for isolation.** Notifications, pinned windows
and overlays may appear in the image. Monitors share a pointer and keyboard,
global shortcuts can affect the entire session, and focus can change between
a check and an event. Clipboard paste, replacement typing, window management
and AT-SPI semantic access are unavailable in this visual provider.

## Troubleshooting

If an output disappears, overlaps another active output, shows a special
workspace or switches away from a permitted workspace, restore the intended
layout and take a fresh screenshot. An observed workspace change invalidates
old states even when the new workspace is also permitted. The controller
never changes workspaces to repair a request.

If capture works but typing fails, inspect `hyprctl -j activewindow` locally.
Keyboard input requires a mapped, unpinned client with a valid `stableId`,
positive `pid`, and both `visible` and `acceptsInput` set to true. The focused
monitor must be in the selected image and the same window must remain active.

## Verification

Run these tests from `controllers/` with the test dependencies installed.
They use synthetic compositor data and local socket pairs.

```bash
python -m unittest \
  computer_controller.tests.test_wayland_tools \
  computer_controller.tests.test_wayland_devices \
  computer_controller.tests.test_hyprland_native \
  computer_controller.tests.test_hyprland_input \
  computer_controller.tests.test_hyprland_routes \
  computer_controller.tests.test_hyprland_multidisplay \
  computer_controller.tests.test_hyprland_combined \
  computer_controller.tests.test_hyprland_holds
```

For a live check, use a disposable Hyprland session with two virtual outputs
and an event viewer. Capture each display through the same controller.
Check the app's press, movement and release events for a drag and a timed
key hold. Try a rotated, scaled output at a negative origin. Capture
the desktop, check that a gap refuses clicks and drag across a shared edge.
Check that earlier display captures are stale. Start and release separate
key and button holds, then let a hold expire. Remove a monitor during
a desktop hold and confirm release and refusal of the old state. The
remaining permitted display should still work.
