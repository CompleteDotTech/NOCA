import threading
import unittest
from contextlib import closing
from functools import partial
from itertools import chain, repeat
from types import SimpleNamespace
from unittest import mock

from computer_controller.contracts.testing.controls import ManualCancellation, ManualClock
from computer_controller.platforms.linux import x11
from computer_controller.tests.test_coordinator import CoordinatorFixture


def repaint(x=0, y=0, width=800, height=600, damage=7):
    return SimpleNamespace(damage=damage, area=x11.NativeRect(x, y, width, height))


class LinuxRepaintTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock(0)
        self.cancellation = ManualCancellation()
        self.capture = mock.Mock()
        with mock.patch.object(x11.X11VisualNative, "_initialize") as initialize:
            initialize.return_value.capture_ready = True
            self.native = x11.X11VisualNative(
                env={"DISPLAY": ":test"}, display=self.capture, clock=self.clock.monotonic_ns
            )
        self.native._last_transform = x11.X11CoordinateTransform(0, 0, 800, 600)
        modules = self.enterContext(mock.patch.object(x11, "importlib"))
        self.open_display = modules.import_module.return_value.Display
        self.monitor = self.open_display.return_value
        screen = self.monitor.screen.return_value
        screen.width_in_pixels, screen.height_in_pixels = 800, 600
        screen.root.damage_create.return_value = 7
        self.events = [repaint()]  # Initial notification on subscription.
        self.monitor.pending_events.side_effect = lambda: len(self.events)
        self.monitor.next_event.side_effect = lambda: self.events.pop(0)
        self.poll = self.enterContext(mock.patch.object(x11, "select")).select
        self.poll.side_effect = self.advance

    def advance(self, _read, _write, _error, timeout):
        self.clock.advance_ns(round(timeout * 1_000_000_000))

    def finish_worker(self):
        worker = self.native._repaint
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())

    def wait_ms(self, *events, click=None, timeout_ms=1000, limit_ms=350):
        start = self.clock.monotonic_ns()
        deadline = start + timeout_ms * 1_000_000
        with closing(self.native.watch_repaint(deadline, click, limit_ms=limit_ms)) as watch:
            self.events.extend(events)
            watch.wait(self.cancellation)
        self.finish_worker()
        return (self.clock.monotonic_ns() - start) / 1_000_000

    def test_ignores_initial_and_unrelated_damage(self):
        self.events[:0] = [repaint(damage=99)] * 256
        self.assertEqual(self.wait_ms(repaint(damage=99)), 350)
        self.monitor.close.assert_called_once()

    def test_click_requires_target_and_app_repaint_in_root_coordinates(self):
        self.native._last_transform = x11.X11CoordinateTransform(-800, 0, 800, 600)
        click = (-700, 100)
        hit = repaint(95, 95, 10, 10)
        away = repaint(145, 95, 10, 10)
        for event in (hit, away):
            self.assertEqual(self.wait_ms(event, click=click), 350)
        for events in ((hit, away), (repaint(),)):
            self.assertTrue(20 <= self.wait_ms(*events, click=click) < 30)
        self.assertEqual(self.capture.mock_calls, [])

    def change_focus_after_dispatch(self):
        self.monitor.get_input_focus.side_effect = chain(
            [SimpleNamespace(focus=1)], repeat(SimpleNamespace(focus=2))
        )

    def test_focus_change_allows_dialog_to_paint(self):
        self.change_focus_after_dispatch()
        self.assertTrue(215 <= self.wait_ms(repaint()) < 225)

    def test_dialog_needs_quiet_after_last_paint(self):
        def late_paint(*args):
            self.advance(*args)
            if self.clock.monotonic_ns() >= 200_000_000:
                self.events.append(repaint())
                self.poll.side_effect = self.advance

        self.change_focus_after_dispatch()
        self.poll.side_effect = late_paint
        self.assertTrue(235 <= self.wait_ms(repaint()) < 255)

    def test_continuous_repaints_are_bounded(self):
        def animate(*args):
            self.advance(*args)
            self.events.append(repaint())

        self.poll.side_effect = animate
        self.assertEqual(self.wait_ms(repaint()), 350)

    def test_reserves_capture_time_and_respects_limit_and_cancellation(self):
        self.assertEqual(self.wait_ms(timeout_ms=380), 140)
        self.assertEqual(self.wait_ms(limit_ms=70), 70)
        self.cancellation.cancel()
        self.assertEqual(self.wait_ms(), 0)

    def test_skips_connection_when_disabled_short_on_time_or_unsupported(self):
        self.assertIsNone(self.native.watch_repaint(1_000_000_000, None, limit_ms=0))
        self.assertIsNone(self.native.watch_repaint(100_000_000, None, limit_ms=350))
        self.open_display.assert_not_called()
        self.monitor.has_extension.return_value = False
        self.assertIsNone(self.native.watch_repaint(1_000_000_000, None, limit_ms=350))
        self.finish_worker()
        self.monitor.damage_query_version.assert_not_called()

    def test_query_and_read_failures_discard_only_monitor(self):
        self.monitor.damage_query_version.side_effect = OSError()
        self.assertIsNone(self.native.watch_repaint(1_000_000_000, None, limit_ms=350))
        self.finish_worker()
        self.monitor.close.assert_called_once()
        self.monitor.damage_query_version.side_effect = None
        self.monitor.pending_events.side_effect = [0, OSError()]
        self.assertEqual(self.wait_ms(), 0)
        self.assertEqual(self.monitor.close.call_count, 2)
        self.capture.close.assert_not_called()
        self.poll.assert_not_called()

    def test_setup_counts_against_wait_and_reserves_capture_time(self):
        self.monitor.sync.side_effect = lambda: self.clock.advance_ms(30)
        self.assertEqual(self.wait_ms(limit_ms=70), 70)
        self.assertEqual(self.wait_ms(timeout_ms=180), 40)
        deadline = self.clock.monotonic_ns() + 140_000_000
        self.assertIsNone(self.native.watch_repaint(deadline, None, limit_ms=350))
        self.finish_worker()

    def test_stalled_setup_does_not_block_capture_or_token_release(self):
        self.check_stall(self.monitor.sync)
        self.monitor.pending_events.assert_not_called()

    def test_cancel_during_setup_discards_watch(self):
        self.monitor.sync.side_effect = self.cancellation.cancel
        watch = self.native.watch_repaint(
            1_000_000_000, None, self.cancellation, limit_ms=350
        )
        self.assertIsNone(watch)
        self.finish_worker()
        self.monitor.close.assert_called_once()
        self.poll.assert_not_called()

    def test_stalled_focus_query_does_not_block_capture_or_token_release(self):
        # Leave a full-screen update queued for the first post-input poll.
        self.monitor.pending_events.side_effect = [0, 1]
        self.check_stall(self.monitor.get_input_focus, after_calls=1)

    def test_stalled_close_does_not_block_capture_or_token_release(self):
        self.check_stall(self.monitor.close)

    def check_stall(self, method, *, after_calls=0):
        blocked = threading.Event()
        release = threading.Event()

        def stall():
            if method.call_count > after_calls:
                blocked.set()
                release.wait(timeout=2)
            return SimpleNamespace(focus=1)

        method.side_effect = stall
        fixture = CoordinatorFixture(
            visual_successor=True,
            watch_repaint=partial(self.native.watch_repaint, limit_ms=100),
        )
        try:
            fixture.coordinator.execute(fixture.plan, fixture.cancellation)
            self.assertTrue(blocked.wait(timeout=1))
            self.assertTrue(self.native._repaint.is_alive())
            self.assertEqual(len(fixture.successor_capture.calls), 1)
            dispatch = [call.method for call in fixture.adapter.calls]
            self.assertEqual(dispatch.count("dispatch_pointer"), 1)
            scheduler = [call.method for call in fixture.scheduler.calls]
            self.assertEqual(scheduler.count("release_physical_token"), 1)
            self.assertIsNone(self.native.watch_repaint(1_000_000_000, None, limit_ms=350))
            self.open_display.assert_called_once()
            self.assertEqual(self.capture.mock_calls, [])
        finally:
            release.set()
            self.finish_worker()
        self.monitor.close.assert_called_once()
