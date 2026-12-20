# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Run the real HTTP, state and input pipelines against a synthetic compositor."""

import os
import tempfile
import unittest
from functools import cached_property
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from computer_controller.main import app
from computer_controller.platforms.linux import hyprland, wayland_devices, wayland_tools
from computer_controller.tests.test_hyprland_native import FakeHyprland


POINT = {"point": {"space": "capture_px", "x": 10, "y": 10}}


class HyprlandRouteFixture(unittest.TestCase):
    def setUp(self):
        self.desktop = FakeHyprland()
        tokens = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tokens"
        tokens.write_text(
            "operator\tcomputer.observe.visual,computer.act.visual\n"
            "observer\tcomputer.observe.visual\n"
            "diagnostics\tcomputer.debug,computer.observe.semantic\n"
        )
        self.enterContext(patch.dict(os.environ, {
            **self.desktop.env,
            "NOCA_SERVICE_AUTH_TOKEN_FILE": str(tokens),
        }, clear=True))
        self.enterContext(patch("platform.system", return_value="Linux"))
        self.enterContext(patch("shutil.which", side_effect=lambda name, **_: name))
        self.enterContext(patch.object(hyprland, "run_tool", self.desktop.run))
        self.submit = self.enterContext(patch.object(wayland_tools, "run_tool", return_value=b""))
        self.input_available = self.enterContext(patch.object(wayland_devices, "input_available", return_value=True))
        self.pointer_device = self.enterContext(
            patch.object(wayland_devices, "VirtualPointer", autospec=True)
        ).return_value
        self.keyboard_device = self.enterContext(
            patch.object(wayland_devices, "VirtualKeyboard", autospec=True)
        ).return_value

    @cached_property
    def client(self):
        # Select the test's environment before the real service lifespan begins.
        return self.enterContext(TestClient(
            app, headers={"Authorization": "Bearer operator"}
        ))

    def data(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]


