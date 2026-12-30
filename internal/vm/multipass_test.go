// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"errors"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestMultipassCheckRunsVersion(t *testing.T) {
	runner := &recordingCommandRunner{}
	client := &MultipassClient{Runner: runner}

	if err := client.Check(context.Background()); err != nil {
		t.Fatalf("Check() error = %v", err)
	}

	if len(runner.calls) != 1 {
		t.Fatalf("len(calls) = %d, want 1", len(runner.calls))
	}

	call := runner.calls[0]
	if call.Name != "multipass" {
		t.Fatalf("call.Name = %q, want %q", call.Name, "multipass")
	}
	if got := strings.Join(call.Args, " "); got != "version" {
		t.Fatalf("call.Args = %q, want %q", got, "version")
	}
}

func TestMultipassLaunchBuildsUbuntu2404Command(t *testing.T) {
	runner := &stdinCommandRunner{}
	client := &MultipassClient{Runner: runner}

	err := client.Launch(context.Background(), LaunchOptions{
		Name:      "vm-alpha",
		CPUs:      6,
		Memory:    "8G",
		Disk:      "40G",
		Timeout:   20 * time.Minute,
		CloudInit: "#cloud-config\nusers: [default]\n",
	})
	if err != nil {
		t.Fatalf("Launch() error = %v", err)
	}

	if len(runner.calls) != 1 {
		t.Fatalf("len(calls) = %d, want 1", len(runner.calls))
	}

	if runner.input != "#cloud-config\nusers: [default]\n" {
		t.Fatalf("stdin = %q, want exact cloud-init YAML", runner.input)
	}
	got := strings.Join(runner.calls[0].Args, " ")
	for _, want := range []string{
		"launch 24.04",
		"--name vm-alpha",
		"--cpus 6",
		"--memory 8G",
		"--disk 40G",
		"--timeout 1200",
		"--cloud-init -",
	} {
		if !strings.Contains(got, want) {
			t.Fatalf("launch command missing %q in %q", want, got)
		}
	}
}

func TestMultipassLaunchWrapsTimeoutFailuresWithTimeoutMessage(t *testing.T) {
	runner := &stdinCommandRunner{err: errors.New("exit status 5: launch failed: Timed out waiting for instance launch.")}
	client := &MultipassClient{Runner: runner}

	err := client.Launch(context.Background(), LaunchOptions{
		Name:      "vm-alpha",
		CPUs:      6,
		Memory:    "8G",
		Disk:      "40G",
		Timeout:   20 * time.Minute,
		CloudInit: "#cloud-config\nusers: [default]\n",
	})
	if err == nil {
		t.Fatal("Launch() error = nil, want timeout failure")
	}
	if !strings.Contains(err.Error(), "timed out waiting for vm-alpha to launch") {
		t.Fatalf("Launch() error = %q, want timeout-specific message", err)
	}
}

func TestMultipassInstanceStateReadsStoppedStateFromJSON(t *testing.T) {
	runner := &recordingCommandRunner{
		results: []runnerResult{{
			stdout: `{"info":{"noca-vm-base":{"state":"Stopped"}}}`,
		}},
	}
	client := &MultipassClient{Runner: runner}

	state, err := client.InstanceState(context.Background(), "noca-vm-base")
	if err != nil {
		t.Fatalf("InstanceState() error = %v", err)
	}
	if state != MultipassStateStopped {
		t.Fatalf("state = %q, want %q", state, MultipassStateStopped)
	}
	if got := strings.Join(runner.calls[0].Args, " "); got != "info noca-vm-base --format json" {
		t.Fatalf("call = %q", got)
	}
}

func TestMultipassCloneStartAndStopBuildExpectedCommands(t *testing.T) {
	runner := &recordingCommandRunner{}
	client := &MultipassClient{Runner: runner}

	if err := client.Clone(context.Background(), "noca-vm-base", "vm-alpha"); err != nil {
		t.Fatalf("Clone() error = %v", err)
	}
	if err := client.Start(context.Background(), "vm-alpha"); err != nil {
		t.Fatalf("Start() error = %v", err)
	}
	if err := client.Stop(context.Background(), "noca-vm-base"); err != nil {
		t.Fatalf("Stop() error = %v", err)
	}

	want := []string{
		"clone noca-vm-base --name vm-alpha",
		"start vm-alpha",
		"stop noca-vm-base",
	}
	if len(runner.calls) != len(want) {
		t.Fatalf("calls = %#v, want %d", runner.calls, len(want))
	}
	for i, call := range runner.calls {
		if got := strings.Join(call.Args, " "); got != want[i] {
			t.Fatalf("call[%d] = %q, want %q", i, got, want[i])
		}
	}
}

