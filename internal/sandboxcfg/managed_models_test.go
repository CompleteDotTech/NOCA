// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandboxcfg

import (
	"bytes"
	"strings"
	"testing"

	"github.com/pelletier/go-toml/v2"
)

const managedConfig = `# Keep my settings
state_dir = "/app/.noca_runs"

[models.default]
model = "noca/general"
base_url = "http://host.openshell.internal:8090/v1"
profile_model = "openai:qwen/qwen3.6-35b-a3b"
api_key_ref = "my-reference"
stream = true

[models.planner]
model = "noca/planning"
base_url = "http://host.openshell.internal:8090/v1"
profile_model = "anthropic:claude-opus"

[services]
base_host = "my-vm"

[parser]
enabled = true
`

func TestOverrideRoundTrip(t *testing.T) {
	original := []byte(managedConfig)
	input := ModelOverrides{
		"default": {"model": "qwen/qwen3.6-35b-a3b", "coordinate_scale": int64(1000), "flat_actions": false},
		"planner": {"model": "noca/planning", "parallel_tool_calls": true},
	}
	saved, err := replaceModelOverrides(original, input)
	if err != nil || !bytes.HasSuffix(saved, original) {
		t.Fatalf("failed to preserve settings: %v", err)
	}
	var config struct {
		Values ModelOverrides `toml:"sandbox_model_overrides"`
	}
	if err := toml.Unmarshal(saved, &config); err != nil {
		t.Fatal(err)
	}
	role := config.Values["default"]
	if role["flat_actions"] != false || role["profile_model"] != "openai:qwen/qwen3.6-35b-a3b" || role["model"] != nil || config.Values["planner"]["profile_model"] != "anthropic:claude-opus" {
		t.Fatal(config.Values)
	}
	same, err := replaceModelOverrides(saved, input)
	if err != nil || !bytes.Equal(saved, same) {
		t.Fatal("repeated set changed the config", err)
	}
	replaced, err := replaceModelOverrides(saved, ModelOverrides{"default": {"coordinate_scale": "pixels"}})
	if err != nil || bytes.Contains(replaced, []byte("flat_actions")) || bytes.Contains(replaced, []byte("parallel_tool_calls")) {
		t.Fatal("stale settings from first file", err)
	}
	reset, err := replaceModelOverrides(replaced, nil)
	if err != nil || !bytes.Equal(reset, original) {
		t.Fatal("reset did not restore original bytes", err)
	}
}

func TestOverridesStayBoundAcrossProfileSync(t *testing.T) {
	saved, err := replaceModelOverrides([]byte(managedConfig), ModelOverrides{"default": {"flat_actions": true}})
	if err != nil {
		t.Fatal(err)
	}
	updated, err := RewriteModelProfiles(saved, map[string]string{"noca/general": "openai:gpt-6", "noca/planning": "anthropic:claude-opus"})
	if err != nil {
		t.Fatal(err)
	}
	first, rest, _ := bytes.Cut(updated, []byte("\n"))
	if !bytes.Contains(first, []byte("openai:qwen/qwen3.6-35b-a3b")) || !bytes.Contains(rest, []byte("openai:gpt-6")) {
		t.Fatal("sync changed override binding or missed current route")
	}
}

func TestOverrideRejections(t *testing.T) {
	for _, tc := range []struct{ cfg, role, hint string }{
		{managedConfig, "default", "other-model"},
		{strings.ReplaceAll(managedConfig, "openai:qwen/qwen3.6-35b-a3b", "openai:invalid id"), "default", "noca/general"},
		{strings.ReplaceAll(managedConfig, "openai:qwen/qwen3.6-35b-a3b", "openai:sk-private"), "default", "noca/general"},
		{managedConfig, "vision", "noca/general"},
		{strings.ReplaceAll(managedConfig, "host.openshell.internal", "direct.example"), "default", "noca/general"},
		{managedConfig + "\n[sandbox_model_overrides.default]\nflat_actions=true\n", "default", "noca/general"},
	} {
		updated, err := replaceModelOverrides([]byte(tc.cfg), ModelOverrides{tc.role: {"model": tc.hint, "flat_actions": true}})
		if err == nil || updated != nil {
			t.Fatal("accepted conflicting or unmanaged settings")
		}
	}
}
