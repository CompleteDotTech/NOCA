# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Geometry, observation and focus facts shared by the Linux visual providers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

from computer_controller.contracts.scalars import RootKind


class LinuxNativeError(RuntimeError):
    """An unavailable native operation with a bounded diagnostic code."""

    reason = "native_unavailable"


@dataclass(frozen=True)
class NativeRect:
    x: int
    y: int
    width: int
    height: int

    def contains(self, x: int, y: int) -> bool:
        return (
            self.x <= x < self.x + self.width
            and self.y <= y < self.y + self.height
        )


@dataclass(frozen=True)
class NativeDisplay:
    display_id: str
    bounds: NativeRect
    scale: float
    primary: bool


@dataclass(frozen=True)
class OutputTransform:
    """Translate local image pixels to desktop coordinates."""

    root_origin_desktop_x: int
    root_origin_desktop_y: int
    root_width: int
    root_height: int

    @property
    def root_bounds_desktop(self) -> NativeRect:
        return NativeRect(
            x=self.root_origin_desktop_x,
            y=self.root_origin_desktop_y,
            width=self.root_width,
            height=self.root_height,
        )

    def root_to_desktop(self, x: int, y: int) -> tuple[int, int]:
        return x + self.root_origin_desktop_x, y + self.root_origin_desktop_y

    def desktop_to_root(self, x: int, y: int) -> tuple[int, int]:
        return x - self.root_origin_desktop_x, y - self.root_origin_desktop_y

    def root_rect_to_desktop(self, value: NativeRect) -> NativeRect:
        x, y = self.root_to_desktop(value.x, value.y)
        return NativeRect(x=x, y=y, width=value.width, height=value.height)

    def desktop_crop_box(
        self,
        value: NativeRect,
    ) -> tuple[int, int, int, int]:
        x, y = self.desktop_to_root(value.x, value.y)
        return x, y, x + value.width, y + value.height


@dataclass(frozen=True)
class NativeScreenGeometry:
    virtual_bounds: NativeRect
    displays: tuple[NativeDisplay, ...]
    transform: OutputTransform


@dataclass(frozen=True)
class NativeCapture:
    image_bytes: bytes
    media_type: str
    bounds: NativeRect
    scale: float
    display_id: str | None
    cursor_position: tuple[int, int] | None
    captured_at: str
    focused_window: NativeRoot | None = None


@dataclass(frozen=True)
class NativeRoot:
    provider_identity: str
    surface_identity: str
    surface_id: int | None
    kind: RootKind
    title: str | None
    app_name: str | None
    pid: int | None
    process_generation: int | None
    bounds: NativeRect
    active: bool
    focused: bool
    visible: bool
    minimized: bool
    transient: bool


@dataclass(frozen=True)
class NativePointHit:
    x: int
    y: int
    hit_surface_id: int | None
    occluded: bool
    occluder_class: str | None


@dataclass(frozen=True)
class NativeWindowPreflight:
    root: NativeRoot | None
    active_surface_id: int | None
    focus_surface_id: int | None
    points: tuple[NativePointHit, ...]


@dataclass(frozen=True)
class NativeCapabilities:
    session_type: str
    capture_ready: bool
    geometry_ready: bool
    roots_ready: bool
    preflight_ready: bool
    reason: str | None
    platform_details: dict[str, object]


def _timestamp() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _session_type(env: Mapping[str, str]) -> str:
    declared = env.get("XDG_SESSION_TYPE", "").strip().lower()
    if declared in {"x11", "wayland"}:
        return declared
    if env.get("WAYLAND_DISPLAY", "").strip():
        return "wayland"
    if env.get("DISPLAY", "").strip():
        return "x11"
    return "unknown"


def focus_identity(root: NativeRoot) -> str:
    return f"{root.surface_identity}|{root.pid}|{root.process_generation}|{root.provider_identity}"