func TestMultipassWaitForCloudInitBuildsExpectedCommand(t *testing.T) {
	runner := &recordingCommandRunner{}
	client := &MultipassClient{Runner: runner}

	if err := client.WaitForCloudInit(context.Background(), "vm-alpha"); err != nil {
		t.Fatalf("WaitForCloudInit() error = %v", err)
	}

	if len(runner.calls) != 1 {
		t.Fatalf("len(calls) = %d, want 1", len(runner.calls))
	}
	if got := strings.Join(runner.calls[0].Args, " "); got != "exec vm-alpha -- cloud-init status --wait" {
		t.Fatalf("call.Args = %q, want %q", got, "exec vm-alpha -- cloud-init status --wait")
	}
}

func TestMultipassWaitForCloudInitAcceptsDegradedDoneStatus(t *testing.T) {
	runner := &recordingCommandRunner{
		results: []runnerResult{{
			stdout: "status: done\nextended_status: degraded done\n",
			err:    errors.New("exit status 2"),
		}},
	}
	client := &MultipassClient{Runner: runner}

	if err := client.WaitForCloudInit(context.Background(), "vm-alpha"); err != nil {
		t.Fatalf("WaitForCloudInit() error = %v, want nil for degraded done", err)
	}
}

func TestMultipassWaitForCloudInitAcceptsDegradedDoneStatusWrappedInErrorText(t *testing.T) {
	runner := &recordingCommandRunner{
		results: []runnerResult{{
			err: errors.New("exit status 2: status: done\nextended_status: degraded done\n"),
		}},
	}
	client := &MultipassClient{Runner: runner}

	if err := client.WaitForCloudInit(context.Background(), "vm-alpha"); err != nil {
		t.Fatalf("WaitForCloudInit() error = %v, want nil for degraded done in error text", err)
	}
}

func TestMultipassExecBuildsExpectedCommand(t *testing.T) {
	runner := &recordingCommandRunner{}
	client := &MultipassClient{Runner: runner}

	if err := client.Exec(context.Background(), "vm-alpha", "bash", "-lc", "chmod +x /home/ubuntu/*-service"); err != nil {
		t.Fatalf("Exec() error = %v", err)
	}

	if len(runner.calls) != 1 {
		t.Fatalf("len(calls) = %d, want 1", len(runner.calls))
	}
	want := []string{"exec", "vm-alpha", "--", "bash", "-lc", "chmod +x /home/ubuntu/*-service"}
	if got := runner.calls[0].Args; !reflect.DeepEqual(got, want) {
		t.Fatalf("call.Args = %#v, want %#v", got, want)
	}
}

func TestCommandErrorIncludesOutputAndWrappedError(t *testing.T) {
	err := commandError{
		Output: "guest output\n",
		Err:    errors.New("exit status 1"),
	}

	got := err.Error()
	for _, want := range []string{"guest output", "exit status 1"} {
		if !strings.Contains(got, want) {
			t.Fatalf("Error() = %q, want %q", got, want)
		}
	}
}

func TestMultipassExecReportsSignificantGuestOutputAndWrapsCommandError(t *testing.T) {
	runner := &recordingCommandRunner{
		results: []runnerResult{{
			err: commandError{
				Output: strings.Join([]string{
					"Ign:1 http://ports.ubuntu.com/ubuntu-ports noble InRelease",
					"Err:1 http://ports.ubuntu.com/ubuntu-ports noble InRelease",
					"  Could not connect to ports.ubuntu.com:80 (91.189.91.104), connection timed out",
					"Reading package lists...",
					"E: Failed to fetch http://ports.ubuntu.com/ubuntu-ports/dists/noble/InRelease  Could not connect to ports.ubuntu.com:80",
					"E: Some index files failed to download. They have been ignored, or old ones used instead.",
					"Package xterm is not available",
				}, "\n"),
				Err: errors.New("exit status 100"),
			},
		}},
	}
	client := &MultipassClient{Runner: runner}

	err := client.Exec(context.Background(), "vm-alpha", "bash", "-lc", "apt-get update && apt-get install -y xfce4")
	if err == nil {
		t.Fatal("Exec() error = nil, want apt failure")
	}
	var commandErr commandError
	if !errors.As(err, &commandErr) {
		t.Fatalf("Exec() error does not wrap commandError: %v", err)
	}
	got := err.Error()
	for _, want := range []string{
		`exec in "vm-alpha" failed`,
		"Could not connect to ports.ubuntu.com",
		"Package xterm is not available",
		"exit status 100",
	} {
		if !strings.Contains(got, want) {
			t.Fatalf("Exec() error = %q, want %q", got, want)
		}
	}
	for _, notWant := range []string{
		"guest package installation failed",
		"verify the VM can reach Ubuntu package mirrors",
	} {
		if strings.Contains(got, notWant) {
			t.Fatalf("Exec() error = %q, did not want apt mirror summary %q", got, notWant)
		}
	}
}

