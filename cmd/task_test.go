// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/spf13/cobra"

	"github.com/NVIDIA/NOCA/internal/config"
	"github.com/NVIDIA/NOCA/internal/openshell"
	"github.com/NVIDIA/NOCA/internal/sandbox"
	"github.com/NVIDIA/NOCA/internal/sandboxpkg"
)

func setTaskFlag(t *testing.T, cmd *cobra.Command, name, value string) {
	t.Helper()
	previous := cmd.Context()
	if previous == nil {
		previous = context.Background()
	}
	cmd.SetContext(t.Context())
	t.Cleanup(func() { cmd.SetContext(previous) })
	if err := cmd.Flags().Set(name, value); err != nil {
		t.Fatalf("Set(%q, %q) error = %v", name, value, err)
	}
}

func installSuccessfulTaskLinker(t *testing.T, sandboxID string) *fakeSandboxLinker {
	t.Helper()
	oldLinkerFactory := newSandboxLinker
	fake := &fakeSandboxLinker{ensureRecord: sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex,
		ID:           sandboxID,
		LinkedVM:     "vm-alpha",
		LinkedVMHost: "10.0.0.10",
	}}
	newSandboxLinker = func() (sandboxLinker, error) {
		return fake, nil
	}
	t.Cleanup(func() { newSandboxLinker = oldLinkerFactory })
	return fake
}

func installTaskSandboxRecord(t *testing.T, record sandbox.Record) {
	t.Helper()
	t.Setenv("HOME", t.TempDir())
	if err := sandbox.NewStore(config.SandboxesPath()).UpsertSandbox(record); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
}

func managedTaskArgs(args ...string) []string {
	return append([]string{"--gateway", "noca-test", "--gateway-endpoint", "https://127.0.0.1:8080", "--workspace", "default"}, args...)
}

func TestCodexExplicitApprovalFlagRejectedBeforeLinkOrExecution(t *testing.T) {
	installTaskSandboxRecord(t, sandbox.Record{ID: "codex-approval", AgentRuntime: sandboxpkg.RuntimeCodex})
	stubManagedGatewayManifest(t)
	oldResolver := resolveGatewayRuntime
	t.Cleanup(func() { resolveGatewayRuntime = oldResolver })
	runtime := &fakeGatewayRuntime{currentAgent: true}
	resolveGatewayRuntime = func(io.Writer) (gatewayCommandRunner, error) { return runtime, nil }
	for _, value := range []string{"true", "false"} {
		command := &cobra.Command{}
		command.Flags().Bool(approveToolsFlagName, false, "")
		setTaskFlag(t, command, approveToolsFlagName, value)
		err := runTaskStart(command, "codex-approval")
		if err == nil || !strings.Contains(err.Error(), "--approve-tools cannot be used") {
			t.Fatalf("flag=%s: %v", value, err)
		}
	}
	if len(runtime.argsHistory) != 0 {
		t.Fatalf("unexpected execution: %v", runtime.argsHistory)
	}
}

func TestCodexUnlinkedStartAndResumeDoNotExecute(t *testing.T) {
	installTaskSandboxRecord(t, sandbox.Record{ID: "unlinked-codex", AgentRuntime: sandboxpkg.RuntimeCodex})
	stubManagedGatewayManifest(t)
	oldResolver, oldLinker := resolveGatewayRuntime, newSandboxLinker
	t.Cleanup(func() { resolveGatewayRuntime = oldResolver; newSandboxLinker = oldLinker })
	runtime := &fakeGatewayRuntime{currentAgent: true}
	resolveGatewayRuntime = func(io.Writer) (gatewayCommandRunner, error) { return runtime, nil }
	newSandboxLinker = func() (sandboxLinker, error) {
		return &fakeSandboxLinker{ensureErr: errors.New("sandbox is not linked to a VM")}, nil
	}
	for _, query := range []string{"new task", ""} {
		command := &cobra.Command{}
		command.Flags().String(taskIDFlagName, "test-task", "")
		command.Flags().String("query", query, "")
		command.Flags().Bool(approveToolsFlagName, false, "")
		if err := runTaskStart(command, "unlinked-codex"); err == nil || !strings.Contains(err.Error(), "not linked") {
			t.Fatalf("query=%q: expected rejection, got %v", query, err)
		}
	}
	if len(runtime.argsHistory) != 0 {
		t.Fatalf("unlinked sandbox executed commands: %v", runtime.argsHistory)
	}
	record, err := sandbox.NewStore(config.SandboxesPath()).GetSandbox("unlinked-codex")
	if err != nil {
		t.Fatal(err)
	}
	if record.ActiveTaskID != "" {
		t.Fatalf("unlinked sandbox recorded task %q", record.ActiveTaskID)
	}
}

