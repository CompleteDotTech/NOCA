# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Combined desktop screenshots and gestures through the public HTTP routes."""

from base64 import b64decode
from io import BytesIO

from PIL import Image

from computer_controller.tests.test_hyprland_multidisplay import HyprlandMultiDisplayFixture


# With the virtual desktop starting at (-40, 0), these are (-30, 20) and (10, 20).
LEFT = {"point": {"space": "capture_px", "x": 10, "y": 20}}
RIGHT = {"point": {"space": "capture_px", "x": 50, "y": 20}}
DRAG = {"action": "drag", "from": LEFT, "to": RIGHT, "duration_ms": 0, "steps": 1}
HELD_MOVE = [
    {"action": "mouse_down", "target": LEFT},
    {"action": "move_pointer", "target": RIGHT},
    {"action": "mouse_up"},
]


class HyprlandCombinedTests(HyprlandMultiDisplayFixture):
    def setUp(self):
        super().setUp()
        self.pointer_device.move.side_effect = self.move

    def move(self, dx, dy, deadline):
        self.desktop.cursor["x"] += dx
        self.desktop.cursor["y"] += dy

    def desktop_root(self):
        roots = [root for root in self.roots() if root["kind"] == "desktop"]
        self.assertEqual(len(roots), 1)
        return roots[0]

    def combined(self):
        return self.capture(root_id=self.desktop_root()["root_id"])

    def act(self, state, *actions):
        response = self.client.post("/actions", json={
            "state_id": state["header"]["state_id"], "actions": actions,
        })
        return self.data(response)["results"]

    def test_explicit_desktop_composes_only_allowed_outputs_at_logical_offsets(self):
        red = BytesIO()
        Image.new("RGB", (60, 45), "red").save(red, format="PNG")
        self.desktop.images["DP-1"] = red.getvalue()
        # One unconfigured monitor fills the strip between the permitted displays.
        self.right["x"] = 4
        self.desktop.monitors.append(dict(self.right, name="DP-3", id=5, x=0, width=4,
                                          activeWorkspace={"id": 99}))
        capabilities = self.data(self.client.get("/screenshot/capabilities"))
        self.assertCountEqual(capabilities["supported_capture_roots"], ["desktop", "display"])
        root = self.desktop_root()
        bounds = {"x": -40, "y": 0, "width": 104, "height": 45}
        self.assertEqual(root["bounds"], bounds)
        state = self.capture(root_id=root["root_id"])
        self.assertEqual(state["header"]["root_id"], root["root_id"])
        self.assertEqual(state["geometry"]["capture_bounds_desktop_px"], bounds)
        self.assertNotIn("display_id", state["geometry"])
        self.assertEqual(state["cursor"]["cursor_position_desktop_px"], {"x": -30, "y": 20})
        self.assertCountEqual(self.captures(), ["DP-2", "DP-1"])
        with Image.open(BytesIO(b64decode(state["image"]["base64"]))) as image:
            self.assertEqual(image.size, (104, 45))
            expected = Image.new("RGB", image.size, "black")
            expected.paste("blue", (0, 10, 40, 40))
            expected.paste("red", (44, 0, 104, 45))
            self.assertEqual(image.convert("RGB"), expected)

    def test_scope_loss_during_composition_discards_all_pixels(self):
        root_id = self.desktop_root()["root_id"]
        self.desktop.on_capture = lambda: self.right.update(activeWorkspace={"id": 9})
        response = self.client.get("/screenshot/", params={"root_id": root_id})
        self.assertEqual(response.json()["error"]["code"], "capture_unavailable")
        self.assertNotIn("data", response.json())
        self.assertEqual([root["kind"] for root in self.roots()], ["display"])
        denied = self.client.get("/screenshot/", params={"root_id": root_id})
        self.assertIn(denied.status_code, (404, 410))

    def test_desktop_and_display_selection_are_mutually_exclusive(self):
        root_id = self.desktop_root()["root_id"]
        for params in ({"root_id": root_id, "display_id": "DP-1"}, {"display_id": "@desktop"}):
            response = self.client.get("/screenshot/", params=params)
            self.assertEqual(response.status_code, 422)
        self.assertEqual(self.captures(), [])
        response = self.client.post("/mouse/click", json={
            "state_id": self.capture(root_id=root_id)["header"]["state_id"],
            "target": {"point": {"space": "display_px", "x": 10, "y": 20}},
        })
        self.assertEqual(response.json()["error"]["code"], "invalid_target")
        self.pointer_device.button.assert_not_called()

    def test_drag_and_held_motion_cross_the_seam_on_a_single_pointer(self):
        for actions in ([DRAG], [dict(DRAG, steps=4)], HELD_MOVE):
            with self.subTest(actions=actions):
                self.desktop.cursor.update(x=-30, y=20)
                self.pointer_device.reset_mock()
                results = self.act(self.combined(), *actions)
                self.assertEqual(len(results), len(actions), results)
                self.assertTrue(all(r["dispatched"] and "error" not in r for r in results), results)
                self.assertEqual(self.desktop.cursor, {"x": 10, "y": 20})
                moves = actions[0].get("steps", 1)
                self.assertEqual([c[0] for c in self.pointer_device.method_calls],
                                 ["button", *(["move"] * moves), "button", "close"])
                self.assertEqual([c.args[:2] for c in self.pointer_device.button.call_args_list],
                                 [("left", True), ("left", False)])

    def test_drag_route_accepts_negative_desktop_coordinates_on_a_combined_state(self):
        self.desktop.cursor.update(x=10, y=20)
        response = self.client.post("/mouse/drag", json={
            "state_id": self.combined()["header"]["state_id"], "from": RIGHT,
            "to": {"point": {"space": "desktop_px", "x": -30, "y": 20}},
            "duration_ms": 0, "steps": 1,
        })
        result, = self.data(response)["results"]
        self.assertTrue(result["dispatched"], result)
        self.assertEqual(self.desktop.cursor, {"x": -30, "y": 20})
        self.assertEqual(self.pointer_device.move.call_args.args[:2], (-40, 0))

    def test_combined_click_maps_negative_origin_and_rejects_black_padding(self):
        gap = {"point": {"space": "capture_px", "x": 10, "y": 9}}
        denied, = self.act(self.combined(), {"action": "click", "target": gap})
        self.assertFalse(denied["dispatched"])
        self.pointer_device.button.assert_not_called()
        self.pointer_device.move.assert_not_called()
        result, = self.act(self.combined(), {"action": "click", "target": LEFT})
        self.assertTrue(result["dispatched"], result)
        self.assertEqual(result["execution"]["desktop_coordinates"], {"x": -30, "y": 20})

    def test_desktop_and_display_actions_invalidate_each_others_older_captures(self):
        def submit_click(state_id):
            return self.client.post("/mouse/click", json={"state_id": state_id, "target": LEFT})

        # Exercise both directions in one session, so the display's own
        # epoch differs from the desktop epoch when its successor is made.
        for source, other in ((self.combined, self.capture), (self.capture, self.combined)):
            with self.subTest(source=source.__name__):
                older = other()["header"]
                latest = source()["header"]
                result = self.data(submit_click(latest["state_id"]))
                self.assertTrue(result["results"][0]["dispatched"], result)
                self.pointer_device.reset_mock()
                denied = submit_click(older["state_id"])
                self.assertEqual(denied.status_code, 409)
                self.assertEqual(denied.json()["error"]["code"], "state_stale")
                self.pointer_device.button.assert_not_called()
                self.pointer_device.move.assert_not_called()
                successor = self.data(submit_click(result["final_successor_state_id"]))
                self.assertTrue(successor["results"][0]["dispatched"], successor)

    def test_display_capture_waits_for_input_on_the_other_display(self):
        state = self.capture()
        handle = self.data(self.client.post("/holds/start", json={
            "state_id": state["header"]["state_id"],
            "hold": {"action": "mouse_down", "target": LEFT},
        }))
        try:
            response = self.client.get("/screenshot/", params={"display_id": "DP-1", "deadline_ms": 100})
            self.assertEqual(response.status_code, 504)
            self.assertEqual(response.json()["error"]["code"], "deadline_exceeded")
            self.assertEqual(self.captures(), ["DP-2"])
        finally:
            self.data(self.client.post("/holds/release", json={"hold_id": handle["hold_id"]}))
        self.assertEqual(self.capture(display_id="DP-1")["geometry"]["display_id"], "DP-1")

    def test_one_step_drag_cannot_jump_over_a_gap_or_an_unapproved_output(self):
        self.right["x"] = 1
        for occupied in (False, True):
            with self.subTest(occupied=occupied):
                if occupied:
                    self.desktop.monitors.append(dict(self.right, name="DP-3", id=5, x=0,
                                                      width=1, activeWorkspace={"id": 99}))
                denied, = self.act(self.combined(), DRAG)
                self.assertFalse(denied["dispatched"], denied)
                self.pointer_device.button.assert_not_called()
                self.pointer_device.move.assert_not_called()

    def test_held_move_cannot_jump_over_a_gap_and_releases_the_button(self):
        self.right["x"] = 1
        results = self.act(self.combined(), *HELD_MOVE)
        self.assertTrue(results[0]["dispatched"], results)
        self.assertFalse(results[1]["dispatched"], results)
        self.assertEqual(results[1]["execution"]["native_error_category"], "hyprland_path_outside_target")
        self.assertEqual(results[1]["cleanup"]["released_buttons"], ["left"])
        self.pointer_device.move.assert_not_called()
        self.assertEqual([c.args[:2] for c in self.pointer_device.button.call_args_list],
                         [("left", True), ("left", False)])
        self.pointer_device.close.assert_called_once()

    def test_workspace_change_retires_the_desktop_even_if_bounds_are_unchanged(self):
        state = self.combined()
        self.left["activeWorkspace"]["id"] = 14
        result, = self.act(state, DRAG)
        self.assertFalse(result["dispatched"], result)
        self.assertEqual(result["error"]["code"], "visual_target_stale")
        self.pointer_device.button.assert_not_called()
        self.pointer_device.move.assert_not_called()
