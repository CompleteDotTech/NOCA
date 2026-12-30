// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandboxcfg

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"maps"
	"strings"

	"github.com/NVIDIA/NOCA/internal/inferenceendpoint"
	"github.com/pelletier/go-toml/v2"
)

const overridesKey = "sandbox_model_overrides"

// UpdateModelOverrides replaces only the CLI-owned compatibility settings. A
// reset works even if a route has since been removed. Commit the route sync and
// the overrides together so a rejected file never partially updates a sandbox.
func UpdateModelOverrides(ctx context.Context, runtime CommandRunner, target string, profiles map[string]string, overrides ModelOverrides) error {
	return updateModelConfig(ctx, runtime, target, func(data []byte) ([]byte, error) {
		if overrides != nil {
			updated, err := RewriteModelProfiles(data, profiles)
			if err != nil {
				return nil, err
			}
			data = updated
		}
		return replaceModelOverrides(data, overrides)
	})
}

// Keep the managed value in one leading inline table. This leaves all other
// TOML bytes intact, including operator comments and credential references.
func replaceModelOverrides(data []byte, overrides ModelOverrides) ([]byte, error) {
	var cfg map[string]any
	if err := toml.Unmarshal(data, &cfg); err != nil {
		return nil, errors.New("invalid sandbox agent TOML")
	}
	if _, exists := cfg[overridesKey]; exists {
		first, rest, _ := bytes.Cut(data, []byte("\n"))
		var header map[string]any
		if !bytes.HasPrefix(first, []byte(overridesKey+" = {")) || toml.Unmarshal(first, &header) != nil {
			return nil, errors.New("cannot safely replace a manually edited sandbox_model_overrides table")
		}
		data = rest
	}
	if overrides == nil {
		return data, nil
	}
	models, _ := cfg["models"].(map[string]any)
	bound := make(ModelOverrides, len(overrides))
	for role, fields := range overrides {
		model, _ := models[role].(map[string]any)
		entry, err := bindModelOverride(model, fields)
		if err != nil {
			return nil, fmt.Errorf("models.%s: %w", role, err)
		}
		bound[role] = entry
	}
	var buf bytes.Buffer
	if err := toml.NewEncoder(&buf).SetTablesInline(true).Encode(map[string]any{overridesKey: bound}); err != nil {
		return nil, errors.New("cannot encode sandbox model settings")
	}
	if bytes.Count(buf.Bytes(), []byte("\n")) != 1 {
		return nil, errors.New("expected a single line of sandbox model settings")
	}
	buf.Write(data)
	return buf.Bytes(), nil
}

func bindModelOverride(model, fields map[string]any) (map[string]any, error) {
	base, _ := model["base_url"].(string)
	if strings.TrimSuffix(base, "/") != inferenceendpoint.BaseURL {
		return nil, errors.New("expected a configured managed router role")
	}
	profile, _ := model["profile_model"].(string)
	provider, upstream, ok := strings.Cut(profile, ":")
	// An unreadable binding would also block the task check used by reset.
	if !ok || !providerType.MatchString(provider) || len(profile) > 1024 ||
		!modelHint.MatchString(profile) || credentialHint.MatchString(profile) {
		return nil, errors.New("expected a valid router profile before setting overrides")
	}
	if hint, ok := fields["model"].(string); ok && hint != model["model"] && !strings.EqualFold(hint, upstream) {
		return nil, errors.New("model does not match the current route; check sandbox config view")
	}
	entry := maps.Clone(fields)
	delete(entry, "model")
	entry["profile_model"] = profile
	return entry, nil
}
