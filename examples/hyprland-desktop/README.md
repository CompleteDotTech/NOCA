<!-- SPDX-FileCopyrightText: 2026 CompleteDotTech -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# NOCA desktop launcher and approval tray

Open **NOCA** from your app launcher or the tray. At `NOCA >`, enter a
desktop task such as `Describe the visible monitors`. When the standalone
agent pauses, leave the terminal open and click the notification or the
amber **N** in the tray. Select **Review** to see the task, proposed tool
arguments and any known display and screenshot expiry. Opening a notification
grants no permission.

## Install for one user

Set up the [standalone agent](../../agent/README.md) and
[Hyprland controller](../../controllers/computer_controller/docs/hyprland.md)
first. On the desktop host, provide an executable `~/.local/bin/noca-agent`
that runs the configured CLI. It can be a wrapper for a container or a remote
agent. Forward each argument unchanged, keep task storage across invocations,
and reserve stdout for the agent's JSON. Check it with
`~/.local/bin/noca-agent config --check`. The launcher uses the existing
model provider and controller settings.

The example uses Linux, a terminal emulator, Python 3.11 or later at
`/usr/bin/python3`, a graphical user session with D-Bus, a
StatusNotifierItem tray and a notification daemon with action support.
For example, Quickshell and Mako can provide the last two. On Debian the
desktop dependencies are available as these packages.

```sh
sudo apt install python3 python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 \
  gir1.2-notify-0.7 gir1.2-gdkpixbuf-2.0 librsvg2-common desktop-file-utils
```

Run these commands from the repository root in your desktop session.

```sh
/usr/bin/python3 examples/hyprland-desktop/install.py
systemctl --user daemon-reload
systemctl --user enable --now noca-desktop-tray.service
```

The installer writes the scripts under `~/.local/lib/noca-desktop`, a user
unit, a desktop entry and three themed icons. If the bar limits visible
items, pin the item with ID `noca-desktop`. If your session does not start
`graphical-session.target`, run the following from its startup hook after
the Wayland environment is available.

```sh
systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XDG_CURRENT_DESKTOP XDG_SESSION_TYPE
systemctl --user start noca-desktop-tray.service
```

For an existing Python front end, use `install.py --existing-entry NAME.desktop`.
Set `Icon=noca-desktop` in that entry and import `noca_tasks` from the
installed directory. Call `noca_tasks.task_prompt(command, line)` for each
task or `/resume` line and print the returned text. The callback
`command(action)` returns an argument list ending with the native subcommand,
for example `[agent_path, "--config", config_path, action]`. The installer
leaves that desktop entry untouched.

## Give permission

- Review every action in the request. **Approve** or **Deny** applies to
  the entire displayed request. NOCA records the response with `respond`
  and continues the same task with `resume`. Questions take a text answer.
- In the terminal use `approve`, `deny` or `later` at `Decision >`. Pressing
  Enter with no reply leaves the task waiting. **Cancel** just closes the
  dialog. Reopen it from the tray, or type `/resume TASK_ID` at `NOCA >`
  to return to a saved task. A saved answer or pending replan can continue
  execution when you resume.
- An expired screenshot disables approval. When available, **Refresh**
  (or `refresh` at the decision prompt) requests a native `replan` and
  resumes the task to obtain a new observation. This can use model requests.
  Refresh is available for a single outstanding input outside recovery.
  The controller checks the actual desktop state again at execution.
- The tray displays requests while an interactive launcher is waiting.
  To review a task started by a separate CLI, use `/resume TASK_ID` with
  the same agent and state directory. Use one prompt per saved task.

## Choose permissions for new tasks

| Tray selection | Effect |
| --- | --- |
| **Ask before changes** | Default. NOCA can observe the desktop and asks before actions that need approval. |
| **Auto-approve next task** | The next new task submitted through any connected prompt takes the permission once. The tray immediately returns to Ask. |
| **YOLO for this tray session** | Each new task from a connected prompt gets pre-approval until you select Ask or exit the tray. |

Both pre-approval modes require confirmation and use NOCA's
`run --approve-tools` for **all available tools**. The instruction to use
`computer_use` guides the model. Restrict actual access in the agent and
controller configuration. A task retains its permission through ordinary
resumes, even if the tray setting changes. NOCA can still require recovery
review and approval for overwriting a file during a transfer.

A blue badge means pre-approval is armed. An amber badge takes precedence
while a request is waiting. The menu check mark shows the selected mode.
Restarting the tray resets it to Ask. With the tray unavailable, new tasks
default to Ask and the terminal still handles decisions.

Banners omit task content. The prompt and review dialog display it. The
prompt alone submits responses and uses a private socket in
`$XDG_RUNTIME_DIR/noca-desktop` to communicate with the tray. Processes
running as your desktop user share this trust boundary. A controller with
desktop input access can also interact with visible controls. Keep sensitive
approval surfaces outside the controlled session when isolation is needed.

## Verify and remove

From this directory, run the tests on a private display and session bus.
The GTK tests require Xvfb, xauth and dbus-run-session. They use synthetic
requests and a mock notification service.

```sh
env -u WAYLAND_DISPLAY GDK_BACKEND=x11 NOCA_TEST_PRIVATE_DISPLAY=1 \
  dbus-run-session -- xvfb-run -a /usr/bin/python3 -B -m unittest discover -v
```

To uninstall, close the prompts, remove any startup hook you added and
run `systemctl --user disable --now noca-desktop-tray.service`. Remove the
unit under `$XDG_CONFIG_HOME/systemd/user`, `~/.local/lib/noca-desktop`,
the generated `applications/noca-desktop.desktop` and the
`icons/hicolor/*/apps/noca-desktop{,-auto,-pending}.{png,svg}` files under
`$XDG_DATA_HOME`. The default config and data roots are `~/.config` and
`~/.local/share`. Restore any custom front end you adapted. Run
`systemctl --user daemon-reload`. Agent tasks and credentials remain in
their existing locations.