func TestTaskStartLaunchesHarnessCommand(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	stubManagedGatewayManifest(t)
	oldResolver := resolveGatewayRuntime
	oldLinkerFactory := newSandboxLinker
	defer func() { resolveGatewayRuntime = oldResolver }()
	defer func() { newSandboxLinker = oldLinkerFactory }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true,
		results: []openshell.Result{
			{Stdout: `{"tasks":[]}`},
			{Stdout: `{"ok":false,"error":{"code":"task_not_found","message":"missing"}}`},
			{Stdout: "123"},
			{Stdout: `{"events":[{"seq":1,"kind":"runner_acquired","data":{"pid":123}}]}`},
		},
	}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	newSandboxLinker = func() (sandboxLinker, error) {
		return &fakeSandboxLinker{ensureRecord: sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", LinkedVM: "vm-alpha"}}, nil
	}

	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed", LinkedVM: "vm-alpha"}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	var stdout bytes.Buffer
	taskStartCmd.SetOut(&stdout)
	setTaskFlag(t, taskStartCmd, "task-id", "task-1")
	setTaskFlag(t, taskStartCmd, "query", "open settings")
	if err := taskStartCmd.RunE(taskStartCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	got := strings.Join(fakeRuntime.argsHistory[2], " ")
	if !strings.Contains(got, "run_with_harness.py") || !strings.Contains(got, "--task-id' 'task-1' '--query' 'open settings'") {
		t.Fatalf("args = %q", got)
	}

	record, err := store.GetSandbox("sbx_123")
	if err != nil {
		t.Fatalf("GetSandbox() error = %v", err)
	}
	if record.ActiveTaskID != "task-1" {
		t.Fatalf("ActiveTaskID = %q, want %q", record.ActiveTaskID, "task-1")
	}
	if got := stdout.String(); got != "Started harness task task-1 in sandbox sbx_123\n" {
		t.Fatalf("stdout = %q", got)
	}
}

func TestTaskStartUsesCanonicalRunsDirOverStaleMetadata(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	stubManagedGatewayManifest(t)
	oldResolver := resolveGatewayRuntime
	oldLinkerFactory := newSandboxLinker
	defer func() { resolveGatewayRuntime = oldResolver }()
	defer func() { newSandboxLinker = oldLinkerFactory }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true,
		results: []openshell.Result{
			{Stdout: `{"tasks":[]}`},
			{Stdout: `{"ok":false,"error":{"code":"task_not_found","message":"missing"}}`},
			{Stdout: "123"},
			{Stdout: `{"events":[{"seq":1,"kind":"runner_acquired","data":{"pid":123}}]}`},
		},
	}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	newSandboxLinker = func() (sandboxLinker, error) {
		return &fakeSandboxLinker{ensureRecord: sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", LinkedVM: "vm-alpha"}}, nil
	}

	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex,
		ID:                "sbx_123",
		Mode:              "managed",
		LinkedVM:          "vm-alpha",
		ActiveTaskRunsDir: "/tmp/old-runs",
	}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	var stdout bytes.Buffer
	taskStartCmd.SetOut(&stdout)
	setTaskFlag(t, taskStartCmd, "task-id", "task-2")
	setTaskFlag(t, taskStartCmd, "query", "open settings")
	if err := taskStartCmd.RunE(taskStartCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	got := strings.Join(fakeRuntime.argsHistory[2], " ")
	if !strings.Contains(got, "'--state-dir' '/app/.noca_runs'") {
		t.Fatalf("args = %q", got)
	}
	if strings.Contains(got, "/tmp/old-runs") {
		t.Fatalf("args = %q", got)
	}

	record, err := store.GetSandbox("sbx_123")
	if err != nil {
		t.Fatalf("GetSandbox() error = %v", err)
	}
	if record.ActiveTaskRunsDir != "/app/.noca_runs" {
		t.Fatalf("ActiveTaskRunsDir = %q, want %q", record.ActiveTaskRunsDir, "/app/.noca_runs")
	}
}

func TestTaskEventsRejectsNonPositiveLimit(t *testing.T) {
	setTaskFlag(t, taskEventsCmd, "task-id", "task-1")
	setTaskFlag(t, taskEventsCmd, "limit", "0")
	t.Cleanup(func() {
		_ = taskEventsCmd.Flags().Set("limit", "0")
		taskEventsCmd.Flags().Lookup("limit").Changed = false
	})
	err := taskEventsCmd.RunE(taskEventsCmd, []string{"sbx_123"})
	if err == nil || !strings.Contains(err.Error(), "positive integer") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskLogsReadsCodexSQLiteEvents(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()
	t.Cleanup(func() {
		_ = taskLogsCmd.Flags().Set("limit", "0")
		taskLogsCmd.Flags().Lookup("limit").Changed = false
	})

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"command":"events","task_id":"task-1","ok":true,"data":{"events":[{"seq":1,"kind":"audit","data":{"message":"hello\n雪\u001b\u007f\u009b"}}]}}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}

	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{
		ID:                "sbx_123",
		Mode:              "managed",
		ActiveTaskID:      "task-1",
		ActiveTaskRunsDir: "/runs",
		AgentRuntime:      "codex",
	}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	var stdout bytes.Buffer
	taskLogsCmd.SetOut(&stdout)
	setTaskFlag(t, taskLogsCmd, "task-id", "task-1")
	setTaskFlag(t, taskLogsCmd, "limit", "2")
	if err := taskLogsCmd.RunE(taskLogsCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	output := stdout.String()
	if strings.ContainsAny(output, "\x1b\x7f\u009b") {
		t.Fatalf("raw control in task logs: %q", output)
	}
	var result struct {
		Events []struct{ Data map[string]string }
	}
	if err := json.Unmarshal(stdout.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if len(result.Events) != 1 || result.Events[0].Data["message"] != "hello\n雪\x1b\x7f\u009b" {
		t.Fatalf("task logs lost event content: %q", output)
	}
	got := strings.Join(fakeRuntime.args, " ")
	if !strings.Contains(got, "run_with_harness.py") || !strings.Contains(got, "events") || !strings.Contains(got, "/runs") {
		t.Fatalf("task logs should query native SQLite events, args = %q", got)
	}
}

func TestTaskStopUsesHarnessCommand(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, results: []openshell.Result{{Stdout: `{}`}, {Stdout: `{"status":"stopped"}`}}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}

	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex,
		ID:                "sbx_123",
		Mode:              "managed",
		ActiveTaskID:      "task-1",
		ActiveTaskRunsDir: "/tmp/old-runs",
	}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	var stdout bytes.Buffer
	taskStopCmd.SetOut(&stdout)
	setTaskFlag(t, taskStopCmd, "task-id", "task-1")
	if err := taskStopCmd.RunE(taskStopCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	got := strings.Join(fakeRuntime.argsHistory[0], " ")
	if !strings.Contains(got, "python3 /app/run_with_harness.py --config /app/config/config.toml --state-dir /tmp/old-runs stop --task-id task-1") {
		t.Fatalf("args = %q", got)
	}
	if got := stdout.String(); got != "Stopped\n" {
		t.Fatalf("stdout = %q", got)
	}
}

func TestTaskPausePrintsUpdatedHarnessState(t *testing.T) {
	stubManagedGatewayManifest(t)
	installTaskSandboxRecord(t, sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"})
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true,
		results: []openshell.Result{
			{Stdout: `{}`},
			{Stdout: `{"task_id":"task-1","status":"paused"}`},
		},
	}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}

	var stdout bytes.Buffer
	taskPauseCmd.SetOut(&stdout)
	setTaskFlag(t, taskPauseCmd, "task-id", "task-1")
	if err := taskPauseCmd.RunE(taskPauseCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	if got := stdout.String(); got != "Paused\n" {
		t.Fatalf("stdout = %q", got)
	}
	if len(fakeRuntime.argsHistory) != 2 {
		t.Fatalf("runtime calls = %d, want 2", len(fakeRuntime.argsHistory))
	}
}

func TestTaskInjectPrintsInjected(t *testing.T) {
	stubManagedGatewayManifest(t)
	installTaskSandboxRecord(t, sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"})
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}

	var stdout bytes.Buffer
	taskInjectCmd.SetOut(&stdout)
	setTaskFlag(t, taskInjectCmd, "task-id", "task-1")
	setTaskFlag(t, taskInjectCmd, "message", "Use Browser 1 for docs")
	if err := taskInjectCmd.RunE(taskInjectCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	got := strings.Join(fakeRuntime.args, " ")
	if !strings.Contains(got, "python3 /app/run_with_harness.py --config /app/config/config.toml --state-dir /app/.noca_runs replan --task-id task-1 --message Use Browser 1 for docs") {
		t.Fatalf("args = %q", got)
	}
	if got := stdout.String(); got != "Injected\n" {
		t.Fatalf("stdout = %q", got)
	}
}

func TestTaskRespondPrintsResponded(t *testing.T) {
	stubManagedGatewayManifest(t)
	installTaskSandboxRecord(t, sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"})
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}

	var stdout bytes.Buffer
	taskRespondCmd.SetOut(&stdout)
	setTaskFlag(t, taskRespondCmd, "task-id", "task-1")
	setTaskFlag(t, taskRespondCmd, "request-id", "req-1")
	setTaskFlag(t, taskRespondCmd, "message", "Use the overview page")
	if err := taskRespondCmd.RunE(taskRespondCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	got := strings.Join(fakeRuntime.args, " ")
	if !strings.Contains(got, "python3 /app/run_with_harness.py --config /app/config/config.toml --state-dir /app/.noca_runs respond --task-id task-1 --request-id req-1 --answer Use the overview page") {
		t.Fatalf("args = %q", got)
	}
	if got := stdout.String(); got != "Responded\n" {
		t.Fatalf("stdout = %q", got)
	}
}

func TestWriteTaskStateRequiresStateField(t *testing.T) {
	var stdout bytes.Buffer
	err := writeTaskState(&stdout, []byte(`{"task_id":"task-1"}`))
	if err == nil || !strings.Contains(err.Error(), "missing state") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskStatusPrintsHarnessJSON(t *testing.T) {
	stubManagedGatewayManifest(t)
	installTaskSandboxRecord(t, sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"})
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"task_id":"task-1","status":"running"}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}

	var stdout bytes.Buffer
	taskStatusCmd.SetOut(&stdout)
	setTaskFlag(t, taskStatusCmd, "task-id", "task-1")
	if err := taskStatusCmd.RunE(taskStatusCmd, []string{"sbx_123"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}
	if !strings.Contains(stdout.String(), `"state": "running"`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
	wantPrefix := []string{"--gateway", "noca-test", "--gateway-endpoint", "https://127.0.0.1:8080", "--workspace", "default"}
	if len(fakeRuntime.args) < len(wantPrefix) || strings.Join(fakeRuntime.args[:len(wantPrefix)], "\x00") != strings.Join(wantPrefix, "\x00") {
		t.Fatalf("legacy task record used an unscoped runtime: %#v", fakeRuntime.args)
	}
	record, err := sandbox.NewStore(config.SandboxesPath()).GetSandbox("sbx_123")
	if err != nil {
		t.Fatal(err)
	}
	if record.GatewayName != "" || record.GatewayEndpoint != "" {
		t.Fatalf("legacy task record was rewritten: %#v", record)
	}
}

func TestTaskListUsesRecordedGatewayAndWorkspace(t *testing.T) {
	stubManagedGatewayManifest(t)
	installTaskSandboxRecord(t, sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex,
		ID:              "sbx_scoped",
		Mode:            "managed",
		GatewayName:     "noca-test",
		GatewayEndpoint: "https://127.0.0.1:8080",
		Workspace:       "default",
	})
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"tasks":[]}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}

	var stdout bytes.Buffer
	taskListCmd.SetOut(&stdout)
	if err := taskListCmd.RunE(taskListCmd, []string{"sbx_scoped"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}
	wantPrefix := []string{
		"--gateway", "noca-test",
		"--gateway-endpoint", "https://127.0.0.1:8080",
		"--workspace", "default",
		"sandbox", "exec", "-n", "sbx_scoped",
	}
	if len(fakeRuntime.args) < len(wantPrefix) || strings.Join(fakeRuntime.args[:len(wantPrefix)], "\x00") != strings.Join(wantPrefix, "\x00") {
		t.Fatalf("args = %#v, want prefix %#v", fakeRuntime.args, wantPrefix)
	}
}

func TestTaskClientRejectsIncompleteGatewayBinding(t *testing.T) {
	stubManagedGatewayManifest(t)
	installTaskSandboxRecord(t, sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex,
		ID:          "sbx_incomplete",
		Mode:        "managed",
		GatewayName: "noca-owned",
	})
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		t.Fatal("resolveGatewayRuntime must not run for an incomplete binding")
		return nil, nil
	}

	_, err := newHarnessClient("sbx_incomplete")
	if err == nil || !strings.Contains(err.Error(), "incomplete gateway binding") {
		t.Fatalf("newHarnessClient() error = %v", err)
	}
}

func TestTaskViewRequiresLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	err := runTaskView(taskViewCmd, "sbx_123")
	if err == nil || !strings.Contains(err.Error(), "requires a Lite sandbox") || strings.Contains(err.Error(), "not implemented yet") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskSendRequiresLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	err := runTaskSend(taskSendCmd, "sbx_123")
	if err == nil || !strings.Contains(err.Error(), "requires a Lite sandbox") || strings.Contains(err.Error(), "not implemented yet") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskSendInvokesAgentLiteRequestWithDirectServiceFlags(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"status_code":200,"body":{"ok":true}}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	installSuccessfulTaskLinker(t, "sbx_lite")
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSendFlags(t)
	setTaskFlag(t, taskSendCmd, "service", "browser")
	setTaskFlag(t, taskSendCmd, "method", "POST")
	setTaskFlag(t, taskSendCmd, "path", "/navigation/go_to_url")
	setTaskFlag(t, taskSendCmd, "json", `{"session_id":"browser-1","url":"https://example.com"}`)

	var stdout bytes.Buffer
	taskSendCmd.SetOut(&stdout)
	if err := taskSendCmd.RunE(taskSendCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	wantArgs := managedTaskArgs(
		"sandbox", "exec", "-n", "sbx_lite", "--no-tty", "--timeout", "90", "--",
		"sh", "-c", "set -eu; if [ -f /app/runtime.env ]; then set -a; . /app/runtime.env; set +a; fi; exec \"$@\"", "noca-native",
		"python3", "-m", "noca_agent", "--config", "/app/config/config.toml", "--mcp-registry", "/sandbox/.noca/mcp/servers.yaml", "--state-dir", "/app/.noca_runs", "lite-request",
		"--service", "browser",
		"--method", "POST",
		"--path", "/navigation/go_to_url",
		"--json", `{"session_id":"browser-1","url":"https://example.com"}`,
	)
	if strings.Join(fakeRuntime.args, "\x00") != strings.Join(wantArgs, "\x00") {
		t.Fatalf("args = %#v, want %#v", fakeRuntime.args, wantArgs)
	}
	if !strings.Contains(stdout.String(), `"status_code": 200`) || !strings.Contains(stdout.String(), `"ok": true`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
}

func TestTaskSendPassesLiteQueryParams(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	installSuccessfulTaskLinker(t, "sbx_lite")
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSendFlags(t)
	setTaskFlag(t, taskSendCmd, "service", "terminal")
	setTaskFlag(t, taskSendCmd, "method", "POST")
	setTaskFlag(t, taskSendCmd, "path", "/command/working-directory")
	setTaskFlag(t, taskSendCmd, "param", "path=/workspace")

	var stdout bytes.Buffer
	taskSendCmd.SetOut(&stdout)
	if err := taskSendCmd.RunE(taskSendCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}
	got := strings.Join(fakeRuntime.args, " ")
	if !strings.Contains(got, "--param path=/workspace") {
		t.Fatalf("args = %#v, want query param", fakeRuntime.args)
	}
}

func TestTaskSendRejectsInvalidJSONBodyBeforeExec(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		t.Fatal("resolveGatewayRuntime should not be called for invalid JSON")
		return nil, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSendFlags(t)
	setTaskFlag(t, taskSendCmd, "service", "browser")
	setTaskFlag(t, taskSendCmd, "method", "POST")
	setTaskFlag(t, taskSendCmd, "path", "/navigation/go_to_url")
	setTaskFlag(t, taskSendCmd, "json", `{"session_id":`)

	err := taskSendCmd.RunE(taskSendCmd, []string{"sbx_lite"})
	if err == nil || !strings.Contains(err.Error(), "--json must be valid JSON") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskViewRequiresLinkedLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	oldLinkerFactory := newSandboxLinker
	defer func() { resolveGatewayRuntime = oldResolver }()
	defer func() { newSandboxLinker = oldLinkerFactory }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	newSandboxLinker = func() (sandboxLinker, error) {
		return &fakeSandboxLinker{ensureErr: errors.New("sandbox sbx_lite is not linked to a VM")}, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	err := runTaskView(taskViewCmd, "sbx_lite")
	if err == nil || !strings.Contains(err.Error(), "not linked to a VM") {
		t.Fatalf("error = %v", err)
	}
	if len(fakeRuntime.argsHistory) != 0 {
		t.Fatalf("runtime args = %#v, want no Lite runtime call", fakeRuntime.argsHistory)
	}
}

func TestTaskSendRequiresLinkedLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	oldLinkerFactory := newSandboxLinker
	defer func() { resolveGatewayRuntime = oldResolver }()
	defer func() { newSandboxLinker = oldLinkerFactory }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	newSandboxLinker = func() (sandboxLinker, error) {
		return &fakeSandboxLinker{ensureErr: errors.New("sandbox sbx_lite is not linked to a VM")}, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSendFlags(t)
	setTaskFlag(t, taskSendCmd, "service", "computer")
	setTaskFlag(t, taskSendCmd, "method", "GET")
	setTaskFlag(t, taskSendCmd, "path", "/screenshot/")

	err := runTaskSend(taskSendCmd, "sbx_lite")
	if err == nil || !strings.Contains(err.Error(), "not linked to a VM") {
		t.Fatalf("error = %v", err)
	}
	if len(fakeRuntime.argsHistory) != 0 {
		t.Fatalf("runtime args = %#v, want no Lite runtime call", fakeRuntime.argsHistory)
	}
}

func TestTaskViewInvokesAgentLiteScreenshotRequest(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"status_code":200,"body":{"screenshot":"abc"}}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	installSuccessfulTaskLinker(t, "sbx_lite")
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	var stdout bytes.Buffer
	taskViewCmd.SetOut(&stdout)
	if err := taskViewCmd.RunE(taskViewCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	wantArgs := managedTaskArgs(
		"sandbox", "exec", "-n", "sbx_lite", "--no-tty", "--timeout", "90", "--",
		"sh", "-c", "set -eu; if [ -f /app/runtime.env ]; then set -a; . /app/runtime.env; set +a; fi; exec \"$@\"", "noca-native",
		"python3", "-m", "noca_agent", "--config", "/app/config/config.toml", "--mcp-registry", "/sandbox/.noca/mcp/servers.yaml", "--state-dir", "/app/.noca_runs", "lite-view",
	)
	if strings.Join(fakeRuntime.args, "\x00") != strings.Join(wantArgs, "\x00") {
		t.Fatalf("args = %#v, want %#v", fakeRuntime.args, wantArgs)
	}
	if !strings.Contains(stdout.String(), `"screenshot": "abc"`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
}

func TestTaskSessionStartRequiresLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	err := runTaskSessionStart(taskSessionStartCmd, "sbx_123")
	if err == nil || !strings.Contains(err.Error(), "requires a Lite sandbox") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskSessionTerminateRequiresLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeCodex, ID: "sbx_123", Mode: "managed"}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}

	err := runTaskSessionTerminate(taskSessionTerminateCmd, "sbx_123")
	if err == nil || !strings.Contains(err.Error(), "requires a Lite sandbox") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskSessionStartRequiresLinkedLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	oldLinkerFactory := newSandboxLinker
	defer func() { resolveGatewayRuntime = oldResolver }()
	defer func() { newSandboxLinker = oldLinkerFactory }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	newSandboxLinker = func() (sandboxLinker, error) {
		return &fakeSandboxLinker{ensureErr: errors.New("sandbox sbx_lite is not linked to a VM")}, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionStartFlags(t)

	err := runTaskSessionStart(taskSessionStartCmd, "sbx_lite")
	if err == nil || !strings.Contains(err.Error(), "not linked to a VM") {
		t.Fatalf("error = %v", err)
	}
	if len(fakeRuntime.argsHistory) != 0 {
		t.Fatalf("runtime args = %#v, want no Lite runtime call", fakeRuntime.argsHistory)
	}
}

func TestTaskSessionTerminateRequiresLinkedLiteSandbox(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	oldLinkerFactory := newSandboxLinker
	defer func() { resolveGatewayRuntime = oldResolver }()
	defer func() { newSandboxLinker = oldLinkerFactory }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	newSandboxLinker = func() (sandboxLinker, error) {
		return &fakeSandboxLinker{ensureErr: errors.New("sandbox sbx_lite is not linked to a VM")}, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionTerminateFlags(t)

	err := runTaskSessionTerminate(taskSessionTerminateCmd, "sbx_lite")
	if err == nil || !strings.Contains(err.Error(), "not linked to a VM") {
		t.Fatalf("error = %v", err)
	}
	if len(fakeRuntime.argsHistory) != 0 {
		t.Fatalf("runtime args = %#v, want no Lite runtime call", fakeRuntime.argsHistory)
	}
}

func TestTaskSessionStartInvokesAgentLiteStart(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"session_id":"smoke-lite-1","status":"running"}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	installSuccessfulTaskLinker(t, "sbx_lite")
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionStartFlags(t)
	setTaskFlag(t, taskSessionStartCmd, "session-id", "smoke-lite-1")

	var stdout bytes.Buffer
	taskSessionStartCmd.SetOut(&stdout)
	if err := taskSessionStartCmd.RunE(taskSessionStartCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	wantArgs := managedTaskArgs(
		"sandbox", "exec", "-n", "sbx_lite", "--no-tty", "--timeout", "30", "--",
		"sh", "-c", "set -eu; if [ -f /app/runtime.env ]; then set -a; . /app/runtime.env; set +a; fi; exec \"$@\"", "noca-native",
		"python3", "-m", "noca_agent", "--config", "/app/config/config.toml", "--mcp-registry", "/sandbox/.noca/mcp/servers.yaml", "--state-dir", "/app/.noca_runs", "lite-start",
		"--session-id", "smoke-lite-1",
	)
	if strings.Join(fakeRuntime.args, "\x00") != strings.Join(wantArgs, "\x00") {
		t.Fatalf("args = %#v, want %#v", fakeRuntime.args, wantArgs)
	}
	if !strings.Contains(stdout.String(), `"session_id": "smoke-lite-1"`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
}

func TestTaskSessionStartPassesForceToAgentLiteStart(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"session_id":"new","replaced_session":{"session_id":"old"}}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	installSuccessfulTaskLinker(t, "sbx_lite")
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionStartFlags(t)
	setTaskFlag(t, taskSessionStartCmd, "session-id", "new")
	setTaskFlag(t, taskSessionStartCmd, "force", "true")

	var stdout bytes.Buffer
	taskSessionStartCmd.SetOut(&stdout)
	if err := taskSessionStartCmd.RunE(taskSessionStartCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	wantArgs := managedTaskArgs(
		"sandbox", "exec", "-n", "sbx_lite", "--no-tty", "--timeout", "30", "--",
		"sh", "-c", "set -eu; if [ -f /app/runtime.env ]; then set -a; . /app/runtime.env; set +a; fi; exec \"$@\"", "noca-native",
		"python3", "-m", "noca_agent", "--config", "/app/config/config.toml", "--mcp-registry", "/sandbox/.noca/mcp/servers.yaml", "--state-dir", "/app/.noca_runs", "lite-start",
		"--session-id", "new",
		"--force",
	)
	if strings.Join(fakeRuntime.args, "\x00") != strings.Join(wantArgs, "\x00") {
		t.Fatalf("args = %#v, want %#v", fakeRuntime.args, wantArgs)
	}
	if !strings.Contains(stdout.String(), `"replaced_session": {`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
}

func TestTaskSessionTerminateInvokesAgentLiteTerminateWithDefaults(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()

	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"status":"succeeded","report":"report.html"}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	installSuccessfulTaskLinker(t, "sbx_lite")
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionTerminateFlags(t)

	var stdout bytes.Buffer
	taskSessionTerminateCmd.SetOut(&stdout)
	if err := taskSessionTerminateCmd.RunE(taskSessionTerminateCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}

	wantArgs := managedTaskArgs(
		"sandbox", "exec", "-n", "sbx_lite", "--no-tty", "--timeout", "30", "--",
		"sh", "-c", "set -eu; if [ -f /app/runtime.env ]; then set -a; . /app/runtime.env; set +a; fi; exec \"$@\"", "noca-native",
		"python3", "-m", "noca_agent", "--config", "/app/config/config.toml", "--mcp-registry", "/sandbox/.noca/mcp/servers.yaml", "--state-dir", "/app/.noca_runs", "lite-terminate",
		"--status", "succeeded",
	)
	if strings.Join(fakeRuntime.args, "\x00") != strings.Join(wantArgs, "\x00") {
		t.Fatalf("args = %#v, want %#v", fakeRuntime.args, wantArgs)
	}
	if !strings.Contains(stdout.String(), `"report": "report.html"`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
}

func TestTaskSessionTerminateRejectsInvalidFlagsBeforeRuntime(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		t.Fatal("resolveGatewayRuntime should not be called for invalid terminate flags")
		return nil, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{AgentRuntime: sandboxpkg.RuntimeNative, ID: "sbx_lite", Mode: "managed", Lite: true}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionTerminateFlags(t)
	setTaskFlag(t, taskSessionTerminateCmd, "status", "done")

	err := taskSessionTerminateCmd.RunE(taskSessionTerminateCmd, []string{"sbx_lite"})
	if err == nil || !strings.Contains(err.Error(), "--status must be one of succeeded, failed, or interrupted") {
		t.Fatalf("error = %v", err)
	}
}

func TestNativeLiteSandboxUsesAgentLiteCommands(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()
	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"ok":true,"data":{"status_code":200}}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	installSuccessfulTaskLinker(t, "sbx_lite")
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{ID: "sbx_lite", Mode: "managed", Lite: true, AgentRuntime: sandboxpkg.RuntimeNative}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSendFlags(t)
	setTaskFlag(t, taskSendCmd, "service", "terminal")
	setTaskFlag(t, taskSendCmd, "method", "POST")
	setTaskFlag(t, taskSendCmd, "path", "/command/execute")
	setTaskFlag(t, taskSendCmd, "json", `{"command":"ls"}`)
	setTaskFlag(t, taskSendCmd, "timeout", "120")

	var stdout bytes.Buffer
	taskSendCmd.SetOut(&stdout)
	if err := taskSendCmd.RunE(taskSendCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}
	args := strings.Join(fakeRuntime.args, " ")
	if !strings.Contains(args, "--timeout 150 --") || !strings.Contains(args, `python3 -m noca_agent`) ||
		!strings.HasSuffix(args, `lite-request --service terminal --method POST --path /command/execute --json {"command":"ls"} --timeout 120`) {
		t.Fatalf("args = %s", args)
	}
	if !strings.Contains(stdout.String(), `"status_code": 200`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
}

func resetTaskSessionStartFlags(t *testing.T) {
	t.Helper()
	reset := func() {
		if flag := taskSessionStartCmd.Flags().Lookup("session-id"); flag != nil {
			_ = taskSessionStartCmd.Flags().Set("session-id", "")
			flag.Changed = false
		}
		if flag := taskSessionStartCmd.Flags().Lookup("force"); flag != nil {
			_ = taskSessionStartCmd.Flags().Set("force", "false")
			flag.Changed = false
		}
		taskSessionStartCmd.SetOut(nil)
	}
	reset()
	t.Cleanup(reset)
}

func resetTaskSessionTerminateFlags(t *testing.T) {
	t.Helper()
	reset := func() {
		for name, value := range map[string]string{"status": "succeeded"} {
			flag := taskSessionTerminateCmd.Flags().Lookup(name)
			if flag == nil {
				continue
			}
			_ = taskSessionTerminateCmd.Flags().Set(name, value)
			flag.Changed = false
		}
		taskSessionTerminateCmd.SetOut(nil)
	}
	reset()
	t.Cleanup(reset)
}

func resetTaskSendFlags(t *testing.T) {
	t.Helper()
	reset := func() {
		for _, name := range []string{"action", "service", "method", "path", "json", "timeout"} {
			flag := taskSendCmd.Flags().Lookup(name)
			if flag == nil {
				continue
			}
			_ = flag.Value.Set(flag.DefValue)
			flag.Changed = false
		}
		if flag := taskSendCmd.Flags().Lookup("param"); flag != nil {
			if value, ok := flag.Value.(interface{ Replace([]string) error }); ok {
				_ = value.Replace(nil)
			}
			flag.Changed = false
		}
		taskSendCmd.SetOut(nil)
	}
	reset()
	t.Cleanup(reset)
}

func TestTaskStartHelpMentionsConditionalQueryRequirement(t *testing.T) {
	var stdout bytes.Buffer
	taskStartCmd.SetOut(&stdout)
	taskStartCmd.SetErr(&stdout)

	if err := taskStartCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "start <target> --task-id <id> [--query") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "required for new tasks, omit for resume") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "--approve-tools") {
		t.Fatalf("tool approval option missing from help: %q", output)
	}
	if !strings.Contains(output, "--model-config") || !strings.Contains(output, "future tasks") {
		t.Fatalf("persistent model config option missing from help: %q", output)
	}
	if strings.Contains(output, "--runs-dir") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskHelpListsViewAndSend(t *testing.T) {
	var stdout bytes.Buffer
	taskCmd.SetOut(&stdout)
	taskCmd.SetErr(&stdout)

	if err := taskCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "view") || !strings.Contains(output, "send") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "session") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskEventsHelpMentionsRequiredTaskIDAndPositiveLimit(t *testing.T) {
	var stdout bytes.Buffer
	taskEventsCmd.SetOut(&stdout)
	taskEventsCmd.SetErr(&stdout)

	if err := taskEventsCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "events <target> --task-id <id> [--after SEQ] [--limit N]") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "Stable harness task identifier (required)") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "must be positive if provided") {
		t.Fatalf("help = %q", output)
	}
	if strings.Contains(output, "--runs-dir") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskHelpListsLogsCommand(t *testing.T) {
	var stdout bytes.Buffer
	taskCmd.SetOut(&stdout)
	taskCmd.SetErr(&stdout)

	if err := taskCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "logs") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskRespondHelpMentionsRequiredFlags(t *testing.T) {
	var stdout bytes.Buffer
	taskRespondCmd.SetOut(&stdout)
	taskRespondCmd.SetErr(&stdout)

	if err := taskRespondCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "respond <target> --task-id <id> --request-id <id> [--message") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "Feedback request ID (required)") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "Human response message") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskViewHelpMentionsStatelessLiteBehavior(t *testing.T) {
	var stdout bytes.Buffer
	taskViewCmd.SetOut(&stdout)
	taskViewCmd.SetErr(&stdout)

	if err := taskViewCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "view <target>") || strings.Contains(output, "--segment") {
		t.Fatalf("help = %q", output)
	}
	if strings.Contains(output, "Stable harness task identifier") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "does not use --task-id") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskSendHelpMentionsStatelessLiteBehavior(t *testing.T) {
	var stdout bytes.Buffer
	taskSendCmd.SetOut(&stdout)
	taskSendCmd.SetErr(&stdout)

	if err := taskSendCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "send <target> --service") {
		t.Fatalf("help = %q", output)
	}
	if strings.Contains(output, "Stable harness task identifier") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "Lite service group") || !strings.Contains(output, "HTTP method") || !strings.Contains(output, "JSON request body") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskSessionHelpListsStartAndTerminate(t *testing.T) {
	var stdout bytes.Buffer
	taskSessionCmd.SetOut(&stdout)
	taskSessionCmd.SetErr(&stdout)

	if err := taskSessionCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "start") || !strings.Contains(output, "status") || !strings.Contains(output, "terminate") {
		t.Fatalf("help = %q", output)
	}
}

