// SPDX-License-Identifier: Apache-2.0

package responses_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/NVIDIA/NOCA/internal/chatgpt"
	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
)

type syntheticProfile struct{}

func (syntheticProfile) Status(context.Context, string) (session.Status, error) {
	return session.Status{ID: "example-registration", Connected: true, Enabled: true}, nil
}
func (syntheticProfile) AccessTokenFor(_ context.Context, label, id string) (string, error) {
	if label != "test" || id != "example-registration" {
		return "", session.ErrLoginRequired
	}
	return "synthetic-host-token", nil
}

// Only the OpenAI transport is simulated. Use the installed signed image,
// a fresh volume and a loopback-only dummy target with no controller.
func TestPodmanSignedAgent(t *testing.T) {
	if os.Getenv("NOCA_TEST_PODMAN") != "1" {
		t.Skip("set NOCA_TEST_PODMAN=1 on a rootless Podman host with the release image")
	}
	upstream := syntheticUpstream{wantTier: "priority"}
	invoke := podmanAgent(t, "", &upstream)
	task := invoke("run", "--task-id", "podman-test", "--mode", "sequential", "--query", "Which test window?")
	if task.Data.Status != "awaiting_input" || len(task.Data.Requests) != 1 {
		t.Fatalf("expected a question, got %+v", task.Data)
	}
	invoke("respond", "--task-id", "podman-test", "--request-id", task.Data.Requests[0].ID, "--answer", "First window")
	again := invoke("resume", "--task-id", "podman-test")
	if again.Data.Status != "awaiting_input" || len(again.Data.Requests) != 2 || upstream.calls.Load() != 2 {
		t.Fatalf("expected a second question from the resumed task, got %+v", again.Data)
	}
}

func testForkImage(t *testing.T) string {
	t.Helper()
	image, present := os.LookupEnv("NOCA_TEST_FORK_IMAGE")
	if present && strings.TrimSpace(image) == "" {
		t.Fatal("NOCA_TEST_FORK_IMAGE was set but empty")
	}
	return image
}

func TestPodmanForkPlanRecovery(t *testing.T) {
	image := testForkImage(t)
	if image == "" {
		t.Skip("set NOCA_TEST_FORK_IMAGE to the local fork image ID on a rootless Podman host")
	}
	upstream := syntheticUpstream{limitFirst: true, wantTier: "ultrafast"}
	invoke := podmanAgent(t, image, &upstream)
	paused := invoke("run", "--task-id", "quota-test", "--mode", "sequential", "--query", "Which test window?")
	if paused.Data.Status != "paused" || upstream.calls.Load() != 1 {
		t.Fatalf("expected one rejected request and a pause, got %+v", paused.Data)
	}
	// Inspect the checkpoint from a fresh, offline container before resuming.
	saved := invoke("status", "--task-id", "quota-test")
	if saved.Data.Status != "paused" || saved.Data.UsedRequests != 1 ||
		saved.Data.Checkpoint.ChatGPTError != "subscription_sharing_usage_limit_exceeded" {
		t.Fatalf("missing persisted plan interruption: %+v", saved.Data)
	}
	resumed := invoke("resume", "--task-id", "quota-test")
	if resumed.Data.Status != "awaiting_input" || len(resumed.Data.Requests) != 1 ||
		resumed.Data.Checkpoint.ChatGPTError != "" || resumed.Data.UsedRequests != 2 || upstream.calls.Load() != 2 {
		t.Fatalf("expected a fresh relay to recover and ask a question, got %+v", resumed.Data)
	}
}

func proofVolume(t *testing.T) string {
	t.Helper()
	volume, err := exec.CommandContext(t.Context(), "podman", "volume", "create").Output()
	if err != nil {
		t.Fatal(err)
	}
	name := strings.TrimSpace(string(volume))
	t.Cleanup(func() {
		if err := exec.CommandContext(context.Background(), "podman", "volume", "rm", name).Run(); err != nil {
			t.Errorf("remove test volume %s: %v", name, err)
		}
	})
	return name
}

