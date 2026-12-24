// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"errors"
	"flag"
	"io"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"testing"

	"github.com/NVIDIA/NOCA/internal/chatgpt"
	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

func TestLocalStatusAndHelp(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	var out bytes.Buffer
	if err := run(t.Context(), []string{"status", "--profile", "lab"}, &out, &out); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.String(), "Profile lab") || !strings.Contains(out.String(), "ChatGPT plan enabled false") ||
		!strings.Contains(out.String(), chatgpt.UsageURL) {
		t.Error(out.String())
	}
	out.Reset()
	if err := run(t.Context(), []string{"agent", "--help"}, &out, &out); !errors.Is(err, flag.ErrHelp) || report(err, &out) != 0 {
		t.Fatal("help must succeed without a container")
	}
	for _, text := range []string{"run, resume", "lite-request", "--volume", "COMMAND --help", "-local-terminal-port"} {
		if !strings.Contains(out.String(), text) {
			t.Errorf("missing %q in launcher help", text)
		}
	}
}

func TestRejectUnintendedUsage(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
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

func TestExplicitDestinationsCannotBeEmpty(t *testing.T) {
	for command, name := range map[string]string{"login": "--ssh", "agent": "--fork-image"} {
		var opt options
		if _, err := opt.parse(command, nil, io.Discard); err != nil {
			t.Fatalf("%s must remain optional: %v", name, err)
		}
		for _, args := range [][]string{{name, ""}, {name + "="}, {name, " \t"}} {
			if _, err := opt.parse(command, args, io.Discard); err == nil {
				t.Errorf("accepted %s %q", command, args)
			}
		}
	}
}

func TestServiceTierFlag(t *testing.T) {
	for _, cmd := range []string{"agent", "check", "benchmark"} {
		var unset options
		if _, err := unset.parse(cmd, nil, io.Discard); err != nil || unset.serviceTier != nil {
			t.Fatal("omission must not override the configured speed")
		}
		for value, want := range map[string]responses.ServiceTier{
			"standard": responses.Standard, "fast": responses.Fast, "priority": responses.Fast, "ultrafast": responses.Ultrafast,
		} {
			var opt options
			if _, err := opt.parse(cmd, []string{"--service-tier", value}, io.Discard); err != nil ||
				opt.serviceTier == nil || *opt.serviceTier != want {
				t.Fatalf("%s failed to parse %q", cmd, value)
			}
		}
		for _, invalid := range []string{"", "turbo", "auto"} {
			var opt options
			if _, err := opt.parse(cmd, []string{"--service-tier", invalid}, io.Discard); err == nil {
				t.Errorf("%s accepted %q", cmd, invalid)
			}
		}
	}
}

func TestBenchmarkRequiresExplicitUsage(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	for _, args := range [][]string{
		{"benchmark", "--model", "selected", "--service-tier", "fast"},
		{"benchmark", "--live", "--service-tier", "fast"},
		{"benchmark", "--live", "--model", "selected"},
		{"benchmark", "--live", "--model", "selected", "--service-tier", "standard"},
	} {
		err := run(t.Context(), args, io.Discard, io.Discard)
		if err == nil || !strings.Contains(err.Error(), "benchmark requires") {
			t.Errorf("expected local validation for %q, got %v", args, err)
		}
	}
	var opt options
	args := []string{"--live", "--model", "selected", "--service-tier", "ultrafast", "--strict-tier"}
	if _, err := opt.parse("benchmark", args, io.Discard); err != nil || !opt.live || !opt.strictTier || opt.model != "selected" {
		t.Fatal("expected an explicit strict benchmark")
	}
}

func TestStrictTierRequiresAcceleratedCheck(t *testing.T) {
	var opt options
	args := []string{"--live", "--model", "selected", "--service-tier", "fast", "--strict-tier"}
	if _, err := opt.parse("check", args, io.Discard); err != nil || !opt.strictTier {
		t.Fatal("strict check flag was lost")
	}
	if _, err := opt.parse("agent", []string{"--strict-tier"}, io.Discard); err == nil {
		t.Fatal("agent should not accept diagnostic flags")
	}
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	for _, extra := range [][]string{nil, {"--service-tier", "standard"}} {
		args := append([]string{"check", "--live", "--model", "selected", "--strict-tier"}, extra...)
		err := run(t.Context(), args, io.Discard, io.Discard)
		if err == nil || !strings.Contains(err.Error(), "--strict-tier requires") {
			t.Fatalf("expected local strict tier validation, got %v", err)
		}
	}
}

func TestModelSpeedColumn(t *testing.T) {
	models := []responses.Model{
		{Slug: "test", DisplayName: "One", ServiceTiers: []responses.CatalogTier{{ID: "ultrafast"}, {ID: "priority"}, {ID: "unsafe\n"}}},
		{Slug: "other", DisplayName: "Two"},
	}
	var out bytes.Buffer
	if err := printModels("lab", models, &out); err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(out.String(), "test\tOne\tstandard, fast, ultrafast\nother\tTwo\tstandard\n") {
		t.Fatal(out.String())
	}
}

func TestAgentExitCode(t *testing.T) {
	err := exec.CommandContext(t.Context(), "sh", "-c", "exit 4").Run()
	var out bytes.Buffer
	if err == nil || report(err, &out) != 4 || out.Len() != 0 {
		t.Errorf("unexpected exit or double diagnostic: %v %q", err, &out)
	}
}

func TestAgentSignalExitCode(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix signal exit codes")
	}
	for sig, want := range map[string]int{"INT": 130, "TERM": 143, "KILL": 137} {
		err := exec.CommandContext(t.Context(), "sh", "-c", "kill -"+sig+" $$").Run()
		if code := report(err, io.Discard); code != want {
			t.Errorf("%s exit code = %d, want %d", sig, code, want)
		}
	}
}