class HyprlandRoutesTests(HyprlandRouteFixture):
    def test_missing_virtual_input_protocol_preserves_observation_only(self):
        self.input_available.return_value = False
        self.assertEqual(self.client.get("/health/ready").status_code, 503)
        capabilities = self.data(self.client.get("/screenshot/capabilities"))
        self.assertEqual(capabilities["input_pointer_backends"], [])
        self.assertEqual(capabilities["input_keyboard_backends"], [])
        self.assertEqual(self.data(self.client.get("/screenshot/"))["state"]["geometry"]["display_id"], "DP-2")
        self.pointer_device.button.assert_not_called()
        self.keyboard_device.set_pressed.assert_not_called()

    def test_diagnostics_use_only_the_scoped_wayland_backend(self):
        headers = {"Authorization": "Bearer diagnostics"}
        with patch("computer_controller.services.http_diagnostics.get_input_backend_status") as probe:
            config = self.data(self.client.get("/debug/inputConfig", headers=headers))
        probe.assert_not_called()
        self.assertEqual(config["session_type"], "wayland")
        self.assertEqual(config["backend_selection_order"], ["wayland-virtual-pointer", "wayland-virtual-keyboard"])
        self.assertEqual(config["virtual_screen"], {"x": -40, "y": 10, "width": 40, "height": 30})
        semantic = self.client.get("/accessibility/capabilities", headers=headers)
        self.assertEqual(semantic.json()["error"]["code"], "unsupported_capability")
        self.assertIsNone(self.client.app.state.semantic_service)

    def test_incomplete_scope_does_not_fall_back_to_xwayland(self):
        os.environ["DISPLAY"] = ":99"
        del os.environ["NOCA_HYPRLAND_WORKSPACE"]
        with patch("computer_controller.platforms.linux.x11.X11VisualNative") as x11:
            self.assertEqual(self.client.get("/health/ready").status_code, 503)
            capabilities = self.data(self.client.get("/screenshot/capabilities"))
        x11.assert_not_called()
        self.assertEqual(capabilities["capture_backends"], [])
        self.assertEqual(capabilities["input_keyboard_backends"], [])
        self.assertEqual(capabilities["input_pointer_backends"], [])
        self.assertEqual(self.desktop.calls, [])
        self.pointer_device.button.assert_not_called()
        self.submit.assert_not_called()

    def test_default_capture_is_bound_to_the_single_configured_display(self):
        self.assertTrue(self.data(self.client.get("/health/ready"))["ready"])
        capabilities = self.data(self.client.get("/screenshot/capabilities"))
        self.assertEqual(capabilities["supported_capture_roots"], ["display"])
        self.assertEqual(capabilities["capture_backends"], ["hyprland-grim"])
        self.assertEqual(capabilities["input_pointer_backends"], ["wayland-virtual-pointer"])
        self.assertEqual(capabilities["input_keyboard_backends"], ["wayland-virtual-keyboard"])
        roots = self.data(self.client.get("/accessibility/roots"))["roots"]
        self.assertEqual([(r["provider"], r["kind"]) for r in roots],
                         [("linux-hyprland", "display")])
        denied = self.client.get("/screenshot/?display_id=DP-1")
        self.assertEqual(denied.status_code, 422)
        self.assertFalse(any(cmd[0] == "grim" for cmd in self.desktop.calls))
        state = self.data(self.client.get("/screenshot/"))["state"]
        self.assertEqual(state["header"]["root_id"], roots[0]["root_id"])
        self.assertEqual(state["geometry"]["display_id"], "DP-2")
        self.assertEqual(state["geometry"]["capture_origin_desktop_px"], {"x": -40, "y": 10})
        self.pointer_device.button.assert_not_called()
        self.submit.assert_not_called()

    def test_click_uses_owned_state_and_capture_coordinates(self):
        state = self.data(self.client.get("/screenshot/?display_id=DP-2"))["state"]
        action = {"state_id": state["header"]["state_id"], "target": POINT}
        denied = self.client.post("/mouse/click", json=action,
                                  headers={"Authorization": "Bearer observer"})
        self.assertEqual(denied.status_code, 403)
        self.pointer_device.button.assert_not_called()
        self.submit.assert_not_called()
        result = self.data(self.client.post("/mouse/click", json=action))["results"][0]
        self.assertTrue(result["dispatched"], result)
        self.assertEqual(result["execution"]["desktop_coordinates"], {"x": -30, "y": 20})
        self.assertEqual([c.args[:2] for c in self.pointer_device.button.call_args_list],
                         [("left", True), ("left", False)])
        self.pointer_device.reset_mock()
        stale = self.client.post("/mouse/click", json=action)
        self.assertEqual(stale.json()["error"]["code"], "state_stale")
        self.pointer_device.button.assert_not_called()
        self.submit.assert_not_called()

    def test_off_output_pointer_position_is_omitted(self):
        self.desktop.cursor = {"x": 10, "y": 10}
        state = self.data(self.client.get("/screenshot/"))["state"]
        self.assertNotIn("cursor_position_desktop_px", state["cursor"])

    def test_explicit_display_keeps_its_generation_until_capture(self):
        adapter = self.client.app.state.visual_adapter
        capture = adapter.capture

        def change_layout(request):
            self.desktop.monitors[1]["x"] += 1
            return capture(request)

        with patch.object(adapter, "capture", side_effect=change_layout):
            response = self.client.get("/screenshot/?display_id=DP-2")
        self.assertEqual(response.json()["error"]["code"], "capture_unavailable")
        self.assertFalse(any(cmd[0] == "grim" for cmd in self.desktop.calls))

    def test_layout_change_invalidates_pointer_and_focus_before_dispatch(self):
        for route, fields, code in (
            ("/mouse/click", {"target": POINT}, "visual_target_stale"),
            ("/keyboard/type", {"target": {"focused": True}, "text": "test"},
             "visual_focus_precondition_failed"),
        ):
            with self.subTest(route=route):
                state = self.data(self.client.get("/screenshot/"))["state"]
                self.desktop.monitors[1]["x"] += 1
                result = self.data(self.client.post(route, json={
                    "state_id": state["header"]["state_id"], **fields,
                }))["results"][0]
                self.assertFalse(result["dispatched"])
                self.assertEqual(result["error"]["code"], code)
                self.pointer_device.button.assert_not_called()
                self.submit.assert_not_called()

    def test_unsupported_batch_rejected_before_the_first_click(self):
        state = self.data(self.client.get("/screenshot/"))["state"]
        for action in (
            {"action": "type_text", "target": {"focused": True}, "text": "abc", "replace": True},
            {"action": "scroll_delta", "target": POINT, "delta_x": 10001, "delta_y": 1},
        ):
            with self.subTest(operation=action["action"]):
                response = self.client.post("/actions", json={
                    "state_id": state["header"]["state_id"],
                    "actions": [{"action": "click", "target": POINT}, action],
                })
                self.assertEqual(response.json()["error"]["code"], "unsupported_capability")
                self.pointer_device.button.assert_not_called()
                self.submit.assert_not_called()

    def test_keyboard_requires_the_same_focused_window(self):
        state = self.data(self.client.get("/screenshot/"))["state"]
        action = {
            "state_id": state["header"]["state_id"],
            "target": {"focused": True},
            "text": "synthetic text",
        }
        with patch.dict(self.desktop.active, monitor=4):
            result = self.data(self.client.post("/keyboard/type", json=action))["results"][0]
        self.assertFalse(result["dispatched"])
        self.assertEqual(result["error"]["code"], "visual_focus_precondition_failed")
        self.pointer_device.button.assert_not_called()
        self.submit.assert_not_called()
        result = self.data(self.client.post("/keyboard/type", json=action))["results"][0]
        self.assertTrue(result["dispatched"], result)
        self.assertEqual(self.submit.call_args.kwargs["stdin"], b"synthetic text")

    def test_workspace_switch_blocks_previously_observed_point(self):
        state = self.data(self.client.get("/screenshot/"))["state"]
        self.desktop.monitors[0]["activeWorkspace"]["id"] = 15
        response = self.client.post("/mouse/click", json={
            "state_id": state["header"]["state_id"], "target": POINT,
        })
        self.assertEqual(response.json()["error"]["code"], "unsupported_capability")
        self.pointer_device.button.assert_not_called()
        self.submit.assert_not_called()
        self.assertEqual(self.client.get("/health/ready").status_code, 503)

    def test_workspace_switch_during_capture_discards_pixels(self):
        def switch():
            self.desktop.monitors[0]["activeWorkspace"]["id"] = 15

        self.desktop.on_capture = switch
        response = self.client.get("/screenshot/")
        self.assertEqual(response.json()["error"]["code"], "capture_unavailable")
        self.assertNotIn("data", response.json())
        self.pointer_device.button.assert_not_called()
        self.submit.assert_not_called()


