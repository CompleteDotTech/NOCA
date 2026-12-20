# Hyprland on Wayland

One computer controller can serve multiple monitors and workspaces in a
Hyprland session. Configure which workspace IDs each output may show. The
controller exposes an output only while a permitted workspace is visible
on it. Each screenshot and action batch belongs to a single output.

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
| Find display root IDs | `GET /accessibility/roots` | `accessibility(command="roots")` |

A display capture has one pixel per logical layout unit. Use the returned
`state.header.state_id` and `capture_px` coordinates for actions on that
image. The controller accounts for rotation, fractional scale and negative
desktop origins. A point on a different monitor is out of bounds even if
both displays are permitted. Take a new screenshot on the other monitor to
act there. Cross-monitor drags and combined desktop images are unsupported.

## Drag, hold and type

Send the following example to `POST /actions` using a fresh screenshot of a
disposable test app. Choose start and end points inside the observed display.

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
  before dispatch. Buttons cannot stay down across requests.
- For keyboard input, focus the intended app and capture again. Use
  `{"action":"hold_key","target":{"focused":true},"key":"a","duration_ms":130}`
  as a single timed action. Text, named key presses and modifier shortcuts
  use the same focused target. Hold times are best effort.
- Scope loss, pointer drift or cancellation can interrupt a gesture. NOCA
  attempts to release held inputs before taking any further screenshots.
  Check each action's execution and cleanup results and inspect the app
  before retrying uncertain input.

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
positive `pid`, and both `visible` and `acceptsInput` set to true. The selected
monitor must have focus and the same window must remain active.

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
  computer_controller.tests.test_hyprland_multidisplay
```

For a live check, use a disposable Hyprland session with two virtual outputs
and an event viewer. Capture each display through the same controller.
Check the app's press, movement and release events for a drag and a timed
key hold. Try a rotated, scaled output at a negative origin. Remove that
output and confirm the old state cannot authorize another click. The
remaining permitted display should still work.