func TestTaskSendActionFlagMarkedDeprecated(t *testing.T) {
	flag := taskSendCmd.Flags().Lookup("action")
	if flag == nil {
		t.Fatal("action flag missing")
	}
	if flag.Deprecated != "use --service, --method, --path, and --json" {
		t.Fatalf("action flag deprecation = %q", flag.Deprecated)
	}
}

func TestTaskPlanShowHelpMentionsExactOneSelectorRule(t *testing.T) {
	var stdout bytes.Buffer
	taskPlanShowCmd.SetOut(&stdout)
	taskPlanShowCmd.SetErr(&stdout)

	if err := taskPlanShowCmd.Help(); err != nil {
		t.Fatalf("Help() error = %v", err)
	}

	output := stdout.String()
	if !strings.Contains(output, "show <target> --task-id <id> (--latest | --version <v>)") {
		t.Fatalf("help = %q", output)
	}
	if !strings.Contains(output, "exactly one of --latest or --version must be provided") {
		t.Fatalf("help = %q", output)
	}
}

func TestLoginReturnsNotImplemented(t *testing.T) {
	err := loginCmd.RunE(loginCmd, nil)
	if err == nil || !strings.Contains(err.Error(), "noca login: not implemented") {
		t.Fatalf("error = %v", err)
	}
}