class HyprlandGestureTests(HyprlandRouteFixture):
    end = {"point": {"space": "capture_px", "x": 18, "y": 14}}

    def setUp(self):
        super().setUp()
        self.pointer_device.move.side_effect = self.move

    def move(self, dx, dy, deadline):
        self.desktop.cursor["x"] += dx
        self.desktop.cursor["y"] += dy

    def submit_actions(self, *actions):
        header = self.data(self.client.get("/screenshot/"))["state"]["header"]
        return self.data(self.client.post("/actions", json={
            "state_id": header["state_id"], "actions": list(actions),
        }))["results"]

    def assert_balanced_button(self):
        self.assertEqual([c.args[:2] for c in self.pointer_device.button.call_args_list],
                         [("left", True), ("left", False)])
        self.pointer_device.close.assert_called_once()
        self.assertTrue(self.data(self.client.get("/health/ready"))["ready"])

    def test_drag_steps_and_final_position(self):
        result, = self.submit_actions({
            "action": "drag", "from": POINT, "to": self.end, "duration_ms": 0, "steps": 4,
        })
        self.assertTrue(result["dispatched"], result)
        self.assertNotIn("error", result)
        self.assertEqual(self.desktop.cursor, {"x": -22, "y": 24})
        self.assertEqual([c.args[:2] for c in self.pointer_device.move.call_args_list], [(2, 1)] * 4)
        self.assert_balanced_button()

    def test_batch_keeps_button_held_until_matching_release(self):
        results = self.submit_actions(
            {"action": "mouse_down", "target": POINT},
            {"action": "move_pointer", "target": self.end},
            {"action": "mouse_up"},
        )
        self.assertEqual(len(results), 3, results)
        self.assertTrue(all(r["dispatched"] and "error" not in r for r in results), results)
        self.assertEqual([c[0] for c in self.pointer_device.method_calls],
                         ["button", "move", "button", "close"])
        self.assert_balanced_button()

    def test_button_cannot_remain_down_across_requests(self):
        header = self.data(self.client.get("/screenshot/"))["state"]["header"]
        response = self.client.post("/actions", json={
            "state_id": header["state_id"], "actions": [{"action": "mouse_down", "target": POINT}],
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_request")
        self.pointer_device.button.assert_not_called()

    def test_scope_loss_mid_drag_stops_motion_and_releases(self):
        def switch(dx, dy, deadline):
            self.move(dx, dy, deadline)
            self.desktop.monitors[0]["activeWorkspace"]["id"] = 99

        self.pointer_device.move.side_effect = switch
        result, = self.submit_actions({
            "action": "drag", "from": POINT, "to": self.end, "duration_ms": 0, "steps": 4,
        })
        self.assertEqual(result["execution"]["status"], "unknown")
        self.assertEqual(result["execution"]["native_error_category"], "hyprland_workspace_unavailable")
        self.assertIsNone(result["execution"]["system_pointer_moved"])
        self.assertEqual(result["cleanup"]["released_buttons"], ["left"])
        self.pointer_device.move.assert_called_once()
        self.desktop.monitors[0]["activeWorkspace"]["id"] = 13
        self.assert_balanced_button()

    def test_partial_drag_releases_before_any_successor_capture(self):
        self.pointer_device.move.side_effect = RuntimeError("interrupted")
        result, = self.submit_actions({
            "action": "drag", "from": POINT, "to": self.end, "duration_ms": 0, "steps": 4,
        })
        self.assertEqual(result["execution"]["status"], "unknown")
        self.assertEqual(result["cleanup"]["released_buttons"], ["left"])
        self.assertEqual(len([cmd for cmd in self.desktop.calls if cmd[0] == "grim"]), 1)
        self.assert_balanced_button()

    def test_hold_requires_focused_window_and_releases_key(self):
        result, = self.submit_actions({
            "action": "hold_key", "target": {"focused": True}, "key": "a", "duration_ms": 10,
        })
        self.assertTrue(result["dispatched"], result)
        self.assertNotIn("error", result)
        self.assertEqual([c.args[0] for c in self.keyboard_device.set_pressed.call_args_list], [True, False])
        self.keyboard_device.close.assert_called_once()
        self.submit.assert_not_called()
