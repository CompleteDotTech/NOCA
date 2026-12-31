// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
)

func TestLinuxInstallSudoInput(t *testing.T) {
	for _, tc := range []struct {
		name   string
		failAt int
	}{
		{"success", 0}, {"staging failure", 1}, {"setup failure", 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			testLinuxInstallSudoInput(t, tc.failAt)
		})
	}
}

type sudoInstallFixture struct {
	calls, failAt              int
	launched, uploaded, locked bool
}

func (s *sudoInstallFixture) installer(t *testing.T, password string, checkPublic func(string)) RemoteServiceInstaller {
	t.Helper()
	return RemoteServiceInstaller{
		verifyPackage: fixtureServicePackageVerifier,
		LockServices: func(_ context.Context, _ sshClient, _ string, i RemoteServiceInstaller) (RemoteServiceInstaller, func(), error) {
			if s.locked {
				t.Fatal("lock still held on retry")
			}
			s.locked = true
			return i, func() { s.locked = false }, nil
		},
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadText:    testRemoteTextUpload,
		UploadArchive: func(context.Context, sshClient, string, string) error { s.uploaded = true; return nil },
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			checkPublic(cmd)
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			if strings.Contains(cmd, "./run_executables.sh") {
				s.launched = true
			}
			return "", nil
		},
		RunInput: func(_ context.Context, _ sshClient, cmd string, input []byte) error {
			checkPublic(cmd)
			s.calls++
			if !s.locked || string(input) != password+"\n" || !strings.Contains(cmd, "sudo ") {
				t.Fatal("expected locked sudo with password on stdin")
			}
			if s.calls == s.failAt {
				return errors.New("untrusted remote error: " + password)
			}
			return nil
		},
	}
}

func testLinuxInstallSudoInput(t *testing.T, failAt int) {
	t.Helper()
	marker := randomSecret(24)
	password := " '" + marker + " $ "
	checkPublic := func(text string) {
		if strings.Contains(text, marker) {
			t.Fatal("sudo input reached command or diagnostics")
		}
	}
	s := sudoInstallFixture{failAt: failAt}
	i := s.installer(t, password, checkPublic)
	opts := InstallOptions{
		Connection:       SSHConnectionInfo{Host: "fixture.invalid", Port: 22, Username: "ubuntu", Password: password},
		ServiceAuthToken: "test-service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Progress:         checkPublic,
		Package:          ServicePackageRef{Platform: linuxARM64ServicePlatform, Version: "0.0.60", FileName: "fixture.tar.gz", LocalPath: "fixture.tar.gz"},
	}
	if failAt != 0 {
		err := i.Install(t.Context(), opts)
		if err == nil {
			t.Fatal("expected failure before launching services")
		}
		checkPublic(err.Error())
		checkInstallGuidance(t, err.Error(), failAt)
		if s.launched || s.locked || s.calls != failAt || s.uploaded != (failAt == 2) {
			t.Fatal("installer did not stop and release the lock at the failed step")
		}
		s.calls, s.failAt = 0, 0
	}
	if err := i.Install(t.Context(), opts); err != nil || !s.launched || s.locked || s.calls != 2 {
		t.Fatal("expected successful staging and setup with stdin")
	}
}

func checkInstallGuidance(t *testing.T, message string, failAt int) {
	t.Helper()
	if !strings.Contains(message, "output withheld") || strings.Contains(message, "untrusted remote error") {
		t.Fatal("credential-bearing step did not withhold diagnostics")
	}
	if failAt == 1 && (!strings.Contains(message, "prepare remote staging") || !strings.Contains(message, "sudo authentication")) {
		t.Fatal("missing staging guidance")
	}
	if failAt == 2 && (!strings.Contains(message, "host prerequisites") || strings.Contains(message, "sudo authentication")) {
		t.Fatal("setup failures should not assume a bad password")
	}
}

