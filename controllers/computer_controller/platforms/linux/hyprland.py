# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Observe an explicitly selected, visible Hyprland workspace on one output."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from io import BytesIO
from types import MappingProxyType
from typing import Mapping

from PIL import Image

from computer_controller.contracts.scalars import RootKind
from .wayland_tools import ToolError, run_tool, session_environment
from .native import (
    LinuxNativeError,
    NativeCapabilities,
    NativeCapture,
    NativeDisplay,
    NativeRect,
    NativeRoot,
    NativeScreenGeometry,
    NativeWindowPreflight,
    OutputTransform,
    focus_identity,
    _session_type,
    _timestamp,
)


class HyprlandUnavailable(LinuxNativeError):
    def __init__(self, reason: str):
        super().__init__("the Hyprland visual backend is unavailable")
        self.reason = reason


def _integer(value: object) -> int:
    if type(value) is not int or abs(value) > 2**31 - 1:
        raise HyprlandUnavailable("invalid_hyprctl_response")
    return value


@dataclass(frozen=True)
class _Output:
    monitor: int
    display: NativeDisplay
    focused: bool


def _bounds(m: dict) -> NativeRect:
    # Mode dimensions precede the output transform. The origin, cursor and
    # window positions are already in compositor layout coordinates.
    w, h = _integer(m["width"]), _integer(m["height"])
    scale, transform = m["scale"], _integer(m["transform"])
    if (
        type(scale) not in (int, float) or not 0 < scale <= 1000
        or transform not in range(8) or min(w, h) <= 0
    ):
        raise HyprlandUnavailable("invalid_output_geometry")
    if transform % 2:
        w, h = h, w
    w, h = math.floor(w / scale + 0.5), math.floor(h / scale + 0.5)
    if min(w, h) <= 0 or w * h > 67_108_864:
        raise HyprlandUnavailable("invalid_output_geometry")
    return NativeRect(_integer(m["x"]), _integer(m["y"]), w, h)


def _output(m: dict, workspace: int, monitors: list) -> _Output:
    special = m["specialWorkspace"]
    if (
        m["disabled"] is not False or m["dpmsStatus"] is not True
        or m["mirrorOf"] != "none"
        or _integer(m["activeWorkspace"].get("id", 0)) != workspace
        or special.get("id") or special["name"] or special.get("address")
    ):
        raise HyprlandUnavailable("hyprland_workspace_unavailable")
    bounds = _bounds(m)
    for other in monitors:
        if other is m or other["disabled"] or not other["dpmsStatus"] or other["mirrorOf"] != "none":
            continue
        b = _bounds(other)
        if (
            b.x < bounds.x + bounds.width and bounds.x < b.x + b.width
            and b.y < bounds.y + bounds.height and bounds.y < b.y + b.height
        ):
            raise HyprlandUnavailable("overlapping_outputs")
    return _Output(
        _integer(m["id"]), NativeDisplay(m["name"], bounds, m["scale"], True),
        m["focused"] is True,
    )


