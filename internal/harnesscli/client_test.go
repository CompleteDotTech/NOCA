// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package harnesscli

import (
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/NVIDIA/NOCA/internal/openshell"
	"github.com/NVIDIA/NOCA/internal/sandboxpkg"
)

func TestUnsupportedRuntimeNeverDispatchesOldCommands(t *testing.T) {
	for _, runtime := range []string{"", "legacy", "unknown"} {
		t.Run(runtime, func(t *testing.T) {
			client := &Client{AgentRuntime: runtime, Runtime: nativeTestRunner(func(args []string) (openshell.Result, error) {
				t.Fatalf("unsupported runtime dispatched %v", args)
				return openshell.Result{}, nil
			})}
			for name, call := range map[string]func() error{
				"start": func() error { return client.Start(t.Context(), "sbx", "t1", "query", "") },
				"stop":  func() error { return client.Stop(t.Context(), "sbx", "t1", "") },
				"list":  func() error { _, err := client.List(t.Context(), "sbx", ""); return err },
				"logs":  func() error { _, err := client.Logs(t.Context(), "sbx", "t1", "", runtime, 10); return err },
				"tools": func() error { _, err := client.ToolCatalog(t.Context(), "sbx", false); return err },
				"lite":  func() error { _, err := client.LiteView(t.Context(), "sbx"); return err },
			} {
				if err := call(); err == nil || !strings.Contains(err.Error(), "recreate") {
					t.Fatalf("%s: %v", name, err)
				}
			}
		})
	}
}

func TestCurrentLiteCommandsPreserveArgumentsAndResults(t *testing.T) {
	var got []string
	client := &Client{AgentRuntime: sandboxpkg.RuntimeNative, Runtime: nativeTestRunner(func(args []string) (openshell.Result, error) {
		command, rest := nativeTestCommand(args)
		got = append([]string{command}, rest...)
		return nativeResponse(`{"session_id":"s1"}`), nil
	})}
	for name, tc := range map[string]struct {
		call func() (json.RawMessage, error)
		want []string
	}{
		"request": {func() (json.RawMessage, error) {
			return client.LiteRequest(t.Context(), "sbx", LiteRequest{Service: " browser ", Method: "post", Path: " /navigation/go_to_url ", JSON: `{"url":"https://example.com"}`, Params: []string{"wait=true"}})
		}, []string{"lite-request", "--service", "browser", "--method", "POST", "--path", "/navigation/go_to_url", "--json", `{"url":"https://example.com"}`, "--param", "wait=true"}},
		"start": {func() (json.RawMessage, error) {
			return client.LiteSessionStart(t.Context(), "sbx", LiteSessionStartOptions{SessionID: " s1 ", Force: true})
		}, []string{"lite-start", "--session-id", "s1", "--force"}},
		"empty session": {func() (json.RawMessage, error) {
			return client.LiteSessionStart(t.Context(), "sbx", LiteSessionStartOptions{SessionID: " "})
		}, []string{"lite-start"}},
		"terminate": {func() (json.RawMessage, error) {
			return client.LiteSessionTerminate(t.Context(), "sbx", LiteSessionTerminateOptions{Status: "succeeded"})
		}, []string{"lite-terminate", "--status", "succeeded"}},
		"view":  {func() (json.RawMessage, error) { return client.LiteView(t.Context(), "sbx") }, []string{"lite-view"}},
		"tools": {func() (json.RawMessage, error) { return client.ToolCatalog(t.Context(), "sbx", true) }, []string{"lite-tools"}},
	} {
		t.Run(name, func(t *testing.T) {
			data, err := tc.call()
			if err != nil || string(data) != `{"session_id":"s1"}` || !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("result=%s args=%v error=%v", data, got, err)
			}
		})
	}
}

func TestCurrentLiteReturnsRuntimeErrors(t *testing.T) {
	failure := errors.New("exec failed")
	client := &Client{AgentRuntime: sandboxpkg.RuntimeNative, Runtime: nativeTestRunner(func([]string) (openshell.Result, error) { return openshell.Result{}, failure })}
	if _, err := client.LiteView(t.Context(), "sbx"); !errors.Is(err, failure) {
		t.Fatalf("error=%v", err)
	}
}