func setupSudoFixture(t *testing.T, mode string) (string, string) {
	t.Helper()
	dir := t.TempDir()
	for name, body := range map[string]string{
		"id": `echo "$FIXTURE_UID"`,
		"sudo": `set -eu
[ "$#" = 3 ] && [ "$2" = -E ] && [ "$3" = ./noca-host-setup.sh ] || exit 2
case "$FIXTURE_MODE" in
  prompt|refusal)
    [ "$1" = -A ] || exit 3
    answer=$("$SUDO_ASKPASS" prompt)
    [ "$answer" = "  quote' \\ \$  " ] || exit 4
    if [ "$FIXTURE_MODE" = refusal ]; then
      if "$SUDO_ASKPASS" prompt 2>/dev/null; then exit 5; fi
      exit 6
    fi ;;
  interrupted)
    rm "${SUDO_ASKPASS%/*}/input"
    exit 11 ;;
  cancelled)
    kill -TERM "$PPID"
    exit 12 ;;
  cached) [ "$1" = -A ] || exit 7 ;;
  empty) [ "$1" = -n ] || exit 8 ;;
  *) exit 9 ;;
esac
exec "$3"`,
		"noca-host-setup.sh": `if IFS= read -r line; then exit 10; fi
printf 'complete'
exit "$FIXTURE_STATUS"`,
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+body+"\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	command := linuxHostSetupCommand(dir, mode != "empty")
	if mode == "ignore-term" {
		// Model a writer that cannot handle TERM while opening the unread FIFO.
		command = "trap '' TERM; exec " + command
		mode = "cached"
	}
	t.Setenv("FIXTURE_MODE", mode)
	return dir, command
}

// Model a sudoers rule allowing only the named installer. A password must be
// available to sudo exactly once if requested, and never to the package.
func TestLinuxSetupClosesPackageStdin(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell fixture")
	}
	for _, tc := range []struct {
		name, mode, uid, status, want string
		exit                          int
	}{
		{"prompt", "prompt", "1000", "0", "complete", 0},
		{"cached", "cached", "1000", "0", "complete", 0},
		{"unused writer ignores TERM", "ignore-term", "1000", "0", "complete", 0},
		{"root", "root", "0", "0", "complete", 0},
		{"no password", "empty", "1000", "0", "complete", 0},
		{"refused", "refusal", "1000", "0", "", 6},
		{"pipe removed before prompt", "interrupted", "1000", "0", "", 11},
		{"termination before prompt", "cancelled", "1000", "0", "", 1},
		{"script failure", "prompt", "1000", "1", "complete", 1},
		{"script custom status", "cached", "1000", "47", "complete", 47},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir, command := setupSudoFixture(t, tc.mode)
			t.Setenv("FIXTURE_UID", tc.uid)
			t.Setenv("FIXTURE_STATUS", tc.status)
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			proc := exec.CommandContext(ctx, "sh", "-c", command)
			proc.WaitDelay = time.Second
			if tc.mode != "empty" {
				proc.Stdin = strings.NewReader("  quote' \\ $  \n")
			}
			out, err := proc.CombinedOutput()
			if proc.ProcessState == nil || proc.ProcessState.ExitCode() != tc.exit || string(out) != tc.want {
				t.Fatalf("unexpected setup result or package input (process error %v)", err)
			}
			if files, err := os.ReadDir(dir); err != nil || len(files) != 3 {
				t.Fatal("temporary sudo files left behind")
			}
		})
	}
}

func TestInstallStepCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	calls := 0
	installer := RemoteServiceInstaller{RunInput: func(context.Context, sshClient, string, []byte) error {
		calls++
		cancel()
		return errors.New("session closed")
	}}
	opts := InstallOptions{Connection: SSHConnectionInfo{Password: randomSecret(24)}, Package: ServicePackageRef{Platform: linuxARM64ServicePlatform}}
	for range 2 {
		if _, err := installer.runInstallStep(ctx, nil, opts, "setup", setupFailureHint); !errors.Is(err, context.Canceled) {
			t.Fatal("expected cancellation")
		}
	}
	if calls != 1 {
		t.Fatal("cancelled operation submitted another credential")
	}
}

