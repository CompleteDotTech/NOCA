// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package harnesscli

import (
	"context"
	"encoding/base64"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/NVIDIA/NOCA/internal/openshell"
	"github.com/NVIDIA/NOCA/internal/sandboxcfg"
	"github.com/NVIDIA/NOCA/internal/sandboxpkg"
)

type modelLaunch struct {
	config                   string
	probes, writes, launches int
	oldImage, active         bool
}

func (m *modelLaunch) run(args []string) (openshell.Result, error) {
	if args[len(args)-2] == "cat" {
		return openshell.Result{Stdout: m.config}, nil
	}
	if strings.Contains(strings.Join(args, " "), "os.replace(name,p)") {
		data, err := base64.StdEncoding.DecodeString(args[len(args)-1])
		m.config = string(data)
		m.writes++
		return openshell.Result{}, err
	}
	command, _ := nativeTestCommand(args)
	switch command {
	case "list":
		if m.active {
			return nativeResponse(`{"tasks":[{"task_id":"other","status":"paused"}]}`), nil
		}
		return nativeResponse(`{"tasks":[]}`), nil
	case "status":
		return openshell.Result{Stdout: `{"ok":false,"error":{"code":"task_not_found"}}`}, errors.New("missing")
	case "config":
		m.probes++
		if m.oldImage {
			return openshell.Result{}, errors.New("unsupported config command")
		}
		return nativeResponse(`{"default":{"model":"noca/general"}}`), nil
	case "shell":
		m.launches++
		if !strings.Contains(m.config, "flat_actions = false") {
			return openshell.Result{}, errors.New("launched before saving")
		}
		return openshell.Result{Stdout: "42"}, nil
	case "events":
		return nativeResponse(`{"events":[{"seq":1,"kind":"runner_acquired","data":{"pid":42}}]}`), nil
	}
	return openshell.Result{}, errors.New("unexpected command")
}

func testModelClient(m *modelLaunch) *Client {
	m.config = "[models.default]\nmodel='noca/general'\nbase_url='http://host.openshell.internal:8090/v1'\n"
	return &Client{Runtime: nativeTestRunner(m.run), AgentRuntime: sandboxpkg.RuntimeNative,
		ModelProfiles:  map[string]string{"noca/general": "openai:qwen4-35b-a3b"},
		ModelOverrides: sandboxcfg.ModelOverrides{"default": {"flat_actions": false}}}
}

func TestNativeStartSavesOnlyOnceBeforeLaunch(t *testing.T) {
	t.Setenv("NOCA_CREDENTIAL_ROOT", t.TempDir())
	var m modelLaunch
	client := testModelClient(&m)
	if err := client.Start(t.Context(), "sb", "first", "open settings", ""); err != nil {
		t.Fatal(err)
	}
	client.ModelOverrides = nil
	if err := client.Start(t.Context(), "sb", "second", "open mail", ""); err != nil {
		t.Fatal(err)
	}
	if m.probes != 1 || m.writes != 1 || m.launches != 2 {
		t.Fatalf("unexpected calls: %+v", m)
	}
}

func TestNativeStartProtectsOverridesUntilAcknowledged(t *testing.T) {
	t.Setenv("NOCA_CREDENTIAL_ROOT", t.TempDir())
	var m modelLaunch
	first, second := testModelClient(&m), testModelClient(&m)
	second.ModelOverrides["default"]["flat_actions"] = true
	checked := false
	first.Runtime = nativeTestRunner(func(args []string) (openshell.Result, error) {
		// The launcher returned a PID, but the runner is not yet visible in list.
		if command, _ := nativeTestCommand(args); command == "events" && !checked {
			checked = true
			checkModelChangesDuringStart(t, second)
		}
		return m.run(args)
	})
	if err := first.Start(t.Context(), "sb", "first", "open settings", ""); err != nil {
		t.Fatal(err)
	}
	if !checked || m.writes != 1 || m.launches != 1 || !strings.Contains(m.config, "flat_actions = false") {
		t.Fatalf("unexpected settings at startup: %+v", m)
	}
}

func checkModelChangesDuringStart(t *testing.T, other *Client) {
	t.Helper()
	for _, op := range []string{"start", "set", "reset"} {
		ctx, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
		var err error
		if op == "start" {
			err = other.Start(ctx, "sb", "second", "open mail", "")
		} else {
			_, err = other.SandboxModelConfig(ctx, "sb", "", op, other.ModelOverrides)
		}
		cancel()
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("competing %s should wait for startup, got %v", op, err)
		}
	}
	ctx, cancel := context.WithTimeout(t.Context(), time.Second)
	defer cancel()
	if _, err := other.SandboxModelConfig(ctx, "sb", "", "view", nil); err != nil {
		t.Fatalf("view during startup: %v", err)
	}
}

func TestNativeModelConfigRejectsUnsafeChanges(t *testing.T) {
	t.Setenv("NOCA_CREDENTIAL_ROOT", t.TempDir())
	for _, scenario := range []string{"active", "old image", "wrong route", "resume"} {
		t.Run(scenario, func(t *testing.T) {
			m := modelLaunch{active: scenario == "active", oldImage: scenario == "old image"}
			client := testModelClient(&m)
			query := "test"
			if scenario == "wrong route" {
				client.ModelOverrides["default"]["model"] = "different"
			}
			if scenario == "resume" {
				query = ""
			}
			if err := client.Start(t.Context(), "sb", "new", query, ""); err == nil {
				t.Fatal("expected rejection")
			}
			if m.writes != 0 || m.launches != 0 {
				t.Fatal("unexpected side effects", m)
			}
		})
	}
}

func TestActiveTaskAllowsOnlyModelView(t *testing.T) {
	t.Setenv("NOCA_CREDENTIAL_ROOT", t.TempDir())
	m := modelLaunch{active: true}
	client := testModelClient(&m)
	for _, action := range []string{"set", "reset"} {
		if _, err := client.SandboxModelConfig(t.Context(), "sb", "", action, client.ModelOverrides); err == nil {
			t.Fatal("accepted mutation with active task")
		}
	}
	if _, err := client.SandboxModelConfig(t.Context(), "sb", "", "view", nil); err != nil {
		t.Fatal(err)
	}
	if m.writes != 0 {
		t.Fatal("unexpected writes during active task")
	}
}
