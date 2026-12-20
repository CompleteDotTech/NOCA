# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Optional Jev features shipped with this agent."""
from __future__ import annotations

from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .jev import JevContext

# Configuration may select a feature, never a module path.
_MODULES = {
    "change": "noca_agent.jev_change",
    "waiting": "noca_agent.jev_waiting",
    "browser": "noca_agent.jev_browser",
    "alerts": "noca_agent.jev_alerts",
    "evidence": "noca_agent.jev_evidence",
    "skills": "noca_agent.jev_skills",
    "box": "noca_agent.jev_box",
}

# Skills run during step preparation and never register executor tools.
_TOOLS_BY_PROFILE = {
    "computer_use": ("change", "waiting", "alerts", "evidence", "box"),
    "browser_use": ("change", "waiting", "browser", "alerts", "evidence"),
}


def available(flag: str) -> bool:
    """Check for a known feature without importing its implementation."""
    module = _MODULES.get(flag)
    return module is not None and find_spec(module) is not None


def tools_for(ctx: JevContext) -> list:
    """Load enabled factories in the tool order for this step's profile."""
    tools = []
    for flag in _TOOLS_BY_PROFILE.get(ctx.profile, ()):
        if not getattr(ctx.settings, flag):
            continue
        registered = import_module(_MODULES[flag]).tools(ctx)
        if flag == "waiting":
            visual, download = registered
            tools.append(visual if ctx.profile == "computer_use" else download)
        else:
            tools.extend(registered)
    return tools