func TestInstallStepKeepsNoninteractivePaths(t *testing.T) {
	for _, tc := range []struct {
		name, platform       string
		local, secure, empty bool
	}{
		{"local", linuxARM64ServicePlatform, true, false, false},
		{"secure", linuxX8664ServicePlatform, false, true, false},
		{"passwordless", linuxARM64ServicePlatform, false, false, true},
		{"windows", "windows", false, false, false},
		{"macos", macOSARM64ServicePlatform, false, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			installer := RemoteServiceInstaller{
				local: tc.local,
				RunCommand: func(context.Context, sshClient, string) (string, error) {
					return "public", nil
				},
				RunInput: func(context.Context, sshClient, string, []byte) error {
					t.Fatal("unexpected credential input")
					return nil
				},
			}
			opts := InstallOptions{SecureCredentials: tc.secure, Package: ServicePackageRef{Platform: tc.platform}}
			if !tc.empty {
				opts.Connection.Password = randomSecret(24)
			}
			if got, err := installer.runInstallStep(t.Context(), nil, opts, "setup", setupFailureHint); err != nil || got != "public" {
				t.Fatal("unexpected install transport")
			}
		})
	}
}

func TestPasswordReplacementPreservesRunningControllers(t *testing.T) {
	for _, tc := range []struct {
		fail, want string
		warning    bool
	}{
		{"marker", "marker", false},
		{"ownership", "marker ownership", false},
		{"stage", "marker ownership stage", false},
		{"setup", "marker ownership stage setup", false},
		{"stop", "marker ownership stage setup stop", true},
		{"extract", "marker ownership stage setup stop extract", true},
		{"launch", "marker ownership stage setup stop extract tls tls tls protect auth launch", true},
	} {
		t.Run(tc.fail, func(t *testing.T) {
			events, err := runPasswordReplacement(t, tc.fail)
			if err == nil || events != tc.want {
				t.Fatalf("failure at %s: got %q (%v), want %q", tc.fail, events, err, tc.want)
			}
			if strings.Contains(err.Error(), "no automatic rollback") != tc.warning {
				t.Fatalf("incorrect stop warning: %v", err)
			}
		})
	}
}

func runPasswordReplacement(t *testing.T, fail string) (string, error) {
	t.Helper()
	stage := linuxServiceInstallRoot + "/1.2.3"
	var events []string
	record := func(event string) error {
		events = append(events, event)
		if event == fail {
			return errors.New("injected failure")
		}
		return nil
	}
	i := RemoteServiceInstaller{
		UploadArchive: func(context.Context, sshClient, string, string) error { return nil },
		UploadText:    func(context.Context, sshClient, string, string, os.FileMode) error { return record("tls") },
		RunInput: func(_ context.Context, _ sshClient, cmd string, _ []byte) error {
			if cmd == "create" {
				return nil
			}
			if cmd != "setup" {
				t.Fatal("unexpected password input")
			}
			return record(cmd)
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			switch {
			case strings.Contains(cmd, "cat --"):
				return `{"version":"1.2.3","path":"/opt/noca/services/1.2.3"}`, record("marker")
			case strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true"):
				return "NOCA_SERVICES_STOPPED=true", record("stop")
			case strings.Contains(cmd, "assert_owned_listener"):
				return "NOCA_SETUP_REQUIRED", record("ownership")
			case strings.Contains(cmd, "noca-host-setup.sh"):
				return "", record("stage")
			case strings.Contains(cmd, "chmod 700"):
				return "", record("protect")
			default:
				return "", record(cmd)
			}
		},
	}
	opts := InstallOptions{Connection: SSHConnectionInfo{Password: randomSecret(12)}, Package: ServicePackageRef{Platform: linuxARM64ServicePlatform}, ServiceTLS: testServiceTLSMaterial()}
	plan := remoteInstallPlan{stageDir: stage, remoteArchive: stage + "/bundle.tar.gz", createCmd: "create", extractCmd: "extract", hostSetupCmd: "setup", authCmd: "auth", launchCmd: "launch"}
	err := i.executeInstallPlan(t.Context(), &fakeSSHClient{}, opts, plan)
	return strings.Join(events, " "), err
}

func TestLinuxStopCommandUsesNumericDeadlines(t *testing.T) {
	cmd := linuxServiceStopCommand("/opt/noca/services/1.2.3")
	if strings.Contains(cmd, "date +%%s") || !strings.Contains(cmd, "date +%s") {
		t.Fatal("stop deadlines need epoch seconds")
	}
}
