# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Exercise both ends of the virtual device wire format with a local socket pair."""

import os
import socket
import struct
import sys
import time
import unittest
from unittest.mock import Mock, patch

from computer_controller.platforms.linux.wayland_devices import VirtualKeyboard, VirtualPointer, input_available


def _event(target, opcode, body):
    return struct.pack("=II", target, ((8 + len(body)) << 16) | opcode) + body


def _global(name, interface):
    text = interface.encode() + b"\0"
    return _event(2, 0, struct.pack("=II", name, len(text)) + text
                  + bytes(-len(text) % 4) + struct.pack("=I", 2))


def _done(callback):
    return _event(callback, 0, struct.pack("=I", 100))


SEAT = _global(11, "wl_seat")
POINTER = _global(12, "zwlr_virtual_pointer_manager_v1")
KEYBOARD = _global(13, "zwp_virtual_keyboard_manager_v1")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux virtual input devices")
class WaylandDeviceTests(unittest.TestCase):
    def setUp(self):
        self.env = {"XDG_RUNTIME_DIR": "/test", "WAYLAND_DISPLAY": "wayland-unit"}
        self.deadline = time.monotonic_ns() + 3_000_000_000
        local, self.peer = socket.socketpair()
        self.addCleanup(self.peer.close)
        self.addCleanup(local.close)
        self.peer.settimeout(1)
        self.client = Mock(wraps=local)
        # Already connected. Fragment incoming events across header and body.
        self.client.connect.return_value = None
        self.client.recv.side_effect = lambda n: local.recv(min(n, 5))
        self.connect = self.enterContext(patch("socket.socket", return_value=self.client))

    def advertise(self, interface):
        delete_first_callback = _event(1, 1, struct.pack("=I", 3))
        self.peer.sendall(SEAT + interface + _done(3) + delete_first_callback + _done(7))

    def requests(self):
        # Read the submitted stream after device.close(). SCM_RIGHTS can
        # accompany any part of it, including a partial header.
        data = bytearray()
        keymaps = []
        while True:
            chunk, control, _, _ = self.peer.recvmsg(4096, socket.CMSG_SPACE(4))
            for level, kind, payload in control:
                fd, = struct.unpack("i", payload)
                with os.fdopen(fd, "rb") as keymap:
                    self.assertEqual((level, kind), (socket.SOL_SOCKET, socket.SCM_RIGHTS))
                    keymaps.append(keymap.read())
            if not chunk:
                break
            data.extend(chunk)
        messages = []
        while data:
            target, word = struct.unpack_from("=II", data)
            size = word >> 16
            self.assertTrue(8 <= size <= len(data))
            messages.append((target, word & 0xFFFF, data[8:size]))
            del data[:size]
        return messages, keymaps

    def test_readiness_only_reads_registry(self):
        self.peer.sendall(SEAT + POINTER + KEYBOARD + _done(3))
        self.assertTrue(input_available(self.env))
        self.client.close.assert_called_once()
        requests, keymaps = self.requests()
        self.assertEqual([(target, opcode) for target, opcode, _ in requests], [(1, 1), (1, 0)])
        self.assertFalse(keymaps)

    def test_readiness_requires_both_input_protocols(self):
        self.peer.sendall(SEAT + POINTER + _done(3))
        self.assertFalse(input_available(self.env))
        self.client.close.assert_called_once()

    def test_one_pointer_across_button_move_and_two_axis_frame(self):
        self.advertise(POINTER)
        self.peer.sendall(_done(8) + _done(9) + _done(10) + _done(11))
        pointer = VirtualPointer(self.env, self.deadline)
        pointer.button("middle", True, self.deadline)
        pointer.move(-43, 16, self.deadline)
        pointer.axis(3, -8, self.deadline)
        pointer.button("middle", False, self.deadline)
        pointer.close()
        self.client.connect.assert_called_once_with("/test/wayland-unit")
        messages, keymaps = self.requests()
        self.assertEqual(keymaps, [])
        self.assertEqual([(obj, op) for obj, op, _ in messages], [
            (1, 1), (1, 0), (2, 0), (2, 0), (5, 0), (1, 0),
            (6, 2), (6, 4), (1, 0), (6, 0), (6, 4), (1, 0),
            (6, 3), (6, 3), (6, 4), (1, 0), (6, 2), (6, 4), (1, 0),
        ])
        self.assertEqual(struct.unpack("=II", messages[4][2]), (4, 6))
        events = [struct.unpack("=ii", body[4:]) for obj, op, body in messages
                  if obj == 6 and op != 4]
        self.assertEqual(events, [
            (0x112, 1), (-43 * 256, 16 * 256), (0, -8 * 256), (1, 3 * 256), (0x112, 0),
        ])

    def test_keymap_by_descriptor_then_key_and_modifier_release(self):
        self.advertise(KEYBOARD)
        self.peer.sendall(_done(8) + _done(9) + _done(10))
        keyboard = VirtualKeyboard(self.env, "Control_L", self.deadline)
        keyboard.set_pressed(True, self.deadline)
        keyboard.set_pressed(False, self.deadline)
        keyboard.close()
        messages, keymaps = self.requests()
        self.assertEqual(len(keymaps), 1)
        self.assertIn(b"[ Control_L ]", keymaps[0])
        self.assertTrue(keymaps[0].endswith(b"\0"))
        events = [(op, body) for obj, op, body in messages if obj == 6]
        self.assertEqual([op for op, _ in events], [0, 1, 2, 1, 2])
        self.assertEqual(struct.unpack("=II", events[0][1]), (1, len(keymaps[0])))
        for index, state in ((1, 1), (3, 0)):
            self.assertEqual(struct.unpack("=II", events[index][1][4:]), (29, state))
            self.assertEqual(struct.unpack("=4I", events[index + 1][1]), (4 * state, 0, 0, 0))

    def test_expired_deadline_before_connect(self):
        with self.assertRaises(RuntimeError):
            VirtualPointer(self.env, 0)
        self.client.connect.assert_not_called()
        self.client.close.assert_called_once()

    def test_missing_or_unsafe_inputs_fail_before_connect(self):
        for change in ({"WAYLAND_DISPLAY": "../other"}, {"XDG_RUNTIME_DIR": ""},
                       {"WAYLAND_SOCKET": "11"}, {"WAYLAND_DISPLAY": ""}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                VirtualPointer(self.env | change, self.deadline)
        with self.assertRaises(RuntimeError):
            VirtualKeyboard(self.env, "a ] }; };", self.deadline)
        self.connect.assert_not_called()

    def test_ambiguous_seat(self):
        self.peer.sendall(SEAT + POINTER + _global(15, "wl_seat") + _done(3))
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            VirtualPointer(self.env, self.deadline)
        self.client.close.assert_called_once()

    def test_missing_interface(self):
        self.peer.sendall(SEAT + KEYBOARD + _done(3))
        with self.assertRaisesRegex(RuntimeError, "missing"):
            VirtualPointer(self.env, self.deadline)
        self.client.close.assert_called_once()

    def test_device_removal_and_invalid_values(self):
        self.advertise(POINTER)
        pointer = VirtualPointer(self.env, self.deadline)
        for operation, args in (
            (pointer.button, ("unknown", True)), (pointer.axis, (0, 0)),
            (pointer.axis, (0, -(1 << 23) - 1)), (pointer.move, (1 << 23, 0)),
            (pointer.button, ("left", 2)), (pointer.move, (False, 1)),
        ):
            with self.subTest(args=args), self.assertRaises(RuntimeError):
                operation(*args, self.deadline)
        self.assertEqual(self.client.sendall.call_count, 2)
        self.peer.sendall(_event(2, 1, struct.pack("=I", 12)))
        with self.assertRaisesRegex(RuntimeError, "removed"):
            pointer.move(0, 1, self.deadline)
        pointer.close()

    def test_protocol_error_hides_server_diagnostic_and_is_not_replayed(self):
        self.advertise(POINTER)
        pointer = VirtualPointer(self.env, self.deadline)
        self.peer.sendall(_event(1, 0, b"private!"))
        with self.assertRaises(RuntimeError) as failure:
            pointer.button("left", True, self.deadline)
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(self.client.sendall.call_count, 3)
        pointer.close()

    def test_failed_release_closes_connection_without_replaying_partial_message(self):
        self.advertise(POINTER)
        self.peer.sendall(_done(8))
        pointer = VirtualPointer(self.env, self.deadline)
        pointer.button("left", True, self.deadline)
        self.peer.sendall(_done(9)[:6])
        self.peer.shutdown(socket.SHUT_WR)
        with self.assertRaises(RuntimeError):
            pointer.button("left", False, self.deadline)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            pointer.button("left", False, self.deadline)
        self.client.close.assert_called_once()
        self.assertEqual(self.client.sendall.call_count, 4)

    def test_invalid_size_terminates_without_waiting_for_body(self):
        self.peer.sendall(struct.pack("=II", 2, 8192 << 16))
        with self.assertRaisesRegex(RuntimeError, "malformed"):
            VirtualPointer(self.env, self.deadline)
        self.client.close.assert_called_once()

    def test_silent_server(self):
        with self.assertRaises(RuntimeError):
            VirtualPointer(self.env, time.monotonic_ns() + 20_000_000)
        self.client.close.assert_called_once()

    def test_disconnected_peer(self):
        self.peer.shutdown(socket.SHUT_WR)
        with self.assertRaisesRegex(RuntimeError, "disconnected"):
            VirtualPointer(self.env, self.deadline)
        self.client.close.assert_called_once()
