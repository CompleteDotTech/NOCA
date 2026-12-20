# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Exercise the real physical-input authority with synthetic Wayland tools."""

import time
import unittest
from unittest.mock import ANY, Mock, call, patch

from computer_controller.contracts import actions
from computer_controller.contracts.adapters import (
    AdapterKeyboardRequest,
    AdapterPointerRequest,
    KeyboardOperation,
    PointerOperation,
)
from computer_controller.contracts.scalars import CoordinateSpace, IntPoint, MouseButton
from computer_controller.contracts.scheduler import PhysicalInputAcquire
from computer_controller.contracts.targets import CoordinatePoint, FocusedTarget, VisualPointTarget
from computer_controller.contracts.testing.visual_conformance import (
    build_visual_adapter_conformance_fixture,
)
from computer_controller.core.physical_input import (
    CancellationState,
    PhysicalInputAuthority,
    PhysicalInputCancelled,
)
from computer_controller.platforms.linux.wayland_tools import ToolError
from computer_controller.services.input_controller import (
    HyprlandInputExecutor,
    InputExecutionTrace,
)


class HyprlandInputTests(unittest.TestCase):
    def setUp(self):
        fixture = build_visual_adapter_conformance_fixture()
        self.authority = PhysicalInputAuthority()
        self.cancellation = CancellationState()
        self.deadline = time.monotonic_ns() + 5_000_000_000
        self.session = self.authority.acquire(
            PhysicalInputAcquire(
                contract_version=1, lease_id="lease_test",
                desktop_resource_key="desktop:test", owner_id="owner_test",
                absolute_deadline_monotonic_ns=self.deadline,
            ),
            cancellation=self.cancellation,
        )
        self.addCleanup(self.session.release)
        self.context = fixture.pointer.context.model_copy(update={
            "physical_input_token_id": self.session.token.token_id,
            "lease_id": "lease_test",
            "absolute_deadline_monotonic_ns": self.deadline,
            "provider": "linux-hyprland",
        })
        self.pointer_checks = list(fixture.pointer.preconditions)
        self.keyboard_checks = list(fixture.keyboard.preconditions)
        self.root_id = fixture.keyboard.expected_focus_root_id
        self.native = Mock()
        self.native.env = {"WAYLAND_DISPLAY": "wayland-test"}
        self.native.cursor_position.return_value = (10, 20)
        self.executor = HyprlandInputExecutor(self.native)
        self.trace = InputExecutionTrace()
        self.tool = self.enterContext(patch(
            "computer_controller.platforms.linux.wayland_tools.run_tool", autospec=True
        ))

        self.open_pointer = self.enterContext(patch(
            "computer_controller.platforms.linux.wayland_devices.VirtualPointer", autospec=True,
        ))
        self.open_keyboard = self.enterContext(patch(
            "computer_controller.platforms.linux.wayland_devices.VirtualKeyboard", autospec=True,
        ))
        self.virtual_pointer = self.open_pointer.return_value
        self.virtual_keyboard = self.open_keyboard.return_value

        def move(dx, dy, deadline):
            x, y = self.native.cursor_position.return_value
            self.native.cursor_position.return_value = x + dx, y + dy

        self.virtual_pointer.move.side_effect = move

    def drag(self, *, bind=True):
        if bind:
            self.executor.bind_preflight(
                self.context, 4, display_id="DP-2", points=((10, 20), (18, 12)),
            )
        self.pointer(PointerOperation.DRAG, bind=False, button=MouseButton.LEFT,
                     start_desktop_px=IntPoint(x=10, y=20), end_desktop_px=IntPoint(x=18, y=12),
                     steps=4, duration_ms=0)

    def assert_released(self):
        self.doCleanups()
        self.assertEqual(self.virtual_pointer.button.call_args_list, [
            call("left", True, self.deadline), call("left", False, ANY),
        ])
        self.virtual_pointer.close.assert_called_once()
        self.assertTrue(self.authority.status()["ready"])

    def pointer(self, operation=PointerOperation.CLICK, *, bind=True, **kwargs):
        if operation != PointerOperation.MOUSE_UP:
            kwargs.setdefault("end_desktop_px", IntPoint(x=10, y=20))
        if operation == PointerOperation.CLICK:
            kwargs.setdefault("click_count", 1)
            kwargs.setdefault("button", MouseButton.LEFT)
        request = AdapterPointerRequest(
            context=self.context, operation=operation, preconditions=self.pointer_checks,
            **kwargs,
        )
        if bind:
            self.executor.bind_preflight(self.context, 4, display_id="DP-2", points=((10, 20),))
        self.executor.dispatch_pointer(self.session, request, self.trace)

    def keyboard(self, operation=KeyboardOperation.TYPE_TEXT, *, bind=True, **kwargs):
        if operation in (KeyboardOperation.TYPE_TEXT, KeyboardOperation.KEY_PRESS):
            kwargs.setdefault("interval_ms", 0)
        request = AdapterKeyboardRequest(
            context=self.context, operation=operation, preconditions=self.keyboard_checks,
            expected_focus_root_id=self.root_id, **kwargs,
        )
        if bind:
            self.executor.bind_preflight(self.context, 4, "window", display_id="DP-2")
        self.executor.dispatch_keyboard(self.session, request, self.trace)

    def test_move_then_click_uses_relative_coordinates_and_readback(self):
        self.native.cursor_position.side_effect = [(25, -7), (10, 20)]
        self.pointer(button=MouseButton.RIGHT)
        self.assertEqual(self.virtual_pointer.method_calls, [
            call.move(-15, 27, self.deadline),
            call.button("right", True, self.deadline),
            call.button("right", False, ANY),
            call.close(),
        ])
        self.assertTrue(self.trace.system_pointer_moved)
        self.assertEqual(self.trace.final_cursor_position, (10, 20))
        self.assertTrue(self.trace.provider_accepted)
        self.assertFalse(self.session.held_input_inventory().buttons)

    def test_planning_detects_unsupported_commands_without_touching_desktop(self):
        target = VisualPointTarget(point=CoordinatePoint(space=CoordinateSpace.CAPTURE_PX, x=1, y=2))
        focus = FocusedTarget(focused=True)
        allowed = (
            actions.ClickAction(action="click", target=target),
            actions.MovePointerAction(action="move_pointer", target=target),
            actions.ScrollAction(action="scroll", target=target, direction=actions.ScrollDirection.UP, amount=2),
            actions.ScrollDeltaAction(action="scroll_delta", target=target, delta_x=40, delta_y=-60),
            actions.KeyPressAction(action="key_press", target=focus, key="left"),
            actions.TypeTextAction(action="type_text", target=focus, text="hello"),
            actions.HotkeyAction(action="hotkey", target=focus, keys=["control", "a"]),
            actions.DragAction(action="drag", from_=target, to=target),
            actions.MouseDownAction(action="mouse_down", target=target),
            actions.MouseUpAction(action="mouse_up"),
            actions.HoldKeyAction(action="hold_key", target=focus, key="a", duration_ms=5),
        )
        refused = (
            actions.ScrollDeltaAction(action="scroll_delta", target=target, delta_x=9999, delta_y=2),
            actions.HoldKeyAction(action="hold_key", target=focus, key="bad", duration_ms=5),
            actions.TypeTextAction(action="type_text", target=focus, text="x\x00"),
            actions.TypeTextAction(action="type_text", target=focus, text="x", replace=True),
            actions.KeyPressAction(action="key_press", target=focus, key="-s"),
            actions.HotkeyAction(action="hotkey", target=focus, keys=["a", "b"]),
        )
        for action in (*allowed, *refused):
            with self.subTest(command=action.action):
                self.assertEqual(self.executor.is_supported(action), action in allowed)
        self.assertFalse(self.native.mock_calls)
        self.tool.assert_not_called()

    def test_motion_miss_stops_without_a_second_move_or_click(self):
        self.native.cursor_position.side_effect = [(3, 15), (10, 19)]
        with self.assertRaises(RuntimeError):
            self.pointer()
        self.virtual_pointer.move.assert_called_once_with(7, 5, self.deadline)
        self.virtual_pointer.button.assert_not_called()
        self.assertIsNone(self.trace.provider_accepted)
        self.assertIsNone(self.trace.final_cursor_position)

    def test_move_only_verifies_final_position(self):
        self.native.cursor_position.side_effect = [(8, 20), (10, 20)]
        self.pointer(PointerOperation.MOVE, duration_ms=0)
        self.virtual_pointer.move.assert_called_once_with(2, 0, self.deadline)
        self.assertTrue(self.trace.provider_accepted)

    def test_recheck_between_clicks(self):
        self.native.cursor_position.side_effect = [(10, 20), (10, 20), (10, 22)]
        with self.assertRaises(RuntimeError):
            self.pointer(click_count=2)
        self.assertEqual(self.virtual_pointer.button.call_args_list, [
            call("left", True, self.deadline), call("left", False, ANY),
        ])

    def test_scroll_order_and_sign(self):
        self.pointer(PointerOperation.SCROLL, scroll_delta_x=8, scroll_delta_y=3)
        self.virtual_pointer.axis.assert_called_once_with(8, -3, self.deadline)

    def test_unowned_release_and_unsupported_scroll_never_reach_device(self):
        with self.assertRaises(RuntimeError):
            self.pointer(PointerOperation.MOUSE_UP, bind=False, button=MouseButton.LEFT)
        with self.assertRaises(ValueError):
            self.pointer(PointerOperation.SCROLL, scroll_delta_y=10_001)
        self.open_pointer.assert_not_called()
        self.assertFalse(self.trace.call_started)

    def test_drag_validates_both_endpoints_and_keeps_one_button_held(self):
        self.drag()
        self.assertEqual(self.native.check_target.call_args_list, [
            call(self.deadline, point=point, display_id="DP-2", expected_provider_generation=4)
            for point in ((10, 20), (18, 12))
        ])
        self.open_pointer.assert_called_once()
        self.assertEqual(self.virtual_pointer.method_calls, [
            call.button("left", True, self.deadline),
            *([call.move(2, -2, self.deadline)] * 4),
            call.button("left", False, ANY),
            call.close(),
        ])
        self.assertEqual(self.trace.final_cursor_position, (18, 12))
        self.assertTrue(self.trace.provider_accepted)
        self.assertFalse(self.session.held_input_inventory().buttons)

    def test_drag_rejects_substituted_start_or_end_before_moving(self):
        for points in (((10, 20),), ((11, 20), (18, 12)), ((10, 20), (16, 12))):
            self.executor.bind_preflight(self.context, 4, display_id="DP-2", points=points)
            with self.assertRaises(RuntimeError):
                self.drag(bind=False)
        self.open_pointer.assert_not_called()

    def test_drag_ends_on_unexpected_motion_without_retry(self):
        self.virtual_pointer.move.side_effect = None  # No movement at the compositor.
        with self.assertRaises(RuntimeError):
            self.drag()
        self.virtual_pointer.move.assert_called_once()
        self.assertIsNone(self.trace.final_cursor_position)
        self.assertIsNone(self.trace.provider_accepted)
        self.assert_released()

    def test_cancelled_drag_releases_via_input_authority(self):
        self.virtual_pointer.move.side_effect = lambda *args: self.cancellation.cancel()
        with self.assertRaises(PhysicalInputCancelled):
            self.drag()
        self.virtual_pointer.move.assert_called_once()
        self.assert_released()

    def test_ambiguous_press_is_released_without_replaying_it(self):
        self.virtual_pointer.button.side_effect = [RuntimeError("private"), None]
        with self.assertRaises(RuntimeError):
            self.pointer()
        self.assertEqual(self.trace.native_error_category, "native_submission_unknown")
        self.assert_released()

    def test_held_button_belongs_to_original_lease(self):
        self.pointer(PointerOperation.MOUSE_DOWN, button=MouseButton.LEFT)
        self.context = self.context.model_copy(update={"lease_id": "other_lease"})
        with self.assertRaises(RuntimeError):
            self.pointer(PointerOperation.MOUSE_UP, bind=False, button=MouseButton.LEFT)
        self.virtual_pointer.button.assert_called_once()
        self.assert_released()

    def test_held_button_cannot_be_carried_to_another_display_or_generation(self):
        self.pointer(PointerOperation.MOUSE_DOWN, button=MouseButton.LEFT)
        for display, generation in (("DP-1", 4), ("DP-2", 5)):
            self.executor.bind_preflight(
                self.context, generation, display_id=display, points=((10, 20),),
            )
            with self.assertRaisesRegex(RuntimeError, "scope changed"):
                self.pointer(PointerOperation.MOVE, duration_ms=0, bind=False)
        self.virtual_pointer.move.assert_not_called()
        self.assert_released()

    def test_long_held_move_polls_scope_before_the_end_of_the_wait(self):
        self.pointer(PointerOperation.MOUSE_DOWN, button=MouseButton.LEFT)
        self.native.cursor_position.side_effect = [(10, 20), RuntimeError("scope lost")]
        with patch("computer_controller.services.input_controller._sleep_until_with_checkpoints") as wait:
            start = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "scope lost"):
                self.pointer(PointerOperation.MOVE, duration_ms=10_000)
            self.assertLess(wait.call_args.args[1] - start, 1)
        self.virtual_pointer.move.assert_not_called()
        self.assert_released()

    def test_held_pointer_blocks_user_motion_between_actions(self):
        self.pointer(PointerOperation.MOUSE_DOWN, button=MouseButton.LEFT)
        self.native.cursor_position.return_value = (35, 22)
        with self.assertRaises(RuntimeError):
            self.pointer(PointerOperation.MOVE, duration_ms=0)
        self.virtual_pointer.move.assert_not_called()
        self.assert_released()

    def test_hold_key_uses_one_keymap_and_balanced_press(self):
        self.keyboard(KeyboardOperation.HOLD_KEY, key="control", duration_ms=1)
        self.open_keyboard.assert_called_once_with(self.native.env, "Control_L", self.deadline)
        self.assertEqual(self.virtual_keyboard.method_calls, [
            call.set_pressed(True, self.deadline), call.set_pressed(False, ANY), call.close(),
        ])
        self.assertFalse(self.session.held_input_inventory().modifier_keys_reverse_order)
        self.tool.assert_not_called()

    def test_focus_loss_during_hold_releases_before_new_input(self):
        self.native.check_target.side_effect = [None, RuntimeError("focus changed")]
        with self.assertRaises(RuntimeError):
            self.keyboard(KeyboardOperation.HOLD_KEY, key="left", duration_ms=1000)
        self.assertEqual(self.session.held_input_inventory().non_modifier_keys, ("left",))
        self.doCleanups()
        self.assertEqual(self.virtual_keyboard.method_calls, [
            call.set_pressed(True, self.deadline), call.set_pressed(False, ANY), call.close(),
        ])
        self.assertTrue(self.authority.status()["ready"])

    def test_cancellation_after_key_down_still_releases(self):
        def cancel(pressed, deadline):
            if pressed:
                self.cancellation.cancel()

        self.virtual_keyboard.set_pressed.side_effect = cancel
        with self.assertRaises(PhysicalInputCancelled):
            self.keyboard(KeyboardOperation.HOLD_KEY, key="a", duration_ms=1000)
        self.doCleanups()
        self.assertEqual(self.virtual_keyboard.method_calls, [
            call.set_pressed(True, self.deadline), call.set_pressed(False, ANY), call.close(),
        ])

    def test_failed_focus_check_closes_keyboard_without_press(self):
        self.native.check_target.side_effect = RuntimeError("lost focus")
        with self.assertRaises(RuntimeError):
            self.keyboard(KeyboardOperation.HOLD_KEY, key="a", duration_ms=100)
        self.virtual_keyboard.set_pressed.assert_not_called()
        self.virtual_keyboard.close.assert_called_once()

    def test_preflight_bound_to_request_coordinates_and_kind(self):
        for update in ({"lease_id": "lease_old"}, {"physical_input_token_id": "stale"},
                       {"action_index": 2}):
            self.executor.bind_preflight(
                self.context.model_copy(update=update), 4, display_id="DP-2", points=((10, 20),)
            )
            with self.assertRaises(RuntimeError):
                self.pointer(bind=False)
        with self.assertRaises(RuntimeError):
            self.pointer(end_desktop_px=IntPoint(x=11, y=20))
        self.executor.bind_preflight(self.context, 4, display_id="DP-2", points=((10, 20),))
        with self.assertRaises(RuntimeError):
            self.keyboard(bind=False, text="test")
        self.context = self.context.model_copy(update={"physical_input_token_id": "foreign"})
        with self.assertRaises(RuntimeError):
            self.pointer()
        self.tool.assert_not_called()

    def test_generation_change_and_lost_focus_stop_input(self):
        self.native.cursor_position.side_effect = RuntimeError("generation changed")
        with self.assertRaises(RuntimeError):
            self.pointer()
        self.native.cursor_position.assert_called_once_with(
            self.deadline, expected_provider_generation=4, for_motion=True,
        )
        self.native.check_target.side_effect = RuntimeError("lost focus")
        with self.assertRaises(RuntimeError):
            self.keyboard(text="test")
        self.tool.assert_not_called()

    def test_unicode_stdin_only_and_one_use_preflight(self):
        text = "-M ctrl café 🐍"
        self.keyboard(text=text)
        self.tool.assert_called_once_with(("wtype", "-"), self.deadline, env=self.native.env, stdin=text.encode())
        self.native.check_target.assert_called_once_with(
            self.deadline, display_id="DP-2", focus="window", expected_provider_generation=4,
        )
        self.assertNotIn(text, repr(vars(self.trace)))
        self.assertTrue(self.trace.provider_accepted)
        with self.assertRaises(RuntimeError):
            self.keyboard(bind=False, text=text)
        self.tool.assert_called_once()

    def test_hotkey_balances_modifiers(self):
        self.keyboard(KeyboardOperation.HOTKEY, keys=["control", "shift", "a"])
        self.tool.assert_called_once_with(
            ("wtype", "-s", "25", "-M", "ctrl", "-M", "shift", "-k", "a", "-m", "shift", "-m", "ctrl"),
            self.deadline, env=self.native.env, stdin=None,
        )
        self.assertFalse(self.session.held_input_inventory().modifier_keys_reverse_order)

    def test_text_stops_if_tab_changed_focus(self):
        self.native.check_target.side_effect = [None, RuntimeError("focus changed")]
        with self.assertRaises(RuntimeError):
            self.keyboard(text="first\tsecond")
        self.tool.assert_called_once_with(
            ("wtype", "-"), self.deadline, env=self.native.env, stdin=b"first\t",
        )
        self.assertIsNone(self.trace.provider_accepted)

    def test_unmapped_input_is_refused(self):
        for operation, args in (
            (KeyboardOperation.KEY_PRESS, {"key": "-s", "presses": 1}),
            (KeyboardOperation.HOTKEY, {"keys": ["ctrl", "control", "x"]}),
            (KeyboardOperation.HOTKEY, {"keys": ["h", "x"]}),
            (KeyboardOperation.HOLD_KEY, {"key": "unknown", "duration_ms": 10}),
            (KeyboardOperation.PASTE, {}),
            (KeyboardOperation.TYPE_TEXT, {"text": "x" * 50 + "\x00"}),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                self.keyboard(operation, **args)
        self.tool.assert_not_called()
        self.assertFalse(self.trace.call_started)

    def test_cancellation_between_presses(self):
        self.tool.side_effect = lambda *a, **kw: self.cancellation.cancel()
        with self.assertRaises(PhysicalInputCancelled):
            self.keyboard(KeyboardOperation.KEY_PRESS, key="enter", presses=2)
        self.tool.assert_called_once_with(("wtype", "-s", "25", "-k", "Return"), self.deadline, env=self.native.env, stdin=None)
        self.assertIsNone(self.trace.provider_accepted)

    def test_tool_failure_is_uncertain_and_not_retried(self):
        self.tool.side_effect = ToolError("private tool output")
        with self.assertRaises(RuntimeError) as exc:
            self.keyboard(text="test")
        self.assertNotIn("private", str(exc.exception) + repr(vars(self.trace)))
        self.tool.assert_called_once()
        self.assertEqual(self.trace.native_error_category, "native_submission_unknown")
        self.assertIsNone(self.trace.emitted_events[0].submitted)
        self.assertFalse(self.trace.call_returned)
        self.assertIsNone(self.trace.provider_accepted)
