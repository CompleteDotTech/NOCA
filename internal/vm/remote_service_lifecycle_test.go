// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"

	"golang.org/x/crypto/ssh"
)

const testWindowsStage = `C:/Users/test/AppData/Local/Temp/noca-services/0.0.66-dev-v42`
const testLinuxStage = `/opt/noca/services/0.0.66-dev-v42`

func TestObserveWindowsServicesReportsOwnedAuthenticatedHealth(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		activeStageJSON(),
		lifecycleStatusJSON(ServiceStateRunning),
	)

	status, err := installer.ObserveServices(context.Background(), windowsLifecycleOptions())
	if err != nil {
		t.Fatalf("ObserveServices() error = %v", err)
	}
	if status.State != ServiceStateRunning || status.Version != "0.0.66-dev-v42" || status.ActiveStage != testWindowsStage {
		t.Fatalf("status = %#v", status)
	}
	if len(status.Services) != 3 || status.Services[0].ProcessID != 101 || !status.Services[0].Owned || !status.Services[0].Ready {
		t.Fatalf("services = %#v", status.Services)
	}

	script := decodedPowerShellScriptContaining(t, commands, "Test-NOCAHealth")
	for _, want := range []string{
		"computer-interaction-service.exe", "browser-use-service.exe", "terminal-use-service.exe",
		"/health/live", "/health/ready", "Authorization: Bearer ", "--cacert", "ExecutablePath",
	} {
		if !strings.Contains(script, want) {
			t.Fatalf("observation script missing %q:\n%s", want, script)
		}
	}
	for _, forbidden := range []string{"Add-NOCAServiceAuthToken", "AppendAllText", "WriteAllText"} {
		if strings.Contains(script, forbidden) {
			t.Fatalf("observation script mutates credentials with %q:\n%s", forbidden, script)
		}
	}
}

func TestStartServicesIsIdempotentWhenAlreadyRunning(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands, activeStageJSON(), lifecycleStatusJSON(ServiceStateRunning), "scheduled task retry cleared")

	status, err := installer.StartServices(context.Background(), windowsLifecycleOptions())
	if err != nil {
		t.Fatalf("StartServices() error = %v", err)
	}
	if status.State != ServiceStateRunning {
		t.Fatalf("state = %q", status.State)
	}
	if len(commands) != 3 {
		t.Fatalf("commands = %#v, want marker read and observation only", commands)
	}
}

func TestStartServicesLaunchesStoppedBundleWithoutChangingToken(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		activeStageJSON(),
		lifecycleStatusJSON(ServiceStateStopped),
		"scheduled task started",
		"",
		"scheduled task retry cleared",
		lifecycleStatusJSON(ServiceStateRunning),
	)

	status, err := installer.StartServices(context.Background(), windowsLifecycleOptions())
	if err != nil {
		t.Fatalf("StartServices() error = %v", err)
	}
	if status.State != ServiceStateRunning {
		t.Fatalf("state = %q", status.State)
	}
	launch := decodedPowerShellScriptContaining(t, commands, "Start-ScheduledTask")
	if !strings.Contains(launch, "NOCAServices-0-0-66-dev-v42") || !strings.Contains(launch, "noca-launch.ps1") || !strings.Contains(launch, "AddMinutes(1)") || !strings.Contains(launch, "-Trigger $trigger") {
		t.Fatalf("launch script = %q", launch)
	}
	cleanup := decodedPowerShellScriptContaining(t, commands, "scheduled task retry cleared")
	for _, forbidden := range []string{"New-ScheduledTaskTrigger", "-Trigger $trigger", "AddYears("} {
		if strings.Contains(cleanup, forbidden) {
			t.Fatalf("successful-start cleanup retains trigger %q:\n%s", forbidden, cleanup)
		}
	}
	joined := strings.Join(commands, "\n")
	for _, forbidden := range []string{"Add-NOCAServiceAuthToken", "AppendAllText", "WriteAllText"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("start commands mutate credentials with %q", forbidden)
		}
	}
}

