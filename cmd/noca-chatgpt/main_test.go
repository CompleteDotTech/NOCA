// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"errors"
	"flag"
	"os/exec"
	"strings"
	"testing"

	"github.com/NVIDIA/NOCA/internal/chatgpt"
)

func TestLocalStatusAndHelp(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	var out bytes.Buffer
	if err := run(t.Context(), []string{"status", "--profile", "lab"}, &out, &out); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.String(), "Profile lab") || !strings.Contains(out.String(), "ChatGPT plan enabled false") ||
		!strings.Contains(out.String(), chatgpt.UsageURL) {
		t.Error(out.String())
	}
	if err := run(t.Context(), []string{"agent", "--help"}, &out, &out); !errors.Is(err, flag.ErrHelp) || report(err, &out) != 0 {
		t.Fatal("help must succeed without a container")
	}
}

func TestRejectUnintendedUsage(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	for _, args := range [][]string{
		{"check", "--model", "example"}, {"check", "--live"}, {"login", "--callback-port", "-1"},
		{"login", "--profile", "../invalid"}, {"models", "unexpected"}, {"agent"}, {"agent", "--", "secure-launch"},
	} {
		var out bytes.Buffer
		if err := run(t.Context(), args, &out, &out); err == nil || report(err, &out) == 0 {
			t.Errorf("accepted %q", args)
		}
	}
}

func TestAgentExitCode(t *testing.T) {
	err := exec.CommandContext(t.Context(), "sh", "-c", "exit 4").Run()
	var out bytes.Buffer
	if err == nil || report(err, &out) != 4 || out.Len() != 0 {
		t.Errorf("unexpected exit or double diagnostic: %v %q", err, &out)
	}
}