func TestAgentSkillInstallWritesSelectedSkill(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := agentSkillCmd.PersistentFlags().Set("agent", "codex"); err != nil {
		t.Fatalf("Set(agent) error = %v", err)
	}
	if err := agentSkillCmd.PersistentFlags().Set("dry-run", "false"); err != nil {
		t.Fatalf("Set(dry-run) error = %v", err)
	}
	t.Cleanup(func() {
		if err := agentSkillCmd.PersistentFlags().Set("agent", "all"); err != nil {
			t.Errorf("reset agent flag: %v", err)
		}
		if err := agentSkillCmd.PersistentFlags().Set("dry-run", "false"); err != nil {
			t.Errorf("reset dry-run flag: %v", err)
		}
	})

	var stdout bytes.Buffer
	agentSkillCmd.SetOut(&stdout)
	t.Cleanup(func() { agentSkillCmd.SetOut(nil) })
	if err := agentSkillCmd.RunE(agentSkillCmd, nil); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}
	if !strings.Contains(stdout.String(), "Installed Codex Skill") {
		t.Fatalf("stdout = %q, want Installed Codex Skill", stdout.String())
	}
	if _, err := os.Stat(filepath.Join(home, ".codex", "skills", "noca-cli", "SKILL.md")); err != nil {
		t.Fatalf("expected Codex skill to be installed: %v", err)
	}
	if _, err := os.Stat(filepath.Join(home, ".claude", "skills", "noca-cli")); !os.IsNotExist(err) {
		t.Fatalf("Claude skill should not be installed for --agent codex, stat error = %v", err)
	}
}

