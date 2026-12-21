// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
	"github.com/pelletier/go-toml/v2"
)

const testConfig = `[models.default]
api = "responses"
model = "selected"
`

func TestConfigOwnership(t *testing.T) {
	for _, data := range []string{
		"[models.default]\nmodel='sensitive'",
		"[models.default]\napi_key='sensitive",
		"state_dir='/tmp/other'\n" + testConfig,
		testConfig + "api_key='sensitive'",
		testConfig + "base_url='http://other'",
		testConfig + "temperature=0.1",
		testConfig + "service_tier='sensitive'",
		testConfig + "service_tier=''",
		testConfig + "service_tier=true",
		testConfig + "[models.planner]\nmodel='other'",
		testConfig + "[services]\nca_file='/tmp/cert'",
		testConfig + "[services]\nauth_token='sensitive'",
		testConfig + "[limits]\nrequest_timeout_seconds=nan",
		testConfig + "[limits]\nmodel_retries=3",
	} {
		if _, err := parseConfig([]byte(data), false, launchModel); err == nil || strings.Contains(err.Error(), "sensitive") {
			t.Errorf("accepted unsafe configuration or leaked a value for %q", data)
		}
	}
	cfg, err := parseConfig([]byte(testConfig+"[limits]\nmodel_retries=3"), true, launchModel)
	if err != nil || cfg.Limits.Requests != 64 || cfg.Limits.Retries != 3 || cfg.Limits.Timeout != 60 {
		t.Fatal("expected finite defaults and fork retries")
	}
}

func TestHostOnlyTierAndOverride(t *testing.T) {
	data := []byte(testConfig + "service_tier='ultrafast'\nreasoning_effort='high'\n[services]\nbase_host='example.org'\n[limits]\nmax_model_requests=7\n")
	for _, fork := range []bool{false, true} {
		cfg, err := parseConfig(data, fork, launchModel)
		if err != nil || cfg.tier != responses.Ultrafast {
			t.Fatalf("configured tier %q, error %v", cfg.tier, err)
		}
		snapshot, err := cfg.agentConfig(data)
		if err != nil || bytes.Contains(snapshot, []byte("service_tier")) {
			t.Fatalf("tier must stay on the host: %v", err)
		}
		var settings map[string]map[string]any
		if err := toml.Unmarshal(snapshot, &settings); err != nil ||
			settings["models"]["default"].(map[string]any)["reasoning_effort"] != "high" ||
			settings["services"]["base_host"] != "example.org" || settings["limits"]["max_model_requests"] != int64(7) {
			t.Fatalf("unexpected snapshot %s: %v", snapshot, err)
		}
	}
	t.Setenv(requestLimitEnv, "7")
	for _, tier := range []responses.ServiceTier{responses.Standard, responses.Fast} {
		l := Launcher{ServiceTier: &tier}
		cfg, err := l.effectiveConfig(data, launchConfigCheck)
		if err != nil || cfg.tier != tier {
			t.Fatalf("CLI override lost: %q, %v", cfg.tier, err)
		}
	}
}

func TestRequestBudgetOverride(t *testing.T) {
	var launcher Launcher
	t.Setenv(requestLimitEnv, "")
	if err := os.Unsetenv(requestLimitEnv); err != nil {
		t.Fatal(err)
	}
	if _, err := launcher.effectiveConfig([]byte(testConfig+"[limits]\nmax_model_requests=0"), launchModel); err == nil {
		t.Error("accepted a zero request limit without an override")
	}
	for _, bad := range []string{"", "0", "-2", "sensitive"} {
		t.Setenv(requestLimitEnv, bad)
		if _, err := launcher.effectiveConfig([]byte(testConfig), launchModel); err == nil || strings.Contains(err.Error(), "sensitive") {
			t.Errorf("expected a redacted error for %q", bad)
		}
	}
	t.Setenv(requestLimitEnv, "1")
	if _, err := launcher.effectiveConfig([]byte(testConfig+"[limits]\nmax_model_requests='bad'"), launchModel); err == nil {
		t.Error("ignored an invalid TOML type")
	}
	for _, limits := range []string{"", "[limits]\nmax_model_requests=12", "[limits]\nmax_model_requests=0"} {
		cfg, err := launcher.effectiveConfig([]byte(testConfig+limits), launchModel)
		if err != nil || cfg.Limits.Requests != 1 {
			t.Errorf("expected a one-request relay budget, got %d: %v", cfg.Limits.Requests, err)
		}
	}
}

