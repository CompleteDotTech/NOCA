// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestDesktopReplacementStopsBeforeExtraction(t *testing.T) {
	for _, platform := range []string{"windows", macOSARM64ServicePlatform, macOSX8664ServicePlatform} {
		for _, current := range []string{"", "dev-1.2.3", "1.0.0"} {
			t.Run(platform+"/"+current, func(t *testing.T) { testDesktopReplacement(t, platform, current, false) })
		}
		t.Run(platform+"/stop-failure", func(t *testing.T) { testDesktopReplacement(t, platform, "1.0.0", true) })
	}
}

func testDesktopReplacement(t *testing.T, platform, current string, stopFails bool) {
	t.Helper()
	root := "/Users/test/.noca/services"
	if platform == "windows" {
		root = "C:/Temp/noca-services"
	}
	destination := root + "/dev-1.2.3"
	var commands []string
	run := desktopReplacementCommands(t, platform, current, root, &commands, stopFails)
	installer := RemoteServiceInstaller{RunCommand: run, UploadArchive: func(context.Context, sshClient, string, string) error {
		commands = append(commands, "upload")
		return nil
	}}
	// Stop at extraction to assert that neither credentials nor launch operations
	// can happen after a failed stop, without invoking native desktop services.
	err := installer.executeInstallPlan(t.Context(), &fakeSSHClient{}, InstallOptions{Package: ServicePackageRef{Platform: platform}}, remoteInstallPlan{stageDir: destination, remoteArchive: destination + "/archive", createCmd: "create-stage", extractCmd: "extract-package"})
	if err == nil {
		t.Fatal("expected injected failure")
	}
	joined := strings.Join(commands, "\n")
	stop := strings.Index(joined, "STOP:")
	extract := strings.Index(joined, "extract-package")
	expectStop := platform == "windows" || current != ""
	if expectStop && (stop < 0 || stop < strings.Index(joined, "upload")) {
		t.Fatalf("missing stop after upload: %s", joined)
	}
	if stopFails {
		if extract >= 0 || !strings.Contains(err.Error(), "no automatic rollback") {
			t.Fatalf("extracted after stop failure: %s; %v", joined, err)
		}
		return
	}
	if extract < 0 || (expectStop && extract < stop) {
		t.Fatalf("extracted before stop: %s", joined)
	}
	assertDesktopStoppedStages(t, platform, current, root, joined)
}

func desktopReplacementCommands(t *testing.T, platform, current, root string, commands *[]string, stopFails bool) func(context.Context, sshClient, string) (string, error) {
	marker := ""
	if current != "" {
		marker = fmt.Sprintf(`{"version":%q,"path":%q}`, current, root+"/"+current)
	}
	return func(_ context.Context, _ sshClient, command string) (string, error) {
		script := command
		if decoded, ok := decodedPowerShellCommand(t, command); ok {
			script = decoded
		}
		switch {
		case strings.Contains(script, "cat --") || strings.Contains(script, "Get-Content -LiteralPath $marker"):
			return marker, nil
		case strings.HasPrefix(script, "test -f"):
			return "", nil
		case strings.Contains(script, "printf present"):
			if current != "" && strings.Contains(script, root+"/"+current+"/run_macos.sh") {
				return "present", nil
			}
			return "", nil
		case strings.Contains(script, "NOCA_SERVICES_STOPPED=true") || strings.Contains(script, "run_macos.sh"):
			*commands = append(*commands, "STOP:"+script)
			if stopFails {
				return "", errors.New("stop failed")
			}
			return "", nil
		case command == "extract-package":
			*commands = append(*commands, command)
			return "", errors.New("injected extraction failure")
		default:
			*commands = append(*commands, command)
			return "", nil
		}
	}
}

func assertDesktopStoppedStages(t *testing.T, platform, current, root, commands string) {
	t.Helper()
	if platform == "windows" {
		for _, version := range []string{"dev-1.2.3", current} {
			if version != "" && !strings.Contains(commands, powershellSingleQuote(root+"/"+version)) {
				t.Fatalf("missing Windows stage %s", version)
			}
		}
		return
	}
	count := strings.Count(commands, "STOP:")
	want := 0
	if current != "" {
		want = 1
	}
	if count != want {
		t.Fatalf("Mac stop count=%d want %d", count, want)
	}
}

