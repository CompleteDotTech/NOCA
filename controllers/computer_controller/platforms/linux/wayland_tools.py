# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Bounded, shell-free calls to tools in the local Wayland session."""

from __future__ import annotations

import os
import selectors
import subprocess
import time
from collections.abc import Mapping

# Do not pass controller authorization, TLS configuration or other service
# settings to desktop tools. Keep the compositor's own permission checks.
_SESSION_ENV = (
    "PATH", "HOME", "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP",
    "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "XKB_CONFIG_ROOT",
)


class ToolError(RuntimeError):
    """The command failed or did not complete. Its effects may be unknown."""


def session_environment(source: Mapping[str, str]) -> dict[str, str]:
    return {name: source[name] for name in _SESSION_ENV if name in source}


def _remaining(deadline_ns: int) -> float:
    remaining = (deadline_ns - time.monotonic_ns()) / 1_000_000_000
    if remaining <= 0:
        raise ToolError("desktop tool deadline expired")
    return remaining


def run_tool(
    argv: tuple[str, ...],
    deadline_ns: int,
    *,
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
    limit: int = 1_048_576,
) -> bytes:
    """Read capped binary output, or pipe text to an input-only command."""
    source = os.environ if env is None else env
    child = session_environment(source)
    child["LC_ALL"] = "C.UTF-8"
    _remaining(deadline_ns)
    try:
        with subprocess.Popen(
            argv, env=child,
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE if stdin is None else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                output = bytearray()
                if stdin is not None:
                    process.communicate(input=stdin, timeout=_remaining(deadline_ns))
                else:
                    with selectors.DefaultSelector() as ready:
                        ready.register(process.stdout, selectors.EVENT_READ)
                        while ready.select(_remaining(deadline_ns)):
                            chunk = process.stdout.read1(min(65536, limit + 1 - len(output)))
                            if not chunk:
                                break
                            output.extend(chunk)
                            if len(output) > limit:
                                raise ToolError("desktop tool output exceeded limit")
                        else:
                            raise ToolError("desktop tool deadline expired")
                    process.wait(timeout=_remaining(deadline_ns))
                if process.returncode:
                    raise ToolError("desktop tool failed")
                _remaining(deadline_ns)
                return bytes(output)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    except (OSError, subprocess.SubprocessError, ValueError):
        # No diagnostics from the child, command line, or operator data.
        raise ToolError("desktop tool unavailable") from None