func TestExplicitPorts(t *testing.T) {
	for _, arg := range []string{"0", "000", "", "65536", "-1", "0x1234"} {
		var opt options
		if _, err := opt.parse("agent", []string{"--local-terminal-port", arg}, io.Discard); err == nil {
			t.Errorf("accepted %q", arg)
		}
	}
	var opt options
	if _, err := opt.parse("agent", nil, io.Discard); err != nil || opt.terminalPort != 0 {
		t.Fatal("omitted local terminal override should use the configured target")
	}
	if _, err := opt.parse("agent", []string{"--local-terminal-port=01234"}, io.Discard); err != nil || opt.terminalPort != 1234 {
		t.Fatal("terminal port must be decimal")
	}
	if _, err := opt.parse("login", []string{"--callback-port=01843"}, io.Discard); err != nil || opt.port != 1843 {
		t.Fatal("callback port must be decimal")
	}
	if _, err := opt.parse("login", []string{"--callback-port=0"}, io.Discard); err != nil || opt.port != 0 {
		t.Fatal("callback port zero should select a free port")
	}
}

type failAfter int

func (w *failAfter) Write(p []byte) (int, error) {
	if *w == 0 {
		return 0, io.ErrClosedPipe
	}
	*w--
	return len(p), nil
}

func TestOutputFailures(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	for _, arg := range []string{"status", "--help"} {
		if err := run(t.Context(), []string{arg}, new(failAfter), io.Discard); !errors.Is(err, io.ErrClosedPipe) {
			t.Errorf("missing %s output error: %v", arg, err)
		}
	}
	out := failAfter(1)
	if err := printModels("lab", []responses.Model{{Slug: "test"}}, &out); !errors.Is(err, io.ErrClosedPipe) {
		t.Errorf("missing model row error: %v", err)
	}
}

func TestClosedOutputPipeReportsFailure(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix SIGPIPE")
	}
	if os.Getenv("NOCA_TEST_CLOSED_OUTPUT") == "1" {
		os.Args = []string{"noca-chatgpt", "--help"}
		main()
		return
	}
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	_ = reader.Close()
	defer func() { _ = writer.Close() }()
	cmd := exec.CommandContext(t.Context(), os.Args[0], "-test.run=^TestClosedOutputPipeReportsFailure$")
	cmd.Env = append(cmd.Environ(), "NOCA_TEST_CLOSED_OUTPUT=1")
	cmd.Stdout, cmd.Stderr = writer, writer
	var exit *exec.ExitError
	if err := cmd.Run(); !errors.As(err, &exit) || exit.ExitCode() != 1 {
		t.Fatalf("expected ordinary error handling instead of signal termination: %v", err)
	}
}