// Implement both sides of bind so that the test can rotate the host token
// or replace the local profile between catalog lookup and the next prediction.
type account struct {
	id, token string
}

func (a *account) Status(context.Context, string) (session.Status, error) {
	return session.Status{ID: a.id, Connected: true, Enabled: true}, nil
}

func (a *account) AccessTokenFor(_ context.Context, label, id string) (string, error) {
	if label != "lab" || id != a.id {
		return "", session.ErrLoginRequired
	}
	return a.token, nil
}

func (a *account) Models(_ context.Context, token string) ([]responses.Model, error) {
	if token != a.token {
		return nil, errors.New("wrong catalog token")
	}
	return []responses.Model{
		{Slug: "selected", AdditionalSpeedTiers: []string{"fast", "ultrafast"}},
		{Slug: "basic"},
	}, nil
}

func (a *account) Complete(_ context.Context, token, model string, tier responses.ServiceTier, data []byte) ([]byte, error) {
	if token != a.token || model != "selected" {
		return nil, errors.New("wrong model or stale token")
	}
	return append([]byte(tier), data...), nil
}

func (a *account) Probe(context.Context, string, string, responses.ServiceTier, []byte) (responses.ProbeResult, error) {
	return responses.ProbeResult{}, errors.New("unexpected live diagnostic")
}

func TestBindSpeedToProfileAndResumeRoute(t *testing.T) {
	a := &account{"original", "first"}
	var log bytes.Buffer
	l := Launcher{Profile: "lab", Profiles: a, Provider: a, Stderr: &log}
	if _, complete, err := l.bind(t.Context(), "basic", responses.Fast); err == nil || complete != nil || log.Len() != 0 {
		t.Fatal("bound an unadvertised tier")
	}
	for tier, route := range map[responses.ServiceTier]string{
		responses.Standard: "original", responses.Fast: "original_fast", responses.Ultrafast: "original_ultrafast",
	} {
		log.Reset()
		id, complete, err := l.bind(t.Context(), "selected", tier)
		if err != nil || id != route {
			t.Fatalf("unexpected relay route %q: %v", id, err)
		}
		if tier != responses.Standard && !strings.Contains(log.String(), tier.Name()) {
			t.Fatal("no usage notice for accelerated speed")
		}
		a.token += "-rotated"
		reply, err := complete(t.Context(), nil)
		if err != nil || string(reply) != string(tier) {
			t.Fatalf("lost bound tier after token refresh: %s, %v", reply, err)
		}
	}
}