func TestStartServicesReconcilesOwnedPartialBundleBeforeLaunch(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		activeStageJSON(),
		lifecycleStatusJSON(ServiceStatePartial),
		"NOCA_SERVICES_STOPPED=true",
		"scheduled task started",
		"",
		"scheduled task retry cleared",
		lifecycleStatusJSON(ServiceStateRunning),
	)

	status, err := installer.StartServices(context.Background(), windowsLifecycleOptions())
	if err != nil {
		t.Fatalf("StartServices() error = %v", err)
	}
	if status.State != ServiceStateRunning {
		t.Fatalf("state = %q", status.State)
	}
	stopIndex := encodedScriptIndex(t, commands, "NOCA_SERVICES_STOPPED=true")
	startIndex := encodedScriptIndex(t, commands, "Start-ScheduledTask")
	if stopIndex < 0 || startIndex <= stopIndex {
		t.Fatalf("commands did not stop before start: %#v", commands)
	}
}

func TestStartServicesReturnsObservedStateWhenVerificationFails(t *testing.T) {
	commands := []string{}
	call := 0
	installer := RemoteServiceInstaller{LockServices: noOpServiceLock,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
			commands = append(commands, command)
			if script, ok := decodedPowerShellCommand(t, command); ok && (strings.Contains(script, "missing launch asset") || strings.Contains(script, "Convert-NOCACompressedBase64ToString")) {
				return "", nil
			}
			call++
			switch call {
			case 1:
				return activeStageJSON(), nil
			case 2:
				return lifecycleStatusJSON(ServiceStateStopped), nil
			case 3:
				return "scheduled task started", nil
			case 4:
				return "computer readiness returned 503", errors.New("verification failed")
			case 5:
				return lifecycleStatusJSON(ServiceStateDegraded), nil
			default:
				t.Fatalf("unexpected command %d: %s", call, command)
				return "", nil
			}
		},
	}

	status, err := installer.StartServices(context.Background(), windowsLifecycleOptions())
	if err == nil || !strings.Contains(err.Error(), "verification failed") || status.State != ServiceStateDegraded || !strings.Contains(status.Error, "verification failed") {
		t.Fatalf("status = %#v, error = %v", status, err)
	}
	launch := decodedPowerShellScriptContaining(t, commands, "Start-ScheduledTask")
	if !strings.Contains(launch, "AddMinutes(1)") || encodedScriptIndex(t, commands, "scheduled task retry cleared") >= 0 {
		t.Fatalf("failed verification must retain the one-minute retry: %#v", commands)
	}
}

func TestStartServicesRefusesForeignPortConflict(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands, activeStageJSON(), lifecycleStatusJSON(ServiceStateConflict))

	status, err := installer.StartServices(context.Background(), windowsLifecycleOptions())
	if err == nil || !strings.Contains(err.Error(), "another executable") {
		t.Fatalf("StartServices() error = %v", err)
	}
	if status.State != ServiceStateConflict || len(commands) != 2 {
		t.Fatalf("status = %#v, commands = %#v", status, commands)
	}
}

func TestStopServicesKillsOnlyActiveStageProcessesAndIsVerifiable(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		activeStageJSON(),
		lifecycleStatusJSON(ServiceStateRunning),
		"NOCA_SERVICES_STOPPED=true",
		lifecycleStatusJSON(ServiceStateStopped),
	)

	status, err := installer.StopServices(context.Background(), windowsLifecycleOptions())
	if err != nil {
		t.Fatalf("StopServices() error = %v", err)
	}
	if status.State != ServiceStateStopped {
		t.Fatalf("state = %q", status.State)
	}
	script := decodedPowerShellScriptContaining(t, commands, "NOCA_SERVICES_STOPPED=true")
	for _, want := range []string{
		"ExecutablePath", "expectedPaths.ContainsKey", "refusing to stop foreign listener",
		"Stop-ScheduledTask", "Disable-ScheduledTask", "Unregister-ScheduledTask", "Stop-Process", "-Force", testWindowsStage,
	} {
		if !strings.Contains(script, want) {
			t.Fatalf("stop script missing %q:\n%s", want, script)
		}
	}
	if strings.Contains(script, "service-auth-token") || strings.Contains(script, "service-tls") {
		t.Fatalf("stop script should not access credentials:\n%s", script)
	}
}

func TestStopServicesIsIdempotentWhenAlreadyStopped(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		activeStageJSON(),
		lifecycleStatusJSON(ServiceStateStopped),
		"NOCA_SERVICES_STOPPED=true",
		lifecycleStatusJSON(ServiceStateStopped),
	)

	status, err := installer.StopServices(context.Background(), windowsLifecycleOptions())
	if err != nil {
		t.Fatalf("StopServices() error = %v", err)
	}
	if status.State != ServiceStateStopped || len(commands) != 4 {
		t.Fatalf("status = %#v, commands = %#v", status, commands)
	}
}

