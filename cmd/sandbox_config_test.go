// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/spf13/cobra"

	"github.com/NVIDIA/NOCA/internal/config"
	"github.com/NVIDIA/NOCA/internal/openshell"
	"github.com/NVIDIA/NOCA/internal/router"
	"github.com/NVIDIA/NOCA/internal/sandbox"
	"github.com/NVIDIA/NOCA/internal/sandboxpkg"
)

func setupModelConfig(t *testing.T) (*fakeGatewayRuntime, string) {
	t.Helper()
	seedRouterConfig(t, map[string]router.Route{
		"noca/general":   {Provider: "nvidia", Model: "qwen4-35b-a3b", Capability: router.CapabilityChat, Timeout: 60},
		"noca/unrelated": {Provider: "nvidia", Model: "unused-route", Capability: router.CapabilityChat, Timeout: 60},
	})
	stubManagedGatewayManifest(t)
	runtime := &fakeGatewayRuntime{currentAgent: true}
	old := resolveGatewayRuntime
	t.Cleanup(func() { resolveGatewayRuntime = old })
	resolveGatewayRuntime = func(io.Writer) (gatewayCommandRunner, error) { return runtime, nil }
	record := sandbox.Record{ID: "desktop", AgentRuntime: sandboxpkg.RuntimeNative}
	if err := sandbox.NewStore(config.SandboxesPath()).UpsertSandbox(record); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(t.TempDir(), "settings.toml")
	if err := os.WriteFile(file, []byte("[models.default]\nflat_actions = false\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return runtime, file
}

func runModelConfig(t *testing.T, args ...string) (string, error) {
	t.Helper()
	var out bytes.Buffer
	command := newSandboxConfigCommand()
	command.SetArgs(args)
	command.SetOut(&out)
	command.SetErr(io.Discard)
	err := command.ExecuteContext(t.Context())
	return out.String(), err
}

func modelConfigRunner(t *testing.T, stored *string) func([]string) (openshell.Result, error) {
	t.Helper()
	return func(args []string) (openshell.Result, error) {
		command := strings.Join(args, " ")
		switch {
		case strings.HasSuffix(command, " list"):
			return openshell.Result{Stdout: `{"tasks":[]}`}, nil
		case strings.Contains(command, "config --model-settings"):
			return openshell.Result{Stdout: `{"default":{"model":"noca/general","profile_model":"nvidia:qwen4-35b-a3b","effective":{"flat_actions":false}}}`}, nil
		case strings.Contains(command, "cat /app/config/config.toml"):
			return openshell.Result{Stdout: *stored}, nil
		case strings.Contains(command, "os.replace(name,p)"):
			data, err := base64.StdEncoding.DecodeString(args[len(args)-1])
			*stored = string(data)
			return openshell.Result{}, err
		}
		t.Fatalf("unexpected command: %v", args)
		return openshell.Result{}, nil
	}
}

func TestSandboxConfigSetViewReset(t *testing.T) {
	runtime, file := setupModelConfig(t)
	stored := "[models.default]\nmodel='noca/general'\nbase_url='http://host.openshell.internal:8090/v1'\n"
	runtime.runFn = modelConfigRunner(t, &stored)
	if _, err := runModelConfig(t, "set", "desktop", "--file", file); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(stored, "flat_actions = false") {
		t.Fatalf("missing model override in sandbox config: %s", stored)
	}

	out, err := runModelConfig(t, "view", "desktop")
	if err != nil || !json.Valid([]byte(out)) || !strings.Contains(out, `"flat_actions": false`) {
		t.Fatalf("view: %s, %v", out, err)
	}
	if args := strings.Join(runtime.args, " "); !strings.Contains(args, "config --model-settings") ||
		!strings.Contains(args, "nvidia:qwen4-35b-a3b") || strings.Contains(args, "NVIDIA_API_KEY") ||
		strings.Contains(args, "unused-route") {
		t.Fatalf("unexpected model view: %s", args)
	}

	// Recovery must still work after the router configuration becomes invalid.
	if err := os.WriteFile(config.RouterConfigPath(), []byte("["), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := runModelConfig(t, "reset", "desktop"); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(stored, "flat_actions") || !strings.Contains(stored, "noca/general") {
		t.Fatalf("unexpected reset: %s", stored)
	}
}

func TestTaskStartModelConfigIsOptionalAndRequiresNewTask(t *testing.T) {
	runtime, file := setupModelConfig(t)
	cmd := &cobra.Command{}
	cmd.Flags().String("query", "", "")
	cmd.Flags().String(modelConfigFlagName, "", "")
	client, err := newTaskStartClient(cmd, "desktop")
	if err != nil || client.ModelOverrides != nil {
		t.Fatalf("normal task should have no new overrides: %v", err)
	}
	setTaskFlag(t, cmd, modelConfigFlagName, file)
	if err := runTaskStart(cmd, "desktop"); err == nil || !strings.Contains(err.Error(), "--query") {
		t.Fatalf("resume should reject --model-config: %v", err)
	}
	setTaskFlag(t, cmd, "query", "open settings")
	client, err = newTaskStartClient(cmd, "desktop")
	if err != nil || client.ModelOverrides["default"]["flat_actions"] != false {
		t.Fatalf("new task should receive explicit false: %v", err)
	}
	setTaskFlag(t, cmd, modelConfigFlagName, "")
	if err := runTaskStart(cmd, "desktop"); err == nil || len(runtime.argsHistory) != 0 {
		t.Fatalf("invalid config should block launch: %v", err)
	}
}

func TestSandboxConfigRejectsUnsupportedRuntimes(t *testing.T) {
	for _, record := range []sandbox.Record{
		{ID: "codex", AgentRuntime: sandboxpkg.RuntimeCodex},
		{ID: "lite", AgentRuntime: sandboxpkg.RuntimeNative, Lite: true},
	} {
		t.Run(record.ID, func(t *testing.T) {
			installTaskSandboxRecord(t, record)
			_, err := runModelConfig(t, "view", record.ID)
			if err == nil || !strings.Contains(err.Error(), "regular native-agent sandbox") {
				t.Fatalf("view: %v", err)
			}
			cmd := &cobra.Command{}
			cmd.Flags().String("query", "open settings", "")
			cmd.Flags().String(modelConfigFlagName, "", "")
			setTaskFlag(t, cmd, modelConfigFlagName, "settings.toml")
			if err := runTaskStart(cmd, record.ID); err == nil || !strings.Contains(err.Error(), "regular native-agent sandbox") {
				t.Fatalf("task start: %v", err)
			}
		})
	}
}