func TestBindingRotatesTokensButPinsRegistrationAndModel(t *testing.T) {
	a := &account{"original", "first"}
	l := Launcher{Profile: "lab", Profiles: a, Provider: a, Stderr: io.Discard}
	if _, _, err := l.bind(t.Context(), "missing", responses.Standard); err == nil {
		t.Fatal("unavailable model accepted")
	}
	id, complete, err := l.bind(t.Context(), "selected", responses.Standard)
	if err != nil || id != "original" {
		t.Fatal(err)
	}
	a.token = "rotated"
	if _, err := complete(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	a.id = "replaced"
	if _, err := complete(t.Context(), nil); !errors.Is(err, session.ErrLoginRequired) {
		t.Fatal("switched accounts")
	}
}

func TestBindingRequiresUsageAnnouncement(t *testing.T) {
	a := &account{"original", "first"}
	reader, writer := io.Pipe()
	_ = reader.Close()
	defer func() { _ = writer.Close() }()
	l := Launcher{Profile: "lab", Profiles: a, Provider: a, Stderr: writer}
	if _, complete, err := l.bind(t.Context(), "selected", responses.Standard); !errors.Is(err, io.ErrClosedPipe) || complete != nil {
		t.Fatalf("bound a model after a failed usage announcement: %v", err)
	}
}

func fakePodman(t *testing.T) *bytes.Buffer {
	t.Helper()
	dir := t.TempDir()
	// Do not emit credential contents. The script checks the temporary files
	// before they are removed, then returns the argument list to the test.
	const script = `#!/bin/sh
set -eu
test -z "${NOCA_AGENT_SERVICES__AUTH_TOKEN-}" || exit 9
for arg do
    case "$arg" in
    --mount=type=bind,*)
        test "${arg%,readonly,relabel=private}" != "$arg"
        source=${arg#*src=}
        source=${source%%,*}
        test -s "$source"
        test "$(stat -c '%a' "$source")" = 600
        case "$source" in
        */service-key) test "$(cat "$source")" = fake-service-token ;;
        */model-key) test "$(cat "$source")" != fake-host-token ;;
        esac
        ;;
    esac
    printf '%s\n' "$arg"
done
`
	if err := os.WriteFile(filepath.Join(dir, "podman"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	t.Setenv("NOCA_AGENT_SERVICES__AUTH_TOKEN", "fake-service-token")
	return new(bytes.Buffer)
}

func TestPodmanArgumentsAndFileLifetime(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux tmpfs mounts")
	}
	out := fakePodman(t)
	t.Setenv(requestLimitEnv, "1")
	a := &account{"registration", "fake-host-token"}
	l := Launcher{ConfigDir: t.TempDir(), Volume: "state", Profile: "lab", Profiles: a, Provider: a, Stdout: out, Stderr: io.Discard}
	// NOCA's model validator strips surrounding whitespace before use.
	cfg := strings.Replace(testConfig, "selected", " selected ", 1)
	if err := os.WriteFile(filepath.Join(l.ConfigDir, "chatgpt.toml"), []byte(cfg), 0600); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"run", "--query", "one argument"}, {"resume", "--task-id", "one"}} {
		for _, image := range []string{"", "sha256:" + strings.Repeat("a", 64)} {
			out.Reset()
			l.ForkImage = image
			if err := l.Agent(t.Context(), args); err != nil {
				t.Fatal(err)
			}
			verifyArguments(t, out.String(), image, args)
		}
	}
}

type cancelOnOutput func()

func (cancel cancelOnOutput) Write(p []byte) (int, error) {
	cancel()
	return len(p), nil
}

func runtimeForCleanupTest(t *testing.T, failure string) string {
	t.Helper()
	// Simulate an interrupted client exiting before its container. Only the
	// matching cidfile may be used for the final stop.
	const script = `#!/bin/sh
set -eu
test -z "${NOCA_AGENT_SERVICES__AUTH_TOKEN-}"
case "$1" in
run)
    if test "$FAIL_AT" = before; then exit 125; fi
    trap 'exit 130' INT
    for arg do
        case "$arg" in
        --cidfile=*) printf 'owned' > "${arg#--cidfile=}" ;;
        esac
    done
    if test "$FAIL_AT" = after; then exit 125; fi
    printf 'ready'
    while :; do sleep 0.05; done
    ;;
stop)
    test "$#" = 4
    test "$2" = --ignore
    test "$3" = --time=2
    printf '%s' "$4" >> "$STOP_LOG"
    test "$(cat "${4#--cidfile=}")" = owned
    ;;
esac
`
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "podman"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	t.Setenv("STOP_LOG", filepath.Join(dir, "stop"))
	t.Setenv("FAIL_AT", failure)
	t.Setenv("NOCA_AGENT_SERVICES__AUTH_TOKEN", "fake-service-token")
	return dir
}

func TestPodmanCancellation(t *testing.T) {
	dir := runtimeForCleanupTest(t, "")
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	l := Launcher{Volume: "state", Stdout: cancelOnOutput(cancel), Stderr: io.Discard}
	command := l.podmanCommand("image", []string{"run"}, &podmanSnapshot{mode: launchModel, dir: dir})
	err := l.run(ctx, command)
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.ExitCode() != 130 || ctx.Err() != context.Canceled {
		t.Fatalf("expected a graceful interrupt, got %v (%v)", err, ctx.Err())
	}
	if got, err := os.ReadFile(filepath.Join(dir, "stop")); err != nil || string(got) != "--cidfile="+command.cidFile {
		t.Fatalf("wrong stop target %q: %v", got, err)
	}
}

