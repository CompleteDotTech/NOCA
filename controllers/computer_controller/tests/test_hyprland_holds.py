# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Exercise bounded holds through independent authenticated HTTP requests."""

import os
import time
from pathlib import Path
from threading import Event
from unittest.mock import patch

from computer_controller.tests.test_hyprland_routes import POINT, HyprlandRouteFixture


BUTTON = {"action": "mouse_down", "target": POINT, "button": "left"}
KEY = {"action": "hold_key", "target": {"focused": True}, "key": "a"}


class HyprlandHoldTests(HyprlandRouteFixture):
    def capture(self):
        return self.data(self.client.get("/screenshot/"))["state"]["header"]["state_id"]

    def start(self, hold, *, state_id=None, **options):
        body = {"state_id": state_id or self.capture(), "hold": hold, **options}
        data = self.data(self.client.post("/holds/start", json=body))
        self.assertEqual(data["status"], "holding", data)
        self.assertGreater(data["remaining_ms"], 0)
        self.assertLessEqual(data["remaining_ms"], options.get("timeout_ms", 2000))
        self.assertRegex(data["hold_id"], r"^hold_[A-Za-z0-9_-]{32}$")
        return {"hold_id": data["hold_id"]}

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["error"]["code"], code)
        self.assertNotIn("data", response.json())

    def assert_button_events(self, *states):
        events = [c.args[:2] for c in self.pointer_device.button.call_args_list]
        self.assertEqual(events, [("left", state) for state in states])

    def assert_key_events(self, *states):
        events = [c.args[0] for c in self.keyboard_device.set_pressed.call_args_list]
        self.assertEqual(events, list(states))

    def test_release_completes_original_button_transaction_once(self):
        body = {"state_id": self.capture(), "hold": BUTTON}
        release = self.start(**body)
        self.assert_button_events(True)
        self.pointer_device.close.assert_not_called()
        self.assert_error(self.client.post("/holds/start", json=body), 409, "resource_conflict")
        self.assert_button_events(True)
        results = self.data(self.client.post("/holds/release", json=release))["results"]
        self.assertEqual([r["action"] for r in results], ["click"])
        self.assertTrue(all(r["dispatched"] and "error" not in r for r in results), results)
        self.assert_button_events(True, False)
        self.pointer_device.close.assert_called_once()
        self.assert_error(self.client.post("/holds/release", json=release), 400, "invalid_target")
        self.assert_error(self.client.post("/holds/start", json=body), 409, "state_stale")
        self.assert_button_events(True, False)
        new = self.start(KEY)
        self.assertNotEqual(release, new)
        self.assert_error(self.client.post("/holds/release", json=release), 400, "invalid_target")
        self.assert_key_events(True)
        self.data(self.client.post("/holds/release", json=new))
        self.assert_key_events(True, False)

    def test_key_hold_requires_both_same_principal_and_visual_action_scope(self):
        tokens = Path(os.environ["NOCA_SERVICE_AUTH_TOKEN_FILE"])
        tokens.write_text(tokens.read_text() + "other\tcomputer.act.visual\n")
        body = {"state_id": self.capture(), "hold": KEY}
        for token, status, code in (
            ("invalid", 401, "invalid_bearer"),
            ("observer", 403, "scope_required"),
            ("other", 404, "state_not_found"),
        ):
            with self.subTest(token=token):
                response = self.client.post("/holds/start", json=body,
                                            headers={"Authorization": f"Bearer {token}"})
                self.assert_error(response, status, code)
                self.assert_key_events()
        release = self.start(KEY)
        for token, status, code in (
            ("invalid", 401, "invalid_bearer"),
            ("observer", 403, "scope_required"),
            ("other", 400, "invalid_target"),
        ):
            with self.subTest(token=token):
                response = self.client.post("/holds/release", json=release,
                                            headers={"Authorization": f"Bearer {token}"})
                self.assert_error(response, status, code)
                self.assertNotIn(release["hold_id"], response.text)
                self.assert_key_events(True)
        result, = self.data(self.client.post("/holds/release", json=release))["results"]
        self.assertTrue(result["dispatched"], result)
        self.assertNotIn("error", result)
        self.assert_key_events(True, False)
        self.keyboard_device.close.assert_called_once()

    def test_timeout_releases_without_owner_and_invalidates_handle(self):
        closed = Event()
        self.pointer_device.close.side_effect = closed.set
        release = self.start(BUTTON, timeout_ms=300)
        self.assert_button_events(True)
        self.assertTrue(closed.wait(2), "button remained held past timeout")
        self.assert_button_events(True, False)
        self.assert_error(self.client.post("/holds/release", json=release), 400, "invalid_target")
        self.assert_button_events(True, False)

    def test_native_acknowledgement_uses_the_hold_deadline(self):
        # Simulate a late acknowledgement after the press has taken effect.
        # A handle must not grant an additional full interval in that case.
        budgets = []

        def late_ack(button, pressed, deadline):
            if pressed:
                budgets.append(deadline - time.monotonic_ns())
                time.sleep(0.13)

        self.pointer_device.button.side_effect = late_ack
        result = self.data(self.client.post("/holds/start", json={
            "state_id": self.capture(), "hold": BUTTON, "timeout_ms": 100,
        }))
        self.assertNotIn("hold_id", result)
        self.assertEqual(len(budgets), 1)
        self.assertLessEqual(budgets[0], 100_000_000)
        self.assert_button_events(True, False)

    def test_disconnect_before_acknowledgement_cancels_and_releases(self):
        pressed = Event()

        def delayed_press(button, down, deadline):
            if down:
                pressed.set()
                time.sleep(0.12)

        async def disconnected():
            return pressed.is_set()

        self.pointer_device.button.side_effect = delayed_press
        state_id = self.capture()
        with patch("starlette.requests.Request.is_disconnected", side_effect=disconnected):
            response = self.client.post("/holds/start", json={
                "state_id": state_id, "hold": BUTTON, "timeout_ms": 5000,
            })
        self.assertNotIn("hold_id", response.text)
        self.assert_button_events(True, False)
        self.pointer_device.close.assert_called_once()

    def test_other_mutations_cannot_use_the_desktop_while_a_key_is_held(self):
        state_id = self.capture()
        release = self.start(KEY, state_id=state_id, timeout_ms=5000)
        response = self.client.post("/mouse/click", json={
            "state_id": state_id, "target": POINT, "deadline_ms": 150,
        })
        self.assert_error(response, 504, "deadline_exceeded")
        self.assert_button_events()
        self.assert_key_events(True)
        self.data(self.client.post("/holds/release", json=release))
        self.assert_key_events(True, False)

    def test_cursor_drift_releases_without_restoring_pointer(self):
        closed = Event()
        self.pointer_device.close.side_effect = closed.set
        self.start(BUTTON, timeout_ms=5000)
        self.desktop.cursor["x"] += 1
        self.assertTrue(closed.wait(2), "button survived cursor drift")
        self.assert_button_events(True, False)
        self.pointer_device.move.assert_not_called()

    def test_layout_change_releases_even_if_held_display_did_not_move(self):
        closed = Event()
        self.pointer_device.close.side_effect = closed.set
        self.start(BUTTON, timeout_ms=5000)
        self.desktop.monitors[1]["x"] += 1
        self.assertTrue(closed.wait(2), "button survived layout generation change")
        self.assert_button_events(True, False)

    def test_focus_loss_releases_key(self):
        closed = Event()
        self.keyboard_device.close.side_effect = closed.set
        self.start(KEY, timeout_ms=5000)
        self.desktop.active["stableId"] = "ff2"
        self.assertTrue(closed.wait(2), "key survived a focus change")
        self.assert_key_events(True, False)

    def test_failed_focus_preflight_never_issues_a_handle_or_blocks_next_start(self):
        body = {"state_id": self.capture(), "hold": KEY}
        self.desktop.active["stableId"] = "ff2"
        data = self.data(self.client.post("/holds/start", json=body))
        self.assertNotIn("hold_id", data)
        result, = data["results"]
        self.assertFalse(result["dispatched"])
        self.assertEqual(result["error"]["code"], "visual_focus_precondition_failed")
        self.assert_key_events()
        release = self.start(KEY)
        self.data(self.client.post("/holds/release", json=release))
        self.assert_key_events(True, False)

    def test_service_shutdown_releases_active_hold(self):
        # Register before opening the fixture's lazy client so lifespan teardown
        # runs first and these checks still see the mocked Wayland device.
        self.addCleanup(self.keyboard_device.close.assert_called_once)
        self.addCleanup(self.assert_key_events, True, False)
        self.start(KEY, timeout_ms=5000)
        self.assert_key_events(True)

    def test_rejects_unbounded_or_unrelated_actions_without_input(self):
        body = {"state_id": self.capture(), "hold": BUTTON}
        for invalid in (
            {"timeout_ms": 99}, {"timeout_ms": 5001}, {"timeout_ms": "100"},
            {"hold": {**BUTTON, "action": "click"}},
            {"hold": {**KEY, "duration_ms": 5001}},
        ):
            with self.subTest(invalid=invalid):
                response = self.client.post("/holds/start", json={**body, **invalid})
                self.assert_error(response, 422, "validation_error")
        self.assert_button_events()
        self.assert_key_events()

    def test_no_fallback_to_other_input_providers(self):
        with patch("platform.system", return_value="unsupported"):
            response = self.client.post("/holds/start", json={"state_id": "state_test", "hold": KEY})
        self.assert_error(response, 422, "unsupported_capability")
        self.assert_key_events()
