# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Hyprland observation contract checks with synthetic monitor data and pixels."""

import json
import time
import unittest
from io import BytesIO
from threading import Event, Thread
from unittest.mock import patch

from PIL import Image

from computer_controller.contracts.scalars import RootKind
from computer_controller.platforms.linux.hyprland import (
    COMBINED_DISPLAY,
    DESKTOP_SURFACE,
    HyprlandUnavailable,
    HyprlandVisualNative,
)
from computer_controller.platforms.linux.native import NativeRect, focus_identity
from computer_controller.platforms.linux.wayland_tools import ToolError


def _image(width, height, color="blue"):
    output = BytesIO()
    Image.new("RGB", (width, height), color).save(output, format="PNG")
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
        self.images = {"DP-1": _image(60, 45)}
        self.calls = []
        self.on_capture = None

    def set_targets(self, targets):
        self.env.pop("NOCA_HYPRLAND_OUTPUT", None)
        self.env.pop("NOCA_HYPRLAND_WORKSPACE", None)
        self.env["NOCA_HYPRLAND_TARGETS"] = json.dumps(targets)

    def run(self, argv, deadline_ns, *, env, limit=1048576):
        self.calls.append(argv)
        if argv[0] == "grim":
            if self.on_capture:
                self.on_capture()
            return self.images.get(argv[argv.index("-o") + 1], self.png)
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

    def roots(self):
        return self.native.enumerate_roots_with_generation(
            absolute_deadline_monotonic_ns=self.deadline, include_transient=True, pid=None
        )

    def configure_both(self):
        self.desktop.set_targets({"DP-2": [13, 14], "DP-1": [7]})
        self.native = self.desktop.native()

    def test_held_input_rechecks_can_time_out_while_a_capture_is_blocked(self):
        entered, resume = Event(), Event()

        def block_frame():
            entered.set()
            resume.wait(3)

        self.desktop.on_capture = block_frame
        worker = Thread(target=self.capture)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            for check in (self.native.cursor_position, self.native.check_target):
                with self.subTest(check=check.__name__):
                    with self.assertRaises(HyprlandUnavailable) as error:
                        check(time.monotonic_ns() + 25_000_000)
                    self.assertEqual(error.exception.reason, "native_deadline_exceeded")
                    self.assertTrue(worker.is_alive())
        finally:
            resume.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_invalid_targets_never_probe_the_compositor(self):
        self.desktop.set_targets({"DP-2": [13]})
        for key in ("NOCA_HYPRLAND_OUTPUT", "NOCA_HYPRLAND_WORKSPACE"):
            with self.subTest(key=key), patch.dict(self.desktop.env, {key: ""}):
                self.assertFalse(self.desktop.native().capabilities().capture_ready)
        invalid = [
            "", "{", "[]", "null", "{}", '{"DP-2":[13],"DP-2":[14]}',
            '{"DP-2":[13],"DP-1":[]}', '{"DP-2":[13.0]}', '{"DP-2":[13,13]}',
            '{"DP-2":[13,true]}', '{"DP-2":["13"]}', '{"DP-2":[0]}',
            '{"DP-2":[13,-1]}', '{"DP-2":[2147483648]}', '{"DP-2":[{}]}',
            '{"DP-2":13}', '{"DP-2":[13],"-":[1]}', '{"bad name":[13]}', '{"@desktop":[13]}',
            json.dumps({"x" * 257: [1]}), json.dumps({"DP-2": list(range(1, 258))}),
            json.dumps({"D" + ":" * 255: [1]}),
            json.dumps({f"DP-{i}": [13] for i in range(65)}),
            '{"DP-2":[13]}' + " " * 65_536,
        ]
        for raw in invalid:
            with self.subTest(raw=raw[:60]):
                self.desktop.env["NOCA_HYPRLAND_TARGETS"] = raw
                native = self.desktop.native()
                self.assertIsNone(native.default_display_id)
                self.assertFalse(native.capabilities().geometry_ready)
        self.assertFalse(self.desktop.calls)

    def test_multi_output_order_geometry_and_per_display_capture(self):
        self.configure_both()
        self.desktop.monitors.reverse()
        self.assertEqual(self.native.default_display_id, "DP-2")
        self.assertEqual(self.native.capabilities().platform_details["scoped_display_ids"],
                         ["DP-2", "DP-1"])
        screen = self.native.screen_geometry(self.deadline)
        self.assertEqual(screen.virtual_bounds, NativeRect(-40, 0, 100, 45))
        self.assertEqual([(d.display_id, d.primary) for d in screen.displays],
                         [("DP-2", True), ("DP-1", False)])
        generation, roots = self.roots()
        self.assertEqual([root.surface_identity for root in roots],
                         ["hyprland:display:DP-2", "hyprland:display:DP-1", DESKTOP_SURFACE])
        self.assertEqual(roots[-1].kind, RootKind.DESKTOP)
        self.assertEqual(roots[-1].bounds, screen.virtual_bounds)
        self.assertEqual(self.capture().display_id, "DP-2")
        second = self.capture(display_id="DP-1")
        self.assertEqual(second.bounds, NativeRect(0, 0, 60, 45))
        self.assertIsNone(second.cursor_position)
        self.assertIsNone(second.focused_window)
        self.assertEqual([call[-2] for call in self.desktop.calls if call[0] == "grim"],
                         ["DP-2", "DP-1"])
        self.desktop.monitors.reverse()
        self.assertEqual(generation, self.native.provider_generation())
        self.assertEqual(self.roots()[1][-1].provider_identity, roots[-1].provider_identity)

    def test_desktop_uses_only_authorized_frames_with_black_gaps(self):
        self.configure_both()
        right = self.desktop.monitors[1]
        self.desktop.monitors.append(dict(right, name="DP-3", id=5, width=20,
                                          activeWorkspace={"id": 21}))
        right["x"] = 20
        self.desktop.images["DP-1"] = _image(60, 45, "red")
        self.desktop.cursor = {"x": 4, "y": 2}
        capture = self.capture(display_id=COMBINED_DISPLAY)
        self.assertIsNone(capture.display_id)
        self.assertIsNone(capture.cursor_position)
        self.assertEqual(capture.scale, 1.0)
        self.assertEqual(capture.bounds, NativeRect(-40, 0, 120, 45))
        with Image.open(BytesIO(capture.image_bytes)) as image:
            self.assertEqual(image.size, (120, 45))
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 0))
            self.assertEqual(image.getpixel((0, 10)), (0, 0, 255))
            self.assertEqual(image.getpixel((59, 12)), (0, 0, 0))
            self.assertEqual(image.getpixel((60, 12)), (255, 0, 0))
        self.assertEqual([call[-2] for call in self.desktop.calls if call[0] == "grim"],
                         ["DP-2", "DP-1"])
        self.desktop.cursor = {"x": 30, "y": 12}
        jpeg = self.capture(display_id=COMBINED_DISPLAY, media_type="image/jpeg")
        self.assertEqual(jpeg.cursor_position, (30, 12))
        with Image.open(BytesIO(jpeg.image_bytes)) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (120, 45)))

    def test_desktop_needs_multiple_visible_outputs_and_bounded_canvas(self):
        with self.assertRaises(HyprlandUnavailable):
            self.capture(display_id=COMBINED_DISPLAY)
        self.configure_both()
        with patch.dict(self.monitor, activeWorkspace={"id": 18}):
            self.assertEqual([r.kind for r in self.roots()[1]], [RootKind.DISPLAY])
            with self.assertRaises(HyprlandUnavailable):
                self.capture(display_id=COMBINED_DISPLAY)
        self.desktop.monitors[1].update(x=100_000, y=100_000)
        with patch.object(Image, "new", side_effect=AssertionError("unbounded allocation")):
            with self.assertRaises(HyprlandUnavailable) as raised:
                self.capture(display_id=COMBINED_DISPLAY)
        self.assertEqual(raised.exception.reason, "capture_too_large")
        self.assertFalse(any(call[0] == "grim" for call in self.desktop.calls))

    def test_desktop_discards_partial_assembly_if_a_frame_changes(self):
        def on_capture():
            if self.desktop.calls[-1][-2] == "DP-1":
                mutate()

        for mutate in (
            lambda: self.desktop.cursor.update(x=-20),
            lambda: self.desktop.active.update(stableId="aa"),
            lambda: self.desktop.monitors[0].update(activeWorkspace={"id": 14}),
            lambda: self.desktop.monitors[0].update(x=-52),
            lambda: self.desktop.images.update({"DP-1": _image(5, 5)}),
        ):
            self.desktop = FakeHyprland()
            self.configure_both()
            self.desktop.on_capture = on_capture
            with self.assertRaises(HyprlandUnavailable):
                self.capture(display_id=COMBINED_DISPLAY)

    def test_desktop_focus_and_points_respect_real_display_regions(self):
        self.configure_both()
        window = self.capture(display_id=COMBINED_DISPLAY).focused_window
        target = focus_identity(window)
        self.native.check_target(self.deadline, display_id=COMBINED_DISPLAY, focus=target)
        self.monitor["focused"] = False
        self.desktop.monitors[1]["focused"] = True
        self.desktop.active.update(monitor=4, workspace={"id": 7})
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_target(self.deadline, display_id=COMBINED_DISPLAY, focus=target)
        other = self.capture(display_id=COMBINED_DISPLAY).focused_window
        self.native.check_target(self.deadline, display_id=COMBINED_DISPLAY, focus=focus_identity(other))
        for point in ((-40, 10), (-1, 39), (0, 0), (59, 44)):
            self.native.check_target(self.deadline, display_id=COMBINED_DISPLAY, point=point)
        for point in ((-41, 10), (-1, 40), (-1, 9), (60, 44)):
            with self.assertRaises(HyprlandUnavailable):
                self.native.check_target(self.deadline, display_id=COMBINED_DISPLAY, point=point)

    def test_drag_checks_continuous_segment_and_rounded_motion(self):
        self.configure_both()
        options = dict(display_id=COMBINED_DISPLAY,
                       expected_provider_generation=self.native.provider_generation())
        for start, end in (((-40, 12), (59, 20)), ((0, 10), (-1, 10)), ((10, 0), (10, 0))):
            self.native.check_path(self.deadline, start=start, end=end, **options)
            self.native.check_path(self.deadline, start=end, end=start, **options)
        for start, end in (((-40, 12), (0, 0)), ((0, 0), (-40, 12)), ((-1, 9), (-1, 9))):
            with self.assertRaises(HyprlandUnavailable):
                self.native.check_path(self.deadline, start=start, end=end, **options)
        # The ideal line crosses the corner at precisely (0, 10), but a
        # rounded intermediate position can still land outside both outputs.
        self.native.check_path(self.deadline, start=(-2, 10), end=(1, 9), **options)
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_path(self.deadline, start=(-2, 10), end=(1, 9),
                                   waypoints=((-1, 9),), **options)
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_path(
                self.deadline, start=(-1, 10), end=(0, 10), display_id="DP-2",
                expected_provider_generation=options["expected_provider_generation"],
            )
        self.desktop.monitors[1]["x"] = 1
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_path(self.deadline, start=(-4, 10), end=(-1, 10), **options)
        # A single missing column must block a one-step drag between two
        # individually permitted endpoints, even after refreshing the state.
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_path(self.deadline, start=(-40, 25), end=(59, 25),
                                   display_id=COMBINED_DISPLAY,
                                   expected_provider_generation=self.native.provider_generation())

    def test_ambiguous_compositor_outputs_do_not_capture(self):
        self.configure_both()
        for change in ({"id": 4}, {"name": "DP-1"}, {"x": -30}):
            with self.subTest(change=change), patch.dict(self.monitor, change):
                with self.assertRaises(HyprlandUnavailable):
                    self.capture(display_id="DP-1")
        self.assertFalse(any(call[0] == "grim" for call in self.desktop.calls))

    def test_missing_default_never_redirects_to_another_permitted_display(self):
        self.configure_both()
        for change in ({"activeWorkspace": {"id": 15}}, {"dpmsStatus": False},
                       {"specialWorkspace": {"name": "special"}}, {"disabled": True},
                       {"mirrorOf": "4"}, {"name": "other"}):
            with self.subTest(change=change), patch.dict(self.monitor, change):
                self.assertEqual(self.native.capabilities().platform_details["scoped_display_ids"],
                                 ["DP-1"])
                self.assertEqual(self.native.screen_geometry(self.deadline).virtual_bounds,
                                 NativeRect(0, 0, 60, 45))
                with self.assertRaises(HyprlandUnavailable):
                    self.capture()
                with self.assertRaises(HyprlandUnavailable):
                    self.native.check_target(self.deadline, point=(10, 10))
                self.assertEqual(self.capture(display_id="DP-1").display_id, "DP-1")
        self.assertEqual(sum(call[0] == "grim" for call in self.desktop.calls), 6)

    def test_visibility_and_allowed_workspace_changes_retire_previous_states(self):
        self.configure_both()
        initial, before = self.roots()
        self.monitor["activeWorkspace"] = {"id": 14}
        current, after = self.roots()
        self.assertGreater(current, initial)
        self.assertNotEqual(before[0].provider_identity, after[0].provider_identity)
        self.assertEqual(before[1].provider_identity, after[1].provider_identity)
        self.assertNotEqual(before[-1].provider_identity, after[-1].provider_identity)
        with self.assertRaises(HyprlandUnavailable):
            self.capture(display_id="DP-2", expected_provider_generation=initial)
        with patch.dict(self.monitor, activeWorkspace={"id": 15}):
            self.assertGreater(self.native.provider_generation(), current)
            self.assertEqual(len(self.roots()[1]), 1)
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_target(self.deadline, point=(-10, 20), expected_provider_generation=current)
        self.desktop.on_capture = lambda: self.monitor.update(activeWorkspace={"id": 13})
        with self.assertRaises(HyprlandUnavailable):
            self.capture()

    def test_multi_display_motion_stays_inside_bound_output_and_omits_gaps(self):
        self.configure_both()
        self.native.check_target(self.deadline, point=(0, 0), display_id="DP-1")
        self.native.check_target(self.deadline, point=(-1, 39), display_id="DP-2")
        for name, point in (("DP-2", (0, 0)), ("DP-1", (-1, 39)), ("DP-1", (60, 0))):
            with self.assertRaises(HyprlandUnavailable):
                self.native.check_target(self.deadline, point=point, display_id=name)
        self.desktop.cursor = {"x": 10, "y": 10}
        self.assertEqual(self.native.cursor_position(self.deadline), (10, 10))
        self.desktop.cursor = {"x": -30, "y": 5}
        with self.assertRaises(HyprlandUnavailable):
            self.native.cursor_position(self.deadline)
        self.assertEqual(self.native.cursor_position(self.deadline, for_motion=True), (-30, 5))

    def test_focus_and_preflight_follow_explicit_second_output_only(self):
        self.configure_both()
        generation = self.native.provider_generation()
        self.monitor["focused"] = False
        self.desktop.monitors[1]["focused"] = True
        self.desktop.active.update(monitor=4, workspace={"id": 7})
        self.assertEqual(generation, self.native.provider_generation())
        self.assertIsNone(self.capture().focused_window)
        self.assertFalse(any(call[-1] == "activewindow" for call in self.desktop.calls))
        window = self.capture(display_id="DP-1").focused_window
        target = focus_identity(window)
        self.native.check_target(self.deadline, display_id="DP-1", focus=target)
        with self.assertRaises(HyprlandUnavailable):
            self.native.check_target(self.deadline, display_id="DP-2", focus=target)
        preflight = dict(absolute_deadline_monotonic_ns=self.deadline,
                         surface_id=window.surface_id, points=())
        self.assertEqual(self.native.preflight_window(**preflight).root, window)
        self.desktop.monitors[1]["activeWorkspace"] = {"id": 8}
        self.desktop.calls.clear()
        self.assertIsNone(self.native.preflight_window(**preflight).root)
        self.assertFalse(any(call[-1] == "activewindow" for call in self.desktop.calls))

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
        gen, roots = self.roots()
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
