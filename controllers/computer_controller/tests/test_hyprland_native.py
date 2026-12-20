# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Hyprland observation contract checks with synthetic monitor data and pixels."""

import json
import time
import unittest
from io import BytesIO
from unittest.mock import patch

from PIL import Image

from computer_controller.contracts.scalars import RootKind
from computer_controller.platforms.linux.hyprland import HyprlandUnavailable, HyprlandVisualNative
from computer_controller.platforms.linux.native import NativeRect, focus_identity
from computer_controller.platforms.linux.wayland_tools import ToolError


def _image(width, height):
    output = BytesIO()
    Image.new("RGB", (width, height), "blue").save(output, format="PNG")
    return output.getvalue()


class FakeHyprland:
    def __init__(self):
        self.env = {
            "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "Hyprland",
            "WAYLAND_DISPLAY": "wayland-1", "HYPRLAND_INSTANCE_SIGNATURE": "test_12",
            "NOCA_HYPRLAND_OUTPUT": "DP-2", "NOCA_HYPRLAND_WORKSPACE": "13",
        }
        self.instances = [{"instance": "test_12", "wl_socket": "wayland-1", "pid": 12}]
        monitor = {
            "name": "DP-2", "id": 3, "x": -40, "y": 10, "width": 60, "height": 45,
            "scale": 1.5, "transform": 0, "activeWorkspace": {"id": 13},
            "specialWorkspace": {"id": 0, "name": ""}, "focused": True,
            "dpmsStatus": True, "mirrorOf": "none", "disabled": False,
        }
        self.monitors = [
            monitor,
            dict(monitor, name="DP-1", id=4, x=0, y=0, focused=False,
                 activeWorkspace={"id": 7}, scale=1),
        ]
        self.active = {
            "visible": True, "acceptsInput": True,
            "monitor": 3, "workspace": {"id": 13}, "address": "0xabc", "stableId": "ff1",
            "mapped": True, "hidden": False, "pid": 123, "at": [-40, 10], "size": [40, 30],
        }
        self.cursor = {"x": -30, "y": 20}
        self.png = _image(40, 30)
        self.calls = []
        self.on_capture = None

    def run(self, argv, deadline_ns, *, env, limit=1048576):
        self.calls.append(argv)
        if argv[0] == "grim":
            if self.on_capture:
                self.on_capture()
            return self.png
        if argv[:2] != ("hyprctl", "-j"):
            raise AssertionError(argv)
        return json.dumps({
            "instances": self.instances, "monitors": self.monitors,
            "activewindow": self.active, "cursorpos": self.cursor,
        }[argv[2]]).encode()

    def native(self):
        return HyprlandVisualNative(env=self.env, runner=self.run)


