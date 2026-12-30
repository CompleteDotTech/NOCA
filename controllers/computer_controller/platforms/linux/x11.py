"""Linux X11 observation primitives without input-dispatch authority."""

from __future__ import annotations

import importlib
import os
import platform
import select
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from io import BytesIO
from typing import Callable, Mapping

from PIL import Image, ImageGrab

from computer_controller.contracts.protocols import Cancellation
from computer_controller.contracts.scalars import RootKind

from .native import (
    LinuxNativeError,
    NativeCapabilities,
    NativeCapture,
    NativeDisplay,
    NativePointHit,
    NativeRect,
    NativeRoot,
    NativeScreenGeometry,
    NativeWindowPreflight,
    OutputTransform as X11CoordinateTransform,
    _session_type,
    _timestamp,
)


class X11NativeError(LinuxNativeError):
    """A bounded native X11 operation failed."""


class X11Unavailable(X11NativeError):
    def __init__(self, reason: str) -> None:
        super().__init__("the Linux X11 visual backend is unavailable")
        self.reason = reason


@dataclass(frozen=True)
class NativeCursor:
    x: int
    y: int
    hotspot_x: int
    hotspot_y: int
    width: int
    height: int
    rgba: bytes


@dataclass(frozen=True)
class X11CapabilitySnapshot(NativeCapabilities):
    xtest_ready: bool


# Leave time for the existing screenshot and state publication.
_CAPTURE_RESERVE_NS = 100_000_000
_MAX_SETUP_NS = 50_000_000
_MAX_EVENTS = 256


class _X11RepaintWatch(threading.Thread):
    """Own a private X11 connection. Only the worker may call Xlib on it."""

    def __init__(
        self,
        display_name: str,
        clock: Callable[[], int],
        deadline_ns: int,
        click: tuple[int, int] | None,
        limit_ms: int,
    ) -> None:
        super().__init__(name="x11-repaint", daemon=True)
        self._display_name = display_name
        self._clock = clock
        self._deadline_ns = deadline_ns
        self._click = click
        self._ready = threading.Event()
        self._dispatched = threading.Event()
        self._done = threading.Event()
        self._setup_start_ns = clock()
        self._budget_ns = min(limit_ms * 1_000_000, self._available_ns())

    def _available_ns(self) -> int:
        return (self._deadline_ns - self._clock() - _CAPTURE_RESERVE_NS) // 2

    def _wait_for(
        self, event: threading.Event, end_ns: int, cancellation: Cancellation | None
    ) -> bool:
        # Keep a real timeout even if the injected clock stops advancing.
        real_end = time.monotonic_ns() + (end_ns - self._clock())
        while True:
            if cancellation is not None and cancellation.is_cancelled():
                return False
            if event.is_set():
                return True
            remaining = min(end_ns - self._clock(), real_end - time.monotonic_ns())
            if remaining <= 0:
                return False
            event.wait(min(0.009, remaining / 1e9))

    def wait_until_armed(self, cancellation: Cancellation | None) -> bool:
        # Setup and polling share one budget. Limit time spent before dispatch.
        end = self._setup_start_ns + min(_MAX_SETUP_NS, self._budget_ns)
        ready = self._wait_for(self._ready, end, cancellation)
        now = self._clock()
        if not ready or self._done.is_set() or now >= end:
            self.close()
            return False
        self._budget_ns -= now - self._setup_start_ns
        return True

    def wait(self, cancellation: Cancellation) -> None:
        self._poll_start_ns = self._clock()
        timeout = min(self._budget_ns, self._available_ns())
        if timeout <= 0 or cancellation.is_cancelled():
            self.close()
            return
        self._poll_end_ns = self._poll_start_ns + timeout
        self._dispatched.set()
        self._wait_for(self._done, self._poll_end_ns, cancellation)
        self.close()

    def close(self) -> None:
        # Never join or flush here. Even closing an X11 connection can block.
        self._done.set()
        self._dispatched.set()
        self._ready.set()

    def run(self) -> None:
        display = None
        try:
            display = importlib.import_module("Xlib.display").Display(self._display_name)
            if self._done.is_set() or not display.has_extension("DAMAGE"):
                return
            display.damage_query_version()
            if self._done.is_set():
                return
            self._subscribe(display)
            self._ready.set()
            remaining = self._deadline_ns - self._clock() - _CAPTURE_RESERVE_NS
            if self._dispatched.wait(remaining / 1e9) and not self._done.is_set():
                self._poll(display)
        except Exception:
            pass  # Optional observation must never prevent input or capture.
        finally:
            self.close()
            if display is not None:
                # Closing this batch's connection also destroys its subscription.
                with suppress(Exception):
                    display.close()

    def _subscribe(self, display) -> None:
        screen = display.screen()
        self._width = screen.width_in_pixels
        self._height = screen.height_in_pixels
        damage = importlib.import_module("Xlib.ext.damage")
        self._id = screen.root.damage_create(damage.DamageReportRawRectangles)
        self._focus = display.get_input_focus().focus
        if self._done.is_set():
            return
        # A new subscription reports the entire screen. Discard it before input.
        display.sync()
        if self._done.is_set():
            return
        for _ in range(display.pending_events()):
            if self._done.is_set():
                return
            display.next_event()

    def _poll(self, display) -> None:
        clock = self._clock
        start = last = self._poll_start_ns
        end = self._poll_end_ns
        hit = away = False
        left, top, right, bottom = self._width, self._height, 0, 0
        while clock() < end and not self._done.is_set():
            count = min(display.pending_events(), _MAX_EVENTS)
            for _ in range(count):
                if self._done.is_set():
                    return
                event = display.next_event()
                if getattr(event, "damage", None) != self._id:
                    continue
                last = clock()
                rect = event.area
                left, top = min(left, rect.x), min(top, rect.y)
                right = max(right, rect.x + rect.width)
                bottom = max(bottom, rect.y + rect.height)
                if self._click is not None:
                    if NativeRect(rect.x, rect.y, rect.width, rect.height).contains(*self._click):
                        hit = True
                    else:
                        away = True
            if count == _MAX_EVENTS:
                continue  # Recheck cancellation and time even during animation.

            # A pressed button alone can precede the application's response.
            broad = 2 * (right - left) >= self._width or 2 * (bottom - top) >= self._height
            if right > left and (self._click is None or (hit and (away or broad))):
                focus_changed = display.get_input_focus().focus != self._focus
                now = clock()
                if focus_changed:
                    # A newly focused dialog often paints its contents in stages.
                    if now - start >= 215_000_000 and now - last >= 35_000_000:
                        return
                elif now - last >= 20_000_000:
                    return
            remaining = end - clock()
            if remaining > 0:
                select.select([display.fileno()], [], [], min(0.009, remaining / 1e9))


