# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import patch

import pytest

from noca_agent.config import ConfigurationError, load_settings


FLAGS = ("change", "waiting", "browser", "alerts", "evidence", "skills", "box")


def test_disabled_features_preserve_configuration_fingerprints():
    with patch("noca_agent.jev_registry.available") as available:
        default = load_settings(environ={})
        disabled = load_settings(environ={f"NOCA_AGENT_JEV__{flag.upper()}": "false" for flag in FLAGS})
    available.assert_not_called()
    assert all(getattr(default.jev, flag) is False for flag in FLAGS)
    assert "jev" not in default.model_dump(mode="json")
    assert disabled.model_dump(mode="json") == default.model_dump(mode="json")


@pytest.mark.parametrize("flag", FLAGS)
def test_enabled_feature_is_the_only_flag_in_the_fingerprint(flag):
    with patch("noca_agent.jev_registry.available", return_value=True) as available:
        settings = load_settings(environ={f"NOCA_AGENT_JEV__{flag.upper()}": "true"})
    available.assert_called_once_with(flag)
    assert settings.model_dump(mode="json")["jev"] == {
        flag: True,
        "router_host": "host.openshell.internal",
        "timeout_seconds": 10,
        "threshold": 0.9,
    }


@pytest.mark.parametrize("flag", FLAGS)
def test_unavailable_feature_fails_at_configuration_load(flag):
    with patch("noca_agent.jev_registry.available", return_value=False) as available:
        with pytest.raises(ConfigurationError, match=rf"jev\.{flag}: .*unavailable"):
            load_settings(environ={f"NOCA_AGENT_JEV__{flag.upper()}": "true"})
    available.assert_called_once_with(flag)


def test_environment_can_disable_an_unavailable_feature_from_toml(tmp_path):
    config = tmp_path / "agent.toml"
    config.write_text("[jev]\nchange = true\nwaiting = true\n")
    with patch("noca_agent.jev_registry.available", side_effect=lambda flag: flag == "change"):
        with pytest.raises(ConfigurationError, match=r"jev\.waiting: .*unavailable"):
            load_settings(config, environ={})
        settings = load_settings(config, environ={"NOCA_AGENT_JEV__WAITING": "false"})
    assert settings.jev.model_dump(exclude_defaults=True) == {"change": True}
