# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0

"""Observe explicitly permitted, visible Hyprland workspaces by output."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from io import BytesIO
from types import MappingProxyType
from typing import Mapping

from PIL import Image

from computer_controller.contracts.scalars import RootKind
from computer_controller.core.resource_keys import display_resource_key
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

# This internal selector cannot match a configured physical connector.
COMBINED_DISPLAY = "@desktop"
DESKTOP_SURFACE = "hyprland:desktop"
_MAX_PIXELS = 67_108_864
_MAX_BYTES = 64 << 20


class HyprlandUnavailable(LinuxNativeError):
    def __init__(self, reason: str):
        super().__init__("the Hyprland visual backend is unavailable")
        self.reason = reason


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate output")
    return values


def _targets(env: Mapping[str, str]) -> dict[str, frozenset[int]]:
    """Parse the entire allowlist or disable the provider. Keep configured order."""
    if "NOCA_HYPRLAND_TARGETS" in env:
        if "NOCA_HYPRLAND_OUTPUT" in env or "NOCA_HYPRLAND_WORKSPACE" in env:
            return {}
        value = env["NOCA_HYPRLAND_TARGETS"]
        if not isinstance(value, str) or len(value) > 65_536:
            return {}
        try:
            raw = json.loads(value, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            return {}
    else:
        output = env.get("NOCA_HYPRLAND_OUTPUT")
        workspace = env.get("NOCA_HYPRLAND_WORKSPACE")
        if not isinstance(output, str) or not isinstance(workspace, str):
            return {}
        if not re.fullmatch("[1-9][0-9]{0,9}", workspace):
            return {}
        raw = {output: [int(workspace)]}
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 64:
        return {}
    targets = {}
    for name, ids in raw.items():
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", name)
            or not isinstance(ids, list) or not 1 <= len(ids) <= 256
            or any(type(w) is not int or not 0 < w < 2**31 for w in ids)
            or len(set(ids)) != len(ids)
        ):
            return {}
        try:
            display_resource_key(f"hyprland:display:{name}")
        except ValueError:
            return {}
        targets[name] = frozenset(ids)
    return targets


def _integer(value: object) -> int:
    if type(value) is not int or abs(value) > 2**31 - 1:
        raise HyprlandUnavailable("invalid_hyprctl_response")
    return value


@dataclass(frozen=True)
class _Output:
    monitor: int
    workspace: int
    display: NativeDisplay
    focused: bool


def _union(outputs: tuple[_Output, ...]) -> NativeRect:
    rects = [o.display.bounds for o in outputs]
    left = min(r.x for r in rects)
    top = min(r.y for r in rects)
    right = max(r.x + r.width for r in rects)
    bottom = max(r.y + r.height for r in rects)
    return NativeRect(left, top, right - left, bottom - top)


def _covered(outputs: tuple[_Output, ...], point: tuple[int, int]) -> bool:
    return any(o.display.bounds.contains(*point) for o in outputs)


def _path_covered(outputs: tuple[_Output, ...], start: tuple[int, int], end: tuple[int, int]) -> bool:
    # A straight drag between pixel centers can cross a gap even when both
    # endpoints belong to authorized displays. Coverage is constant between
    # rectangle edges. Check each crossing and the open intervals exactly,
    # independently of the number of native motion events.
    rects = [o.display.bounds for o in outputs]
    if any(r.contains(*start) and r.contains(*end) for r in rects):
        return True
    if not _covered(outputs, start) or not _covered(outputs, end):
        return False
    dx, dy = end[0] - start[0], end[1] - start[1]
    x, y = Fraction(2 * start[0] + 1, 2), Fraction(2 * start[1] + 1, 2)
    crossings = {Fraction(1)}
    for r in rects:
        if dx:
            crossings.update(((r.x - x) / dx, (r.x + r.width - x) / dx))
        if dy:
            crossings.update(((r.y - y) / dy, (r.y + r.height - y) / dy))
    previous = Fraction(0)
    for t in sorted(c for c in crossings if 0 < c <= 1):
        for sample in ((previous + t) / 2, t):
            point = math.floor(x + sample * dx), math.floor(y + sample * dy)
            if not _covered(outputs, point):
                return False
        previous = t
    return True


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
    if min(w, h) <= 0 or w * h > _MAX_PIXELS:
        raise HyprlandUnavailable("invalid_output_geometry")
    return NativeRect(_integer(m["x"]), _integer(m["y"]), w, h)


def _output(m: dict, workspaces: frozenset[int], monitors: list, *, primary: bool) -> _Output | None:
    if m["disabled"] is not False or m["dpmsStatus"] is not True or m["mirrorOf"] != "none":
        return None
    workspace = _integer(m["activeWorkspace"].get("id", 0))
    special = m["specialWorkspace"]
    if workspace not in workspaces or special.get("id") or special["name"] or special.get("address"):
        return None
    bounds = _bounds(m)
    for other in monitors:
        if other is m or other["disabled"] or not other["dpmsStatus"] or other["mirrorOf"] != "none":
            continue
        b = _bounds(other)
        if (
            b.x < bounds.x + bounds.width and bounds.x < b.x + b.width
            and b.y < bounds.y + bounds.height and bounds.y < b.y + b.height
        ):
            return None
    return _Output(
        _integer(m["id"]), workspace, NativeDisplay(m["name"], bounds, m["scale"], primary),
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
        for name in (
            "NOCA_HYPRLAND_OUTPUT", "NOCA_HYPRLAND_WORKSPACE",
            "NOCA_HYPRLAND_TARGETS", "WAYLAND_SOCKET",
        ):
            if name in source:
                session[name] = source[name]
        self._env = MappingProxyType(session)
        self._run = run_tool if runner is None else runner
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        self._scope = None
        self._generation = 0
        self._targets = _targets(self._env)

    @property
    def env(self) -> Mapping[str, str]:
        return self._env

    @property
    def default_display_id(self) -> str | None:
        return next(iter(self._targets), None)

    def _select(self, outputs: dict[str, _Output], display_id: str | None) -> tuple[_Output, ...]:
        if display_id == COMBINED_DISPLAY and len(outputs) >= 2:
            return tuple(outputs.values())
        # Never fall back to another monitor when the default leaves scope.
        name = self.default_display_id if display_id is None else display_id
        if name is None or name not in outputs:
            raise HyprlandUnavailable("display_not_found")
        return (outputs[name],)

    def _checkpoint(self, deadline: int) -> None:
        if self._closed:
            raise HyprlandUnavailable("backend_closed")
        if self._clock() >= deadline:
            raise HyprlandUnavailable("native_deadline_exceeded")

    @contextmanager
    def _locked_until(self, deadline: int):
        # A held input must be able to unwind even if another observer is
        # waiting on grim or the compositor while holding the provider lock.
        remaining = (deadline - self._clock()) / 1e9
        if remaining <= 0 or not self._lock.acquire(timeout=min(remaining, threading.TIMEOUT_MAX)):
            raise HyprlandUnavailable("native_deadline_exceeded")
        try:
            self._checkpoint(deadline)
            yield
        finally:
            self._lock.release()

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

    def _read(self, deadline: int) -> tuple[dict[str, _Output], tuple]:
        self._checkpoint(deadline)
        instance = self._env.get("HYPRLAND_INSTANCE_SIGNATURE")
        socket = self._env.get("WAYLAND_DISPLAY")
        if (
            _session_type(self._env) != "wayland" or not instance or not socket
            or self._env.get("WAYLAND_SOCKET") or not self._targets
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
        by_name = {m["name"]: m for m in monitors}
        monitor_ids = {_integer(m["id"]) for m in monitors}
        if len(by_name) != len(monitors) or len(monitor_ids) != len(monitors):
            raise HyprlandUnavailable("ambiguous_outputs")
        outputs = {}
        for name, workspaces in self._targets.items():
            if name not in by_name:
                continue
            output = _output(by_name[name], workspaces, monitors, primary=name == self.default_display_id)
            if output is not None:
                outputs[name] = output
        if not outputs:
            raise HyprlandUnavailable("hyprland_workspace_unavailable")
        # Never retain titles, serials or workspace names from other outputs.
        topology = tuple(sorted(
            (m["name"], m["id"], m["x"], m["y"], m["width"], m["height"],
             m["scale"], m["transform"], m["mirrorOf"], m["disabled"], m["dpmsStatus"])
            for m in monitors
        ))
        # Distinguish even two permitted workspaces on the very same monitor.
        # A focus change alone must not invalidate a pointer move across outputs.
        active = tuple((name, output.workspace) for name, output in outputs.items())
        return outputs, (matches[0]["pid"], topology, active)

    def _observe(self, deadline: int, expected: int | None = None) -> dict[str, _Output]:
        try:
            outputs, scope = self._read(deadline)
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
        return outputs

    def capabilities(self) -> NativeCapabilities:
        with self._lock:
            details = {
                "session_type": _session_type(self._env),
                "wayland_backend": "hyprland",
                "coordinate_unit": "logical_pixels",
                "desktop_origin": "compositor_layout",
                "scoped_display_ids": [],
            }
            reason = None
            try:
                details["scoped_display_ids"] = list(self._observe(self._clock() + 1_000_000_000))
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
        with self._locked_until(absolute_deadline_monotonic_ns):
            outputs = self._observe(absolute_deadline_monotonic_ns, expected_provider_generation)
            bounds = _union(tuple(outputs.values()))
            return NativeScreenGeometry(
                bounds, tuple(output.display for output in outputs.values()),
                OutputTransform(bounds.x, bounds.y, bounds.width, bounds.height),
            )

    def enumerate_roots_with_generation(
        self, *, absolute_deadline_monotonic_ns: int, include_transient: bool, pid: int | None,
    ) -> tuple[int, tuple[NativeRoot, ...]]:
        with self._locked_until(absolute_deadline_monotonic_ns):
            outputs = self._observe(absolute_deadline_monotonic_ns)
            if pid is not None:
                return self._generation, ()
            roots = tuple(NativeRoot(
                provider_identity=f"hyprland-output:{output.monitor}:{output.workspace}",
                surface_identity=f"hyprland:display:{name}",
                surface_id=None, kind=RootKind.DISPLAY, title=None, app_name=None,
                pid=None, process_generation=None, bounds=output.display.bounds,
                active=True, focused=False, visible=True, minimized=False, transient=False,
            ) for name, output in outputs.items())
            if len(outputs) >= 2:
                roots += (NativeRoot(
                    provider_identity=f"hyprland-desktop:{self._generation}",
                    surface_identity=DESKTOP_SURFACE,
                    surface_id=None, kind=RootKind.DESKTOP, title=None, app_name=None,
                    pid=None, process_generation=None, bounds=_union(tuple(outputs.values())),
                    active=True, focused=False, visible=True, minimized=False, transient=False,
                ),)
            return self._generation, roots

    def _cursor(self, deadline: int) -> tuple[int, int]:
        pos = self._query("cursorpos", deadline)
        return _integer(pos.get("x")), _integer(pos.get("y"))

    def cursor_position(
        self, absolute_deadline_monotonic_ns: int, *, expected_provider_generation: int | None = None,
        for_motion: bool = False,
    ) -> tuple[int, int]:
        with self._locked_until(absolute_deadline_monotonic_ns):
            outputs = self._observe(absolute_deadline_monotonic_ns, expected_provider_generation)
            position = self._cursor(absolute_deadline_monotonic_ns)
            # Relative movement needs a starting point even on another display.
            if not for_motion and not any(o.display.bounds.contains(*position) for o in outputs.values()):
                raise HyprlandUnavailable("cursor_outside_display")
            return position

    @staticmethod
    def window_surface_id(surface_identity: str) -> int | None:
        match = re.fullmatch(r"hyprland:window:([0-9a-f]{32})", surface_identity)
        return int(match[1], 16) if match else None

    def _focus(self, outputs: tuple[_Output, ...], deadline: int) -> NativeRoot | None:
        focused = [o for o in outputs if o.focused]
        if len(focused) != 1:
            return None
        output = focused[0]
        window = self._query("activewindow", deadline)
        if (
            not window or window.get("mapped") is not True or window.get("hidden") is not False
            or window.get("visible") is not True or window.get("suspended", False) is not False
            or window.get("acceptsInput") is not True or window.get("pinned", False) is not False
            or _integer(window.get("monitor")) != output.monitor
            or not isinstance(window.get("workspace"), dict)
            or _integer(window["workspace"].get("id", 0)) != output.workspace
        ):
            return None
        pid = _integer(window.get("pid"))
        stable = window.get("stableId", "")
        if pid <= 0 or not isinstance(stable, str) or not re.fullmatch(r"[0-9a-fA-F]{1,32}", stable):
            return None
        # Do not expose raw compositor addresses. A display can own keyboard
        # focus only while the same active client still belongs to this scope.
        value = f"{self._generation}:{output.monitor}:{output.workspace}:{pid}:{stable}"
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
        with self._locked_until(absolute_deadline_monotonic_ns):
            if points or expected_pid is not None or expected_process_generation is not None:
                raise HyprlandUnavailable("window_scope_unsupported")
            outputs = self._observe(absolute_deadline_monotonic_ns, expected_provider_generation)
            root = self._focus(tuple(outputs.values()), absolute_deadline_monotonic_ns)
            if root is None or root.surface_id != surface_id:
                return NativeWindowPreflight(None, None, None, ())
            return NativeWindowPreflight(root, surface_id, surface_id, ())

    def check_target(
        self, deadline_ns: int, *, display_id: str | None = None, point: tuple[int, int] | None = None,
        focus: str | None = None, expected_provider_generation: int | None = None,
    ) -> None:
        with self._locked_until(deadline_ns):
            outputs = self._select(self._observe(deadline_ns, expected_provider_generation), display_id)
            if point is not None and focus is None and _covered(outputs, point):
                return
            if focus is not None and point is None:
                current = self._focus(outputs, deadline_ns)
                if current is not None and focus_identity(current) == focus:
                    return
            raise HyprlandUnavailable("hyprland_target_changed")

    def check_path(
        self, deadline_ns: int, *, display_id: str, start: tuple[int, int], end: tuple[int, int],
        expected_provider_generation: int, waypoints: tuple[tuple[int, int], ...] = (),
    ) -> None:
        with self._locked_until(deadline_ns):
            outputs = self._select(self._observe(deadline_ns, expected_provider_generation), display_id)
            if not _path_covered(outputs, start, end):
                raise HyprlandUnavailable("hyprland_path_outside_target")
            # Rounding the actual motion steps can push a near-edge path into
            # a gap even when the requested straight segment was valid.
            if waypoints:
                for a, b in zip((start, *waypoints), (*waypoints, end)):
                    self._checkpoint(deadline_ns)
                    if not _path_covered(outputs, a, b):
                        raise HyprlandUnavailable("hyprland_path_outside_target")
            self._checkpoint(deadline_ns)

    def _grab(self, output: _Output, deadline: int) -> bytes:
        # Always name one authorized output. A global grab would also include
        # pixels from unconfigured monitors inside the bounding rectangle.
        self._checkpoint(deadline)
        try:
            return self._run(
                ("grim", "-c", "-s", "1", "-o", output.display.display_id, "-"),
                deadline, env=self._env, limit=_MAX_BYTES,
            )
        except ToolError:
            raise HyprlandUnavailable("grim_unavailable") from None

    @staticmethod
    def _encode(image: Image.Image, media_type: str) -> bytes:
        buffer = BytesIO()
        if media_type == "image/png":
            image.save(buffer, format="PNG")
        else:
            if image.mode != "RGB":
                image = image.convert("RGB")
            image.save(buffer, format="JPEG", quality=90)
        if buffer.tell() > _MAX_BYTES:
            raise HyprlandUnavailable("capture_too_large")
        return buffer.getvalue()

    def capture(
        self, *, absolute_deadline_monotonic_ns: int, media_type: str,
        display_id: str | None = None, surface_id: int | None = None,
        expected_provider_generation: int | None = None, expected_pid: int | None = None,
        expected_process_generation: int | None = None,
    ) -> NativeCapture:
        if (display_id not in (None, COMBINED_DISPLAY) and display_id not in self._targets) or any(
            v is not None for v in (surface_id, expected_pid, expected_process_generation)
        ):
            raise HyprlandUnavailable("display_not_found")
        if media_type not in ("image/png", "image/jpeg"):
            raise HyprlandUnavailable("capture_media_type_unsupported")
        deadline = absolute_deadline_monotonic_ns
        with self._locked_until(deadline):
            outputs = self._select(self._observe(deadline, expected_provider_generation), display_id)
            bounds = _union(outputs)
            if max(bounds.width, bounds.height) > 1_000_000 or bounds.width * bounds.height > _MAX_PIXELS:
                raise HyprlandUnavailable("capture_too_large")
            combined = display_id == COMBINED_DISPLAY
            generation = self._generation
            focused = self._focus(outputs, deadline)
            # Per-output frames are sequential. Discard the whole result if
            # a workspace, focus or cursor moves between them.
            original_cursor = self._cursor(deadline) if combined else None
            self._checkpoint(deadline)
            canvas = Image.new("RGB", (bounds.width, bounds.height), "black") if combined else None
            try:
                for output in outputs:
                    data = self._grab(output, deadline)
                    area = output.display.bounds
                    with Image.open(BytesIO(data), formats=["PNG"]) as image:
                        if image.size != (area.width, area.height):
                            raise HyprlandUnavailable("capture_geometry_mismatch")
                        image.load()
                        if canvas is not None:
                            canvas.paste(image, (area.x - bounds.x, area.y - bounds.y))
                        elif media_type == "image/jpeg":
                            data = self._encode(image, media_type)
                    cursor = self._cursor(deadline)
                    after = self._select(self._observe(deadline, generation), display_id)
                    if (
                        after != outputs or self._focus(after, deadline) != focused
                        or (combined and cursor != original_cursor)
                    ):
                        raise HyprlandUnavailable("capture_target_changed")
                if canvas is not None:
                    data = self._encode(canvas, media_type)
            except (OSError, ValueError, Image.DecompressionBombError):
                raise HyprlandUnavailable("invalid_grim_image") from None
            self._checkpoint(deadline)
            return NativeCapture(
                image_bytes=data, media_type=media_type, bounds=bounds,
                scale=1.0 if combined else outputs[0].display.scale,
                display_id=None if combined else outputs[0].display.display_id,
                cursor_position=cursor if _covered(outputs, cursor) else None,
                captured_at=_timestamp(), focused_window=focused,
            )