func TestStopServicesRefusesForeignPortConflict(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands, activeStageJSON(), lifecycleStatusJSON(ServiceStateConflict))

	status, err := installer.StopServices(context.Background(), windowsLifecycleOptions())
	if err == nil || !strings.Contains(err.Error(), "another executable") {
		t.Fatalf("StopServices() error = %v", err)
	}
	if status.State != ServiceStateConflict || len(commands) != 2 {
		t.Fatalf("status = %#v, commands = %#v", status, commands)
	}
}

func TestServiceLifecycleRejectsUnsupportedPlatformBeforeConnecting(t *testing.T) {
	installer := RemoteServiceInstaller{LockServices: noOpServiceLock, Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
		t.Fatal("unsupported platform should not connect")
		return nil, nil
	}}
	status, err := installer.ObserveServices(context.Background(), ServiceLifecycleOptions{Platform: "darwin-arm64"})
	if err == nil || !strings.Contains(err.Error(), "not supported") || status.State != ServiceStateError || status.Platform != "darwin-arm64" || status.Error == "" {
		t.Fatalf("status = %#v, error = %v", status, err)
	}
}

func TestObserveLinuxServicesReportsOwnedAuthenticatedHealth(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		linuxActiveStageJSON(),
		linuxLifecycleStatus(ServiceStateRunning),
	)

	status, err := installer.ObserveServices(context.Background(), linuxLifecycleOptions(linuxARM64ServicePlatform))
	if err != nil {
		t.Fatalf("ObserveServices() error = %v", err)
	}
	if status.State != ServiceStateRunning || status.Version != "0.0.66-dev-v42" || status.ActiveStage != testLinuxStage {
		t.Fatalf("status = %#v", status)
	}
	if len(status.Services) != 3 || status.Services[0].ProcessID != 201 || status.Services[0].ExecutablePath != testLinuxStage+"/computer-interaction-service" || !status.Services[0].Owned || !status.Services[0].Ready {
		t.Fatalf("services = %#v", status.Services)
	}
	joined := strings.Join(commands, "\n")
	for _, want := range []string{"lsof -tiTCP", "/proc/$pid/exe", "/health/live", "/health/ready", "Authorization: Bearer %s", "curl --config -", "--cacert"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("Linux observation command missing %q:\n%s", want, joined)
		}
	}
	for _, forbidden := range []string{"printf '\\n%s\\n'", "service-auth-token.tmp", "mv -f"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("Linux observation command appears to mutate credentials with %q", forbidden)
		}
	}
}

func TestStartLinuxServicesLaunchesStoppedBundleWithoutChangingCredentials(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		linuxActiveStageJSON(),
		linuxLifecycleStatus(ServiceStateStopped),
		"NOCA_SERVICES_LAUNCH_STARTED=true",
		"",
		linuxLifecycleStatus(ServiceStateRunning),
	)

	status, err := installer.StartServices(context.Background(), linuxLifecycleOptions(linuxX8664ServicePlatform))
	if err != nil {
		t.Fatalf("StartServices() error = %v", err)
	}
	if status.State != ServiceStateRunning {
		t.Fatalf("status = %#v", status)
	}
	joined := strings.Join(commands, "\n")
	for _, want := range []string{"NOCA_SERVICE_START_MODE=background", "run_executables.sh", "noca-services-lifecycle.log", "/health/ready"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("Linux start commands missing %q:\n%s", want, joined)
		}
	}
	for _, forbidden := range []string{"service-auth-token.tmp", "AppendAllText", "WriteAllText"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("Linux start commands mutate credentials with %q", forbidden)
		}
	}
}

func TestStartLinuxServicesReconcilesPartialBundleBeforeLaunch(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		linuxActiveStageJSON(),
		linuxLifecycleStatus(ServiceStatePartial),
		"NOCA_SERVICES_STOPPED=true",
		"NOCA_SERVICES_LAUNCH_STARTED=true",
		"",
		linuxLifecycleStatus(ServiceStateRunning),
	)
	status, err := installer.StartServices(context.Background(), linuxLifecycleOptions(linuxARM64ServicePlatform))
	if err != nil || status.State != ServiceStateRunning {
		t.Fatalf("status = %#v, error = %v", status, err)
	}
	stopIndex, startIndex := -1, -1
	for index, command := range commands {
		if strings.Contains(command, "NOCA_SERVICES_STOPPED=true") {
			stopIndex = index
		}
		if strings.Contains(command, "NOCA_SERVICES_LAUNCH_STARTED=true") {
			startIndex = index
		}
	}
	if stopIndex < 0 || startIndex <= stopIndex {
		t.Fatalf("commands did not stop before start: %#v", commands)
	}
}

