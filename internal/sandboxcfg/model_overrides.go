// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandboxcfg

import (
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"

	"github.com/pelletier/go-toml/v2"
)

// ModelOverrides contains compatibility settings by role. An optional model
// identifies the intended route and never changes where requests are sent.
type ModelOverrides map[string]map[string]any

const maxModelConfigBytes = 64 << 10

var (
	providerType   = regexp.MustCompile(`^[a-z0-9_-]+$`)
	modelHint      = regexp.MustCompile(`(?i)^[a-z0-9][a-z0-9._+-]*([/:][a-z0-9][a-z0-9._+-]*)*$`)
	credentialHint = regexp.MustCompile(`(?i)(^|[/:])(sk-|nvapi-|hf_|ghp_|github_pat_|AIza[0-9a-z_-]{35})`)
)

// ReadModelOverrides extracts only model compatibility fields. Never forward
// raw TOML or parser errors, which can include credentials from the source.
func ReadModelOverrides(path string) (ModelOverrides, error) {
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil, errors.New("model config must be a readable regular file")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, errors.New("cannot open model config")
	}
	defer func() { _ = file.Close() }()
	data, err := io.ReadAll(io.LimitReader(file, maxModelConfigBytes+1))
	if err != nil {
		return nil, errors.New("cannot read model config")
	}
	if len(data) > maxModelConfigBytes {
		return nil, errors.New("model config exceeds 64 KiB")
	}
	return parseModelOverrides(data)
}

func parseModelOverrides(data []byte) (ModelOverrides, error) {
	var root map[string]any
	if err := toml.Unmarshal(data, &root); err != nil {
		return nil, errors.New("invalid model config TOML")
	}
	// The standalone examples include placeholders for the endpoint and VM.
	// Managed sandboxes already own both settings.
	if value, ok := root["services"]; ok {
		services, _ := value.(map[string]any)
		if len(services) != 1 || services["base_host"] != "target.example" {
			return nil, errors.New("model config cannot change sandbox services")
		}
		delete(root, "services")
	}
	models, _ := root["models"].(map[string]any)
	if len(root) != 1 || len(models) == 0 {
		return nil, errors.New("model config must contain only [models.<role>] tables")
	}
	out := make(ModelOverrides, len(models))
	for role, value := range models {
		switch role {
		case "default", "planner", "computer_use", "browser_use", "terminal_use", "vision":
		default:
			return nil, errors.New("unsupported model role")
		}
		fields, _ := value.(map[string]any)
		if err := validateModelOverrides(fields); err != nil {
			return nil, err
		}
		out[role] = fields
	}
	return out, nil
}

func validateModelOverrides(fields map[string]any) error {
	hasOverride := false
	for key, value := range fields {
		switch key {
		case "base_url":
			if value != "https://your-model-endpoint.example/v1" {
				return errors.New("model config cannot change the sandbox endpoint")
			}
			delete(fields, key)
			continue
		case "model":
			name, _ := value.(string)
			if len(name) > 512 || !modelHint.MatchString(name) || credentialHint.MatchString(name) {
				return errors.New("model must be a model ID or router alias")
			}
			continue
		}
		if err := validateCompatibilityField(key, value); err != nil {
			return err
		}
		hasOverride = true
	}
	if !hasOverride {
		return errors.New("each model role requires at least one compatibility setting")
	}
	return nil
}

func validateCompatibilityField(key string, value any) error {
	switch key {
	case "coordinate_scale":
		scale, _ := value.(int64)
		if value != "pixels" && (scale < 1 || scale > 1_000_000) {
			return errors.New("coordinate_scale must be pixels or an integer from 1 to 1000000")
		}
	case "flat_actions", "constrained_planner_schema", "repair_json_arguments",
		"parallel_tool_calls", "force_tool_calls", "omit_tool_patterns":
		if _, ok := value.(bool); !ok {
			return fmt.Errorf("%s must be a boolean", key)
		}
	default:
		return errors.New("model config accepts only model compatibility settings")
	}

	return nil
}