func TestMultipassExecSurfacesNonNetworkAptErrors(t *testing.T) {
	runner := &recordingCommandRunner{
		results: []runnerResult{{
			err: commandError{
				Output: "Reading package lists...\nE: Unable to locate package noca-missing\n",
				Err:    errors.New("exit status 100"),
			},
		}},
	}
	client := &MultipassClient{Runner: runner}

	err := client.Exec(context.Background(), "vm-alpha", "bash", "-lc", "apt-get install -y noca-missing")
	if err == nil {
		t.Fatal("Exec() error = nil, want apt failure")
	}
	if !strings.Contains(err.Error(), "E: Unable to locate package noca-missing") {
		t.Fatalf("Exec() error = %q, want package error", err)
	}
}

func TestMultipassInfoParsesIPv4(t *testing.T) {
	client := &MultipassClient{
		Runner: fakeCommandRunner{
			stdout: "Name: vm-alpha\nIPv4: 192.168.64.8\nRelease: Ubuntu 24.04 LTS\n",
		},
	}

	info, err := client.Info(context.Background(), "vm-alpha")
	if err != nil {
		t.Fatalf("Info() error = %v", err)
	}
	if info.IPv4 != "192.168.64.8" {
		t.Fatalf("info.IPv4 = %q, want %q", info.IPv4, "192.168.64.8")
	}
}

func TestMultipassInfoParsesIPv4FromIndentedList(t *testing.T) {
	client := &MultipassClient{
		Runner: fakeCommandRunner{
			stdout: "Name: vm-alpha\nIPv4:\n  - 192.168.64.8\n  - 10.0.2.15\nRelease: Ubuntu 24.04 LTS\n",
		},
	}

	info, err := client.Info(context.Background(), "vm-alpha")
	if err != nil {
		t.Fatalf("Info() error = %v", err)
	}
	if info.IPv4 != "192.168.64.8" {
		t.Fatalf("info.IPv4 = %q, want %q", info.IPv4, "192.168.64.8")
	}
}

func TestMultipassInfoReturnsErrorWhenIPv4Missing(t *testing.T) {
	client := &MultipassClient{
		Runner: fakeCommandRunner{
			stdout: "Name: vm-alpha\nRelease: Ubuntu 24.04 LTS\n",
		},
	}

	_, err := client.Info(context.Background(), "vm-alpha")
	if err == nil {
		t.Fatal("Info() error = nil, want missing IPv4 error")
	}
	if !strings.Contains(err.Error(), `did not include IPv4`) {
		t.Fatalf("Info() error = %v, want missing IPv4 message", err)
	}
}

func TestMultipassDeletePurgesNamedInstanceOnly(t *testing.T) {
	runner := &recordingCommandRunner{}
	client := &MultipassClient{Runner: runner}

	if err := client.Delete(context.Background(), "vm-alpha"); err != nil {
		t.Fatalf("Delete() error = %v", err)
	}

	if len(runner.calls) != 1 {
		t.Fatalf("len(calls) = %d, want 1", len(runner.calls))
	}

	if got := strings.Join(runner.calls[0].Args, " "); got != "delete --purge vm-alpha" {
		t.Fatalf("call = %q, want %q", got, "delete --purge vm-alpha")
	}
}

func TestMultipassDeleteStopsWhenDeleteFails(t *testing.T) {
	runner := &recordingCommandRunner{
		results: []runnerResult{{err: errors.New("boom")}},
	}
	client := &MultipassClient{Runner: runner}

	err := client.Delete(context.Background(), "vm-alpha")
	if err == nil {
		t.Fatal("Delete() error = nil, want delete failure")
	}
	if len(runner.calls) != 1 {
		t.Fatalf("len(calls) = %d, want 1", len(runner.calls))
	}
}

func TestIsMissingMultipassInstanceError(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		want bool
	}{
		{name: "does not exist", err: errors.New(`inspect multipass vm "vm-alpha": instance does not exist`), want: true},
		{name: "not found", err: errors.New("vm-alpha not found"), want: true},
		{name: "other failure", err: errors.New("multipass daemon unavailable"), want: false},
		{name: "nil", err: nil, want: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := isMissingMultipassInstanceError(tc.err); got != tc.want {
				t.Fatalf("isMissingMultipassInstanceError(%v) = %v, want %v", tc.err, got, tc.want)
			}
		})
	}
}

type fakeCommandRunner struct {
	stdout string
	err    error
}

func (f fakeCommandRunner) Run(_ context.Context, _ string, _ ...string) (string, error) {
	return f.stdout, f.err
}

type commandCall struct {
	Name string
	Args []string
}

type runnerResult struct {
	stdout string
	err    error
}

type recordingCommandRunner struct {
	calls   []commandCall
	results []runnerResult
}

func (r *recordingCommandRunner) Run(_ context.Context, name string, args ...string) (string, error) {
	r.calls = append(r.calls, commandCall{Name: name, Args: append([]string(nil), args...)})

	if len(r.results) == 0 {
		return "", nil
	}

	result := r.results[0]
	r.results = r.results[1:]
	return result.stdout, result.err
}