func TestDesktopReplacementRejectsForeignMarkerBeforeStop(t *testing.T) {
	for _, platform := range []string{"windows", macOSARM64ServicePlatform} {
		t.Run(platform, func(t *testing.T) {
			root := "/Users/test/.noca/services"
			foreign := "/Users/other/.noca/services/1.0.0"
			if platform == "windows" {
				root = "C:/Temp/noca-services"
				foreign = "C:/Other/noca-services/1.0.0"
			}
			installer := RemoteServiceInstaller{RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
				if strings.Contains(command, "run_macos.sh") {
					t.Fatal("touched foreign stage")
				}
				return fmt.Sprintf(`{"version":"1.0.0","path":%q}`, foreign), nil
			}}
			attempted, err := installer.stopServicesForInstall(t.Context(), &fakeSSHClient{}, InstallOptions{Package: ServicePackageRef{Platform: platform}}, &remoteInstallPlan{stageDir: root + "/dev-1.2.3"})
			if err == nil || attempted {
				t.Fatalf("foreign stage accepted: %v", err)
			}
		})
	}
}

func TestWindowsReplacementChecksOwnershipBeforeStoppingTasks(t *testing.T) {
	stages := []string{"C:/Temp/noca-services/dev-1.2.3", "C:/Temp/noca-services/1.0.0"}
	script, _ := decodedPowerShellCommand(t, windowsServiceStopStagesCommand(stages))
	ownership := strings.Index(script, "refusing to stop foreign listener")
	stop := strings.Index(script, "Stop-ScheduledTask")
	if ownership < 0 || stop < ownership {
		t.Fatal("tasks stopped before validating listener ownership")
	}
	for _, stage := range stages {
		if !strings.Contains(script, powershellSingleQuote(windowsScheduledTaskName(path.Base(stage)))) {
			t.Fatalf("missing task for %s", stage)
		}
	}
	for _, required := range []string{"Disable-ScheduledTask", "Unregister-ScheduledTask", "-TaskPath '\\'", "$expectedPaths.ContainsKey", "$remaining.Count -eq 0 -and $listeners.Count -eq 0", "controller processes or listeners remain after stop"} {
		if !strings.Contains(script, required) {
			t.Fatalf("missing %s", required)
		}
	}
	if strings.Contains(script, "NOCAServices-*") {
		t.Fatal("must not stop unrelated tasks")
	}
}

func TestMacOSReplacementWaitRejectsRemainingJobsAndWorkers(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell fixture")
	}
	for _, scenario := range []string{"stopped", "job", "worker", "inspection-failure"} {
		t.Run(scenario, func(t *testing.T) {
			directory := t.TempDir()
			for name, body := range map[string]string{
				"id":        "echo 501",
				"shasum":    "cat >/dev/null; echo 0123456789abcdef",
				"launchctl": `[ "$STOP_CASE" = job ]`,
				"ps": `if [ "$STOP_CASE" = inspection-failure ]; then exit 1; fi
if [ "$STOP_CASE" = worker ]; then echo '/Users/test user/.noca/services/dev-1.2.3/dist/computer_controller'; fi`,
				"sleep": "exit 0",
			} {
				if err := os.WriteFile(filepath.Join(directory, name), []byte("#!/bin/sh\n"+body+"\n"), 0700); err != nil {
					t.Fatal(err)
				}
			}
			command := exec.Command("sh", "-c", macOSReplacementStoppedCommand("/Users/test user/.noca/services/dev-1.2.3"))
			command.Env = append(os.Environ(), "PATH="+directory+string(os.PathListSeparator)+os.Getenv("PATH"), "STOP_CASE="+scenario)
			output, err := command.CombinedOutput()
			if (err != nil) != (scenario != "stopped") {
				t.Fatalf("scenario %s: %v; %s", scenario, err, output)
			}
		})
	}
}
