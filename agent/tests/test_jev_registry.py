# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from pydantic_ai import ModelRetry, RunUsage

from noca_agent import jev_registry
from noca_agent.config import JevSettings
from noca_agent.executor import Observation
from noca_agent.jev import JevContext


FLAGS = ("change", "waiting", "browser", "alerts", "evidence", "skills", "box")


def context(profile, enabled=()):
    with patch.object(jev_registry, "find_spec"):
        settings = JevSettings(**{flag: True for flag in enabled})
    clients = SimpleNamespace(settings=SimpleNamespace(jev=settings))
    hooks = SimpleNamespace(clients=clients, observations=[], check_cancel=lambda: None, pause=None)
    return JevContext(hooks, profile, RunUsage())


@pytest.mark.parametrize("flag", FLAGS)
def test_availability_checks_only_known_modules_without_importing(flag):
    with patch.object(jev_registry, "import_module") as load, patch.object(jev_registry, "find_spec") as find:
        assert jev_registry.available(flag)
        find.assert_called_once_with(f"noca_agent.jev_{flag}")
        find.return_value = None
        assert not jev_registry.available(flag)
        load.assert_not_called()


def test_unknown_names_never_reach_module_discovery():
    with patch.object(jev_registry, "find_spec") as find:
        for name in ("client", "noca_agent.jev_change", "../change", "CHANGE", ""):
            assert not jev_registry.available(name)
        find.assert_not_called()


@pytest.mark.parametrize("profile,enabled,expected", [
    ("computer_use", (), []),
    ("browser_use", (), []),
    ("computer_use", ("skills", "browser"), []),
    ("browser_use", ("skills", "box"), []),
    ("terminal_use", FLAGS, []),
    ("computer_use", ("waiting",), ["visual"]),
    ("browser_use", ("waiting",), ["download"]),
    ("computer_use", ("alerts",), ["alerts"]),
    ("computer_use", FLAGS, ["change", "visual", "alerts", "evidence", "box"]),
    ("browser_use", FLAGS, ["change", "download", "browser", "alerts", "evidence"]),
])
def test_loads_only_enabled_tools_in_profile_order(profile, enabled, expected):
    modules = {}
    for flag in FLAGS:
        tools = ["visual", "download"] if flag == "waiting" else [flag]
        modules[f"noca_agent.jev_{flag}"] = SimpleNamespace(tools=Mock(return_value=tools))
    with patch.object(jev_registry, "import_module", side_effect=modules.__getitem__) as load:
        ctx = context(profile, enabled)
        load.assert_not_called()
        assert ctx.tools() == expected
    selected = ["waiting" if tool in ("visual", "download") else tool for tool in expected]
    assert load.call_args_list == [call(f"noca_agent.jev_{flag}") for flag in selected]
    for flag in selected:
        modules[f"noca_agent.jev_{flag}"].tools.assert_called_once_with(ctx)


def test_missing_dependency_of_enabled_feature_propagates():
    ctx = context("computer_use", ("change",))
    with patch.object(jev_registry, "import_module", side_effect=ModuleNotFoundError("dependency")):
        with pytest.raises(ModuleNotFoundError, match="dependency"):
            ctx.tools()


def test_only_visual_wait_can_supply_an_original_screenshot(tmp_path):
    ctx = context("computer_use")
    ctx.hooks.artifacts = tmp_path
    observation = Observation("obs-1", "jev_wait_until", "wait", {}, [str(tmp_path / "obs-1-0.png")])
    ctx.observations.append(observation)
    assert ctx.artifact_index(observation.id) == 0
    observation.tool = "jev_wait_download"
    with pytest.raises(ModelRetry, match="original screenshot"):
        ctx.artifact_index(observation.id)
