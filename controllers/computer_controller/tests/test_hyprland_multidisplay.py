# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Exercise display selection through the HTTP controller and its state store."""

import os
from unittest.mock import patch

from computer_controller.tests import test_hyprland_routes as routes


class HyprlandMultiDisplayFixture(routes.HyprlandRouteFixture):
    def setUp(self):
        super().setUp()
        self.desktop.set_targets({"DP-2": [13, 14], "DP-1": [7]})
        del os.environ["NOCA_HYPRLAND_OUTPUT"], os.environ["NOCA_HYPRLAND_WORKSPACE"]
        os.environ.update(self.desktop.env)
        self.left, self.right = self.desktop.monitors

    def capture(self, **params):
        return self.data(self.client.get("/screenshot/", params=params))["state"]

    def captures(self):
        return [cmd[cmd.index("-o") + 1] for cmd in self.desktop.calls if cmd[0] == "grim"]

    def roots(self):
        return self.data(self.client.get("/accessibility/roots"))["roots"]


class HyprlandMultiDisplayTests(HyprlandMultiDisplayFixture):
    def test_default_and_explicit_captures_retain_the_correct_root(self):
        # Neither provider enumeration order nor lexicographic order defines the default.
        self.desktop.monitors.reverse()
        screen = self.data(self.client.get("/screenshot/screen"))
        self.assertCountEqual([d["display_id"] for d in screen["displays"]], ["DP-1", "DP-2"])
        self.assertEqual(screen["virtual_screen_bounds_desktop_px"],
                         {"x": -40, "y": 0, "width": 100, "height": 45})
        roots = self.roots()
        self.assertCountEqual([r["kind"] for r in roots], ["display", "display", "desktop"])
        by_x = {r["bounds"]["x"]: r["root_id"] for r in roots if r["kind"] == "display"}
        left, right = self.capture(), self.capture(display_id="DP-1")
        self.assertNotEqual(left["header"]["resource_key"], right["header"]["resource_key"])
        for state, display, x in ((left, "DP-2", -40), (right, "DP-1", 0)):
            self.assertEqual(state["header"]["root_id"], by_x[x])
            self.assertEqual(state["geometry"]["display_id"], display)
            by_root = self.capture(root_id=by_x[x])
            self.assertEqual(by_root["geometry"], state["geometry"])
        self.assertIn("cursor_position_desktop_px", left["cursor"])
        self.assertNotIn("cursor_position_desktop_px", right["cursor"])
        self.assertEqual(self.captures(), ["DP-2", "DP-1", "DP-2", "DP-1"])

    def test_hidden_default_never_falls_back_to_the_next_visible_display(self):
        previous = self.capture()["header"]
        self.left["activeWorkspace"]["id"] = 15
        self.assertTrue(self.data(self.client.get("/health/ready"))["ready"])
        capabilities = self.data(self.client.get("/screenshot/capabilities"))
        self.assertEqual(capabilities["supported_capture_roots"], ["display"])
        self.assertEqual([r["bounds"]["x"] for r in self.roots()], [0])
        screen = self.data(self.client.get("/screenshot/screen"))
        self.assertEqual([d["display_id"] for d in screen["displays"]], ["DP-1"])
        for params in ({}, {"display_id": "DP-2"}, {"root_id": previous["root_id"]}):
            denied = self.client.get("/screenshot/", params=params)
            self.assertIn(denied.status_code, (404, 410, 422))
        self.assertEqual(self.captures(), ["DP-2"])
        self.assertEqual(self.capture(display_id="DP-1")["geometry"]["display_id"], "DP-1")

    def test_discovery_never_returns_cached_displays_after_scope_loss(self):
        self.assertEqual(len(self.roots()), 3)
        self.left["activeWorkspace"]["id"] = 7
        self.right["activeWorkspace"]["id"] = 13
        self.assertEqual(self.client.get("/health/ready").status_code, 503)
        response = self.client.get("/accessibility/roots")
        if response.status_code == 200:
            self.assertEqual(response.json()["data"]["roots"], [])
        else:
            self.assertEqual(response.json()["error"]["code"], "unsupported_capability")
        self.assertEqual(self.captures(), [])

    def test_mixing_legacy_and_multiple_targets_never_falls_back(self):
        os.environ.update(DISPLAY=":99", NOCA_HYPRLAND_OUTPUT="DP-2", NOCA_HYPRLAND_WORKSPACE="13")
        with patch("computer_controller.platforms.linux.x11.X11VisualNative") as x11:
            self.assertEqual(self.client.get("/health/ready").status_code, 503)
            capabilities = self.data(self.client.get("/screenshot/capabilities"))
        x11.assert_not_called()
        self.assertEqual(capabilities["capture_backends"], [])
        self.assertEqual(self.desktop.calls, [])

    def test_each_click_is_bounded_by_the_observed_display(self):
        for output, x, y, other_x in (("DP-2", -30, 20, 10), ("DP-1", 10, 10, -30)):
            with self.subTest(output=output):
                self.desktop.cursor.update(x=x, y=y)
                header = self.capture(display_id=output)["header"]
                denied = self.client.post("/mouse/click", json={
                    "state_id": header["state_id"],
                    "target": {"point": {"space": "desktop_px", "x": other_x, "y": 20}},
                })
                self.assertEqual(denied.json()["error"]["code"], "invalid_target")
                self.pointer_device.button.assert_not_called()
                clicked = self.client.post("/mouse/click", json={
                    "state_id": header["state_id"],
                    "target": {"point": {"space": "display_px", "x": 10, "y": 10}},
                })
                result = self.data(clicked)["results"][0]
                self.assertTrue(result["dispatched"], result)
                self.assertEqual(result["execution"]["desktop_coordinates"], {"x": x, "y": y})
                self.assertEqual([c.args[:2] for c in self.pointer_device.button.call_args_list],
                                 [("left", True), ("left", False)])
                self.pointer_device.reset_mock()

    def test_focused_window_on_another_permitted_display_cannot_receive_text(self):
        left = self.capture()["header"]
        self.left["focused"], self.right["focused"] = False, True
        self.desktop.active.update(monitor=4, workspace={"id": 7}, at=[0, 0])
        action = {"target": {"focused": True}, "text": "scoped text"}
        denied = self.client.post("/keyboard/type", json={**action, "state_id": left["state_id"]})
        result = self.data(denied)["results"][0]
        self.assertFalse(result["dispatched"])
        self.assertEqual(result["error"]["code"], "visual_focus_precondition_failed")
        self.submit.assert_not_called()
        right = self.capture(display_id="DP-1")["header"]
        accepted = self.client.post("/keyboard/type", json={**action, "state_id": right["state_id"]})
        self.assertTrue(self.data(accepted)["results"][0]["dispatched"])
        self.assertEqual(self.submit.call_args.kwargs["stdin"], b"scoped text")

    def test_workspace_change_within_allowlist_still_requires_a_fresh_capture(self):
        previous = self.capture()["header"]
        self.left["activeWorkspace"]["id"] = 14
        self.desktop.active["workspace"]["id"] = 14
        response = self.client.post("/mouse/click", json={
            "state_id": previous["state_id"], "target": routes.POINT,
        })
        result = self.data(response)["results"][0]
        self.assertFalse(result["dispatched"])
        self.assertEqual(result["error"]["code"], "visual_target_stale")
        self.pointer_device.button.assert_not_called()
        current = self.capture()["header"]
        self.assertNotEqual(current["root_id"], previous["root_id"])