class HyprlandNativeTests(unittest.TestCase):
    def setUp(self):
        self.which = self.enterContext(patch("shutil.which", side_effect=lambda name, **_: name))
        self.desktop = FakeHyprland()
        self.native = self.desktop.native()
        self.monitor = self.desktop.monitors[0]
        self.deadline = time.monotonic_ns() + 10_000_000_000

    def capture(self, **kwargs):
        kwargs.setdefault("media_type", "image/png")
        return self.native.capture(absolute_deadline_monotonic_ns=self.deadline, **kwargs)

    def test_scope_is_required_and_no_probe_captures(self):
        for key in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
                    "NOCA_HYPRLAND_OUTPUT", "NOCA_HYPRLAND_WORKSPACE"):
            with self.subTest(key=key):
                native = HyprlandVisualNative(self.desktop.env | {key: ""}, runner=self.desktop.run)
                self.assertFalse(native.capabilities().capture_ready)
        for extra in ({"XDG_SESSION_TYPE": "x11"}, {"WAYLAND_SOCKET": "3"},
                      {"NOCA_HYPRLAND_OUTPUT": "-"}, {"NOCA_HYPRLAND_WORKSPACE": "-1"}):
            with self.subTest(extra=extra):
                native = HyprlandVisualNative(self.desktop.env | extra, runner=self.desktop.run)
                self.assertFalse(native.capabilities().geometry_ready)
        self.assertEqual(self.desktop.calls, [])
        self.which.side_effect = lambda name, **_: name if name != "grim" else None
        self.assertFalse(self.native.capabilities().capture_ready)
        self.assertEqual(self.desktop.calls, [])

    def test_only_configured_output_is_visible(self):
        self.desktop.env["NOCA_HYPRLAND_OUTPUT"] = "DP-1"
        self.assertEqual(self.native.env["NOCA_HYPRLAND_OUTPUT"], "DP-2")
        self.assertTrue(self.native.capabilities().capture_ready)
        gen, roots = self.native.enumerate_roots_with_generation(
            absolute_deadline_monotonic_ns=self.deadline, include_transient=True, pid=None
        )
        self.assertEqual([(r.kind, r.surface_identity) for r in roots],
                         [(RootKind.DISPLAY, "hyprland:display:DP-2")])
        self.assertEqual(gen, self.native.provider_generation())
        bounds = NativeRect(-40, 10, 40, 30)
        self.assertEqual(roots[0].bounds, bounds)
        self.assertEqual(self.native.screen_geometry(self.deadline).virtual_bounds, bounds)
        self.assertEqual(self.native.cursor_position(self.deadline), (-30, 20))
        for kwargs in ({"display_id": "DP-1"}, {"surface_id": 123}):
            with self.assertRaises(HyprlandUnavailable):
                self.capture(**kwargs)
        self.assertFalse(any(call[0] == "grim" for call in self.desktop.calls))
        capture = self.capture()
        self.assertEqual(capture.bounds, bounds)
        self.assertEqual(capture.image_bytes, self.desktop.png)
        self.assertIn(("grim", "-c", "-s", "1", "-o", "DP-2", "-"), self.desktop.calls)

    def test_grim_denial_does_not_retry_or_change_output(self):
        def deny():
            raise ToolError("private diagnostic")

        self.desktop.on_capture = deny
        with self.assertRaises(HyprlandUnavailable) as raised:
            self.capture()
        self.assertEqual(raised.exception.reason, "grim_unavailable")
        self.assertEqual([call for call in self.desktop.calls if call[0] == "grim"],
                         [("grim", "-c", "-s", "1", "-o", "DP-2", "-")])

    def test_off_output_cursor_is_only_available_for_relative_movement(self):
        self.desktop.cursor = {"x": 10, "y": 10}
        self.assertIsNone(self.capture().cursor_position)
        with self.assertRaises(HyprlandUnavailable):
            self.native.cursor_position(self.deadline)
        self.assertEqual(self.native.cursor_position(self.deadline, for_motion=True), (10, 10))

    def test_rotated_fractional_scale_jpeg(self):
        self.monitor.update(transform=5, x=-30, y=-45)
        self.desktop.png = _image(30, 40)
        capture = self.capture(display_id="DP-2", media_type="image/jpeg")
        self.assertEqual(capture.bounds, NativeRect(-30, -45, 30, 40))
        with Image.open(BytesIO(capture.image_bytes)) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (30, 40)))
        self.desktop.png = _image(40, 30)
        with self.assertRaises(HyprlandUnavailable):
            self.capture()
        self.desktop.png = b"not pixels"
        with self.assertRaises(HyprlandUnavailable):
            self.capture()

    def test_scope_rejections(self):
        for change in (
            {"activeWorkspace": {"id": 14}}, {"specialWorkspace": {"name": "special"}},
            {"activeWorkspace": {"name": "13"}}, {"activeWorkspace": {"id": True}},
            {"disabled": True}, {"dpmsStatus": False}, {"mirrorOf": "4"},
            {"x": -39}, {"scale": 0}, {"transform": 8}, {"width": -1},
            {"width": 1000000, "height": 1000000},
        ):
            with self.subTest(change=change), patch.dict(self.monitor, change):
                self.assertFalse(self.native.capabilities().capture_ready)
                with self.assertRaises(HyprlandUnavailable):
                    self.capture()
        self.desktop.instances[0]["wl_socket"] = "wayland-2"
        with self.assertRaises(HyprlandUnavailable):
            self.capture()
        self.assertFalse(any(call[0] == "grim" for call in self.desktop.calls))

    def test_changed_layout_or_workspace_invalidates_current_states(self):
        generation = self.native.provider_generation()
        self.native.check_target(self.deadline, point=(-40, 10), expected_provider_generation=generation)
        for point in ((0, 10), (-40, 40), (-41, 10)):
            with self.assertRaises(HyprlandUnavailable):
                self.native.check_target(self.deadline, point=point)
        with patch.dict(self.monitor, activeWorkspace={"id": 31}):
            self.assertFalse(self.native.capabilities().capture_ready)
        with self.assertRaises(HyprlandUnavailable):
            self.capture(expected_provider_generation=generation)
        generation = self.native.provider_generation()
        self.desktop.monitors[1]["x"] += 1
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_target(self.deadline, point=(-40, 10), expected_provider_generation=generation)
        with self.assertRaises(HyprlandUnavailable):
            self.native.cursor_position(self.deadline, expected_provider_generation=generation)

    def test_discard_pixels_on_mid_capture_changes(self):
        for mutate in (
            lambda: self.monitor.update(x=-42),
            lambda: self.desktop.active.update(stableId="ff2"),
            lambda: self.monitor.update(activeWorkspace={"id": 14}),
        ):
            self.desktop.on_capture = mutate
            with self.assertRaises(HyprlandUnavailable):
                self.capture()

    def test_keyboard_focus_bound_to_observed_window_on_selected_workspace(self):
        self.monitor["specialWorkspace"] = {"address": "", "type": "", "name": ""}
        captured = self.capture().focused_window
        identity = focus_identity(captured)
        self.assertNotIn("0xabc", identity)
        self.native.check_target(self.deadline, focus=identity)
        surface_id = self.native.window_surface_id(captured.surface_identity)
        preflight = self.native.preflight_window(
            absolute_deadline_monotonic_ns=self.deadline, surface_id=surface_id, points=()
        )
        self.assertEqual(preflight.focus_surface_id, surface_id)
        self.assertEqual(preflight.root, captured)
        for change in (
            {"mapped": False}, {"hidden": True}, {"visible": False}, {"pid": 124},
            {"acceptsInput": False}, {"suspended": True}, {"workspace": {"id": 14}},
            {"monitor": 5}, {"stableId": "ff2"}, {"stableId": ""}, {"pinned": True},
        ):
            with self.subTest(change=change), patch.dict(self.desktop.active, change):
                with self.assertRaises(HyprlandUnavailable):
                    self.native.check_target(self.deadline, focus=identity)
        for field in ("visible", "acceptsInput"):
            with self.subTest(missing=field), patch.dict(self.desktop.active):
                del self.desktop.active[field]
                self.assertIsNone(self.capture().focused_window)
        self.monitor["focused"] = False
        self.assertIsNone(self.capture().focused_window)

    def test_deadlines_close_and_malformed_responses(self):
        with self.assertRaises(HyprlandUnavailable):
            self.native.screen_geometry(0)
        self.assertFalse(self.desktop.calls)
        for payload in (b"not json", b"null", b"[null]", b"[{}]"):
            with self.subTest(payload=payload):
                native = HyprlandVisualNative(self.desktop.env, runner=lambda *a, **k: payload)
                self.assertFalse(native.capabilities().capture_ready)
        with patch.object(self.native, "_run", side_effect=ToolError("untrusted tool message")):
            with self.assertRaises(HyprlandUnavailable) as raised:
                self.capture()
            self.assertNotIn("untrusted", str(raised.exception))
        self.native.close()
        self.assertFalse(self.native.capabilities().capture_ready)
        with self.assertRaises(HyprlandUnavailable):
            self.capture()