func TestStartResumeMissingTaskReturnsHelpfulError(t *testing.T) {
	t.Setenv("NOCA_CREDENTIAL_ROOT", t.TempDir())
	client := &Client{AgentRuntime: sandboxpkg.RuntimeNative, Runtime: nativeTestRunner(func(args []string) (openshell.Result, error) {
		command, _ := nativeTestCommand(args)
		switch command {
		case "list":
			return nativeResponse(`{"tasks":[]}`), nil
		case "status":
			return openshell.Result{Stdout: `{"ok":false,"error":{"code":"task_not_found"}}`}, errors.New("exit 4")
		default:
			t.Fatalf("unexpected launch: %v", args)
			return openshell.Result{}, nil
		}
	})}
	if err := client.Start(t.Context(), "sbx", "missing", "", ""); err == nil || !strings.Contains(err.Error(), "does not exist; pass --query") {
		t.Fatalf("error=%v", err)
	}
}

func TestListAndActiveTaskUseCurrentTaskStore(t *testing.T) {
	client := &Client{AgentRuntime: sandboxpkg.RuntimeCodex, Runtime: nativeTestRunner(func(args []string) (openshell.Result, error) {
		command, _ := nativeTestCommand(args)
		if command != "list" {
			t.Fatalf("unexpected metadata lookup: %v", args)
		}
		return nativeResponse(`{"tasks":[{"task_id":"done","status":"stopped"},{"task_id":"active","status":"running","query":"hello"}]}`), nil
	})}
	raw, err := client.List(t.Context(), "sbx", "")
	var payload listResponse
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &payload); err != nil || len(payload.Tasks) != 2 {
		t.Fatalf("list=%s,error=%v", raw, err)
	}
	active, err := client.ActiveTask(t.Context(), "sbx", "")
	if err != nil || active == nil || active.TaskID != "active" || active.OriginalQuery != "hello" {
		t.Fatalf("task=%+v,error=%v", active, err)
	}
}

func TestLogsUsePersistedEventsAndLimit(t *testing.T) {
	for _, runtime := range []string{sandboxpkg.RuntimeNative, sandboxpkg.RuntimeCodex} {
		t.Run(runtime, func(t *testing.T) {
			client := &Client{AgentRuntime: runtime, Runtime: nativeTestRunner(func(args []string) (openshell.Result, error) {
				command, _ := nativeTestCommand(args)
				if command != "events" {
					t.Fatalf("unexpected file-log access: %v", args)
				}
				return nativeResponse(`{"events":[{"seq":1,"kind":"old"},{"seq":2,"kind":"new"},{"seq":3,"kind":"newest"}]}`), nil
			})}
			output, err := client.Logs(t.Context(), "sbx", "t1", "/runs", runtime, 2)
			if err != nil || strings.Contains(output, `"old"`) || !strings.Contains(output, "newest") {
				t.Fatalf("logs=%s,error=%v", output, err)
			}
		})
	}
}

func TestLogsAllowsEmptyEventHistory(t *testing.T) {
	client := &Client{AgentRuntime: sandboxpkg.RuntimeCodex, Runtime: nativeTestRunner(func([]string) (openshell.Result, error) { return nativeResponse(`{"events":[]}`), nil })}
	output, err := client.Logs(t.Context(), "sbx", "t1", "", "codex", 0)
	if err != nil || !strings.Contains(output, `"events":[]`) {
		t.Fatalf("logs=%s,error=%v", output, err)
	}
}

func TestValidateLiteSessionTerminateRejectsBadInput(t *testing.T) {
	for _, status := range []string{"done", "success"} {
		if err := ValidateLiteSessionTerminate(LiteSessionTerminateOptions{Status: status}); err == nil || !strings.Contains(err.Error(), "--status must be one of succeeded, failed, or interrupted") {
			t.Fatalf("status %s: %v", status, err)
		}
	}
}

func TestValidateLiteRequestRejectsBadInput(t *testing.T) {
	for _, tc := range []struct {
		req  LiteRequest
		want string
	}{
		{LiteRequest{Service: "mail", Method: "GET", Path: "/health"}, "--service"},
		{LiteRequest{Service: "terminal", Method: "PUT", Path: "/status"}, "--method"},
		{LiteRequest{Service: "computer", Path: "/health"}, "--method"},
		{LiteRequest{Service: "computer", Method: "GET", Path: "health"}, "must start with /"},
		{LiteRequest{Service: "browser", Method: "POST", Path: "/go", JSON: `{"session_id":`}, "--json"},
		{LiteRequest{Service: "terminal", Method: "GET", Path: "/health", Params: []string{"verbose"}}, "--param"},
		{LiteRequest{Service: "terminal", Method: "GET", Path: "/status", Timeout: -1}, "--timeout"},
		{LiteRequest{Service: "terminal", Method: "GET", Path: "/status", Timeout: 601}, "--timeout"},
	} {
		if err := ValidateLiteRequest(tc.req); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Fatalf("request=%+v,error=%v", tc.req, err)
		}
	}
}
