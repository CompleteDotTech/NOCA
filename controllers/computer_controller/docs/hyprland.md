# Hyprland on Wayland

The optional `linux-hyprland` provider controls **one visible workspace on one
monitor at a time**. You can select any supported output in a multi-monitor
layout. Restart the computer controller to change the selection. Other Wayland
compositors need their own integration.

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
2. Install `hyprctl`, `grim`, `wlrctl` and `wtype` on the host and make them
   available on the controller's `PATH`. The tested environment used Hyprland
   0.57.2, grim 1.5.0, wlrctl 0.2.2 and wtype 0.5. The compositor must permit
   screen capture, virtual pointer and virtual keyboard operations. Readiness
   checks the selection and tool availability without injecting input.
3. Inspect `hyprctl -j monitors` locally. Pick an enabled, powered,
   non-mirrored output's `name` and its current positive numeric
   `activeWorkspace.id`. Use the session's existing `XDG_RUNTIME_DIR`,
   `WAYLAND_DISPLAY`, `HYPRLAND_INSTANCE_SIGNATURE` and Wayland session type.
4. From `controllers/` with the environment activated, substitute your own
   output and workspace in this local-only example.

   ```bash
   export COMPUTER_INTERACTION_HOST=127.0.0.1
   export NOCA_HYPRLAND_OUTPUT=DP-2
   export NOCA_HYPRLAND_WORKSPACE=13
   python -m computer_controller.run_server
   ```

For a remote agent, configure a reachable private listener and a certificate
valid for the address the agent uses. Setting either selection variable opts
in. Missing or invalid selections fail closed, even if XWayland sets
`DISPLAY`. Unset both variables and restart to restore the default Linux
provider in an [X11 session](linux-visual-adapter.md).

## Observe and act

Use authenticated requests from the [computer API](../../docs/computer.md).
Check `GET /health/ready` and `GET /screenshot/capabilities`. The latter should
list `hyprland-grim`, `wlrctl`, `wtype` and a single capture kind, `display`.

When using the NOCA agent, ask it to start with `computer(action="screenshot")`.
That observation already targets the selected display root. If the agent needs
an explicit root ID, `accessibility(command="roots")` lists the display. There
are no individual window roots in this mode.

- Start with `GET /screenshot/`. An explicit `display_id` must match the
  configured output. Use the returned `state.header.state_id` and
  `capture_px` coordinates for a visual action. The image has one pixel per
  logical layout unit. Its desktop origin can be negative. NOCA handles
  rotation, scale and the origin when mapping a point.
- The controller supports pointer movement, clicks, scrolling, typed text,
  named key presses and modifier shortcuts. It checks pointer position before
  a click or scroll. For keyboard input, focus the intended app and capture
  again. The same visible client must still accept input on the selected
  workspace. Use `{"focused": true}` as the keyboard target.
- Drag, held inputs, clipboard paste, text replacement, window management
  and AT-SPI semantic access are unavailable. Batches containing unsupported
  visual actions are refused before the first action. Inspect the per-action
  result and the app before repeating any uncertain input.

**Use a disposable desktop for sensitive work.** The output selection limits
capture and target checks. It cannot isolate applications. Notifications,
pinned windows and overlays may appear in the image. The pointer and keyboard
are shared across monitors, global shortcuts can affect the whole session,
and focus can change between a check and an event.

If the output disappears, overlaps another active output, shows a special
workspace or switches away from the selected workspace, restore the intended
layout and take a fresh screenshot. The controller never switches workspaces
to repair a failed request. If the compositor denies a helper, check the
session's permissions before trying again.

If capture works but typing fails, inspect `hyprctl -j activewindow` locally.
Keyboard input requires a mapped, unpinned client with a valid `stableId`,
positive `pid`, and both `visible` and `acceptsInput` set to true. The selected
monitor must have focus. A ready controller can still refuse keyboard input
when the compositor omits these fields or a different client gains focus.

## Verification

Run these tests from `controllers/` with the test dependencies installed.
They use synthetic compositor data and require no live desktop.

```bash
python -m unittest \
  computer_controller.tests.test_wayland_tools \
  computer_controller.tests.test_hyprland_native \
  computer_controller.tests.test_hyprland_input \
  computer_controller.tests.test_hyprland_routes
```

For a live check, use a disposable Hyprland session with two virtual outputs
and an event viewer or empty text editor. Confirm that the other output is
rejected. Click in the test app, capture again and type a short string.
Verify the app received the input. Repeat with a rotated, scaled output at a
negative origin. Remove the selected output and check that readiness fails
and the previous screenshot cannot authorize another click.