func podmanAgent(t *testing.T, image string, upstream *syntheticUpstream) func(...string) agentResult {
	t.Helper()
	// The operator's host override takes precedence over the fixture's TOML.
	t.Setenv("NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS", "4")
	t.Setenv("NOCA_AGENT_SERVICES__AUTH_TOKEN", "synthetic-controller-token")
	name := proofVolume(t)
	var stdout bytes.Buffer
	// Both the relay and Podman can write diagnostics concurrently.
	stderr, err := os.CreateTemp(t.TempDir(), "diagnostics")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = stderr.Close() })
	l := chatgpt.Launcher{ConfigDir: t.TempDir(), Volume: name, Profile: "test", ForkImage: image,
		Profiles: syntheticProfile{}, Provider: responses.NewTestClient(upstream.send), Stdout: &stdout, Stderr: stderr}
	const config = `[models.default]
model = "gpt-podman-test"
api = "responses"
service_tier = "fast"
[services]
base_host = "127.0.0.1"
[limits]
model_retries = 0
max_model_requests = 4
`
	// Exercise a one-invocation override across plan recovery in the fork.
	if image != "" {
		tier := responses.Ultrafast
		l.ServiceTier = &tier
	}
	if err := os.WriteFile(filepath.Join(l.ConfigDir, "chatgpt.toml"), []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	return func(args ...string) agentResult {
		t.Helper()
		stdout.Reset()
		err := l.Agent(t.Context(), args)
		diagnostics, readErr := os.ReadFile(stderr.Name())
		if readErr != nil {
			t.Fatal(readErr)
		}
		if strings.Contains(stdout.String()+string(diagnostics), "synthetic-") {
			t.Fatal("credential or provider detail in agent output")
		}
		var result agentResult
		if err != nil || json.Unmarshal(stdout.Bytes(), &result) != nil || !result.OK {
			t.Fatalf("%s failed: %v\n%s\n%s", args[0], err, &stdout, diagnostics)
		}
		return result
	}
}

type agentResult struct {
	OK   bool
	Data struct {
		Status       string
		Requests     []struct{ ID string }
		UsedRequests int `json:"used_requests"`
		Checkpoint   struct {
			ChatGPTError string `json:"chatgpt_error"`
		}
	}
}

type syntheticUpstream struct {
	calls      atomic.Int32
	wantTier   string
	limitFirst bool
	action     func(int32, []byte) (string, string)
}

func (s *syntheticUpstream) send(req *http.Request) (*http.Response, error) {
	if req.Header.Get("Authorization") != "Bearer synthetic-host-token" || req.URL.Host != "api.openai.com" {
		return nil, errors.New("unexpected destination or credential")
	}
	reply := func(media, body string) *http.Response {
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {media}}, Body: io.NopCloser(strings.NewReader(body))}
	}
	if req.Method == http.MethodGet && req.URL.Path == "/v1/models" {
		return reply("application/json", `{"models":[{"visibility":"list","slug":"gpt-podman-test","service_tiers":[{"id":"priority"},{"id":"ultrafast"}]}]}`), nil
	}
	if req.Method != http.MethodPost || req.URL.Path != "/v1/responses" {
		return nil, errors.New("unexpected route")
	}
	defer func() { _ = req.Body.Close() }()
	body, err := io.ReadAll(req.Body)
	if err != nil || !bytes.Contains(body, []byte(`"name":"noca"`)) {
		return nil, errors.New("expected namespaced functions")
	}
	var payload struct {
		Tier string `json:"service_tier"`
	}
	if json.Unmarshal(body, &payload) != nil || payload.Tier != s.wantTier {
		return nil, errors.New("unexpected service tier")
	}
	n := s.calls.Add(1)
	if s.limitFirst && n == 1 {
		limit := reply("application/json", `{"error":{"code":"subscription_sharing_usage_limit_exceeded","message":"synthetic-private-detail"}}`)
		limit.StatusCode = http.StatusTooManyRequests
		return limit, nil
	}
	if s.action != nil {
		name, args := s.action(n, body)
		return toolReply(n, body, name, args)
	}
	if !s.limitFirst && n == 2 && !bytes.Contains(body, []byte("First window")) {
		return nil, errors.New("answer was lost")
	}
	return toolReply(n, body, "clarify", fmt.Sprintf(`{"question":"Which window %d?"}`, n))
}
func toolReply(n int32, body []byte, name, args string) (*http.Response, error) {
	if name == "" || !bytes.Contains(body, []byte(`"name":"`+name+`"`)) {
		return nil, errors.New("missing required tool or controller evidence")
	}
	quoted, err := json.Marshal(args)
	if err != nil {
		return nil, err
	}
	const template = `data: {"type":"response.completed","response":{"id":"resp-%[1]d","object":"response","created_at":1,"status":"completed","model":"gpt-podman-test","output":[{"type":"function_call","namespace":"noca","call_id":"call-%[1]d","id":"fc-%[1]d","name":"%[2]s","arguments":%[3]s,"status":"completed"}],"usage":{"input_tokens":2,"output_tokens":3,"total_tokens":5}}}`
	event := fmt.Sprintf(template, n, name, quoted) + "\n\n"
	return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(strings.NewReader(event))}, nil
}
