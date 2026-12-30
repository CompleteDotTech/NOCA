// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package harnesscli

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/NVIDIA/NOCA/internal/config"
	"github.com/NVIDIA/NOCA/internal/sandboxcfg"
	"github.com/NVIDIA/NOCA/internal/sandboxpkg"
	"github.com/gofrs/flock"
)

// Hold the same per-sandbox lock across the idle check and either a settings
// change or task startup. The agent reads the file after the launcher returns.
func lockSandboxModels(ctx context.Context, target string) (func(), error) {
	dir := config.FilePath("model-locks")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("prepare sandbox model lock: %w", err)
	}
	name := fmt.Sprintf("%x.lock", sha256.Sum256([]byte(target)))
	lock := flock.New(filepath.Join(dir, name), flock.SetPermissions(0o600))
	locked, err := lock.TryLockContext(ctx, 25*time.Millisecond)
	if err != nil {
		return nil, fmt.Errorf("lock sandbox model settings: %w", err)
	}
	if !locked {
		return nil, errors.New("could not lock sandbox model settings")
	}
	return func() { _ = lock.Unlock() }, nil
}

// SandboxModelConfig uses the same task guard and agent as native task start.
// A view can be taken while a task is active and never writes the sandbox.
func (c *Client) SandboxModelConfig(ctx context.Context, target, runsDir, operation string, settings sandboxcfg.ModelOverrides) (json.RawMessage, error) {
	if c.AgentRuntime != sandboxpkg.RuntimeNative {
		return nil, errors.New("sandbox model configuration requires a native agent")
	}
	if operation == "view" {
		return c.previewModels(ctx, target, runsDir)
	}
	unlock, err := lockSandboxModels(ctx, target)
	if err != nil {
		return nil, err
	}
	defer unlock()
	active, err := c.ActiveTask(ctx, target, runsDir)
	if err != nil {
		return nil, err
	}
	if active != nil {
		return nil, fmt.Errorf("finish or stop task %s before changing sandbox model settings", active.TaskID)
	}
	switch operation {
	case "set":
		return nil, c.setModelOverrides(ctx, target, runsDir, settings)
	case "reset":
		return nil, sandboxcfg.UpdateModelOverrides(ctx, c.Runtime, target, nil, nil)
	default:
		return nil, errors.New("unknown sandbox config operation")
	}
}

func (c *Client) setModelOverrides(ctx context.Context, target, runsDir string, settings sandboxcfg.ModelOverrides) error {
	if c.AgentRuntime != sandboxpkg.RuntimeNative || len(settings) == 0 || len(c.ModelProfiles) == 0 {
		return errors.New("model settings require a native sandbox and configured router routes")
	}
	// Check compatibility before writing a key unknown to older agent images.
	if _, err := c.modelSettings(ctx, target, runsDir, nil); err != nil {
		return err
	}
	return sandboxcfg.UpdateModelOverrides(ctx, c.Runtime, target, c.ModelProfiles, settings)
}

// Only send the identities used by this sandbox. The host router may also
// contain private routes used by other sandboxes.
func (c *Client) previewModels(ctx context.Context, target, runsDir string) (json.RawMessage, error) {
	current, err := c.modelSettings(ctx, target, runsDir, nil)
	if err != nil || c.ModelProfiles == nil {
		return current, err
	}
	var roles map[string]struct {
		Model string `json:"model"`
	}
	if err := json.Unmarshal(current, &roles); err != nil {
		return nil, errors.New("invalid sandbox model settings response")
	}
	selected := make(map[string]string)
	for _, role := range roles {
		if profile, ok := c.ModelProfiles[role.Model]; ok {
			selected[role.Model] = profile
		}
	}
	return c.modelSettings(ctx, target, runsDir, selected)
}

func (c *Client) modelSettings(ctx context.Context, target, runsDir string, selected map[string]string) (json.RawMessage, error) {
	args := []string{"config", "--model-settings"}
	if selected != nil {
		profiles, err := json.Marshal(selected)
		if err != nil {
			return nil, err
		}
		args = append(args, "--model-profiles", string(profiles))
	}
	result, err := c.nativeExec(ctx, target, 30, runsDir, args...)
	if err != nil {
		return nil, errors.New("cannot inspect model settings; check the sandbox agent supports config --model-settings and its routes are configured")
	}
	return json.RawMessage(result.Stdout), nil
}