func TestLogoutReturnsNotImplemented(t *testing.T) {
	err := logoutCmd.RunE(logoutCmd, nil)
	if err == nil || !strings.Contains(err.Error(), "noca logout: not implemented") {
		t.Fatalf("error = %v", err)
	}
}

func TestStatusReturnsNotImplemented(t *testing.T) {
	err := statusCmd.RunE(statusCmd, nil)
	if err == nil || !strings.Contains(err.Error(), "noca status: not implemented") {
		t.Fatalf("error = %v", err)
	}
}

func TestUpgradeReturnsNotImplemented(t *testing.T) {
	err := upgradeCmd.RunE(upgradeCmd, nil)
	if err == nil || !strings.Contains(err.Error(), "noca upgrade: not implemented") {
		t.Fatalf("error = %v", err)
	}
}

func resetTaskSessionStatusFlags(t *testing.T) {
	t.Helper()
	reset := func() {
		for _, name := range []string{"session-id", "limit"} {
			if flag := taskSessionStatusCmd.Flags().Lookup(name); flag != nil {
				_ = flag.Value.Set(flag.DefValue)
				flag.Changed = false
			}
		}
		taskSessionStatusCmd.SetOut(nil)
	}
	reset()
	t.Cleanup(reset)
}

func TestTaskSessionStatusUsesAgentLiteStatus(t *testing.T) {
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()
	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"ok":true,"data":{"session_id":"s1","request_count":2}}`}}
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		return fakeRuntime, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{ID: "sbx_lite", Mode: "managed", Lite: true, AgentRuntime: sandboxpkg.RuntimeNative}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionStatusFlags(t)
	setTaskFlag(t, taskSessionStatusCmd, "session-id", "s1")
	setTaskFlag(t, taskSessionStatusCmd, "limit", "5")

	var stdout bytes.Buffer
	taskSessionStatusCmd.SetOut(&stdout)
	if err := taskSessionStatusCmd.RunE(taskSessionStatusCmd, []string{"sbx_lite"}); err != nil {
		t.Fatalf("RunE() error = %v", err)
	}
	if args := strings.Join(fakeRuntime.args, " "); !strings.HasSuffix(args, "lite-status --session-id s1 --limit 5") {
		t.Fatalf("args = %s", args)
	}
	if !strings.Contains(stdout.String(), `"request_count": 2`) {
		t.Fatalf("stdout = %q", stdout.String())
	}
}

func TestTaskSessionStatusRejectsInvalidLimitBeforeRuntime(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	defer func() { resolveGatewayRuntime = oldResolver }()
	resolveGatewayRuntime = func(stdout io.Writer) (gatewayCommandRunner, error) {
		t.Fatal("resolveGatewayRuntime should not be called for an invalid limit")
		return nil, nil
	}
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{ID: "sbx_lite", Mode: "managed", Lite: true, AgentRuntime: sandboxpkg.RuntimeNative}); err != nil {
		t.Fatalf("UpsertSandbox() error = %v", err)
	}
	resetTaskSessionStatusFlags(t)
	setTaskFlag(t, taskSessionStatusCmd, "limit", "0")
	err := taskSessionStatusCmd.RunE(taskSessionStatusCmd, []string{"sbx_lite"})
	if err == nil || !strings.Contains(err.Error(), "--limit must be between 1 and 1000") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskEventsRejectsNegativeAfter(t *testing.T) {
	setTaskFlag(t, taskEventsCmd, "after", "-1")
	t.Cleanup(func() {
		_ = taskEventsCmd.Flags().Set("after", "0")
		taskEventsCmd.Flags().Lookup("after").Changed = false
	})
	if err := runTaskEvents(taskEventsCmd, "sbx"); err == nil || !strings.Contains(err.Error(), "--after must be a non-negative integer") {
		t.Fatalf("error = %v", err)
	}
}

func TestTaskEventsForwardsExplicitAfter(t *testing.T) {
	for _, after := range []string{"0", "1000"} {
		t.Run(after, func(t *testing.T) {
			testTaskEventsForwardsExplicitAfter(t, after)
		})
	}
}

func testTaskEventsForwardsExplicitAfter(t *testing.T, after string) {
	t.Helper()
	stubManagedGatewayManifest(t)
	t.Setenv("HOME", t.TempDir())
	oldResolver := resolveGatewayRuntime
	t.Cleanup(func() { resolveGatewayRuntime = oldResolver })
	fakeRuntime := &fakeGatewayRuntime{currentAgent: true, result: openshell.Result{Stdout: `{"ok":true,"data":{"events":[{"seq":1001,"kind":"progress","data":{}},{"seq":1002,"kind":"progress","data":{}}]}}`}}
	resolveGatewayRuntime = func(io.Writer) (gatewayCommandRunner, error) { return fakeRuntime, nil }
	store := sandbox.NewStore(config.SandboxesPath())
	if err := store.UpsertSandbox(sandbox.Record{ID: "sbx_123", Mode: "managed", AgentRuntime: sandboxpkg.RuntimeNative}); err != nil {
		t.Fatal(err)
	}
	for name, value := range map[string]string{"task-id": "t1", "after": after, "limit": "1"} {
		flag := taskEventsCmd.Flags().Lookup(name)
		oldValue, oldChanged := flag.Value.String(), flag.Changed
		t.Cleanup(func() { _ = flag.Value.Set(oldValue); flag.Changed = oldChanged })
		setTaskFlag(t, taskEventsCmd, name, value)
	}
	var stdout bytes.Buffer
	taskEventsCmd.SetOut(&stdout)
	t.Cleanup(func() { taskEventsCmd.SetOut(nil) })
	if err := runTaskEvents(taskEventsCmd, "sbx_123"); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(strings.Join(fakeRuntime.args, " "), "--after "+after+" --limit") {
		t.Fatalf("args = %v", fakeRuntime.args)
	}
	if !strings.Contains(stdout.String(), `"seq": 1001`) || strings.Contains(stdout.String(), `"seq": 1002`) {
		t.Fatalf("output = %s", stdout.String())
	}
}