func TestStopLinuxServicesValidatesOwnershipAndKillsOnlyActiveStageBinaries(t *testing.T) {
	commands := []string{}
	installer := lifecycleTestInstaller(t, &commands,
		linuxActiveStageJSON(),
		linuxLifecycleStatus(ServiceStateRunning),
		"NOCA_SERVICES_STOPPED=true",
		linuxLifecycleStatus(ServiceStateStopped),
	)
	status, err := installer.StopServices(context.Background(), linuxLifecycleOptions(linuxARM64ServicePlatform))
	if err != nil || status.State != ServiceStateStopped {
		t.Fatalf("status = %#v, error = %v", status, err)
	}
	joined := strings.Join(commands, "\n")
	for _, want := range []string{"refusing to stop foreign listener", "/proc/[0-9]*/exe", "computer-interaction-service", "kill $owned_pids", `kill -9 "$pid"`, "services did not stop"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("Linux stop command missing %q:\n%s", want, joined)
		}
	}
	if strings.Contains(joined, "rm -") {
		t.Fatalf("Linux stop command must not delete stage files:\n%s", joined)
	}
}

func TestParseLinuxServiceObservationRejectsMalformedValues(t *testing.T) {
	_, err := parseLinuxServiceObservation("NOCA_STATE\trunning\t\nNOCA_SERVICE\tcomputer\tnot-a-port\t0\t\tfalse\tfalse\tfalse\tfalse\t")
	if err == nil || !strings.Contains(err.Error(), "invalid service values") {
		t.Fatalf("parseLinuxServiceObservation() error = %v", err)
	}
}

func TestServiceLifecycleReportsConnectionFailuresAsUnreachable(t *testing.T) {
	for _, failure := range []string{"connection refused", "ssh: unable to authenticate", "i/o timeout"} {
		t.Run(failure, func(t *testing.T) {
			installer := RemoteServiceInstaller{LockServices: noOpServiceLock, Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
				return nil, errors.New(failure)
			}}
			status, err := installer.ObserveServices(context.Background(), windowsLifecycleOptions())
			if err == nil || !strings.Contains(err.Error(), failure) || status.State != ServiceStateUnreachable || !strings.Contains(status.Error, failure) || status.Platform != "windows" {
				t.Fatalf("status = %#v, error = %v", status, err)
			}
		})
	}
}

func TestServiceLifecycleReportsStageMarkerFailureAsStructuredError(t *testing.T) {
	installer := RemoteServiceInstaller{LockServices: noOpServiceLock,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(context.Context, sshClient, string) (string, error) {
			return "", errors.New("active stage marker missing")
		},
	}
	status, err := installer.ObserveServices(context.Background(), linuxLifecycleOptions(linuxARM64ServicePlatform))
	if err == nil || status.State != ServiceStateError || !strings.Contains(status.Error, "active stage marker missing") || status.Platform != linuxARM64ServicePlatform {
		t.Fatalf("status = %#v, error = %v", status, err)
	}
}

func TestServiceLifecycleReportsRemoteObservationFailureAsStructuredError(t *testing.T) {
	call := 0
	installer := RemoteServiceInstaller{LockServices: noOpServiceLock,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
			if strings.Contains(command, "cmp -s --") {
				return "", nil
			}
			call++
			if call == 1 {
				return linuxActiveStageJSON(), nil
			}
			return "lsof: permission denied", errors.New("remote command failed")
		},
	}
	status, err := installer.ObserveServices(context.Background(), linuxLifecycleOptions(linuxARM64ServicePlatform))
	if err == nil || status.State != ServiceStateError || !strings.Contains(status.Error, "remote command failed") || status.ActiveStage != testLinuxStage {
		t.Fatalf("status = %#v, error = %v", status, err)
	}
}

