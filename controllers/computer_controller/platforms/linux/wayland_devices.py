# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Wayland connections for pointer gestures and timed key holds.

Only the v1 requests needed by a virtual pointer or single-key keyboard are
bound. No client surfaces, physical input listeners or desktop-wide shortcuts
are registered. The physical-input session owns explicit release and cleanup.
"""

from __future__ import annotations

import os
import socket
import struct
import tempfile
import time
from collections.abc import Mapping


# Wayland messages consist of native-endian 32-bit words. The upper half of
# the second word is the message size including the two header words.
def _words(*values: int) -> bytes:
    return struct.pack(f"={len(values)}I", *values)


def _request(target: int, opcode: int, payload: bytes = b"") -> bytes:
    return _words(target, ((8 + len(payload)) << 16) | opcode) + payload


def _timestamp() -> int:
    return (time.monotonic_ns() // 1_000_000) & 0xFFFFFFFF


def _socket_path(env: Mapping[str, str]) -> str:
    display = env.get("WAYLAND_DISPLAY", "")
    directory = env.get("XDG_RUNTIME_DIR", "")
    if env.get("WAYLAND_SOCKET") or display in ("", ".", "..") or "\0" in display:
        raise RuntimeError("invalid Wayland session")
    if os.path.isabs(display):
        return display
    if "/" in display or not os.path.isabs(directory):
        raise RuntimeError("invalid Wayland socket path")
    return os.path.join(directory, display)


_SEAT = b"wl_seat"
_POINTER = b"zwlr_virtual_pointer_manager_v1"
_KEYBOARD = b"zwp_virtual_keyboard_manager_v1"


class _Connection:
    # Client IDs are allocated in order. wl_display=1, registry=2, sync=3,
    # seat=4, manager=5, virtual device=6. Later sync callbacks use 7 onward.
    _manager: bytes | None = None

    def __init__(self, env: Mapping[str, str], deadline_ns: int):
        path = _socket_path(env)
        self._globals: dict[int, bytes] = {}
        self._callback = 3
        self._closed = False
        try:
            self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self._timeout(deadline_ns)
                self._socket.connect(path)
                self._sync(_request(1, 1, _words(2)), deadline_ns)  # get_registry
                if self._manager is None:
                    return
                self._callback = 7
                self._sync(
                    self._bind(_SEAT, 4) + self._bind(self._manager, 5)
                    + _request(5, 0, _words(4, 6)), deadline_ns,
                )
            except BaseException:
                self.close()
                raise
        except (OSError, ValueError):
            raise RuntimeError("Wayland connection unavailable") from None

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._socket.close()

    def _timeout(self, deadline_ns: int) -> None:
        remaining = deadline_ns - time.monotonic_ns()
        if remaining <= 0:
            raise RuntimeError("Wayland device deadline expired")
        self._socket.settimeout(remaining / 1_000_000_000)

    def _read(self, count: int, deadline_ns: int) -> bytes:
        data = bytearray()
        while len(data) < count:
            self._timeout(deadline_ns)
            chunk = self._socket.recv(count - len(data))
            if not chunk:
                raise RuntimeError("Wayland device disconnected")
            data.extend(chunk)
        return bytes(data)

    def interface_id(self, interface: bytes) -> int:
        matches = [name for name, value in self._globals.items() if value == interface]
        if len(matches) != 1:
            raise RuntimeError("missing or ambiguous Wayland interface")
        return matches[0]

    def _bind(self, interface: bytes, object_id: int) -> bytes:
        size = len(interface) + 1
        string = interface.ljust((size + 3) & ~3, b"\0")
        return _request(2, 0, _words(self.interface_id(interface), size) + string + _words(1, object_id))

    def _global(self, body: bytes) -> None:
        name, length = struct.unpack_from("=II", body)
        if not 1 < length <= 256 or len(body) != 12 + ((length + 3) & ~3) or body[7 + length]:
            raise RuntimeError("malformed Wayland interface")
        interface = body[8:7 + length]
        wanted = (_SEAT, self._manager) if self._manager else (_SEAT, _KEYBOARD, _POINTER)
        if interface in wanted and body[-4:] != _words(0):
            self._globals[name] = interface

    def _sync(self, requests: bytes, deadline_ns: int, fd: int | None = None) -> None:
        if self._closed:
            raise RuntimeError("Wayland device is closed")
        # A sync callback acknowledges processing of the preceding requests,
        # without asserting that any particular application consumed the events.
        deadline_ns = min(deadline_ns, time.monotonic_ns() + 2_000_000_000)
        callback = self._callback
        self._callback += 1
        data = requests + _request(1, 0, _words(callback))
        try:
            self._timeout(deadline_ns)
            if fd is not None:
                sent = self._socket.sendmsg(
                    [data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", fd))],
                )
                if sent <= 0:
                    raise RuntimeError("Wayland keymap not submitted")
                data = data[sent:]
                self._timeout(deadline_ns)
            self._socket.sendall(data)
            for _ in range(1024):
                target, word = struct.unpack("=II", self._read(8, deadline_ns))
                size, opcode = word >> 16, word & 0xFFFF
                if not 8 <= size <= 4096 or size % 4:
                    raise RuntimeError("malformed Wayland event")
                body = self._read(size - 8, deadline_ns)
                if target == callback and opcode == 0 and len(body) == 4:
                    return
                if target == 1 and opcode == 0:  # wl_display.error
                    raise RuntimeError("Wayland device request failed")
                if target == 2 and opcode == 0 and callback == 3:
                    self._global(body)
                if target == 2 and opcode == 1:  # wl_registry.global_remove
                    name, = struct.unpack("=I", body)
                    if name in self._globals:
                        raise RuntimeError("Wayland device interface removed")
            raise RuntimeError("excessive Wayland events")
        except (OSError, struct.error, ValueError):
            self.close()
            raise RuntimeError("Wayland device communication failed") from None
        except RuntimeError:
            # A failed round trip may leave a partial frame. Never submit a
            # second request on it or recreate an already-held virtual device.
            self.close()
            raise


def input_available(env: Mapping[str, str]) -> bool:
    """Check the registry without binding devices or sending any input."""
    try:
        connection = _Connection(env, time.monotonic_ns() + 500_000_000)
        try:
            for interface in (_SEAT, _POINTER, _KEYBOARD):
                connection.interface_id(interface)
            return True
        finally:
            connection.close()
    except RuntimeError:
        return False


class VirtualPointer(_Connection):
    _manager = _POINTER
    _buttons = {"left": 0x110, "right": 0x111, "middle": 0x112}

    @staticmethod
    def _check_delta(dx: int, dy: int) -> None:
        if any(type(n) is not int or not -(1 << 23) <= n < 1 << 23 for n in (dx, dy)):
            raise RuntimeError("invalid Wayland pointer displacement")

    def move(self, dx: int, dy: int, deadline_ns: int) -> None:
        self._check_delta(dx, dy)
        # motion uses signed 24.8 fixed point. Each step ends with frame.
        motion = struct.pack("=Iii", _timestamp(), dx * 256, dy * 256)
        self._sync(_request(6, 0, motion) + _request(6, 4), deadline_ns)

    def axis(self, dx: int, dy: int, deadline_ns: int) -> None:
        self._check_delta(dx, dy)
        timestamp = _timestamp()
        # wl_pointer.axis vertical=0, horizontal=1. Both belong to one frame.
        axes = b"".join(
            _request(6, 3, struct.pack("=IIi", timestamp, axis, delta * 256))
            for axis, delta in enumerate((dy, dx)) if delta
        )
        if not axes:
            raise RuntimeError("invalid Wayland scroll")
        self._sync(axes + _request(6, 4), deadline_ns)

    def button(self, button: str, pressed: bool, deadline_ns: int) -> None:
        if button not in self._buttons or type(pressed) is not bool:
            raise RuntimeError("invalid Wayland button")
        event = _words(_timestamp(), self._buttons[button], int(pressed))
        self._sync(_request(6, 2, event) + _request(6, 4), deadline_ns)


# Fixed XKB names and matching evdev codes. Never insert user text in a keymap.
_KEYS = {
    **dict(zip("1234567890", range(2, 12))),
    **dict(zip("qwertyuiop", range(16, 26))),
    **dict(zip("asdfghjkl", range(30, 39))),
    **dict(zip("zxcvbnm", range(44, 51))),
    **{f"F{i}": 58 + i for i in range(1, 11)},
    "F11": 87, "F12": 88, "Escape": 1, "BackSpace": 14, "Tab": 15, "Return": 28,
    "Control_L": 29, "Shift_L": 42, "Alt_L": 56, "space": 57, "Caps_Lock": 58,
    "Num_Lock": 69, "Home": 102, "Up": 103, "Page_Up": 104, "Left": 105,
    "Right": 106, "End": 107, "Down": 108, "Page_Down": 109, "Insert": 110,
    "Delete": 111, "Super_L": 125,
}
_MODIFIERS = {
    "Shift_L": ("Shift", 1), "Control_L": ("Control", 4),
    "Alt_L": ("Mod1", 8), "Super_L": ("Mod4", 64),
}


class VirtualKeyboard(_Connection):
    _manager = _KEYBOARD

    def __init__(self, env: Mapping[str, str], key: str, deadline_ns: int):
        if type(key) is not str or key not in _KEYS:
            raise RuntimeError("unsupported Wayland key")
        self._code = _KEYS[key]
        modifier, self._mask = _MODIFIERS.get(key, ("", 0))
        mapping = f"modifier_map {modifier} {{ <KEY> }};" if modifier else ""
        # XKB keycodes are evdev codes plus eight. No external includes.
        keymap = f"""xkb_keymap {{
            xkb_keycodes {{ minimum=8; maximum=255; <KEY>={self._code + 8}; }};
            xkb_types {{ type "ONE_LEVEL" {{ modifiers=None; }}; }};
            xkb_compatibility {{}};
            xkb_symbols {{ key <KEY> {{ type="ONE_LEVEL", [ {key} ] }}; {mapping} }};
        }};\0""".encode("ascii")
        super().__init__(env, deadline_ns)
        try:
            # Some standalone Python builds lack memfd_create. TemporaryFile
            # provides an anonymous, mmap-capable descriptor on Linux.
            with tempfile.TemporaryFile(buffering=0) as file:
                if os.pwrite(file.fileno(), keymap, 0) != len(keymap):
                    raise RuntimeError("incomplete Wayland keymap")
                self._sync(_request(6, 0, _words(1, len(keymap))), deadline_ns, file.fileno())
        except BaseException as exc:
            self.close()
            if isinstance(exc, OSError):
                raise RuntimeError("Wayland keymap unavailable") from None
            raise

    def set_pressed(self, pressed: bool, deadline_ns: int) -> None:
        if type(pressed) is not bool:
            raise RuntimeError("invalid Wayland key state")
        event = _request(6, 1, _words(_timestamp(), self._code, int(pressed)))
        if self._mask:
            event += _request(6, 2, _words(self._mask if pressed else 0, 0, 0, 0))
        self._sync(event, deadline_ns)
