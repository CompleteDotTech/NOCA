// SPDX-License-Identifier: Apache-2.0

package responses_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"testing"

	"github.com/NVIDIA/NOCA/internal/chatgpt"
	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

// This test requires a disposable, authenticated NOCA terminal controller
// on host loopback. Only the inference transport is synthetic. The expected
// file contents must never be supplied in the task prompt.
func TestPodmanTerminalEvidence(t *testing.T) {
	if os.Getenv("NOCA_TEST_TERMINAL_PORT") == "" {
		t.Skip("requires a disposable terminal controller")
	}
	t.Setenv("NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS", "4")
	port, err := strconv.Atoi(os.Getenv("NOCA_TEST_TERMINAL_PORT"))
	if err != nil || port < 1 || port > 65535 || os.Getenv("NOCA_AGENT_SERVICES__AUTH_TOKEN") == "" {
		t.Fatal("configure a local terminal port and controller token")
	}
	marker := os.Getenv("NOCA_TEST_MARKER")
	if !regexp.MustCompile(`^noca-[a-z0-9]{8,40}$`).MatchString(marker) {
		t.Fatal("set NOCA_TEST_MARKER to the unique contents of proof.txt")
	}
	ctx := t.Context()
	dir := t.TempDir()
	ca, err := os.ReadFile(os.Getenv("NOCA_TEST_CA_FILE"))
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "service-ca.pem"), ca, 0600); err != nil {
		t.Fatal(err)
	}
	const config = `[models.default]
api="responses"
model="gpt-podman-test"
[services]
base_host="127.0.0.1"
ca_file="/config/service-ca.pem"
[limits]
model_retries=0
max_model_requests=4
`
	if err := os.WriteFile(filepath.Join(dir, "chatgpt.toml"), []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	upstream := &syntheticUpstream{action: terminalAction(marker)}
	var out bytes.Buffer
	image := testForkImage(t)
	l := chatgpt.Launcher{ConfigDir: dir, Volume: proofVolume(t), Profile: "test", ForkImage: image,
		LocalTerminalPort: port, Profiles: syntheticProfile{}, Provider: responses.NewTestClient(upstream.send), Stdout: &out, Stderr: os.Stderr}
	if err := l.Agent(ctx, []string{"run", "--mode", "sequential", "--task-id", "terminal-proof", "--query", "Read proof.txt using the terminal read_file tool and report its contents."}); err != nil {
		t.Fatal(err)
	}
	var r struct {
		OK   bool
		Data struct {
			Status string
			Final  struct{ Conclusion string }
		}
	}
	if err := json.Unmarshal(out.Bytes(), &r); err != nil {
		t.Fatal(err)
	}
	if !r.OK || r.Data.Status != "succeeded" || r.Data.Final.Conclusion != marker || upstream.calls.Load() != 4 {
		t.Fatalf("unexpected terminal outcome: status %s after %d predictions", r.Data.Status, upstream.calls.Load())
	}
}

var observation = regexp.MustCompile(`obs-[a-f0-9]{32}`)

func terminalAction(marker string) func(int32, []byte) (string, string) {
	return func(n int32, body []byte) (string, string) {
		switch n {
		case 1:
			return "propose_plan", `{"steps":[{"id":"s1","description":"Read proof.txt","profile":"terminal_use"}]}`
		case 2:
			return "terminal", `{"command":"read_file","path":"proof.txt"}`
		}
		obs := observation.Find(body)
		if obs == nil || !bytes.Contains(body, []byte(marker)) {
			return "", ""
		}
		if n == 3 {
			return "terminate", fmt.Sprintf(`{"status":"completed","conclusion":"%s","evidence":["%s"]}`, marker, obs)
		}
		return "assess", fmt.Sprintf(`{"conclusion":"%s","requirements":[{"requirement_id":"r1","status":"satisfied","reason":"Read proof.txt","evidence":[{"step_id":"s1","observation_id":"%s"}]}]}`, marker, obs)
	}

}