func lifecycleTestInstaller(t *testing.T, commands *[]string, outputs ...string) RemoteServiceInstaller {
	t.Helper()
	call := 0
	return RemoteServiceInstaller{LockServices: noOpServiceLock,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
			if strings.Contains(command, "cmp -s --") && strings.Contains(command, "secure-launch.sh") {
				return "", nil
			}
			*commands = append(*commands, command)
			if strings.Contains(command, "missing launch asset") {
				return "", nil
			}
			if script, ok := decodedPowerShellCommand(t, command); ok && (strings.Contains(script, "missing launch asset") || strings.Contains(script, "Convert-NOCACompressedBase64ToString")) {
				return "", nil
			}
			if call >= len(outputs) {
				t.Fatalf("unexpected command %d: %s", call, command)
			}
			output := outputs[call]
			call++
			return output, nil
		},
	}
}

func windowsLifecycleOptions() ServiceLifecycleOptions {
	return ServiceLifecycleOptions{
		Connection: SSHConnectionInfo{Host: "10.0.0.30", Port: 22, Username: "user", Password: "secret"},
		Platform:   "windows",
	}
}

func linuxLifecycleOptions(platform string) ServiceLifecycleOptions {
	return ServiceLifecycleOptions{
		Connection: SSHConnectionInfo{Host: "10.0.0.40", Port: 22, Username: "ubuntu", Password: "secret"},
		Platform:   platform,
	}
}

func activeStageJSON() string {
	return `{"version":"0.0.66-dev-v42","path":"` + testWindowsStage + `"}`
}

func linuxActiveStageJSON() string {
	return `{"version":"0.0.66-dev-v42","path":"` + testLinuxStage + `"}`
}

func linuxLifecycleStatus(state ServiceLifecycleState) string {
	listening := state != ServiceStateStopped
	owned := state != ServiceStateStopped && state != ServiceStateConflict
	live := state == ServiceStateRunning || state == ServiceStateDegraded
	ready := state == ServiceStateRunning
	if state == ServiceStatePartial {
		live = false
	}
	diagnostic := ""
	if state == ServiceStateConflict {
		diagnostic = "one or more required ports are owned by another executable"
	}
	lines := []string{fmt.Sprintf("NOCA_STATE\t%s\t%s", state, diagnostic)}
	for index, service := range []struct {
		name       string
		port       int
		executable string
	}{{"computer", 8000, "computer-interaction-service"}, {"browser", 8001, "browser-use-service"}, {"terminal", 8002, "terminal-use-service"}} {
		pid := 0
		path := ""
		if listening {
			pid = 201 + index
			path = testLinuxStage + "/" + service.executable
		}
		lines = append(lines, fmt.Sprintf("NOCA_SERVICE\t%s\t%d\t%d\t%s\t%t\t%t\t%t\t%t\t", service.name, service.port, pid, path, listening, owned, live, ready))
	}
	return strings.Join(lines, "\n")
}

func lifecycleStatusJSON(state ServiceLifecycleState) string {
	listening := state != ServiceStateStopped
	owned := state != ServiceStateStopped && state != ServiceStateConflict
	live := state == ServiceStateRunning || state == ServiceStateDegraded
	ready := state == ServiceStateRunning
	if state == ServiceStatePartial {
		live = false
	}
	services := []ServiceProcessStatus{
		{Name: "computer", Port: 8000, ProcessID: 101, Listening: listening, Owned: owned, Live: live, Ready: ready},
		{Name: "browser", Port: 8001, ProcessID: 102, Listening: listening, Owned: owned, Live: live, Ready: ready},
		{Name: "terminal", Port: 8002, ProcessID: 103, Listening: listening, Owned: owned, Live: live, Ready: ready},
	}
	if state == ServiceStateStopped {
		for index := range services {
			services[index].ProcessID = 0
		}
	}
	status := ServiceLifecycleStatus{State: state, Services: services}
	data, _ := json.Marshal(status)
	return string(data)
}

func encodedScriptIndex(t *testing.T, commands []string, want string) int {
	t.Helper()
	for index, command := range commands {
		script, ok := decodedPowerShellCommand(t, command)
		if ok && strings.Contains(script, want) {
			return index
		}
	}
	return -1
}

func noOpServiceLock(_ context.Context, _ sshClient, platform string, i RemoteServiceInstaller) (RemoteServiceInstaller, func(), error) {
	// Record the public command through the same fake transport without
	// appending stdin to the command history.
	if isLinuxServicePlatform(platform) && i.RunInput == nil && i.RunCommand != nil {
		run := i.RunCommand
		i.RunInput = func(ctx context.Context, client sshClient, command string, _ []byte) error {
			_, err := run(ctx, client, command)
			return err
		}
	}
	return i, func() {}, nil
}
