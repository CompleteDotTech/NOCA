// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestStageLinuxSetupWithoutReplacingRunningFiles(t *testing.T) {
	for _, tc := range []struct {
		name, member string
		ok           bool
	}{
		{"release", "./noca-host-setup.sh", true},
		{"legacy", "noca-host-setup.sh", true},
		{"missing", "other", false},
		{"nested", "child/noca-host-setup.sh", false},
		{"symlink", "noca-host-setup.sh", false},
		{"empty", "noca-host-setup.sh", false},
		{"nonexecutable", "noca-host-setup.sh", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			testStageLinuxSetup(t, tc.name, tc.member, tc.ok)
		})
	}
}

func testStageLinuxSetup(t *testing.T, name, member string, wantOK bool) {
	t.Helper()
	source, stage := t.TempDir(), t.TempDir()
	archive := filepath.Join(t.TempDir(), "new package.tar.gz")
	const setup = "noca-host-setup.sh"
	const binary = "computer_controller"
	write := func(dir, file, value string, mode os.FileMode) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, file), []byte(value), mode); err != nil {
			t.Fatal(err)
		}
	}
	write(stage, setup, "old", 0700)
	write(stage, binary, "running", 0700)
	write(source, binary, "replacement", 0700)
	if err := os.Mkdir(filepath.Join(source, "child"), 0700); err != nil {
		t.Fatal(err)
	}
	switch name {
	case "symlink":
		if err := os.Symlink(binary, filepath.Join(source, member)); err != nil {
			t.Fatal(err)
		}
	case "empty":
		write(source, member, "", 0700)
	case "nonexecutable":
		write(source, member, "new", 0600)
	default:
		write(source, member, "new", 0700)
	}
	if out, err := exec.Command("tar", "-czf", archive, "-C", source, member, binary).CombinedOutput(); err != nil {
		t.Fatalf("test archive: %v: %s", err, out)
	}
	out, err := exec.Command("sh", "-c", stageLinuxSetupCommand(stage, archive)).CombinedOutput()
	if (err == nil) != wantOK {
		t.Fatalf("stage setup: %v: %s", err, out)
	}
	want := "old"
	if wantOK {
		want = "new"
	}
	for file, expected := range map[string]string{setup: want, binary: "running"} {
		if got, err := os.ReadFile(filepath.Join(stage, file)); err != nil || string(got) != expected {
			t.Fatalf("%s: %q (%v)", file, got, err)
		}
	}
	if files, err := os.ReadDir(stage); err != nil || len(files) != 2 {
		t.Fatal("unexpected files left in stage")
	}
}

func TestLinuxSetupCheckOnStoppedHost(t *testing.T) {
	current, destination := t.TempDir(), t.TempDir()
	check := func(want string) {
		t.Helper()
		script := "lsof() { return 1; }\n" + linuxSetupCheckScript(current, destination)
		if got, err := exec.Command("sh", "-c", script).CombinedOutput(); err != nil || string(got) != want {
			t.Fatalf("setup check returned %q (%v), want %q", got, err, want)
		}
	}
	const installer = "noca-host-setup.sh"
	if err := os.WriteFile(filepath.Join(current, installer), []byte("old"), 0700); err != nil {
		t.Fatal(err)
	}
	check("")
	file := filepath.Join(destination, installer)
	if err := os.WriteFile(file, []byte("leftover"), 0700); err != nil {
		t.Fatal(err)
	}
	check("NOCA_SETUP_REQUIRED\n")
	if err := os.Remove(file); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("missing", file); err != nil {
		t.Fatal(err)
	}
	check("NOCA_SETUP_REQUIRED\n")
}