func TestRuntimeClientFailure(t *testing.T) {
	l := Launcher{Volume: "state", Stdout: io.Discard, Stderr: io.Discard}
	for _, failure := range []string{"before", "after"} {
		dir := runtimeForCleanupTest(t, failure)
		cmd := l.podmanCommand("image", []string{"run"}, &podmanSnapshot{mode: launchModel, dir: dir})
		var exit *exec.ExitError
		if err := l.run(t.Context(), cmd); !errors.As(err, &exit) || exit.ExitCode() != 125 {
			t.Fatalf("lost runtime error: %v", err)
		}
		got, err := os.ReadFile(filepath.Join(dir, "stop"))
		if failure == "before" && !errors.Is(err, os.ErrNotExist) {
			t.Error("attempted a stop without a container ID")
		}
		if failure == "after" && (err != nil || string(got) != "--cidfile="+cmd.cidFile) {
			t.Errorf("expected one stop for owned container: %q, %v", got, err)
		}
	}
}

func verifyArguments(t *testing.T, args, image string, child []string) {
	t.Helper()
	if strings.Contains(args, "fake-") {
		t.Fatal("credential exposed in argv")
	}
	expected := []string{"--pull=never", "--network=pasta:-T,18427:", modelEnv + "BASE_URL=http://127.0.0.1:18427/p/registration/v1",
		"dst=/run/noca-model-key,readonly", "dst=/run/noca-service-key,readonly",
		"NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS=1\n", strings.Join(child, "\n") + "\n"}
	if image == "" {
		expected = append(expected, "NOCA_AGENT_LIMITS__MODEL_RETRIES=0")
	} else {
		expected = append(expected, modelEnv+"CHATGPT_PLAN=true", image)
	}
	for _, key := range expected {
		if !strings.Contains(args, key) {
			t.Errorf("missing %s", key)
		}
	}
	_, tail, _ := strings.Cut(args, "--mount=type=bind,src=")
	file, _, _ := strings.Cut(tail, ",")
	if _, err := os.Stat(filepath.Dir(file)); !os.IsNotExist(err) {
		t.Fatal("snapshot still present")
	}
}

func TestConfigAndControllerCommandsNeedNoProfile(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux tmpfs mounts")
	}
	out := fakePodman(t)
	t.Setenv("NOCA_AGENT_SERVICES__AUTH_TOKEN", "")
	l := Launcher{ConfigDir: t.TempDir(), Volume: "state", LocalTerminalPort: 18543, Stdout: out, Stderr: io.Discard}
	cfg := testConfig + "[services]\nca_file='/config/service-ca.pem'"
	if err := os.WriteFile(filepath.Join(l.ConfigDir, "chatgpt.toml"), []byte(cfg), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(l.ConfigDir, "service-ca.pem"), []byte("test-ca"), 0600); err != nil {
		t.Fatal(err)
	}
	const controller = "--network=pasta:-T,18543:18543"
	for _, tc := range []struct{ command, network string }{
		{"config", "--network=none"},
		{"pause", controller}, {"stop", controller},
		{"lite-request", controller}, {"lite-view", controller},
	} {
		out.Reset()
		if err := l.Agent(t.Context(), []string{tc.command}); err != nil {
			t.Fatal(err)
		}
		args := out.String()
		if !strings.Contains(args, tc.network+"\n") || !strings.Contains(args, "/p/offline/v1") ||
			!strings.Contains(args, "dst=/config/service-ca.pem,readonly") || strings.Contains(args, "service-key") {
			t.Errorf("%s: unexpected controller or model arguments", tc.command)
		}
	}
}