class X11VisualNative:
    """One locked X11 connection for capture, geometry, and preflight facts."""

    provider = "linux-x11"
    capture_backend = "x11-imagegrab-xfixes"

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        display=None,
        image_grabber=None,
        clock=time.monotonic_ns,
    ) -> None:
        self._env = dict(os.environ if env is None else env)
        self._display_name = self._env.get("DISPLAY", "").strip()
        self._clock = clock
        self._lock = threading.RLock()
        self._uses_pillow_grabber = image_grabber is None
        self._image_grabber = (
            ImageGrab.grab if image_grabber is None else image_grabber
        )
        self._owns_display = display is None
        self._display = display
        self._repaint: _X11RepaintWatch | None = None
        self._last_transform: X11CoordinateTransform | None = None
        self._x = None
        self._closed = False
        self._provider_generation = 0
        self._snapshot = self._initialize()

    def _initialize(self) -> X11CapabilitySnapshot:
        session_type = _session_type(self._env)
        details: dict[str, object] = {
            "session_type": session_type,
            "display_configured": bool(self._display_name),
            "xauthority_configured": bool(
                self._env.get("XAUTHORITY", "").strip()
            ),
            "coordinate_unit": "physical_pixels",
            "desktop_origin": "primary_display_top_left",
            "capture_origin": "x11_root_top_left",
            "wayland_backend": "unavailable",
        }
        if platform.system() != "Linux":
            return self._unavailable_snapshot(
                session_type, "non_linux_platform", details
            )
        if session_type == "wayland":
            return self._unavailable_snapshot(
                session_type, "wayland_backend_unavailable", details
            )
        if not self._display_name and self._display is None:
            return self._unavailable_snapshot(
                session_type, "display_unavailable", details
            )
        try:
            self._x = importlib.import_module("Xlib.X")
            if self._display is None:
                display_module = importlib.import_module("Xlib.display")
                self._display = display_module.Display(self._display_name)
            extensions = {
                name: bool(self._display.has_extension(name))
                for name in ("RANDR", "XFIXES", "XTEST")
            }
            pillow_xcb_available = bool(
                getattr(Image.core, "HAVE_XCB", False)
            )
            capture_transport_ready = (
                pillow_xcb_available
                if self._uses_pillow_grabber
                else True
            )
            details["capture_transport"] = (
                "pillow_xcb" if self._uses_pillow_grabber else "injected"
            )
            details["pillow_xcb_available"] = pillow_xcb_available
            ewmh = self._ewmh_available()
            details["ewmh"] = ewmh
            if extensions["RANDR"]:
                importlib.import_module("Xlib.ext.randr")
            if extensions["XFIXES"]:
                importlib.import_module("Xlib.ext.xfixes")
                version = self._display.xfixes_query_version()
                details["xfixes_version"] = {
                    "major": int(version.major_version),
                    "minor": int(version.minor_version),
                }
                if int(version.major_version) < 2:
                    extensions["XFIXES"] = False
            details["extensions"] = dict(extensions)
            reason = next(
                (
                    value
                    for available, value in (
                        (extensions["RANDR"], "randr_unavailable"),
                        (extensions["XFIXES"], "cursor_composition_unavailable"),
                        (
                            capture_transport_ready,
                            "pillow_xcb_unavailable",
                        ),
                        (ewmh, "ewmh_unavailable"),
                        (extensions["XTEST"], "xtest_unavailable"),
                    )
                    if not available
                ),
                None,
            )
            if reason is not None:
                details["unavailable_reason"] = reason
            self._provider_generation += 1
            details["provider_generation"] = self._provider_generation
            return X11CapabilitySnapshot(
                session_type="x11",
                capture_ready=(
                    extensions["XFIXES"] and capture_transport_ready
                ),
                geometry_ready=extensions["RANDR"],
                roots_ready=ewmh,
                preflight_ready=ewmh,
                xtest_ready=extensions["XTEST"],
                reason=reason,
                platform_details=details,
            )
        except Exception as exc:
            self._drop_display_locked()
            self._x = None
            details["probe_error"] = type(exc).__name__
            return self._unavailable_snapshot(
                session_type, "x11_connection_unavailable", details
            )

    @staticmethod
    def _unavailable_snapshot(
        session_type: str,
        reason: str,
        details: dict[str, object],
    ) -> X11CapabilitySnapshot:
        values = dict(details)
        values["unavailable_reason"] = reason
        return X11CapabilitySnapshot(
            session_type=session_type,
            capture_ready=False,
            geometry_ready=False,
            roots_ready=False,
            preflight_ready=False,
            xtest_ready=False,
            reason=reason,
            platform_details=values,
        )

    def capabilities(self) -> X11CapabilitySnapshot:
        with self._lock:
            if self._closed:
                return self._snapshot
            if self._display is not None and self._x is not None:
                try:
                    self._probe_connection_locked()
                except Exception as exc:
                    self._invalidate_connection_locked(exc)
                return self._snapshot
            if (
                self._owns_display
                and self._snapshot.reason == "x11_connection_unavailable"
            ):
                self._snapshot = self._initialize()
            return self._snapshot

    def provider_generation(self) -> int:
        with self._lock:
            if self._provider_generation < 1:
                raise X11Unavailable("x11_connection_unavailable")
            return self._provider_generation

    def _require_provider_generation_locked(
        self,
        expected_provider_generation: int | None,
    ) -> None:
        if (
            expected_provider_generation is not None
            and expected_provider_generation != self._provider_generation
        ):
            raise X11Unavailable("provider_generation_changed")

    @staticmethod
    def _require_process_generation(
        root: NativeRoot,
        *,
        expected_pid: int | None,
        expected_process_generation: int | None,
    ) -> None:
        if expected_pid is None and expected_process_generation is None:
            return
        if (
            root.pid != expected_pid
            or root.process_generation != expected_process_generation
        ):
            raise X11Unavailable("process_generation_changed")

    @staticmethod
    def window_surface_id(surface_identity: str) -> int | None:
        prefix = "x11:window:"
        if not surface_identity.startswith(prefix):
            return None
        try:
            value = int(surface_identity[len(prefix) :], 10)
        except ValueError:
            return None
        return value if value > 0 else None

    def watch_repaint(
        self,
        deadline_ns: int,
        click: tuple[int, int] | None,
        cancellation: Cancellation | None = None,
        *,
        limit_ms: int,
    ) -> _X11RepaintWatch | None:
        """Skip monitoring if capture is busy or a previous worker is stuck."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if (
                self._closed or not self._snapshot.capture_ready
                or limit_ms <= 0 or deadline_ns - self._clock() <= _CAPTURE_RESERVE_NS
                or (self._repaint is not None and self._repaint.is_alive())
            ):
                return None
            if click is not None:
                # Use the geometry already read for the visual state. A fresh
                # XRandR query here could block the capture connection.
                if self._last_transform is None:
                    return None
                click = self._last_transform.desktop_to_root(*click)
            watch = _X11RepaintWatch(
                self._display_name, self._clock, deadline_ns, click, limit_ms
            )
            self._repaint = watch
            watch.start()
        finally:
            self._lock.release()
        return watch if watch.wait_until_armed(cancellation) else None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._repaint is not None:
                self._repaint.close()
            self._drop_display_locked()
            self._x = None
            details = dict(self._snapshot.platform_details)
            self._snapshot = self._unavailable_snapshot(
                self._snapshot.session_type,
                "x11_connection_closed",
                details,
            )

    def _probe_connection_locked(self) -> None:
        sync = getattr(self._display, "sync", None)
        if callable(sync):
            sync()

    def _drop_display_locked(self) -> None:
        self._last_transform = None
        display, self._display = self._display, None
        if display is not None:
            try:
                display.close()
            except Exception:
                pass

    def _invalidate_connection_locked(self, exc: Exception) -> None:
        details = dict(self._snapshot.platform_details)
        details["probe_error"] = type(exc).__name__
        self._drop_display_locked()
        self._x = None
        self._snapshot = self._unavailable_snapshot(
            self._snapshot.session_type,
            "x11_connection_unavailable",
            details,
        )

    def _require(self, capability: str) -> None:
        snapshot = self.capabilities()
        if not bool(getattr(snapshot, capability)):
            raise X11Unavailable(snapshot.reason or capability)
        if self._display is None or self._x is None:
            raise X11Unavailable("x11_connection_unavailable")

    def _checkpoint(self, absolute_deadline_monotonic_ns: int) -> None:
        if self._clock() >= absolute_deadline_monotonic_ns:
            raise X11Unavailable("native_deadline_exceeded")

    @property
    def _root(self):
        return self._display.screen().root

    def screen_geometry(
        self,
        absolute_deadline_monotonic_ns: int,
        *,
        expected_provider_generation: int | None = None,
    ) -> NativeScreenGeometry:
        self._require("geometry_ready")
        self._checkpoint(absolute_deadline_monotonic_ns)
        with self._lock:
            self._require_provider_generation_locked(
                expected_provider_generation
            )
            resources = self._root.xrandr_get_screen_resources_current()
            primary_reply = self._root.xrandr_get_output_primary()
            primary_output = int(primary_reply.output)
            raw_displays: list[NativeDisplay] = []
            for output in resources.outputs:
                self._checkpoint(absolute_deadline_monotonic_ns)
                info = self._display.xrandr_get_output_info(
                    output,
                    resources.config_timestamp,
                )
                if int(info.crtc) == 0:
                    continue
                crtc = self._display.xrandr_get_crtc_info(
                    info.crtc,
                    resources.config_timestamp,
                )
                if int(crtc.width) <= 0 or int(crtc.height) <= 0:
                    continue
                name = (
                    info.name
                    if isinstance(info.name, str)
                    else bytes(info.name).decode("utf-8", "replace")
                )
                raw_displays.append(
                    NativeDisplay(
                        display_id=name,
                        bounds=NativeRect(
                            x=int(crtc.x),
                            y=int(crtc.y),
                            width=int(crtc.width),
                            height=int(crtc.height),
                        ),
                        scale=1.0,
                        primary=int(output) == primary_output,
                    )
                )
            if not raw_displays:
                raise X11Unavailable("display_geometry_unavailable")
            primary = next(
                (item for item in raw_displays if item.primary),
                None,
            )
            if primary is None and len(raw_displays) == 1:
                only = raw_displays[0]
                primary = NativeDisplay(
                    display_id=only.display_id,
                    bounds=only.bounds,
                    scale=only.scale,
                    primary=True,
                )
                raw_displays[0] = primary
            if primary is None:
                raise X11Unavailable("primary_display_unavailable")
            root_geometry = self._root.get_geometry()
            root_width = int(root_geometry.width)
            root_height = int(root_geometry.height)
            if root_width <= 0 or root_height <= 0:
                raise X11Unavailable("root_geometry_unavailable")
            for display in raw_displays:
                bounds = display.bounds
                if (
                    bounds.x < 0
                    or bounds.y < 0
                    or bounds.x + bounds.width > root_width
                    or bounds.y + bounds.height > root_height
                ):
                    raise X11Unavailable("display_geometry_outside_root")
            transform = X11CoordinateTransform(
                root_origin_desktop_x=-primary.bounds.x,
                root_origin_desktop_y=-primary.bounds.y,
                root_width=root_width,
                root_height=root_height,
            )
            displays = [
                NativeDisplay(
                    display_id=item.display_id,
                    bounds=transform.root_rect_to_desktop(item.bounds),
                    scale=item.scale,
                    primary=item.primary,
                )
                for item in raw_displays
            ]
            left = min(item.bounds.x for item in displays)
            top = min(item.bounds.y for item in displays)
            right = max(item.bounds.x + item.bounds.width for item in displays)
            bottom = max(item.bounds.y + item.bounds.height for item in displays)
            self._checkpoint(absolute_deadline_monotonic_ns)
            self._last_transform = transform
            return NativeScreenGeometry(
                virtual_bounds=NativeRect(
                    x=left,
                    y=top,
                    width=right - left,
                    height=bottom - top,
                ),
                displays=tuple(displays),
                transform=transform,
            )

    def coordinate_transform(
        self,
        absolute_deadline_monotonic_ns: int,
    ) -> X11CoordinateTransform:
        return self.screen_geometry(absolute_deadline_monotonic_ns).transform

    def cursor_position(
        self,
        absolute_deadline_monotonic_ns: int,
    ) -> tuple[int, int]:
        self._require("capture_ready")
        self._require("geometry_ready")
        self._checkpoint(absolute_deadline_monotonic_ns)
        with self._lock:
            transform = self.coordinate_transform(
                absolute_deadline_monotonic_ns
            )
            pointer = self._root.query_pointer()
            self._checkpoint(absolute_deadline_monotonic_ns)
            return transform.root_to_desktop(
                int(pointer.root_x),
                int(pointer.root_y),
            )

    def capture(
        self,
        *,
        absolute_deadline_monotonic_ns: int,
        media_type: str,
        display_id: str | None = None,
        surface_id: int | None = None,
        expected_provider_generation: int | None = None,
        expected_pid: int | None = None,
        expected_process_generation: int | None = None,
    ) -> NativeCapture:
        self._require("capture_ready")
        self._require("geometry_ready")
        self._checkpoint(absolute_deadline_monotonic_ns)
        with self._lock:
            geometry = self.screen_geometry(
                absolute_deadline_monotonic_ns,
                expected_provider_generation=expected_provider_generation,
            )
            resolved_display: NativeDisplay | None = None
            if display_id is not None:
                resolved_display = next(
                    (item for item in geometry.displays if item.display_id == display_id),
                    None,
                )
                if resolved_display is None:
                    raise X11Unavailable("display_not_found")
                bounds = resolved_display.bounds
            elif surface_id is not None:
                root = self._window_root(surface_id, geometry.transform)
                if root is None:
                    raise X11Unavailable("root_not_found")
                self._require_process_generation(
                    root,
                    expected_pid=expected_pid,
                    expected_process_generation=expected_process_generation,
                )
                if not root.visible or root.minimized:
                    raise X11Unavailable("root_not_visible")
                bounds = root.bounds
            else:
                bounds = geometry.virtual_bounds
            crop_box = geometry.transform.desktop_crop_box(bounds)
            left, top, right, bottom = crop_box
            # Capture only real screen pixels, never padded off-screen pixels.
            # Publish the clipped origin as well as dimensions so subsequent
            # capture-coordinate actions retain the correct desktop mapping.
            left, top = max(0, left), max(0, top)
            right = min(right, geometry.transform.root_width)
            bottom = min(bottom, geometry.transform.root_height)
            if right <= left or bottom <= top:
                raise X11Unavailable("capture_bounds_outside_root")
            crop_box = (left, top, right, bottom)
            bounds = geometry.transform.root_rect_to_desktop(
                NativeRect(left, top, right - left, bottom - top)
            )
            focused_before = self._focused_window(geometry.transform)
            try:
                with self._image_grabber(
                    bbox=None,
                    xdisplay=self._display_name,
                ) as root_image:
                    if root_image.size != (
                        geometry.transform.root_width,
                        geometry.transform.root_height,
                    ):
                        raise X11Unavailable(
                            "root_capture_geometry_mismatch"
                        )
                    image = root_image.crop(crop_box).convert("RGBA")
            except X11Unavailable:
                raise
            except Exception as exc:
                raise X11Unavailable(
                    "capture_backend_unavailable"
                ) from exc
            if image.size != (bounds.width, bounds.height):
                raise X11Unavailable("capture_geometry_mismatch")
            cursor = self._cursor_image(geometry.transform)
            cursor_image = Image.frombytes(
                "RGBA",
                (cursor.width, cursor.height),
                cursor.rgba,
            )
            image.alpha_composite(
                cursor_image,
                (
                    cursor.x - cursor.hotspot_x - bounds.x,
                    cursor.y - cursor.hotspot_y - bounds.y,
                ),
            )
            output = BytesIO()
            if media_type == "image/png":
                image.save(output, format="PNG")
            elif media_type == "image/jpeg":
                image.convert("RGB").save(output, format="JPEG", quality=90)
            else:
                raise X11Unavailable("capture_media_type_unsupported")
            self._checkpoint(absolute_deadline_monotonic_ns)
            return NativeCapture(
                image_bytes=output.getvalue(),
                media_type=media_type,
                bounds=bounds,
                scale=1.0 if resolved_display is None else resolved_display.scale,
                display_id=None if resolved_display is None else resolved_display.display_id,
                cursor_position=(cursor.x, cursor.y),
                captured_at=_timestamp(),
                focused_window=(
                    focused_before
                    if focused_before == self._focused_window(geometry.transform)
                    else None
                ),
            )

    def enumerate_roots(
        self,
        *,
        absolute_deadline_monotonic_ns: int,
        include_transient: bool,
        pid: int | None,
    ) -> tuple[NativeRoot, ...]:
        _, roots = self.enumerate_roots_with_generation(
            absolute_deadline_monotonic_ns=absolute_deadline_monotonic_ns,
            include_transient=include_transient,
            pid=pid,
        )
        return roots

    def enumerate_roots_with_generation(
        self,
        *,
        absolute_deadline_monotonic_ns: int,
        include_transient: bool,
        pid: int | None,
    ) -> tuple[int, tuple[NativeRoot, ...]]:
        self._require("roots_ready")
        self._checkpoint(absolute_deadline_monotonic_ns)
        with self._lock:
            geometry = self.screen_geometry(absolute_deadline_monotonic_ns)
            roots: list[NativeRoot] = []
            if pid is None:
                roots.append(self._desktop_root(geometry))
                roots.extend(self._display_roots(geometry))
            for surface_id in self._stacking_surface_ids():
                self._checkpoint(absolute_deadline_monotonic_ns)
                root = self._window_root(surface_id, geometry.transform)
                if root is None:
                    continue
                if pid is not None and root.pid != pid:
                    continue
                if root.transient and not include_transient:
                    continue
                roots.append(root)
            self._checkpoint(absolute_deadline_monotonic_ns)
            return self._provider_generation, tuple(roots)

    def preflight_window(
        self,
        *,
        absolute_deadline_monotonic_ns: int,
        surface_id: int,
        points: tuple[tuple[int, int], ...],
        expected_provider_generation: int | None = None,
        expected_pid: int | None = None,
        expected_process_generation: int | None = None,
    ) -> NativeWindowPreflight:
        self._require("preflight_ready")
        self._checkpoint(absolute_deadline_monotonic_ns)
        with self._lock:
            geometry = self.screen_geometry(
                absolute_deadline_monotonic_ns,
                expected_provider_generation=expected_provider_generation,
            )
            transform = geometry.transform
            root = self._window_root(surface_id, transform)
            if root is not None:
                self._require_process_generation(
                    root,
                    expected_pid=expected_pid,
                    expected_process_generation=expected_process_generation,
                )
            active_surface_id = self._active_surface_id()
            focus_surface_id = self._focus_surface_id()
            hits: list[NativePointHit] = []
            stacking = tuple(reversed(self._stacking_surface_ids()))
            for x, y in points:
                self._checkpoint(absolute_deadline_monotonic_ns)
                hit_root = next(
                    (
                        item
                        for candidate in stacking
                        if (
                            item := self._window_root(candidate, transform)
                        ) is not None
                        and item.visible
                        and not item.minimized
                        and item.bounds.contains(x, y)
                    ),
                    None,
                )
                hit_surface_id = None if hit_root is None else hit_root.surface_id
                occluded = hit_surface_id is not None and hit_surface_id != surface_id
                hits.append(
                    NativePointHit(
                        x=x,
                        y=y,
                        hit_surface_id=hit_surface_id,
                        occluded=occluded,
                        occluder_class=(
                            hit_root.kind.value if occluded and hit_root is not None else None
                        ),
                    )
                )
            self._checkpoint(absolute_deadline_monotonic_ns)
            return NativeWindowPreflight(
                root=root,
                active_surface_id=active_surface_id,
                focus_surface_id=focus_surface_id,
                points=tuple(hits),
            )

    def _ewmh_available(self) -> bool:
        stacking = self._atom("_NET_CLIENT_LIST_STACKING")
        active = self._atom("_NET_ACTIVE_WINDOW")
        supporting = self._property_values(
            self._root,
            "_NET_SUPPORTING_WM_CHECK",
        )
        return bool(stacking and active and supporting and supporting[0])

    def _atom(self, name: str) -> int:
        return int(self._display.intern_atom(name, only_if_exists=True) or 0)

    def _property(self, window, name: str):
        atom = self._atom(name)
        if not atom:
            return None
        return window.get_full_property(atom, self._x.AnyPropertyType)

    def _property_values(self, window, name: str) -> tuple[int, ...]:
        try:
            prop = self._property(window, name)
            if prop is None or prop.value is None:
                return ()
            return tuple(int(item) for item in prop.value)
        except Exception:
            return ()

    def _property_text(self, window, *names: str) -> str | None:
        for name in names:
            try:
                prop = self._property(window, name)
                if prop is None or prop.value is None:
                    continue
                value = prop.value
                if isinstance(value, str):
                    text = value
                elif isinstance(value, bytes):
                    text = value.decode("utf-8", "replace")
                else:
                    text = bytes(value).decode("utf-8", "replace")
                text = text.rstrip("\x00")
                if text:
                    return text[:4096]
            except Exception:
                continue
        return None

    def _stacking_surface_ids(self) -> tuple[int, ...]:
        return self._property_values(self._root, "_NET_CLIENT_LIST_STACKING")

    def _active_surface_id(self) -> int | None:
        values = self._property_values(self._root, "_NET_ACTIVE_WINDOW")
        return values[0] if values and values[0] else None

    def _focus_surface_id(self) -> int | None:
        try:
            focused = self._display.get_input_focus().focus
            surface_id = int(getattr(focused, "id", focused))
            clients = set(self._stacking_surface_ids())
            visited: set[int] = set()
            while surface_id and surface_id not in visited:
                if surface_id in clients:
                    return surface_id
                visited.add(surface_id)
                window = self._display.create_resource_object("window", surface_id)
                parent = window.query_tree().parent
                surface_id = int(getattr(parent, "id", parent))
            return None
        except Exception:
            return None

    def _focused_window(self, transform: X11CoordinateTransform) -> NativeRoot | None:
        active = self._active_surface_id()
        if active is None or active != self._focus_surface_id():
            return None
        root = self._window_root(active, transform)
        if root is None or not root.visible or root.minimized or root.process_generation is None:
            return None
        return root

    def _window_root(
        self,
        surface_id: int,
        transform: X11CoordinateTransform,
    ) -> NativeRoot | None:
        try:
            window = self._display.create_resource_object("window", surface_id)
            attributes = window.get_attributes()
            geometry = window.get_geometry()
            translated = self._root.translate_coords(window, 0, 0)
            bounds = transform.root_rect_to_desktop(NativeRect(
                x=int(translated.x),
                y=int(translated.y),
                width=int(geometry.width),
                height=int(geometry.height),
            ))
            pid_values = self._property_values(window, "_NET_WM_PID")
            pid = pid_values[0] if pid_values and pid_values[0] > 0 else None
            process_generation = self._process_generation(pid)
            if process_generation is None:
                pid = None
            state_atoms = set(self._property_values(window, "_NET_WM_STATE"))
            hidden_atom = self._atom("_NET_WM_STATE_HIDDEN")
            minimized = bool(hidden_atom and hidden_atom in state_atoms)
            window_type = self._window_kind(window)
            transient = bool(window.get_wm_transient_for()) or window_type in {
                RootKind.DIALOG,
                RootKind.MENU,
                RootKind.POPOVER,
                RootKind.SHEET,
            }
            wm_class = window.get_wm_class()
            app_name = None
            if wm_class:
                app_name = str(wm_class[-1])[:1024]
            active = self._active_surface_id() == surface_id
            focused = self._focus_surface_id() == surface_id
            return NativeRoot(
                provider_identity=f"x11-window:{surface_id}",
                surface_identity=f"x11:window:{surface_id}",
                surface_id=surface_id,
                kind=window_type,
                title=self._property_text(window, "_NET_WM_NAME", "WM_NAME"),
                app_name=app_name,
                pid=pid,
                process_generation=process_generation,
                bounds=bounds,
                active=active,
                focused=focused,
                visible=int(attributes.map_state) == int(self._x.IsViewable),
                minimized=minimized,
                transient=transient,
            )
        except Exception:
            return None

    def _window_kind(self, window) -> RootKind:
        values = self._property_values(window, "_NET_WM_WINDOW_TYPE")
        mapping = {
            self._atom("_NET_WM_WINDOW_TYPE_DIALOG"): RootKind.DIALOG,
            self._atom("_NET_WM_WINDOW_TYPE_MENU"): RootKind.MENU,
            self._atom("_NET_WM_WINDOW_TYPE_DROPDOWN_MENU"): RootKind.MENU,
            self._atom("_NET_WM_WINDOW_TYPE_POPUP_MENU"): RootKind.POPOVER,
        }
        for value in values:
            kind = mapping.get(value)
            if kind is not None:
                return kind
        return RootKind.WINDOW

    @staticmethod
    def _process_generation(pid: int | None) -> int | None:
        if pid is None:
            return None
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as stat_file:
                stat = stat_file.read()
            command_end = stat.rfind(")")
            if command_end < 0:
                return None
            # The remaining sequence begins with field 3. Start time is field
            # 22, so its zero-based offset in this suffix is 19. Parsing from
            # the final parenthesis preserves process names containing spaces.
            fields = stat[command_end + 1 :].split()
            value = int(fields[19])
            return value if value > 0 else None
        except (OSError, ValueError, IndexError):
            return None

    def _desktop_root(self, geometry: NativeScreenGeometry) -> NativeRoot:
        return NativeRoot(
            provider_identity="x11-desktop:0",
            surface_identity="x11:desktop:0",
            surface_id=None,
            kind=RootKind.DESKTOP,
            title=None,
            app_name=None,
            pid=None,
            process_generation=None,
            bounds=geometry.virtual_bounds,
            active=True,
            focused=False,
            visible=True,
            minimized=False,
            transient=False,
        )

    def _display_roots(
        self,
        geometry: NativeScreenGeometry,
    ) -> tuple[NativeRoot, ...]:
        return tuple(
            NativeRoot(
                provider_identity=f"x11-display:{item.display_id}",
                surface_identity=f"x11:display:{item.display_id}",
                surface_id=None,
                kind=RootKind.DISPLAY,
                title=None,
                app_name=None,
                pid=None,
                process_generation=None,
                bounds=item.bounds,
                active=item.primary,
                focused=False,
                visible=True,
                minimized=False,
                transient=False,
            )
            for item in geometry.displays
        )

    def _cursor_image(
        self,
        transform: X11CoordinateTransform,
    ) -> NativeCursor:
        try:
            reply = self._display.xfixes_get_cursor_image(self._root)
            rgba = bytearray()
            for pixel in reply.cursor_image:
                value = int(pixel)
                rgba.extend(
                    (
                        (value >> 16) & 0xFF,
                        (value >> 8) & 0xFF,
                        value & 0xFF,
                        (value >> 24) & 0xFF,
                    )
                )
            width = int(reply.width)
            height = int(reply.height)
            if width <= 0 or height <= 0 or len(rgba) != width * height * 4:
                raise X11Unavailable("cursor_image_invalid")
            x, y = transform.root_to_desktop(int(reply.x), int(reply.y))
            return NativeCursor(
                x=x,
                y=y,
                hotspot_x=int(reply.xhot),
                hotspot_y=int(reply.yhot),
                width=width,
                height=height,
                rgba=bytes(rgba),
            )
        except X11Unavailable:
            raise
        except Exception as exc:
            raise X11Unavailable("cursor_composition_unavailable") from exc


__all__ = [
    "NativeCapture",
    "NativeDisplay",
    "NativePointHit",
    "NativeRect",
    "NativeRoot",
    "NativeScreenGeometry",
    "NativeWindowPreflight",
    "X11CoordinateTransform",
    "X11CapabilitySnapshot",
    "X11NativeError",
    "X11Unavailable",
    "X11VisualNative",
]