class HyprlandVisualNative:
    """Keep capabilities and every operation bound to the same compositor."""

    provider = "linux-hyprland"
    capture_backend = "hyprland-grim"

    def __init__(
        self, env: Mapping[str, str] | None = None, *, runner=None, clock=time.monotonic_ns,
    ) -> None:
        source = os.environ if env is None else env
        session = session_environment(source)
        for name in ("NOCA_HYPRLAND_OUTPUT", "NOCA_HYPRLAND_WORKSPACE", "WAYLAND_SOCKET"):
            if name in source:
                session[name] = source[name]
        self._env = MappingProxyType(session)
        self._run = run_tool if runner is None else runner
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        self._scope = None
        self._generation = 0
        self._output = self._env.get("NOCA_HYPRLAND_OUTPUT", "")
        workspace = self._env.get("NOCA_HYPRLAND_WORKSPACE", "")
        self._workspace = int(workspace) if re.fullmatch("[1-9][0-9]{0,9}", workspace) else 0

    @property
    def env(self) -> Mapping[str, str]:
        return self._env

    def _checkpoint(self, deadline: int) -> None:
        if self._closed:
            raise HyprlandUnavailable("backend_closed")
        if self._clock() >= deadline:
            raise HyprlandUnavailable("native_deadline_exceeded")

    def _query(self, command: str, deadline: int) -> dict | list:
        self._checkpoint(deadline)
        try:
            raw = self._run(("hyprctl", "-j", command), deadline, env=self._env)
            self._checkpoint(deadline)
            data = json.loads(raw)
        except (ToolError, ValueError, RecursionError):
            raise HyprlandUnavailable("hyprctl_unavailable") from None
        if command in ("instances", "monitors"):
            if isinstance(data, list) and all(isinstance(row, dict) for row in data):
                return data
        elif isinstance(data, dict):
            return data
        raise HyprlandUnavailable("invalid_hyprctl_response")

    def _read(self, deadline: int) -> tuple[_Output, tuple]:
        self._checkpoint(deadline)
        instance = self._env.get("HYPRLAND_INSTANCE_SIGNATURE")
        socket = self._env.get("WAYLAND_DISPLAY")
        if (
            _session_type(self._env) != "wayland" or not instance or not socket
            or self._env.get("WAYLAND_SOCKET") or not 0 < self._workspace < 2**31
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", self._output)
        ):
            raise HyprlandUnavailable("hyprland_scope_not_configured")
        if not all(
            shutil.which(tool, path=self._env.get("PATH", os.defpath))
            for tool in ("grim", "hyprctl")
        ):
            raise HyprlandUnavailable("hyprland_tools_unavailable")
        matches = [
            row for row in self._query("instances", deadline)
            if row.get("instance") == instance and row.get("wl_socket") == socket
        ]
        if len(matches) != 1 or _integer(matches[0]["pid"]) <= 0:
            raise HyprlandUnavailable("hyprland_instance_mismatch")
        monitors = self._query("monitors", deadline)
        selected = [row for row in monitors if row.get("name") == self._output]
        if len(selected) != 1:
            raise HyprlandUnavailable("display_not_found")
        output = _output(selected[0], self._workspace, monitors)
        # Never retain titles, serials or workspace names from other outputs.
        topology = tuple(sorted(
            (m["name"], m["id"], m["x"], m["y"], m["width"], m["height"],
             m["scale"], m["transform"], m["mirrorOf"], m["disabled"], m["dpmsStatus"])
            for m in monitors
        ))
        return output, (matches[0]["pid"], topology)

    def _observe(self, deadline: int, expected: int | None = None) -> _Output:
        try:
            output, scope = self._read(deadline)
        except HyprlandUnavailable:
            self._scope = None
            raise
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            self._scope = None
            raise HyprlandUnavailable("invalid_hyprctl_response") from None
        # A previously observed loss of the workspace invalidates its states
        # even if it returns with exactly the same monitor layout.
        if scope != self._scope:
            self._generation += 1
            self._scope = scope
        if expected is not None and self._generation != expected:
            raise HyprlandUnavailable("provider_generation_changed")
        return output

    def capabilities(self) -> NativeCapabilities:
        with self._lock:
            details = {
                "session_type": _session_type(self._env),
                "wayland_backend": "hyprland",
                "coordinate_unit": "logical_pixels",
                "desktop_origin": "compositor_layout",
            }
            reason = None
            try:
                self._observe(self._clock() + 1_000_000_000)
                details["scoped_display_id"] = self._output
            except HyprlandUnavailable as exc:
                reason = exc.reason
                details["unavailable_reason"] = reason
            ready = reason is None
            return NativeCapabilities(
                session_type=details["session_type"], capture_ready=ready, geometry_ready=ready,
                roots_ready=ready, preflight_ready=ready,
                reason=reason, platform_details=details,
            )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._scope = None

    def provider_generation(self) -> int:
        with self._lock:
            self._observe(self._clock() + 1_000_000_000)
            return self._generation

    def screen_geometry(
        self, absolute_deadline_monotonic_ns: int, *, expected_provider_generation: int | None = None,
    ) -> NativeScreenGeometry:
        with self._lock:
            display = self._observe(absolute_deadline_monotonic_ns, expected_provider_generation).display
            b = display.bounds
            return NativeScreenGeometry(
                b, (display,), OutputTransform(b.x, b.y, b.width, b.height)
            )

    def enumerate_roots_with_generation(
        self, *, absolute_deadline_monotonic_ns: int, include_transient: bool, pid: int | None,
    ) -> tuple[int, tuple[NativeRoot, ...]]:
        with self._lock:
            output = self._observe(absolute_deadline_monotonic_ns)
            root = NativeRoot(
                provider_identity=f"hyprland-output:{output.monitor}:{self._workspace}",
                surface_identity=f"hyprland:display:{self._output}",
                surface_id=None, kind=RootKind.DISPLAY, title=None, app_name=None,
                pid=None, process_generation=None, bounds=output.display.bounds,
                active=True, focused=False, visible=True, minimized=False, transient=False,
            )
            return self._generation, (root,) if pid is None else ()

    def _cursor(self, deadline: int) -> tuple[int, int]:
        pos = self._query("cursorpos", deadline)
        return _integer(pos.get("x")), _integer(pos.get("y"))

    def cursor_position(
        self, absolute_deadline_monotonic_ns: int, *, expected_provider_generation: int | None = None,
        for_motion: bool = False,
    ) -> tuple[int, int]:
        with self._lock:
            output = self._observe(absolute_deadline_monotonic_ns, expected_provider_generation)
            position = self._cursor(absolute_deadline_monotonic_ns)
            # Relative movement needs a starting point even on another display.
            if not for_motion and not output.display.bounds.contains(*position):
                raise HyprlandUnavailable("cursor_outside_display")
            return position

    @staticmethod
    def window_surface_id(surface_identity: str) -> int | None:
        match = re.fullmatch(r"hyprland:window:([0-9a-f]{32})", surface_identity)
        return int(match[1], 16) if match else None

    def _focus(self, output: _Output, deadline: int) -> NativeRoot | None:
        if not output.focused:
            return None
        window = self._query("activewindow", deadline)
        if (
            not window or window.get("mapped") is not True or window.get("hidden") is not False
            or window.get("visible") is not True or window.get("suspended", False) is not False
            or window.get("acceptsInput") is not True or window.get("pinned", False) is not False
            or _integer(window.get("monitor")) != output.monitor
            or not isinstance(window.get("workspace"), dict)
            or _integer(window["workspace"].get("id", 0)) != self._workspace
        ):
            return None
        pid = _integer(window.get("pid"))
        stable = window.get("stableId", "")
        if pid <= 0 or not isinstance(stable, str) or not re.fullmatch(r"[0-9a-fA-F]{1,32}", stable):
            return None
        # Do not expose raw compositor addresses. A display can own keyboard
        # focus only while the same active client still belongs to this scope.
        value = f"{self._generation}:{output.monitor}:{pid}:{stable}"
        identity = hashlib.blake2s(value.encode(), digest_size=16).hexdigest()
        return NativeRoot(
            provider_identity=f"hyprland-active:{identity}",
            surface_identity=f"hyprland:window:{identity}", surface_id=int(identity, 16),
            kind=RootKind.WINDOW, title=None, app_name=None,
            pid=None, process_generation=None, bounds=output.display.bounds,
            active=True, focused=True, visible=True, minimized=False, transient=False,
        )

    def preflight_window(
        self, *, absolute_deadline_monotonic_ns: int, surface_id: int,
        points: tuple[tuple[int, int], ...], expected_provider_generation: int | None = None,
        expected_pid: int | None = None, expected_process_generation: int | None = None,
    ) -> NativeWindowPreflight:
        with self._lock:
            if points or expected_pid is not None or expected_process_generation is not None:
                raise HyprlandUnavailable("window_scope_unsupported")
            output = self._observe(absolute_deadline_monotonic_ns, expected_provider_generation)
            root = self._focus(output, absolute_deadline_monotonic_ns)
            if root is None or root.surface_id != surface_id:
                return NativeWindowPreflight(None, None, None, ())
            return NativeWindowPreflight(root, surface_id, surface_id, ())

    def check_target(
        self, deadline_ns: int, *, point: tuple[int, int] | None = None,
        focus: str | None = None, expected_provider_generation: int | None = None,
    ) -> None:
        with self._lock:
            output = self._observe(deadline_ns, expected_provider_generation)
            if point is not None and focus is None and output.display.bounds.contains(*point):
                return
            if focus is not None and point is None:
                current = self._focus(output, deadline_ns)
                if current is not None and focus_identity(current) == focus:
                    return
            raise HyprlandUnavailable("hyprland_target_changed")

    def capture(
        self, *, absolute_deadline_monotonic_ns: int, media_type: str,
        display_id: str | None = None, surface_id: int | None = None,
        expected_provider_generation: int | None = None, expected_pid: int | None = None,
        expected_process_generation: int | None = None,
    ) -> NativeCapture:
        if display_id not in (None, self._output) or any(
            v is not None for v in (surface_id, expected_pid, expected_process_generation)
        ):
            raise HyprlandUnavailable("display_not_found")
        if media_type not in ("image/png", "image/jpeg"):
            raise HyprlandUnavailable("capture_media_type_unsupported")
        deadline = absolute_deadline_monotonic_ns
        with self._lock:
            output = self._observe(deadline, expected_provider_generation)
            generation = self._generation
            focused = self._focus(output, deadline)
            try:
                data = self._run(
                    ("grim", "-c", "-s", "1", "-o", self._output, "-"),
                    deadline, env=self._env, limit=64 << 20,
                )
            except ToolError:
                raise HyprlandUnavailable("grim_unavailable") from None
            cursor = self._cursor(deadline)
            after = self._observe(deadline, generation)
            if after != output or self._focus(after, deadline) != focused:
                raise HyprlandUnavailable("capture_target_changed")
            bounds = output.display.bounds
            try:
                with Image.open(BytesIO(data), formats=["PNG"]) as image:
                    if image.size != (bounds.width, bounds.height):
                        raise HyprlandUnavailable("capture_geometry_mismatch")
                    image.load()
                    if media_type == "image/jpeg":
                        output_file = BytesIO()
                        image.convert("RGB").save(output_file, format="JPEG", quality=90)
                        data = output_file.getvalue()
            except (OSError, ValueError, Image.DecompressionBombError):
                raise HyprlandUnavailable("invalid_grim_image") from None
            self._checkpoint(deadline)
            return NativeCapture(
                image_bytes=data, media_type=media_type, bounds=bounds, scale=output.display.scale,
                display_id=self._output, cursor_position=cursor if bounds.contains(*cursor) else None,
                captured_at=_timestamp(),
                focused_window=focused,
            )