func TestServicesOnlyCommands(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux tmpfs mounts")
	}
	out := fakePodman(t)
	l := Launcher{ConfigDir: t.TempDir(), Volume: "state", LocalTerminalPort: 18543, Stdout: out, Stderr: io.Discard}
	t.Setenv(requestLimitEnv, "4")
	const services = "[services]\nbase_host='desktop.example'\nca_file='/config/service-ca.pem'\n[limits]\nmax_model_requests=0\n"
	if err := os.WriteFile(filepath.Join(l.ConfigDir, "chatgpt.toml"), []byte(services), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(l.ConfigDir, "service-ca.pem"), []byte("test-ca"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, image := range []string{"", "sha256:" + strings.Repeat("a", 64)} {
		l.ForkImage = image
		for _, tc := range []struct{ command, network string }{
			{"config", "--network=none"},
			{"lite-request", "--network=pasta:-T,18543:18543"},
			{"lite-view", "--network=pasta:-T,18543:18543"},
		} {
			out.Reset()
			if err := l.Agent(t.Context(), []string{tc.command}); err != nil {
				t.Fatal(err)
			}
			args := out.String()
			if !strings.Contains(args, tc.network+"\n") || !strings.Contains(args, "dst=/config/service-ca.pem,readonly") ||
				!strings.Contains(args, "dst=/run/noca-service-key,readonly") || strings.Contains(args, modelEnv) ||
				strings.Contains(args, "model-key") || !strings.Contains(args, requestLimitEnv+"=4\n") {
				t.Errorf("%s: expected only controller configuration", tc.command)
			}
		}
	}
}

func TestMissingOrInvalidModelRejectedBeforeLaunch(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux tmpfs mounts")
	}
	out := fakePodman(t)
	l := Launcher{ConfigDir: t.TempDir(), Volume: "state", Stdout: out, Stderr: io.Discard}
	for _, tc := range []struct {
		config string
		args   []string
	}{
		{"[services]", []string{"run"}},
		{"[services]", []string{"resume"}},
		{"[services]", []string{"config", "--check"}},
		{"[models.default]", []string{"config"}},
		{testConfig + "base_url='http://other'", []string{"lite-view"}},
	} {
		if err := os.WriteFile(filepath.Join(l.ConfigDir, "chatgpt.toml"), []byte(tc.config), 0600); err != nil {
			t.Fatal(err)
		}
		if err := l.Agent(t.Context(), tc.args); err == nil || out.Len() != 0 {
			t.Errorf("%q: expected model validation before launch", tc.args)
		}
	}
}

func TestOfflineCommandsNeedNeitherConfigNorProfile(t *testing.T) {
	out := fakePodman(t)
	l := Launcher{Volume: "state", Stdout: out, Stderr: io.Discard}
	for _, args := range [][]string{
		{"list"}, {"status", "--task-id", "one"}, {"result"}, {"events"}, {"respond", "--task-id", "one"}, {"replan"},
		{"lite-start"}, {"lite-tools"}, {"lite-status"}, {"lite-terminate"},
		{"--help"}, {"run", "--help"}, {"resume", "-h"}, {"unknown", "--help"},
	} {
		out.Reset()
		if err := l.Agent(t.Context(), args); err != nil || !strings.Contains(out.String(), "--network=none") ||
			strings.Contains(out.String(), "type=bind") || !strings.HasSuffix(out.String(), strings.Join(args, "\n")+"\n") {
			t.Errorf("offline %s: %v", args, err)
		}
	}
}

func TestInvalidCommandsDoNotLaunch(t *testing.T) {
	out := fakePodman(t)
	l := Launcher{Volume: "state", Stdout: out, Stderr: io.Discard}
	for _, args := range [][]string{nil, {"unknown"}, {"unknown", "--helpful"}, {"--other", "run"}} {
		if err := l.Agent(t.Context(), args); err == nil || out.Len() != 0 {
			t.Errorf("expected %q to be rejected before launch", args)
		} else if len(args) != 0 && !strings.Contains(err.Error(), "noca-chatgpt agent --help") {
			t.Errorf("expected a pointer to launcher help, got %v", err)
		}
	}
	l.ForkImage = "localhost/unpinned:latest"
	if err := l.Agent(t.Context(), []string{"list"}); err == nil {
		t.Fatal("accepted unpinned image")
	}
	l.ForkImage, l.Volume = "", "state,dst=/other"
	if err := l.Agent(t.Context(), []string{"list"}); err == nil {
		t.Fatal("accepted invalid volume")
	}
}
