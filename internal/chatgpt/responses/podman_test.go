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

func (syntheticProfile) Status(string) (session.Status, error) {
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
	t.Setenv("NOCA_AGENT_SERVICES__AUTH_TOKEN", "synthetic-controller-token")
	volume, err := exec.CommandContext(t.Context(), "podman", "volume", "create").Output()
	if err != nil {
		t.Fatal(err)
	}
	name := strings.TrimSpace(string(volume))
	t.Cleanup(func() {
		if err := exec.Command("podman", "volume", "rm", name).Run(); err != nil {
			t.Errorf("clean up test volume %s: %v", name, err)
		}
	})
	var calls atomic.Int32
	provider := responses.NewTestClient(func(req *http.Request) (*http.Response, error) {
		return syntheticUpstream(req, &calls)
	})
	var stdout, stderr bytes.Buffer
	l := chatgpt.Launcher{ConfigDir: t.TempDir(), Volume: name, Profile: "test",
		Profiles: syntheticProfile{}, Provider: provider, Stdout: &stdout, Stderr: &stderr}
	const config = `[models.default]
model = "gpt-podman-test"
api = "responses"
[services]
base_host = "127.0.0.1"
[limits]
model_retries = 0
max_model_requests = 4
`
	if err := os.WriteFile(filepath.Join(l.ConfigDir, "chatgpt.toml"), []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	invoke := func(args ...string) agentResult {
		t.Helper()
		stdout.Reset()
		stderr.Reset()
		err := l.Agent(t.Context(), args)
		if strings.Contains(stdout.String()+stderr.String(), "synthetic-") {
			t.Fatal("credential in agent output")
		}
		var result agentResult
		if err != nil || json.Unmarshal(stdout.Bytes(), &result) != nil || !result.OK {
			t.Fatalf("%s failed: %v\n%s\n%s", args[0], err, &stdout, &stderr)
		}
		return result
	}
	task := invoke("run", "--task-id", "podman-test", "--mode", "sequential", "--query", "Which test window?")
	if task.Data.Status != "awaiting_input" || len(task.Data.Requests) != 1 {
		t.Fatalf("expected a question, got %s\n%s", &stdout, &stderr)
	}
	invoke("respond", "--task-id", "podman-test", "--request-id", task.Data.Requests[0].ID, "--answer", "First window")
	again := invoke("resume", "--task-id", "podman-test")
	if again.Data.Status != "awaiting_input" || len(again.Data.Requests) != 2 || calls.Load() != 2 {
		t.Fatalf("expected a second question from the resumed task, got %s\n%s", &stdout, &stderr)
	}
}

type agentResult struct {
	OK   bool
	Data struct {
		Status   string
		Requests []struct{ ID string }
	}
}

func syntheticUpstream(req *http.Request, calls *atomic.Int32) (*http.Response, error) {
	if req.Header.Get("Authorization") != "Bearer synthetic-host-token" || req.URL.Host != "api.openai.com" {
		return nil, errors.New("unexpected destination or credential")
	}
	reply := func(media, body string) *http.Response {
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {media}}, Body: io.NopCloser(strings.NewReader(body))}
	}
	if req.Method == http.MethodGet && req.URL.Path == "/v1/models" {
		return reply("application/json", `{"models":[{"visibility":"list","slug":"gpt-podman-test"}]}`), nil
	}
	if req.Method != http.MethodPost || req.URL.Path != "/v1/responses" {
		return nil, errors.New("unexpected route")
	}
	defer func() { _ = req.Body.Close() }()
	body, err := io.ReadAll(req.Body)
	if err != nil || !bytes.Contains(body, []byte(`"name":"clarify"`)) || !bytes.Contains(body, []byte(`"name":"noca"`)) {
		return nil, errors.New("expected namespaced planner functions")
	}
	n := calls.Add(1)
	if n == 2 && !bytes.Contains(body, []byte("First window")) {
		return nil, errors.New("answer was lost")
	}
	const event = `data: {"type":"response.completed","response":{"id":"resp-%[1]d","object":"response","created_at":1,"status":"completed","model":"gpt-podman-test","output":[{"type":"function_call","namespace":"noca","call_id":"call-%[1]d","id":"fc-%[1]d","name":"clarify","arguments":"{\"question\":\"Which window %[1]d?\"}","status":"completed"}],"usage":{"input_tokens":2,"output_tokens":3,"total_tokens":5}}}`
	return reply("text/event-stream", fmt.Sprintf(event, n)+"\n\n"), nil
}
