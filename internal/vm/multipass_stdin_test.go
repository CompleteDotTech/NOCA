// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"encoding/base64"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

type stdinCommandRunner struct {
	recordingCommandRunner
	input string
	err   error
}

func (r *stdinCommandRunner) RunWithStdin(_ context.Context, input io.Reader, name string, args ...string) (string, error) {
	data, err := io.ReadAll(input)
	if err != nil {
		return "", err
	}
	r.input = string(data)
	r.calls = append(r.calls, commandCall{Name: name, Args: append([]string(nil), args...)})
	return "", r.err
}

func TestMultipassCredentialScriptUsesStdinAndSuppressesSensitiveDiagnostics(t *testing.T) {
	const secret = "distinctive-multipass-password"
	script := guestPasswordSetupCommand("ubuntu", secret)
	for _, fail := range []bool{false, true} {
		runner := &stdinCommandRunner{}
		if fail {
			runner.err = errors.New(script + base64.StdEncoding.EncodeToString([]byte(secret)))
		}
		client := &MultipassClient{Runner: runner}
		err := client.ExecWithStdin(context.Background(), "vm-test", script, "bash", "-s")
		if (err != nil) != fail {
			t.Fatalf("failure = %t, err = %v", fail, err)
		}
		if err != nil && strings.Contains(err.Error(), secret) {
			t.Fatal("credential-bearing command error leaked its input")
		}
		if runner.input != script+"\n" || strings.Join(runner.calls[0].Args, " ") != "exec vm-test -- bash -s" {
			t.Fatal("script was not delivered only through stdin")
		}
	}
}

func TestMultipassCredentialStdinRequiresSupportingRunner(t *testing.T) {
	runner := &recordingCommandRunner{}
	client := &MultipassClient{Runner: runner}
	if err := client.ExecWithStdin(context.Background(), "vm-test", "private", "bash", "-s"); err == nil || len(runner.calls) != 0 {
		t.Fatal("unsupported runner must fail without falling back to argv")
	}
}

func TestMultipassPrivateFailureSuppressesAllDiagnostics(t *testing.T) {
	const secret = "synthetic-secret-that-must-stay-private"
	for _, tc := range []struct{ output, want string }{
		{"NOCA_DESKTOP_STAGE=packages\n" + secret, "credential setup"},
		{"NOCA_DESKTOP_STAGE=packages\nNOCA_DESKTOP_STAGE=chromium\n" + secret, "credential setup"},
		{"NOCA_DESKTOP_STAGE=service_startup\nNOCA_DESKTOP_STAGE=" + secret, "credential setup"},
		{"NOCA_DESKTOP_STAGE=" + secret, "credential setup"},
	} {
		runner := &stdinCommandRunner{err: commandError{Output: tc.output, Err: errors.New("failed: " + secret)}}
		client := &MultipassClient{Runner: runner}
		err := client.ExecWithStdin(context.Background(), "vm-test", secret, "bash", "-s")
		if err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), secret) {
			t.Fatalf("unsafe or missing diagnostic: %v", err)
		}
	}
}

func TestMultipassCredentialScriptSubprocessDoesNotExposeInput(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("subprocess fixture uses a POSIX shell")
	}
	dir := t.TempDir()
	fixture := "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$MULTIPASS_ARG_TRACE\"\ncat >&2\nexit 1\n"
	if err := os.WriteFile(filepath.Join(dir, "multipass"), []byte(fixture), 0o700); err != nil {
		t.Fatal(err)
	}
	trace := filepath.Join(dir, "args")
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	t.Setenv("MULTIPASS_ARG_TRACE", trace)
	const secret = "secret-from-private-stdin"
	err := NewMultipassClient().ExecWithStdin(context.Background(), "vm-fixture", secret, "bash", "-s")
	if err == nil || strings.Contains(err.Error(), secret) {
		t.Fatalf("expected failure without leaking input: %v", err)
	}
	args, err := os.ReadFile(trace)
	if err != nil {
		t.Fatal(err)
	}
	if string(args) != "exec\nvm-fixture\n--\nbash\n-s\n" {
		t.Fatalf("unexpected subprocess arguments: %s", args)
	}
}

func TestMultipassLaunchStdinRequiresSupportingRunner(t *testing.T) {
	runner := &recordingCommandRunner{}
	client := &MultipassClient{Runner: runner}
	err := client.Launch(context.Background(), LaunchOptions{Name: "vm-test", CloudInit: "#cloud-config\n"})
	if err == nil || !strings.Contains(err.Error(), "does not support stdin") || len(runner.calls) != 0 {
		t.Fatalf("unsupported runner must fail before launch: calls=%v, err=%v", runner.calls, err)
	}
}

func TestMultipassLaunchPreservesFailure(t *testing.T) {
	cause := errors.New("launch failed: image unavailable")
	client := &MultipassClient{Runner: &stdinCommandRunner{err: cause}}
	err := client.Launch(context.Background(), LaunchOptions{Name: "vm-test", CloudInit: "#cloud-config\n"})
	if !errors.Is(err, cause) || !strings.Contains(err.Error(), "launch multipass vm \"vm-test\"") {
		t.Fatalf("Launch() error = %v, want launch context and original error", err)
	}
}

func TestMultipassLaunchSubprocessReadsCloudInitUntilEOF(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("subprocess fixture uses a POSIX shell")
	}
	dir := t.TempDir()
	fixture := "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$MULTIPASS_ARG_TRACE\"\ncat > \"$MULTIPASS_INPUT_TRACE\"\n"
	if err := os.WriteFile(filepath.Join(dir, "multipass"), []byte(fixture), 0o700); err != nil {
		t.Fatal(err)
	}
	argsPath, inputPath := filepath.Join(dir, "args"), filepath.Join(dir, "input")
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	t.Setenv("MULTIPASS_ARG_TRACE", argsPath)
	t.Setenv("MULTIPASS_INPUT_TRACE", inputPath)
	t.Setenv("TMPDIR", filepath.Join(dir, "missing"))
	cloudInit, err := BuildCloudInit(CloudInitOptions{Username: "ubuntu"})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	err = NewMultipassClient().Launch(ctx, LaunchOptions{
		Name: "vm-test", CPUs: 6, Memory: "8G", Disk: "40G",
		Timeout: 20 * time.Minute, CloudInit: cloudInit,
	})
	if err != nil {
		t.Fatalf("Launch() error = %v", err)
	}
	input, err := os.ReadFile(inputPath)
	if err != nil {
		t.Fatal(err)
	}
	if string(input) != cloudInit {
		t.Fatalf("stdin = %q, want %q", input, cloudInit)
	}
	args, err := os.ReadFile(argsPath)
	if err != nil {
		t.Fatal(err)
	}
	want := "launch\n24.04\n--name\nvm-test\n--cpus\n6\n--memory\n8G\n--disk\n40G\n--timeout\n1200\n--cloud-init\n-\n"
	if string(args) != want {
		t.Fatalf("argv = %q, want %q", args, want)
	}
}

func TestMultipassLaunchCanceledContext(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	dir := t.TempDir()
	if runtime.GOOS == "windows" {
		t.Skip("subprocess fixture uses a POSIX shell")
	}
	if err := os.WriteFile(filepath.Join(dir, "multipass"), []byte("#!/bin/sh\nexit 0\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	err := NewMultipassClient().Launch(ctx, LaunchOptions{Name: "vm-test", CloudInit: "#cloud-config\n"})
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("Launch() error = %v, want context.Canceled", err)
	}
}
