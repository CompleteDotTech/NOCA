// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandboxcfg

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestReadModelOverridesExamples(t *testing.T) {
	files, err := filepath.Glob("../../agent/examples/models/*.toml")
	if err != nil || len(files) < 11 {
		t.Fatalf("expected the bundled model examples, found %d: %v", len(files), err)
	}
	for _, path := range files {
		t.Run(filepath.Base(path), func(t *testing.T) {
			got, err := ReadModelOverrides(path)
			if err != nil {
				t.Fatal(err)
			}
			fields := got["default"]
			if len(got) != 1 || len(fields) < 2 || fields["model"] == nil || fields["base_url"] != nil {
				t.Fatalf("expected only the model hint and compatibility fields, got %v", got)
			}
		})
	}
}

func TestReadModelOverridesPreservesExplicitValues(t *testing.T) {
	got, err := ReadModelOverrides(writeModelConfig(t, `
[models.default]
model = "noca/general"
coordinate_scale = "pixels"
flat_actions = false
omit_tool_patterns = true
repair_json_arguments = false
[models.planner]
constrained_planner_schema = false
parallel_tool_calls = false
force_tool_calls = true
[models.computer_use]
coordinate_scale = 1
[models.vision]
coordinate_scale = 1000000
`))
	want := ModelOverrides{
		"default": {"model": "noca/general", "coordinate_scale": "pixels", "flat_actions": false,
			"omit_tool_patterns": true, "repair_json_arguments": false},
		"planner":      {"constrained_planner_schema": false, "parallel_tool_calls": false, "force_tool_calls": true},
		"computer_use": {"coordinate_scale": int64(1)},
		"vision":       {"coordinate_scale": int64(1_000_000)},
	}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, %v, want %v", got, err, want)
	}
}

func TestReadModelOverridesRejectsInvalidInputWithoutEchoingIt(t *testing.T) {
	const model = "[models.default]\n"
	const valid = model + "flat_actions = true\n"
	for name, input := range map[string]string{
		"empty":        "",
		"model only":   model + "model = 'noca/general'",
		"empty role":   valid + "[models.vision]",
		"unknown role": valid + "[models.PRIVATE]\ncoordinate_scale = 1000",
		"bad section":  valid + "[parser]\nenabled = true",
		"bad table":    "[models]\ndefault = true",
		"malformed":    valid + "PRIVATE = [",
		"duplicate":    valid + "flat_actions = false",
		"unknown":      valid + "PRIVATE = true",
		"transport":    valid + "api = 'responses'",
		"profile":      valid + "profile_model = 'PRIVATE'",
		"credential":   valid + "api_key = 'PRIVATE'",
		"service key":  valid + "[services]\nbase_host='target.example'\nauth_token='PRIVATE'",
		"service host": valid + "[services]\nbase_host='PRIVATE'",
		"endpoint":     valid + "base_url = 'https://PRIVATE.example'",
		"URL as ID":    valid + "model = 'https://PRIVATE.example'",
		"token as ID":  valid + "model = 'sk-PRIVATE'",
		"nested token": valid + "model = 'local:nvapi-PRIVATE'",
		"model type":   valid + "model = 123",
		"bool string":  valid + "parallel_tool_calls = 'false'",
		"scale type":   valid + "coordinate_scale = true",
		"scale string": valid + "coordinate_scale = '1000'",
		"scale small":  valid + "coordinate_scale = 0",
		"scale large":  valid + "coordinate_scale = 1000001",
		"oversized":    valid + "#" + strings.Repeat("x", maxModelConfigBytes),
	} {
		t.Run(name, func(t *testing.T) {
			got, err := ReadModelOverrides(writeModelConfig(t, input))
			if got != nil || err == nil || strings.Contains(err.Error(), "PRIVATE") {
				t.Fatal("expected an error with no file contents or partial overrides")
			}
		})
	}
	dir := t.TempDir()
	for _, path := range []string{dir, filepath.Join(dir, "missing")} {
		if _, err := ReadModelOverrides(path); err == nil {
			t.Fatal("expected a readable regular file to be required")
		}
	}
}

func writeModelConfig(t *testing.T, text string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "model.toml")
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}
